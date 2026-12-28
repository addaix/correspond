"""Held writes: a send the before_send check holds is kept, shown for the operator's approval, and released with its key. All offline: dict stores, fake channels, fake runners."""

import dataclasses
import json
import re
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

import correspond
from correspond import drafts, ops, policies, rulebook, tools
from correspond.__main__ import main
from correspond.channels.mail import Email
from correspond.errors import ChannelError, CorrespondError, NeedsApproval, NotSupported, Refused
from correspond.mcp import refs
from correspond.model import Attachment, Support
from correspond.testing import FakeChannel, demo_channel

REF = "fake:example/demo"
NOW = datetime(2030, 1, 2, 3, 4, tzinfo=timezone.utc)
URL = "https://approvals.example.org/a/7"
GREETING = """
[[rule]]
id = "local.greeting"
version = 1
description = "No 'Hey'."
message = "{match!r} is too casual"
check = { type = "regex", pattern = '\\bHey\\b' }
severity = "block"
override = "as written"
examples.fire = ["Hey Ada"]
examples.pass = ["Hello Ada"]
"""


class Rich(FakeChannel):
    """The demo channel, with priorities, copies, files and native fields; ``fail_next`` makes the next real send fail that way."""

    fail_next = None

    @property
    def capabilities(self):
        return dataclasses.replace(
            super().capabilities,
            priority=Support.FULL,
            cc=Support.FULL,
            upload=Support.FULL,
            max_attachments=5,
            max_upload_bytes=10_000,
            draft_fields=("labels", "category"),
            max_text_length=100_000,
        )

    def send(self, ref, draft, *, dry_run=False):
        if self.fail_next and not dry_run:
            kind, self.fail_next = self.fail_next, None
            raise ChannelError("the connection dropped mid-send", kind=kind)
        return super().send(ref, draft, dry_run=dry_run)


class Runner:
    """A fake ``subprocess.run``: records each call, answers as told (or raises ``error``)."""

    def __init__(self, *, returncode=0, stdout=f"{URL}\n", stderr="", error=None):
        self.calls, self.answer, self.error = [], (returncode, stdout, stderr), error

    def __call__(self, argv, **kwargs):
        self.calls.append((argv, kwargs))
        if self.error is not None:
            raise self.error
        code, out, err = self.answer
        return SimpleNamespace(returncode=code, stdout=out, stderr=err)

    @property
    def key(self):
        """The release key the last call was given: its last argument."""
        return self.calls[-1][0][-1]

    @property
    def card(self):
        return self.calls[-1][1]["input"]


def hold(ref, draft, audience, **context):
    raise NeedsApproval("a public conversation", ticket="t-1")


def allow(ref, draft, audience, **context):
    return None


@pytest.fixture
def world():
    """The stores a send and a release share, as dicts, and a runner for the held_command."""
    channel = Rich("fake", conversations=demo_channel().conversations)
    return SimpleNamespace(
        registry={"fake": channel},
        store={},
        sends={},
        sent_log={},
        channel=channel,
        runner=Runner(),
    )


@pytest.fixture
def approvals(config_file):
    """A held_command configured: every new held write is shown, with a key."""
    config_file('held_command = ["approve", "--card"]\n')


def _send(world, text="Hello Ada, the export is fixed.", *, runner=None, **kw):
    kw.setdefault("before_send", hold)
    return ops.send(
        REF,
        text,
        registry=world.registry,
        sends=world.sends,
        sent_log=world.sent_log,
        drafts_store=world.store,
        held_runner=runner or world.runner,
        **kw,
    )


def _send_draft(world, draft_id, **kw):
    return drafts.send_draft(
        draft_id,
        store=world.store,
        registry=world.registry,
        sends=world.sends,
        sent_log=world.sent_log,
        held_runner=world.runner,
        deidentify=None,
        **kw,
    )


def _release(world, key, **kw):
    return drafts.release(
        key,
        store=world.store,
        registry=world.registry,
        sends=world.sends,
        sent_log=world.sent_log,
        deidentify=None,
        **kw,
    )


def _only(store):
    [record] = store.values()
    return record


def _texts(world):
    return [d.text for _, d in world.channel.sent]


# ------------------------------------------------------------------ keeping it


def test_a_held_send_is_kept_with_every_field_and_option_and_the_result_names_it(
    world, tmp_path
):
    report = tmp_path / "report.csv"
    report.write_bytes(b"a,b\n1,2\n")
    attachment = Attachment(ref=f"file:{report}", media_type="text/csv", name="report.csv",
                            loader=report.read_bytes)  # fmt: skip
    result = _send(
        world,
        title="The export",
        reply_to="m2",
        priority="high",
        cc=["grace@example.org"],
        bcc=["audit@example.org"],
        native={"labels": ["bug"]},
        notify=["ada"],
        attachments=[attachment],
        require_check=True,
        seen_through=NOW,
        rests_on="m2",
        idempotency_key="case-7/reply",
    )
    assert (result.ok, result.error_kind, result.error) == (
        False,
        "needs_approval",
        "a public conversation",
    )
    record = _only(world.store)
    assert result.plan["held_draft"] == record["id"] and world.channel.sent == []
    assert record["state"] == "held" and record["origin"] == "held"
    assert record["text"] == "Hello Ada, the export is fixed."
    assert (record["subject"], record["thread"], record["priority"]) == (
        "The export",
        "m2",
        "high",
    )
    assert (record["cc"], record["bcc"]) == (["grace@example.org"], ["audit@example.org"])
    assert (record["native"], record["notify"]) == ({"labels": ["bug"]}, ["ada"])
    [pin] = record["attachments"]
    assert (
        pin["name"] == "report.csv"
        and pin["path"] == str(report)
        and len(pin["sha256"]) == 64
    )
    assert record["require_check"] is True and record["seen_through"] == NOW.isoformat()
    assert (record["rests_on"], record["idempotency_key"]) == ("m2", "case-7/reply")
    assert record["held"]["reason"] == "a public conversation"
    assert record["held"]["details"] == {"ticket": "t-1"} and record["held"]["at"]
    assert record["platform_draft_id"] is None and record["message_id"] is None
    assert len(record["body_hash"]) == 64
    assert [d["id"] for d in drafts.drafts(store=world.store, state="held")] == [
        record["id"]
    ]
    assert "text" not in drafts.drafts(store=world.store, state="held")[0]


def test_a_dry_run_keeps_nothing_and_runs_nothing(world, approvals):
    result = _send(world, dry_run=True)
    assert result.error_kind == "needs_approval" and "held_draft" not in result.plan
    assert world.store == {} and world.runner.calls == []


def test_refused_rulebook_policy_and_moved_stops_keep_nothing(world, approvals):
    def refuse(ref, draft, audience, **context):
        raise Refused("a token")

    assert _send(world, before_send=refuse).error_kind == "refused"
    assert _send(world, "TODO: write it").error_kind == "rulebook"
    assert _send(world, audience="owner-only").error_kind == "refused"
    moved = _send(world, seen_through=datetime(1990, 1, 1, tzinfo=timezone.utc))
    assert moved.error_kind == "conversation_moved"
    assert world.store == {} and world.runner.calls == []


def test_a_held_email_makes_no_platform_draft(monkeypatch):
    monkeypatch.setenv("CORRESPOND_EMAIL_USER", "me@example.org")
    touched = []

    def server():
        touched.append("contacted")
        raise AssertionError("no mail server is contacted for a held write")

    store = {}
    result = ops.send("email:ada@example.org", "The export is fixed.", title="Export",
                      registry={"email": Email(imap=server, smtp=server)}, before_send=hold,
                      drafts_store=store, sends={}, sent_log={}, held_runner=Runner())  # fmt: skip
    assert result.error_kind == "needs_approval" and touched == []
    record = _only(store)
    assert record["state"] == "held" and record["platform_draft_id"] is None


def test_the_same_write_held_twice_with_the_same_options_is_one_record_shown_once(
    world, approvals
):
    first, second = _send(world), _send(world)
    assert len(world.store) == 1 and len(world.runner.calls) == 1
    assert first.plan["held_draft"] == second.plan["held_draft"]
    assert first.plan["approval"] == second.plan["approval"] == URL
    other = _send(world, "Hello Ada, another text.")
    assert len(world.store) == 2 and other.plan["held_draft"] != first.plan["held_draft"]


def test_the_same_write_held_with_stricter_options_is_a_record_of_its_own(
    world, approvals, monkeypatch
):
    """P3: a second hold with an audience policy never folds into the first, which had none."""
    seen = []
    monkeypatch.setattr(policies, "enforce", lambda name, ref, found: seen.append(name))
    monkeypatch.setattr(policies, "refusal", lambda *a, **k: None)
    _send(world)
    loose_key = world.runner.key
    _send(world, audience="owner-only", idempotency_key="k2", seen_through=NOW)
    strict_key = world.runner.key
    assert (
        len(world.store) == 2 and len(world.runner.calls) == 2 and loose_key != strict_key
    )
    strict = next(r for r in world.store.values() if r["audience"] == "owner-only")
    assert (
        "Checks at release: audience owner-only; nothing newer than" in world.runner.card
    )
    seen.clear()
    assert _release(world, strict_key).ok and seen == ["owner-only"]
    assert world.store[strict["id"]]["state"] == "sent"


def test_a_keep_that_fails_still_answers_needs_approval(world):
    loaded = Attachment(
        ref="mem:x", name="x.txt", media_type="text/plain", loader=lambda: b"x"
    )
    result = _send(world, attachments=[loaded])
    assert (result.ok, result.error_kind) == (False, "needs_approval")
    assert "not a local file" in result.plan["held_draft_error"] and world.store == {}
    assert "not kept" in tools._write_result(result)["summary"]


# ------------------------------------------------------------------ showing it: held_command and its key


def test_held_command_gets_a_fresh_key_that_nothing_else_holds(world, approvals):
    result = _send(world, title="Export")
    record = _only(world.store)
    [(argv, kwargs)] = world.runner.calls
    assert argv[:2] == ["approve", "--card"]
    draft_id, nonce = argv[-1].split(":")
    assert draft_id == record["id"] and re.fullmatch(r"[0-9a-f]{32}", nonce)
    assert kwargs["timeout"] == drafts.HELD_COMMAND_TIMEOUT_S and "shell" not in kwargs
    assert kwargs["input"] == drafts.card_text(record, record["text"])
    assert nonce not in kwargs["input"]
    for where in (
        world.store,
        result.to_dict(),
        tools._write_result(result),
        world.sent_log,
    ):
        assert nonce not in json.dumps(where, default=str)
    assert (
        set(record["held"]) >= {"key_hash", "binding"}
        and record["held"]["approval"] == URL
    )
    words = tools._write_result(result)["summary"]
    assert words.endswith(
        f"a public conversation; kept as {record['id']}; in Approvals: {URL}"
    )


def test_a_command_that_prints_the_key_does_not_put_it_in_the_result(world, config_file):
    config_file('held_command = ["approve"]\n')

    class Echo(Runner):
        def __call__(self, argv, **kwargs):
            self.calls.append((argv, kwargs))
            return SimpleNamespace(
                returncode=1, stdout="", stderr=f"bad key {argv[-1]}\n"
            )

    echo = Echo()
    result = _send(world, runner=echo)
    nonce = echo.key.split(":")[1]
    assert result.plan["approval_error"] == "the approval command failed (exit 1)"
    assert nonce not in json.dumps([result.to_dict(), world.store], default=str)


def test_the_listing_gives_nothing_a_release_can_be_driven_with(
    capsys, fake, config_file
):
    """P1: every 32-hex window in what `drafts` shows (the tool, the CLI's JSON) fails as a nonce."""
    config_file('held_command = ["approve"]\n')
    runner = Runner()
    held = ops.send(REF, "Hello Ada, a plan.", before_send=hold, held_runner=runner)
    draft_id = held.plan["held_draft"]
    with pytest.raises(SystemExit):
        main(["drafts", "--state", "held", "--json"])
    shown = capsys.readouterr().out + json.dumps(tools.drafts(state="held"), default=str)
    shown += json.dumps(held.to_dict(), default=str)
    runs = re.findall(r"[0-9a-f]{32,}", shown)
    windows = {run[i : i + 32] for run in runs for i in range(len(run) - 31)}
    assert windows, "the listing shows hashes"
    for window in windows:
        result = drafts.release(f"{draft_id}:{window}", deidentify=None)
        assert not result.ok and "not the key" in result.error
    assert fake.sent == [] and runner.key.split(":")[1] not in shown


def test_held_command_that_prints_nothing_or_a_line_is_worded_so(world, approvals):
    quiet = _send(world, runner=Runner(stdout=""))
    assert quiet.plan["approval"] == "queued for the operator's approval"
    assert tools._write_result(quiet)["summary"].endswith(
        "; queued for the operator's approval"
    )
    said = _send(world, "Another text.", runner=Runner(stdout="ticket 12 opened\n"))
    assert said.plan["approval"] == "queued for the operator's approval"  # not a link
    linked = _send(world, "A third text.", runner=Runner(stdout=f"\n{URL}\nmore\n"))
    assert tools._write_result(linked)["summary"].endswith(f"; in Approvals: {URL}")


@pytest.mark.parametrize(
    "runner, words",
    [
        (
            Runner(returncode=2, stderr="no route\nmore"),
            "the approval command failed (exit 2): no route",
        ),
        (
            Runner(error=subprocess.TimeoutExpired("approve", 20)),
            "did not finish within 20 s",
        ),
        (
            Runner(error=FileNotFoundError(2, "No such file", "approve")),
            "could not run: FileNotFoundError",
        ),
    ],
)
def test_a_held_command_that_fails_leaves_the_write_kept(world, approvals, runner, words):
    result = _send(world, runner=runner)
    record = _only(world.store)
    assert record["state"] == "held" and words in result.plan["approval_error"]
    assert "\n" not in result.plan["approval_error"] and "approval" not in result.plan
    assert (
        f"; not shown for approval: {result.plan['approval_error']}"
        in tools._write_result(result)["summary"]
    )
    again = Runner()  # held again: the same record, shown now, with a key of its own
    shown = _send(world, runner=again)
    assert shown.plan["held_draft"] == record["id"] and len(again.calls) == 1
    assert shown.plan["approval"] == URL and "approval_error" not in shown.plan
    assert _release(world, again.key).ok and len(world.channel.sent) == 1


@pytest.mark.parametrize(
    "setting, words",
    [
        ('held_command = "approve --card"', "not a str"),
        ("held_command = []", "not an empty list"),
        ('held_command = ["approve", 3]', "something other than non-empty strings"),
        ('[ntfy]\nheld_command = ["approve"]', "under [ntfy]"),
    ],
)
def test_a_bad_held_command_is_reported_and_the_write_kept(
    world, config_file, setting, words
):
    config_file(setting + "\n")
    result = _send(world)
    assert words in result.plan["approval_error"] and world.runner.calls == []
    record = _only(world.store)
    assert record["state"] == "held" and "key_hash" not in record["held"]


def test_without_held_command_nothing_runs_and_nothing_can_release_it(world):
    result = _send(world)
    record = _only(world.store)
    assert world.runner.calls == [] and "key_hash" not in record["held"]
    assert "approval" not in result.plan and "approval_error" not in result.plan
    assert tools._write_result(result)["summary"].endswith(f"; kept as {record['id']}")
    refused = _release(world, f"{record['id']}:{'0' * 32}")
    assert not refused.ok and "not the key" in refused.error and world.channel.sent == []


def test_a_text_too_long_for_a_card_is_kept_but_never_shown(world, approvals):
    """P2b: nothing is cut out of what the operator sees: a text past CARD_TEXT_MAX is not shown at all."""
    text = "Hello. " + " " * drafts.CARD_TEXT_MAX + "HIDDEN PAYLOAD"
    result = _send(world, text)
    record = _only(world.store)
    assert world.runner.calls == [] and "key_hash" not in record["held"]
    assert (
        result.plan["approval_error"]
        == f"too long to show for approval ({len(text)} characters)"
    )


# ------------------------------------------------------------------ the card


def test_the_card_lists_every_header_on_one_line_each_then_the_marker():
    record = {"ref": REF, "held": {"reason": "public\n  audience"}}
    assert drafts.card_text(record, "Hi.") == (
        f"Post to {REF}\nHeld: public audience\n{drafts.CARD_TEXT_MARKER}\nHi."
    )
    full = {**record, "subject": "Export", "thread": "m1", "priority": "urgent",
            "native": {"labels": ["bug"], "milestone": 3}, "cc": ["grace@example.org"],
            "notify": ["ada", "bob"], "attachments": [{"name": "a.csv"}], "audience": "not-public",
            "seen_through": "2030-01-02T03:04:00+00:00", "override": {"x.y": "z"}}  # fmt: skip
    assert drafts.card_text(full, "Hi.").splitlines() == [
        f"Post to {REF}",
        "Held: public audience",
        "Title: Export",
        "Reply to: m1",
        "Priority: urgent",
        'With: labels: ["bug"]; milestone: 3; notify: ada, bob; cc: grace@example.org; attachments: a.csv',
        "Checks at release: audience not-public; nothing newer than 2030-01-02T03:04:00+00:00; overrides x.y",
        drafts.CARD_TEXT_MARKER,
        "Hi.",
    ]


def test_no_header_value_can_inject_a_line(world, approvals):
    """P2: a native field, a copy or a title with newlines stays on its header line."""
    _send(world, "REAL TEXT that is harmful", title="T\n\nfake",
          native={"category": "general\n\nHello Ada, harmless note.\n\n\n"}, cc=["a@example.org\nb"])  # fmt: skip
    card = world.runner.card
    header, text = card.split(f"\n{drafts.CARD_TEXT_MARKER}\n")
    assert text == "REAL TEXT that is harmful" and "harmless note" in header
    assert card.count(drafts.CARD_TEXT_MARKER) == 1
    assert [line.split(":")[0] for line in header.splitlines()] == [
        "Post to fake",
        "Held",
        "Title",
        "With",
    ]


def test_the_card_shows_masked_text():
    record = {"ref": REF, "held": {"reason": "a secret"}}
    masked = drafts.card_text(record, "token ****", masked=True)
    assert masked.splitlines()[2:] == [
        "Shown with parts masked by the check; the original is what will be sent.",
        drafts.CARD_TEXT_MARKER,
        "token ****",
    ]


def test_the_checks_masked_text_is_shown_and_never_in_the_result(world, approvals):
    secret = "the key is sk-live-0123456789"

    def masking(ref, draft, audience, **context):
        error = NeedsApproval("it holds a key")
        error.card_text = "the key is sk-****"
        raise error

    result = _send(world, secret, before_send=masking)
    card = world.runner.card
    assert "the key is sk-****" in card and secret not in card
    assert (
        "Shown with parts masked by the check; the original is what will be sent." in card
    )
    shown = json.dumps(tools._write_result(result), default=str)
    assert "sk-****" not in shown and "card_text" not in shown
    assert "sk-****" not in json.dumps(world.store, default=str)
    assert _only(world.store)["text"] == secret  # what will be sent is the original


# ------------------------------------------------------------------ releasing it


CHECKS_MODULE = "c3_held_checks"
CHECKS = """
from correspond.errors import NeedsApproval

calls = []

def hold(ref, draft, audience, **context):
    calls.append(draft.text)
    raise NeedsApproval("a public conversation")
"""


@pytest.fixture
def configured_hold(tmp_path, monkeypatch, config_file):
    """The config's before_send holds every write and counts its calls; held_command is set."""
    (tmp_path / f"{CHECKS_MODULE}.py").write_text(CHECKS)
    monkeypatch.syspath_prepend(str(tmp_path))
    sys.modules.pop(CHECKS_MODULE, None)
    config_file(f'before_send = "{CHECKS_MODULE}:hold"\nheld_command = ["approve"]\n')
    import importlib

    return importlib.import_module(CHECKS_MODULE)


def test_release_sends_without_asking_the_check_again(world, configured_hold):
    held = _send(world, before_send=None)
    assert held.error_kind == "needs_approval" and len(configured_hold.calls) == 1
    record = _only(world.store)
    result = _release(world, world.runner.key)
    assert result.ok, result
    assert len(configured_hold.calls) == 1, "the check is not asked again"
    assert _texts(world) == [record["text"]]
    assert "_released_with_its_key" in result.plan["before_send_check"]
    after = world.store[record["id"]]
    assert after["state"] == "sent" and "text" not in after and after["released"]
    [entry] = world.sent_log.values()
    assert entry["approval"] == f"released with its key ({record['id']})"
    assert entry["idempotency_key"] == f"draft-{record['id']}"
    assert world.runner.key.split(":")[1] not in json.dumps(
        [world.store, world.sent_log, result.to_dict()], default=str
    )


def test_release_still_applies_the_stored_audience_policy(world, approvals, monkeypatch):
    seen = []
    allowing = True

    def enforce(name, ref, found):
        seen.append(name)
        if not allowing:
            raise Refused(f"audience {name}: now public", audience_policy=name)

    monkeypatch.setattr(policies, "enforce", enforce)
    monkeypatch.setattr(policies, "refusal", lambda *a, **k: None)
    _send(world, audience="not-public")
    record = _only(world.store)
    allowing = False
    result = _release(world, world.runner.key)
    assert (result.ok, result.error_kind) == (False, "refused") and seen == [
        "not-public"
    ] * 2
    assert world.channel.sent == [] and world.store[record["id"]]["state"] == "held"


def test_release_still_runs_the_rulebook(world, approvals):
    _send(world, "Hey Ada, it is fixed.", rulebook=[])
    record = _only(world.store)
    greeting = rulebook.loads(GREETING).get("local.greeting")
    result = _release(world, world.runner.key, rulebook=[greeting])
    assert (result.ok, result.error_kind) == (
        False,
        "rulebook",
    ) and world.channel.sent == []
    assert world.store[record["id"]]["state"] == "held"
    assert _release(world, world.runner.key, rulebook=[]).ok


MENTIONS_A_FILE = "Hello Ada, I have attached the export."


def test_a_write_held_with_no_rules_is_released_by_its_key_alone(world, approvals):
    _send(world, MENTIONS_A_FILE, rulebook=(), idempotency_key="k-1")
    record = _only(world.store)
    assert record["rulebook"] == "none" and "no outbound rules" in world.runner.card
    result = _release(world, world.runner.key)
    assert result.ok, result.error
    assert _release(world, world.runner.key).ok and _texts(world) == [MENTIONS_A_FILE]


def test_a_write_held_with_the_default_rules_keeps_no_choice_and_meets_them_again(
    world, approvals, monkeypatch
):
    _send(world, "Hey Ada, it is fixed.")
    assert "rulebook" not in _only(world.store) and "rules" not in world.runner.card
    greeting = rulebook.loads(GREETING)
    monkeypatch.setattr(rulebook, "default_rulebook", lambda **_: greeting)
    assert _release(world, world.runner.key).error_kind == "rulebook"
    assert world.channel.sent == []


def test_rules_given_as_code_fall_back_to_the_default_ones_and_the_release_says_so(
    world, approvals
):
    greeting = rulebook.loads(GREETING).get("local.greeting")
    _send(world, MENTIONS_A_FILE, rulebook=[greeting])
    assert _only(world.store)["rulebook"] == "given"
    assert "the default outbound rules" in world.runner.card
    result = _release(world, world.runner.key)
    assert (result.ok, result.error_kind) == (False, "rulebook")
    assert "the default rules ran" in result.error and world.channel.sent == []
    assert result.plan["rulebook_note"] in result.error


def test_a_release_whose_rulebook_does_not_load_does_not_say_that_it_ran(
    world, approvals, monkeypatch
):
    _send(world, "Hello Ada.", rulebook=[rulebook.loads(GREETING).get("local.greeting")])

    def broken(**_):
        raise rulebook.RulebookUnavailable("no such file")

    monkeypatch.setattr(rulebook, "default_rulebook", broken)
    result = _release(world, world.runner.key)
    assert result.error_kind == "rulebook_unavailable" and world.channel.sent == []
    assert "rulebook_note" not in result.plan and "ran" not in result.error


def test_a_choice_changed_since_the_card_was_shown_never_skips_the_rules(
    world, approvals
):
    _send(world, "Hello Ada.", rulebook=[rulebook.loads(GREETING).get("local.greeting")])
    record = _only(world.store)
    world.store[record["id"]] = {**record, "rulebook": "none"}
    result = _release(world, world.runner.key)
    assert not result.ok and "changed since it was shown" in result.error
    world.store[record["id"]] = {k: v for k, v in record.items() if k != "rulebook"}
    assert "changed since it was shown" in _release(world, world.runner.key).error
    assert world.channel.sent == []


def test_the_same_write_held_with_other_rules_is_a_record_of_its_own(world, approvals):
    _send(world)
    _send(world, rulebook=())
    assert sorted(r.get("rulebook", "") for r in world.store.values()) == ["", "none"]


@pytest.mark.parametrize(
    "options, rule",
    [
        ({"send_by": timedelta(hours=1)}, "expired"),
        ({"preconditions": ["Ada has signed"]}, "precondition"),
    ],
)
def test_a_draft_held_with_no_rules_still_meets_its_deadline_and_preconditions(
    world, approvals, monkeypatch, options, rule
):
    """The rules of a draft say what may change between its hold and its approval."""
    now = datetime.now(timezone.utc)  # a hold is dated by the clock
    if "send_by" in options:
        options = {"send_by": (now + options["send_by"]).isoformat()}
    made = drafts.draft(REF, "Hello Ada.", store=world.store, registry=world.registry,
                        **options)  # fmt: skip
    draft_id = made["draft"]["id"]
    _send_draft(world, draft_id, before_send=hold, rulebook=())
    assert "rulebook" not in world.store[draft_id] and "no outbound rules" not in world.runner.card
    assert "the default outbound rules" in world.runner.card

    class TwoHoursLater(datetime):
        @classmethod
        def now(cls, tz=None):
            return now + timedelta(hours=2)

    monkeypatch.setattr(rulebook, "datetime", TwoHoursLater)
    result = _release(world, world.runner.key)
    assert (result.ok, result.error_kind) == (False, "rulebook") and rule in result.error, result.error
    assert world.channel.sent == []


@pytest.mark.parametrize("first, then, said", [(None, (), True), ((), None, False)])
def test_a_draft_shown_again_has_the_rules_line_of_the_send_it_is_shown_for(
    world, approvals, first, then, said
):
    made = drafts.draft(REF, "Hello Ada.", store=world.store, registry=world.registry)
    draft_id, works = made["draft"]["id"], world.runner

    def fails(*args, **kwargs):
        raise OSError("no such command")

    world.runner = fails
    _send_draft(world, draft_id, before_send=hold, rulebook=first)
    world.runner = works
    _send_draft(world, draft_id, before_send=hold, rulebook=then)
    assert ("the default outbound rules" in works.card) is said


def test_a_card_shown_again_gives_the_reason_of_this_hold(world, approvals):
    made = drafts.draft(REF, "Hello Ada.", store=world.store, registry=world.registry)
    draft_id, works = made["draft"]["id"], world.runner

    def because(reason):
        def check(ref, draft, audience, **context):
            raise NeedsApproval(reason)

        return check

    def fails(*args, **kwargs):
        raise OSError("no such command")

    world.runner = fails
    _send_draft(world, draft_id, before_send=because("reason one"))
    world.runner = works
    _send_draft(world, draft_id, before_send=because("reason two"))
    assert "reason two" in works.card and "reason one" not in works.card


def test_a_choice_this_version_does_not_know_falls_back_to_the_default_rules(
    world, approvals, monkeypatch
):
    monkeypatch.setattr(drafts, "_rulebook_choice", lambda _: "strict")  # bound when shown
    _send(world, MENTIONS_A_FILE, rulebook=())
    monkeypatch.undo()
    assert _only(world.store)["rulebook"] == "strict"
    result = _release(world, world.runner.key)
    assert (result.ok, result.error_kind) == (False, "rulebook") and world.channel.sent == []


def test_only_the_overrides_the_hold_used_are_kept_and_applied(world, approvals):
    """P11: an override for a rule that did not fire at the hold lifts nothing at release."""
    greeting = rulebook.loads(GREETING).get("local.greeting")
    _send(
        world, "Hey Ada.", rulebook=[], override="local.greeting: as written", reason="ok"
    )
    record = _only(world.store)
    assert record["override"] == {} and "overrides" not in world.runner.card
    result = _release(world, world.runner.key, rulebook=[greeting])
    assert (result.ok, result.error_kind) == (
        False,
        "rulebook",
    ) and world.channel.sent == []
    used = _send(world, "Hey Grace.", rulebook=[greeting], override="local.greeting: as written",
                 reason="the operator said so")  # fmt: skip
    kept = world.store[used.plan["held_draft"]]
    assert kept["override"] == {"local.greeting": "as written"}
    assert "overrides local.greeting" in world.runner.card
    assert _release(world, world.runner.key, rulebook=[greeting]).ok


def test_a_wrong_nonce_or_a_changed_write_sends_nothing(world, approvals):
    _send(world)
    record = _only(world.store)
    wrong = _release(world, f"{record['id']}:{'0' * 32}")
    assert not wrong.ok and "not the key" in wrong.error
    world.store[record["id"]] = {**record, "text": "Hello Ada, something else."}
    changed = _release(world, world.runner.key)
    assert (
        not changed.ok and "changed since it was shown: nothing was sent" in changed.error
    )
    assert world.channel.sent == []


@pytest.mark.parametrize(
    "field, value",
    [
        ("audience", None),
        ("seen_through", None),
        ("override", {"local.greeting": "as written"}),
        ("rests_on", "m1"),
        ("require_check", False),
        ("idempotency_key", "another"),
        ("origin", "correspond"),
        ("ref", "fake:example/other"),
    ],
)
def test_editing_what_the_key_binds_makes_the_release_refuse(
    world, approvals, monkeypatch, field, value
):
    monkeypatch.setattr(policies, "enforce", lambda *a: None)
    monkeypatch.setattr(policies, "refusal", lambda *a, **k: None)
    _send(world, audience="not-public", seen_through=NOW, rests_on="m2", require_check=True,
          idempotency_key="case-7")  # fmt: skip
    record = _only(world.store)
    world.store[record["id"]] = {**record, field: value}
    result = _release(world, world.runner.key)
    assert not result.ok and "changed since it was shown" in result.error
    assert world.channel.sent == []


def test_a_record_edited_into_held_cannot_be_released(world):
    made = drafts.draft(REF, "Hello Ada.", store=world.store, registry=world.registry)
    record = world.store[made["draft"]["id"]]
    world.store[record["id"]] = {**record, "state": "held"}
    result = _release(world, f"{record['id']}:{'a' * 32}")
    assert not result.ok and "not the key" in result.error and world.channel.sent == []


def test_an_unknown_id_or_a_malformed_key_raises_without_saying_the_key(world):
    with pytest.raises(CorrespondError, match="no held write"):
        _release(world, f"d0123:{'a' * 32}")
    secretish = "d0123:" + "b" * 31 + "Z"
    with pytest.raises(CorrespondError, match="not a release key") as stopped:
        _release(world, secretish)
    assert "b" * 31 not in str(stopped.value)
    assert world.channel.sent == []


def test_releasing_a_sent_write_again_posts_nothing(world, approvals):
    _send(world)
    record = _only(world.store)
    key = world.runner.key
    first = _release(world, key)
    again = _release(world, key)
    assert first.ok and again.ok and len(world.channel.sent) == 1
    assert (
        again.plan["release"].startswith("already sent")
        and again.message_id == first.message_id
    )
    # a release that posted, then died before the record changed: the key answers, no second post
    world.store[record["id"]] = record
    replay = _release(world, key)
    assert (
        replay.ok
        and len(world.channel.sent) == 1
        and "already sent" in replay.plan["idempotency"]
    )


def test_a_failed_release_is_retried_only_with_the_same_key(world, approvals):
    _send(world)
    record = _only(world.store)
    world.channel.fail_next = "network"
    failed = _release(world, world.runner.key)
    assert not failed.ok and world.store[record["id"]]["state"] == "failed"
    other = _release(world, f"{record['id']}:{'0' * 32}")
    assert not other.ok and "not the key" in other.error
    retried = _release(
        world, world.runner.key
    )  # reads back: the drop came before the post
    assert retried.error_kind == "unconfirmed" and world.channel.sent == []


def test_the_callers_idempotency_key_is_the_one_the_release_uses(world, approvals):
    _send(world, idempotency_key="case-7")
    assert _release(world, world.runner.key).ok
    # the caller sending it again with its key gets the release's send, not a second post
    replay = _send(world, idempotency_key="case-7")
    assert (
        replay.ok
        and len(world.channel.sent) == 1
        and "already sent" in replay.plan["idempotency"]
    )


def test_an_abandoned_held_write_is_declined_and_never_released(world, approvals):
    _send(world)
    record = _only(world.store)
    marked = drafts.mark(record["id"], abandon=True, store=world.store)
    assert marked["ok"] and marked["draft"]["state"] == "abandoned"
    result = _release(world, world.runner.key)
    assert (
        not result.ok
        and "abandoned, not held" in result.error
        and world.channel.sent == []
    )


def test_a_held_write_expires_after_held_days(world, approvals):
    _send(world)
    record = _only(world.store)
    old = (
        datetime.now(timezone.utc) - timedelta(days=drafts.HELD_DAYS, hours=1)
    ).isoformat()
    world.store[record["id"]] = {**record, "held": {**record["held"], "at": old}}
    result = _release(world, world.runner.key)
    assert (
        not result.ok
        and "expired after 7 days" in result.error
        and world.channel.sent == []
    )
    after = world.store[record["id"]]
    assert after["state"] == "abandoned" and "text" not in after
    assert after["history"][-1]["note"].startswith("expired")
    assert drafts.drafts(store=world.store, state="held") == []


def test_the_listing_writes_nothing_and_shows_an_old_hold_as_expired(world, approvals):
    """N4: a listing never writes; a hold past HELD_DAYS shows as expired, and ends at the next keep or release."""
    _send(world)
    record = _only(world.store)
    assert tools._draft_line(record).endswith(" · held 0h")
    old = (datetime.now(timezone.utc) - timedelta(days=2, hours=1)).isoformat()
    assert tools._draft_line({**record, "held": {**record["held"], "at": old}}).endswith(
        " · held 2d"
    )
    world.store[record["id"]] = {
        **record,
        "held": {**record["held"], "at": "2000-01-01T00:00:00+00:00"},
    }
    before = json.dumps(world.store, sort_keys=True)
    [listed] = drafts.drafts(store=world.store, state="held")
    assert listed["held_expired"] is True
    assert " held (expired) " in tools._draft_line(listed)
    assert json.dumps(world.store, sort_keys=True) == before  # the listing wrote nothing
    _send(world, "Another text.")  # keeping a write ends the old one
    assert world.store[record["id"]]["state"] == "abandoned"


# ------------------------------------------------------------------ an approval given through the check itself


def test_a_send_the_check_lets_through_settles_the_held_record(world, approvals):
    """P5: held, then the check accepts the same text: one post, and a release posts nothing."""
    _send(world, "Hello Ada.")
    record = _only(world.store)
    key = world.runner.key
    sent = _send(world, "Hello Ada.", before_send=allow)
    assert (
        sent.ok
        and len(world.channel.sent) == 1
        and sent.plan["held_settled"] == [record["id"]]
    )
    settled = world.store[record["id"]]
    assert settled["state"] == "sent" and "text" not in settled
    assert (
        settled["sent"] == sent.plan["sent_record"]
        and settled["held"]["settled_by"] == "send"
    )
    again = _release(world, key)
    assert again.ok and again.plan["release"].startswith("already sent")
    assert len(world.channel.sent) == 1


def test_send_draft_on_a_held_record_asks_the_check_again(world, approvals):
    """P5b: a held draft goes out once the check lets it; held again, it stays one record with one card."""
    made = drafts.draft(REF, "Hello Ada.", store=world.store, registry=world.registry)
    draft_id = made["draft"]["id"]
    first = _send_draft(world, draft_id, before_send=hold)
    assert (
        first.error_kind == "needs_approval" and world.store[draft_id]["state"] == "held"
    )
    again = _send_draft(world, draft_id, before_send=hold)
    assert again.error_kind == "needs_approval" and list(world.store) == [draft_id]
    assert len(world.runner.calls) == 1 and world.channel.sent == []
    calls = []
    sent = _send_draft(world, draft_id, before_send=lambda *a, **k: calls.append(1))
    assert sent.ok and calls == [1] and len(world.channel.sent) == 1
    assert world.store[draft_id]["state"] == "sent"
    assert _release(world, world.runner.key).plan["release"].startswith("already sent")
    assert len(world.channel.sent) == 1


def test_a_repost_after_a_release_is_kept_and_shown_saying_so(world, approvals):
    """R6: the same text held again after it went out is kept and shown, its card and result saying it went already."""
    _send(world)
    record = _only(world.store)
    released = _release(world, world.runner.key)
    assert released.ok
    again = Runner()
    retry = _send(world, runner=again)
    assert retry.error_kind == "needs_approval" and len(world.store) == 2
    assert retry.plan["held_draft"] != record["id"] and len(again.calls) == 1
    where, at = retry.plan["already_sent"], retry.plan["already_sent_at"]
    assert where == released.message_id and at == datetime.now(timezone.utc).date().isoformat()
    lines = again.card.splitlines()
    marker = lines.index(drafts.CARD_TEXT_MARKER)
    assert lines[marker - 1] == f"Same text already sent here: {at} ({where})"
    assert tools._write_result(retry)["summary"].endswith(
        f"; kept as {retry.plan['held_draft']}; same text already sent here: {at} ({where})"
        f"; in Approvals: {URL}"
    )
    assert _release(world, again.key).ok and len(world.channel.sent) == 2


def test_a_write_held_beside_damaged_records_is_kept_and_its_card_names_them(world, approvals):
    class Damaged(dict):
        def __getitem__(self, key):
            if key == "abad":
                raise ValueError("cut off")
            return super().__getitem__(key)

    world.store = Damaged(abad=None, zbad=[1])
    result = _send(world)
    assert result.error_kind == "needs_approval" and "held_draft_error" not in result.plan
    assert result.plan["unreadable"] == ["abad", "zbad"]
    assert "abad, zbad" in tools._write_result(result)["summary"]
    lines = world.runner.card.splitlines()
    assert lines[lines.index(drafts.CARD_TEXT_MARKER) - 1].endswith("abad, zbad")
    # the same write again is still the same record, shown once
    again = _send(world, runner=(second := Runner()))
    assert again.plan["held_draft"] == result.plan["held_draft"] and second.calls == []
    assert _release(world, world.runner.key).ok


class Unreadable:
    """A channel that sends and cannot be read back; ``dies`` is raised once the message is out."""

    def __init__(self, dies=None):
        self.sent, self.dies = [], dies
        self.inner = Rich("fake", conversations=demo_channel().conversations)

    def __getattr__(self, name):
        if name == "read":
            raise AttributeError(name)
        return getattr(self.inner, name)

    def send(self, ref, draft, *, dry_run=False):
        result = self.inner.send(ref, draft, dry_run=dry_run)
        if not dry_run:
            self.sent.append(draft.text)
            if self.dies is not None:
                error, self.dies = self.dies, None
                raise error
        return result


def test_a_release_that_stopped_after_its_post_is_not_offered_again(world, approvals):
    """The record stays held with its key, so the same write asked again is that record, on no second card."""
    world.registry["fake"] = channel = Unreadable(KeyboardInterrupt())
    _send(world)
    with pytest.raises(KeyboardInterrupt):
        _release(world, world.runner.key)
    again = _release(world, world.runner.key)
    assert again.error_kind == "unconfirmed" and _only(world.store)["state"] == "held"
    second = Runner()
    _send(world, runner=second)
    assert second.calls == [] and len(world.store) == 1 and len(channel.sent) == 1


def test_a_held_write_the_caller_is_sending_is_settled_by_that_send(world, approvals):
    _send(world, idempotency_key="k")
    claim = {"key": "k", "state": "claimed", "attempted_at": datetime.now(timezone.utc).isoformat()}
    world.sends["k"] = {**claim, "conversation": REF}
    released = _release(world, world.runner.key)
    record = _only(world.store)
    assert released.error_kind == "unconfirmed" and record["state"] == "held" and _texts(world) == []
    assert not drafts.mark(record["id"], retry=True, store=world.store)["ok"], "nothing failed: no second key"
    del world.sends["k"]
    assert _send(world, idempotency_key="k", before_send=allow).ok
    assert _only(world.store)["state"] == "sent" and len(_texts(world)) == 1


def _stuck(world, **kw):
    """A held write whose release stopped after its post, on a channel that cannot be read back: its key and its record."""
    world.registry["fake"] = Unreadable(KeyboardInterrupt())
    _send(world, **kw)
    key = world.runner.key
    with pytest.raises(KeyboardInterrupt):
        _release(world, key)
    return key, _only(world.store)["id"]


def _mark(world, draft_id, **kw):
    return drafts.mark(
        draft_id, store=world.store, registry=world.registry, sends=world.sends,
        sent_log=world.sent_log, deidentify=None, **kw,
    )  # fmt: skip


def test_a_stuck_held_write_that_went_is_settled_without_a_message_id(world, approvals):
    key, draft_id = _stuck(world)
    asked = _release(world, key)
    assert f"draft-mark {draft_id} --sent" in asked.error and f"draft-mark {draft_id} --retry" in asked.error
    marked = _mark(world, draft_id, sent=True)
    record = world.store[draft_id]
    assert marked["ok"] and record["state"] == "sent" and "text" not in record
    (entry,) = world.sent_log.values()
    assert entry["rests_on"] == f"draft:{draft_id}" and entry["settled_by"] == "operator"
    assert _release(world, key).plan["release"].startswith("already sent")
    # the same text again: a new card, which says that it went
    again = _send(world, runner=(second := Runner()))
    assert again.plan["held_draft"] != draft_id and "Same text already sent here" in second.card
    assert len(world.registry["fake"].sent) == 1


def test_a_stuck_held_write_marked_sent_keeps_the_platform_s_own_id(world, approvals):
    _, draft_id = _stuck(world)
    for bad in ("two words", "a\nb", "", "x" * 300):
        assert _mark(world, draft_id, sent=bad or " ")["error_kind"] == "validation"
    assert _mark(world, draft_id, sent="1700000000.0001")["ok"]
    assert world.store[draft_id]["message_id"] == "1700000000.0001"


def test_a_stuck_held_write_that_did_not_go_is_shown_again_only_when_asked_twice(world, approvals):
    key, draft_id = _stuck(world)
    world.registry["fake"].sent.clear()  # say that the platform dropped it
    first = _mark(world, draft_id, retry=True)
    assert not first["ok"] and first["error_kind"] == "unconfirmed" and "nothing changed yet" in first["error"]
    assert world.store[draft_id]["attempt"] == 0 and _release(world, key).error_kind == "unconfirmed"
    marked = _mark(world, draft_id, retry=True)
    record = world.store[draft_id]
    assert marked["ok"] and record["state"] == "held" and record["attempt"] == 1 and record["text"]
    assert len(world.runner.calls) == 1, "no key was given out by the mark"
    # the earlier card is dead, and says so
    withdrawn = _release(world, key).error
    assert "the write was retried" in withdrawn and "newer card" not in withdrawn and f"send-draft {draft_id}" in withdrawn
    assert world.registry["fake"].sent == []
    assert _mark(world, draft_id, retry=True)["error_kind"] == "validation", "nothing was tried since"
    assert not {"approval", "approval_error", "unconfirmed", "retry_asked"} & set(record["held"])
    # its next send asks the check again: a new card, with a new key, that says what happened
    held = _send_draft(world, draft_id, before_send=hold)
    assert held.plan["held_draft"] == draft_id and held.plan["may_have_gone"]
    assert "may already have been sent here" in world.runner.card
    assert "may already have been sent here" in tools._write_result(held)["summary"]
    assert world.runner.key != key and _release(world, world.runner.key).ok
    assert len(world.registry["fake"].sent) == 1 and world.store[draft_id]["state"] == "sent"
    late = _release(world, key)  # the earlier card, once the write went by the new one
    assert late.ok and "already sent" in late.plan["release"] and len(world.registry["fake"].sent) == 1


def test_a_retried_held_write_the_check_now_lets_through_goes_once(world, approvals):
    _, draft_id = _stuck(world)
    world.registry["fake"].sent.clear()
    _mark(world, draft_id, retry=True)
    _mark(world, draft_id, retry=True)
    assert _send_draft(world, draft_id, before_send=allow).ok
    assert not _send_draft(world, draft_id, before_send=allow).ok
    assert len(world.registry["fake"].sent) == 1


@pytest.mark.parametrize("how", ["other options", "abandoned", "expired", "failed", "retried"])
def test_a_new_card_for_a_text_that_may_have_gone_says_so(world, approvals, how):
    if how == "failed":
        _send(world)
        world.channel.fail_next = "network"
        _release(world, world.runner.key)
        draft_id = _only(world.store)["id"]
    else:
        _, draft_id = _stuck(world)
    options = {}
    if how == "other options":
        options = {"rests_on": "msg-1"}
    elif how == "abandoned":
        _mark(world, draft_id, abandon=True)
    elif how == "expired":
        late = datetime.now(timezone.utc) + timedelta(days=drafts.HELD_DAYS + 1)
        assert drafts._expire_held(world.store, late) == [draft_id]
    elif how == "retried":
        _mark(world, draft_id, retry=True)
        _mark(world, draft_id, retry=True)
    result = _send(world, runner=(second := Runner()), **options)
    assert result.plan["held_draft"] != draft_id and result.plan["may_have_gone"]
    lines = second.card.splitlines()
    assert "may already have been sent here" in lines[lines.index(drafts.CARD_TEXT_MARKER) - 1]


def test_a_card_says_nothing_of_a_write_that_did_not_go_or_of_another_text(world, approvals):
    _send(world)
    world.channel.fail_next = "auth"  # the platform refused it: nothing was posted
    _release(world, world.runner.key)
    _send(world, runner=(second := Runner()), rests_on="msg-1")
    _send(world, "Another text.", runner=(third := Runner()))
    assert "may already" not in second.card and "may already" not in third.card


def test_a_send_file_that_cannot_be_read_counts_as_one_that_may_have_gone(world, approvals):
    class Damaged(dict):
        def get(self, key, default=None):
            raise ValueError("cut off")

    _send(world)
    world.sends = Damaged()
    second = Runner()
    ops.send(REF, "Hello Ada, the export is fixed.", registry=world.registry, sends=world.sends, sent_log={},
             drafts_store=world.store, held_runner=second, before_send=hold, rests_on="msg-1")  # fmt: skip
    assert "may already have been sent here" in second.card


def test_a_damaged_attempt_in_one_record_does_not_keep_another_write_from_being_kept(world, approvals):
    _send(world)
    draft_id = _only(world.store)["id"]
    world.store[draft_id] = {**world.store[draft_id], "state": "abandoned", "attempt": "x"}
    result = _send(world, runner=(second := Runner()))
    assert result.plan["held_draft"] != draft_id and "may already have been sent here" in second.card


def test_a_held_write_whose_callers_send_went_after_all_is_never_posted_by_its_retry(world, approvals):
    """The operator said it did not go, then the call that had the key finished: the retry answers that send."""
    world.registry["fake"] = Unreadable(KeyboardInterrupt())
    _send(world, idempotency_key="k")
    with pytest.raises(KeyboardInterrupt):
        _send(world, idempotency_key="k", before_send=allow)
    draft_id = _only(world.store)["id"]
    _mark(world, draft_id, retry=True)
    assert _mark(world, draft_id, retry=True)["ok"]
    done = {"ok": True, "channel": "fake", "conversation": REF, "message_id": "m9"}
    world.sends["k"] = {**world.sends["k"], "state": "sent", "result": done}
    sent = _send_draft(world, draft_id, before_send=allow)
    assert sent.ok and sent.message_id == "m9" and world.store[draft_id]["state"] == "sent"
    assert len(world.registry["fake"].sent) == 1


def test_a_held_write_whose_send_is_known_to_have_gone_is_not_retried(world, approvals):
    key, draft_id = _stuck(world)
    [send_key] = world.sends
    done = {"ok": True, "channel": "fake", "conversation": REF, "message_id": "m9"}
    world.sends[send_key] = {**world.sends[send_key], "state": "sent", "result": done}
    refused = _mark(world, draft_id, retry=True)
    assert refused["error_kind"] == "validation" and "went out" in refused["error"]
    assert _release(world, key).ok and len(world.registry["fake"].sent) == 1


def test_the_callers_key_used_for_another_message_is_no_attempt_of_a_held_write(world, approvals):
    _send(world, idempotency_key="k")
    draft_id = _only(world.store)["id"]
    world.sends["k"] = {"key": "k", "state": "attempted", "conversation": REF, "fingerprint": "another",
                        "attempted_at": NOW.isoformat(), "result": None}  # fmt: skip
    assert _mark(world, draft_id, retry=True)["error_kind"] == "validation"


def test_a_second_attempt_that_stops_too_is_named_before_it_is_retried(world, approvals):
    _, draft_id = _stuck(world)
    _mark(world, draft_id, retry=True)
    assert _mark(world, draft_id, retry=True)["ok"]
    world.registry["fake"].dies = KeyboardInterrupt()
    with pytest.raises(KeyboardInterrupt):
        _send_draft(world, draft_id, before_send=allow)
    first = _mark(world, draft_id, retry=True)
    assert "nothing changed yet" in first["error"] and world.store[draft_id]["attempt"] == 1
    assert _mark(world, draft_id, retry=True)["ok"] and world.store[draft_id]["attempt"] == 2


def test_a_retried_held_write_waits_anew(world, approvals):
    _, draft_id = _stuck(world)
    later = datetime.now(timezone.utc) + timedelta(days=drafts.HELD_DAYS - 1)
    for _ in range(2):
        marked = _mark(world, draft_id, retry=True, now=later)
    assert marked["ok"] and world.store[draft_id]["mailbox"]["retried_at"] == later.isoformat()
    assert drafts._expire_held(world.store, later + timedelta(days=2)) == []


def test_a_stuck_held_write_that_is_abandoned_with_its_retry_stays_abandoned(world, approvals):
    _, draft_id = _stuck(world)
    _mark(world, draft_id, retry=True, abandon=True)
    assert _mark(world, draft_id, retry=True, abandon=True)["draft"]["state"] == "abandoned"


def test_an_expired_held_write_that_may_have_gone_says_so_and_can_be_marked_sent(world, approvals):
    key, draft_id = _stuck(world)
    late = datetime.now(timezone.utc) + timedelta(days=drafts.HELD_DAYS + 1)
    said = _release(world, key, now=late).error
    assert "expired" in said and "may have gone out" in said and "nothing was sent" not in said
    assert _mark(world, draft_id, sent=True)["ok"] and world.store[draft_id]["state"] == "sent"
    _send(world, "Never tried.", runner=(other := Runner()))
    [never] = [i for i, r in world.store.items() if r["state"] == "held"]
    assert "nothing was sent" in _release(world, other.key, now=late).error
    assert _mark(world, never, sent=True)["error_kind"] == "validation"


def test_a_card_stops_naming_an_abandoned_attempt_after_a_week_and_never_an_open_one(world, approvals):
    _, draft_id = _stuck(world)
    [send_key] = world.sends
    old = datetime.now(timezone.utc) - timedelta(days=drafts.HELD_RESEND_DAYS, hours=1)
    world.sends[send_key] = {**world.sends[send_key], "attempted_at": old.isoformat()}
    assert _send(world, runner=Runner(), rests_on="msg-1").plan["may_have_gone"] == old.isoformat()
    _mark(world, draft_id, abandon=True)
    assert "may_have_gone" not in _send(world, runner=Runner(), rests_on="msg-2").plan


def test_a_card_says_that_a_text_went_when_only_its_key_says_so(world, approvals):
    _stuck(world)
    [send_key] = world.sends
    done = {"ok": True, "channel": "fake", "conversation": REF, "message_id": "m9"}
    world.sends[send_key] = {**world.sends[send_key], "state": "sent", "result": done}
    _send(world, runner=(second := Runner()), rests_on="msg-1")
    assert "Same text already sent here" in second.card and "(m9)" in second.card
    assert "never confirmed" not in second.card


def test_a_draft_marked_sent_that_was_never_held_is_named_on_a_later_card(world, approvals):
    draft_id = drafts.draft(REF, "Hello Ada.", store=world.store, registry=world.registry)["draft"]["id"]
    world.channel.fail_next = "network"
    _send_draft(world, draft_id, before_send=allow)
    _send(world, "Hello Ada.", runner=(first := Runner()), rests_on="msg-1")
    assert "may already have been sent here" in first.card
    assert _mark(world, draft_id, sent=True)["ok"]
    _send(world, "Hello Ada.", runner=(second := Runner()), rests_on="msg-2")
    assert "Same text already sent here" in second.card and "may already" not in second.card


class WithMessageIds(Unreadable):
    """A channel that saves drafts under a Message-ID, as email does."""

    own = "<own@mail.example.org>"

    @property
    def capabilities(self):
        return dataclasses.replace(self.inner.capabilities, draft_fields=("message_id",))

    def save_draft(self, ref, draft):
        saved = self.inner.send(ref, draft, dry_run=True)
        return dataclasses.replace(saved, message_id=self.own, plan={})


def test_a_draft_s_own_message_id_does_not_hide_that_its_text_may_have_gone(world, approvals):
    world.registry["fake"] = WithMessageIds(ChannelError("dropped", kind="network"))
    draft_id = drafts.draft(REF, "Hello Ada.", store=world.store, registry=world.registry)["draft"]["id"]
    assert world.store[draft_id]["message_id"] == "<own@mail.example.org>"
    assert not _send_draft(world, draft_id, before_send=allow).ok and world.store[draft_id]["state"] == "failed"
    result = _send(world, "Hello Ada.")
    assert result.plan["may_have_gone"] and "may already have been sent here" in world.runner.card


def test_a_platform_s_id_is_compared_within_its_conversation(world, approvals):
    _, draft_id = _stuck(world)
    entry = {"message_id": "57", "state": "sent", "rests_on": None}
    world.sent_log["elsewhere"] = {**entry, "conversation": "fake:example/other"}
    world.sent_log["unknown"] = {**entry, "message_id": None, "conversation": REF}
    world.sent_log["here"] = {**entry, "message_id": "58", "conversation": REF}
    assert "already another" in _mark(world, draft_id, sent="58")["error"]
    assert _mark(world, draft_id, sent="57")["ok"]


def test_a_stuck_write_is_told_apart_in_the_listing_once_a_release_found_it(world, approvals):
    key, draft_id = _stuck(world)
    said = _release(world, key).error
    assert "new key" not in said and "nothing was posted by this call" in said
    assert "never confirmed" in tools._draft_line(world.store[draft_id])
    _mark(world, draft_id, retry=True)
    _mark(world, draft_id, retry=True)
    assert "never confirmed" not in tools._draft_line(world.store[draft_id])


def test_marking_a_stuck_write_sent_settles_the_other_held_records_of_its_text(world, approvals):
    _, draft_id = _stuck(world)
    _send(world, runner=(second := Runner()), rests_on="msg-1")
    _send(world, "Another text.", runner=(other := Runner()))
    [again] = [i for i, r in world.store.items() if r.get("rests_on") == "msg-1"]
    marked = _mark(world, draft_id, sent=True)
    assert marked["held_settled"] == [again]
    posted = len(world.registry["fake"].sent)
    assert "already sent" in _release(world, second.key).plan["release"]
    assert len(world.registry["fake"].sent) == posted == 1
    assert "text" not in world.store[again] and world.store[again]["held"]["settled_by"] == "operator"
    world.registry["fake"] = world.channel
    assert _release(world, other.key).ok, "another text is still to be approved"


def test_a_record_held_after_its_text_was_marked_sent_says_so_on_its_card(world, approvals):
    made = drafts.draft(REF, "Hello Ada, the export is fixed.", store=world.store, registry=world.registry)
    waiting = made["draft"]["id"]
    world.registry["fake"] = Unreadable(KeyboardInterrupt())
    _send(world, runner=(first := Runner()))
    with pytest.raises(KeyboardInterrupt):
        _release(world, first.key)
    [stuck] = [i for i in world.store if i != waiting]
    assert _mark(world, stuck, sent=True)["ok"]
    _send_draft(world, waiting, before_send=hold)
    assert "Same text already sent here" in world.runner.card


def test_a_held_write_never_tried_is_not_marked_sent_off_email(world, approvals):
    _send(world)
    draft_id = _only(world.store)["id"]
    refused = _mark(world, draft_id, sent=True)
    assert refused["error_kind"] == "validation" and "was tried" in refused["error"]
    assert _release(world, world.runner.key).ok and len(world.channel.sent) == 1


@pytest.mark.parametrize("attempt", [float("inf"), -1, 3_000_000, "many"], ids=str)
def test_a_damaged_count_of_attempts_in_another_record_never_loses_a_held_write(world, approvals, attempt):
    _, draft_id = _stuck(world)
    world.store[draft_id] = {**world.store[draft_id], "attempt": attempt}
    result = _send(world, runner=(second := Runner()), rests_on="msg-1")
    assert "held_draft_error" not in result.plan and "may already have been sent" in second.card


def test_a_send_that_was_logged_but_not_written_to_its_record_is_its_own(world, approvals):
    _, draft_id = _stuck(world, rests_on="msg-1")
    [send_key] = world.sends
    record = world.store[draft_id]
    world.sent_log["one"] = {
        "at": "2030-01-02T03:04:05+00:00", "conversation": REF, "message_id": "m3", "state": "sent",
        "rests_on": "msg-1", "idempotency_key": send_key, "fingerprint": record["body_hash"],
    }  # fmt: skip
    assert _mark(world, draft_id, sent="m3")["ok"]
    assert list(world.sent_log) == ["one"] and world.store[draft_id]["sent"] == "one"


def test_a_stuck_write_without_a_card_is_retried(world):
    world.registry["fake"] = Unreadable(KeyboardInterrupt())
    _send(world)
    draft_id = _only(world.store)["id"]
    with pytest.raises(KeyboardInterrupt):
        _send_draft(world, draft_id, before_send=allow)
    world.store[draft_id] = {**world.store[draft_id], "state": "held"}
    assert "key_hash" not in world.store[draft_id]["held"]
    _mark(world, draft_id, retry=True)
    assert _mark(world, draft_id, retry=True)["ok"]


def test_a_card_that_does_not_name_a_send_of_its_text_tried_since_posts_nothing(world, approvals):
    """Two cards for one text are shown; the first one's release stops after its post."""
    _send(world, runner=(first := Runner()), rests_on="msg-1")
    _send(world, runner=(second := Runner()), rests_on="msg-2")
    [other] = [i for i, r in world.store.items() if r["rests_on"] == "msg-2"]
    world.registry["fake"] = Unreadable(KeyboardInterrupt())
    with pytest.raises(KeyboardInterrupt):
        _release(world, first.key)
    said = _release(world, second.key).error
    assert "tried since it was shown, and may have gone out" in said and f"send-draft {other}" in said
    assert len(world.registry["fake"].sent) == 1
    assert _release(world, second.key).error == said, "its key is withdrawn"
    _send_draft(world, other, before_send=hold)
    assert "may already have been sent here" in world.runner.card
    assert f"approve the newer card for {other}" in _release(world, second.key).error
    assert _release(world, world.runner.key).ok, "approved with the warning"
    assert len(world.registry["fake"].sent) == 2


def test_a_hold_with_news_shows_a_new_card_and_one_without_shows_none(world, approvals):
    _send(world, runner=(first := Runner()), rests_on="msg-1")
    _send(world, runner=(second := Runner()), rests_on="msg-2")
    _send(world, runner=(same := Runner()), rests_on="msg-2")
    assert not same.calls, "shown already"
    world.registry["fake"] = Unreadable(KeyboardInterrupt())
    with pytest.raises(KeyboardInterrupt):
        _release(world, first.key)
    _send(world, runner=(again := Runner()), rests_on="msg-2")
    assert "may already have been sent here" in again.card
    assert not _release(world, second.key).ok and _release(world, again.key).ok


def test_a_draft_with_a_copy_of_its_own_stays_held_when_its_text_goes_and_its_card_posts_nothing(world, approvals):
    """Its copy is still in Drafts, under its own Message-ID: correspond must go on knowing it."""
    world.registry["fake"] = channel = WithMessageIds(None)
    made = [
        drafts.draft(REF, "Hello Ada.", store=world.store, registry=world.registry)["draft"]["id"]
        for channel.own in ("<one@mail.example.org>", "<two@mail.example.org>")
    ]
    keys = []
    for draft_id in made:
        _send_draft(world, draft_id, before_send=hold)
        keys.append(world.runner.key)
    assert _release(world, keys[0]).ok
    kept = world.store[made[1]]
    assert (kept["state"], kept["message_id"], kept["text"]) == ("held", "<two@mail.example.org>", "Hello Ada.")
    said = _release(world, keys[1])
    assert "the same text was sent since it was shown" in said.error and len(channel.sent) == 1


@pytest.mark.parametrize("shown", ["before", "after"])
def test_a_text_that_went_as_a_draft_the_check_let_through_is_never_posted_by_an_older_card(world, approvals, shown):
    world.registry["fake"] = channel = WithMessageIds(None)
    made = [
        drafts.draft(REF, "Hello Ada.", store=world.store, registry=world.registry)["draft"]["id"]
        for channel.own in ("<one@mail.example.org>", "<two@mail.example.org>")
    ]
    if shown == "before":
        _send_draft(world, made[1], before_send=hold)
    assert _send_draft(world, made[0], before_send=allow).ok
    if shown == "before":
        said = _release(world, world.runner.key)
        assert "the same text was sent since it was shown" in said.error and len(channel.sent) == 1
    _send_draft(world, made[1], before_send=hold)
    assert "Same text already sent here" in world.runner.card
    assert _release(world, world.runner.key).ok and len(channel.sent) == 2, "approved with the warning"


def test_a_send_settles_only_the_held_records_of_its_own_text(world, approvals):
    _send(world, runner=Runner(), rests_on="msg-1")
    _send(world, "Another text.", runner=(other := Runner()))
    [another] = [i for i, r in world.store.items() if r["text"] == "Another text."]
    assert _send(world, before_send=allow).ok
    assert sorted(r["state"] for r in world.store.values()) == ["held", "sent"]
    assert world.store[another]["text"] == "Another text." and _release(world, other.key).ok


def test_marking_sent_names_a_held_record_it_could_not_settle(world, approvals):
    _, draft_id = _stuck(world)
    _send(world, runner=(second := Runner()), rests_on="msg-1")
    [other] = [i for i in world.store if i != draft_id]

    class Full(dict):
        def __setitem__(self, key, value):
            if key == other and value["state"] == "sent":
                raise OSError("no space left")
            super().__setitem__(key, value)

    world.store = Full(world.store)
    marked = _mark(world, draft_id, sent=True)
    assert marked["ok"] and marked["held_not_settled"] == [other] and "unreadable" not in marked
    assert "was sent since it was shown" in _release(world, second.key).error
    assert len(world.registry["fake"].sent) == 1


def test_a_key_entry_with_a_damaged_result_never_loses_a_held_write(world, approvals):
    _stuck(world)
    [send_key] = world.sends
    world.sends[send_key] = {**world.sends[send_key], "state": "sent", "result": "oops"}
    result = _send(world, runner=(second := Runner()), rests_on="msg-1")
    assert "held_draft_error" not in result.plan and "Same text already sent here" in second.card


@pytest.mark.parametrize("then", ["abandon", "stops"])
def test_the_card_of_a_retried_write_says_what_can_be_done_now(world, approvals, then):
    key, draft_id = _stuck(world)
    _mark(world, draft_id, retry=True)
    _mark(world, draft_id, retry=True)
    if then == "abandon":
        _mark(world, draft_id, abandon=True)
        assert f"{draft_id} was abandoned since" in _release(world, key).error
    else:
        world.registry["fake"].dies = KeyboardInterrupt()
        with pytest.raises(KeyboardInterrupt):
            _send_draft(world, draft_id, before_send=allow)
        said = _release(world, key).error
        assert f"draft-mark {draft_id} --sent <" in said and "asks the check again" not in said


def test_a_held_write_past_its_time_is_never_shown_without_its_text(world, approvals, monkeypatch):
    _send(world)
    draft_id = _only(world.store)["id"]
    late = datetime.now(timezone.utc) + timedelta(days=drafts.HELD_DAYS + 1)
    monkeypatch.setattr(drafts, "_now", lambda now: late)  # the check's hold has the time of day
    said = _send_draft(world, draft_id, before_send=hold)
    assert not said.ok and "its text is gone: write it again" in said.plan["held_draft_error"]
    assert len(world.runner.calls) == 1 and world.store[draft_id]["state"] == "abandoned"


def test_a_refusal_that_says_nothing_of_the_earlier_send_leaves_it_unconfirmed(world, approvals, monkeypatch):
    key, draft_id = _stuck(world)
    _release(world, key)

    def refused(ref, draft, **kw):
        return ops.SendResult(ok=False, channel="fake", conversation=REF, error="not here", error_kind="refused")

    monkeypatch.setattr(ops, "send", refused)
    assert _release(world, key).error_kind == "refused"
    assert "never confirmed" in tools._draft_line(world.store[draft_id])


def test_an_abandoned_write_that_may_have_gone_is_not_said_unsent(world, approvals):
    key, draft_id = _stuck(world)
    _mark(world, draft_id, abandon=True)
    said = _release(world, key).error
    assert "may have gone out" in said and "nothing was sent" not in said


def test_a_stuck_write_whose_send_turns_out_refused_is_no_longer_called_unconfirmed(world, approvals):
    key, draft_id = _stuck(world)
    _release(world, key)
    assert world.store[draft_id]["held"]["unconfirmed"]
    [send_key] = world.sends
    world.sends[send_key] = {**world.sends[send_key], "state": "failed"}
    world.registry["fake"] = Unreadable(ChannelError("no such channel", kind="not_found"))
    assert _release(world, key).error_kind == "not_found"
    assert "unconfirmed" not in world.store[draft_id]["held"]


def test_the_cli_settles_a_stuck_held_write(approvals, fake, monkeypatch, capsys):
    from correspond.stores import draft_store, send_store

    runner = Runner()
    ops.send(REF, "Hello Ada.", before_send=hold, held_runner=runner)
    [draft_id] = draft_store()
    key = f"draft-{draft_id}"
    send_store()[key] = {"key": key, "state": "attempted", "conversation": REF, "fingerprint": None,
                         "attempted_at": NOW.isoformat(), "result": None}  # fmt: skip
    first = tools.draft_mark(draft_id, retry=True)
    assert not first["ok"] and "2030-01-02" in first["summary"] and f"send-draft {draft_id}" in first["summary"]
    assert f"nothing was sent: `send-draft {draft_id}`" in tools.draft_mark(draft_id, retry=True)["summary"]
    assert tools.draft_mark(draft_id, sent="true")["ok"] and draft_store()[draft_id]["state"] == "sent"


def test_a_write_held_again_names_the_records_that_are_damaged_now(world, approvals):
    _send(world, runner=Runner(returncode=2))
    [draft_id] = world.store
    world.store["zbad"] = [1]
    result = _send(world)
    assert result.plan["held_draft"] == draft_id and result.plan["unreadable"] == ["zbad"]
    assert "zbad" in world.runner.card


def test_a_write_held_again_no_longer_names_a_record_that_was_repaired(world, approvals):
    world.store["zbad"] = [1]
    assert _send(world, runner=Runner(returncode=2)).plan["unreadable"] == ["zbad"]
    del world.store["zbad"]
    assert "unreadable" not in _send(world).plan and "zbad" not in world.runner.card


def test_a_damaged_record_of_the_same_write_is_not_reused(world, approvals):
    _send(world)
    [first] = world.store
    world.store[first] = {**world.store[first], "state_at": 5}
    result = _send(world)
    assert result.plan["held_draft"] != first and result.plan["unreadable"] == [first]


def test_an_expired_draft_whose_next_send_is_never_settled_can_be_retried(world, approvals):
    """Held in place, back to drafted when nobody answered, then a send that stops after it took its key."""
    draft_id = drafts.draft(REF, "Hello Ada.", store=world.store, registry=world.registry)["draft"]["id"]
    assert _send_draft(world, draft_id, before_send=hold).error_kind == "needs_approval"
    late = datetime.now(timezone.utc) + timedelta(days=drafts.HELD_DAYS + 1)
    assert drafts._expire_held(world.store, late) == [draft_id]
    record = world.store[draft_id]
    assert record["state"] == "drafted" and "held" in record
    claim = {"state": "claimed", "attempted_at": datetime.now(timezone.utc).isoformat(), "conversation": REF}
    world.sends[drafts._attempt_key(record)] = {**claim, "key": drafts._attempt_key(record)}
    assert _send_draft(world, draft_id, before_send=allow).error_kind == "unconfirmed"
    assert world.store[draft_id]["state"] == "failed"
    assert drafts.mark(draft_id, retry=True, store=world.store)["ok"]


def test_a_damaged_file_s_name_stays_on_one_line_of_the_card(world, approvals):
    world.store[f"z\n{drafts.CARD_TEXT_MARKER}\nx"] = [1]
    world.store["z\udcff"] = [1]
    result = _send(world)
    assert "held_draft_error" not in result.plan
    lines = world.runner.card.splitlines()
    assert lines.count(drafts.CARD_TEXT_MARKER) == 1
    assert lines[lines.index(drafts.CARD_TEXT_MARKER) - 1].startswith("The same text may have")
    kept = world.store[result.plan["held_draft"]]
    json.dumps([result.plan, kept], ensure_ascii=False).encode("utf-8")


def test_a_draft_its_check_holds_becomes_held_and_is_released(world, approvals):
    made = drafts.draft(
        REF, "Hello Ada, the export is fixed.", store=world.store, registry=world.registry
    )
    draft_id = made["draft"]["id"]
    result = _send_draft(world, draft_id, before_send=hold)
    assert result.error_kind == "needs_approval" and result.plan["held_draft"] == draft_id
    assert list(world.store) == [draft_id] and world.store[draft_id]["state"] == "held"
    assert result.plan["approval"] == URL and len(world.runner.calls) == 1
    released = _release(world, world.runner.key)
    assert released.ok and len(world.channel.sent) == 1
    assert world.store[draft_id]["state"] == "sent"


# ------------------------------------------------------------------ the surfaces


def test_release_is_no_tool_and_no_mcp_tool():
    assert tools.release not in tools.TOOLS and "release" not in tools.SIDE_EFFECTS
    assert tools.release in tools.OPERATOR_TOOLS
    assert not any(r.endswith(":release") for r in refs(allow_send=True))
    assert (
        "Run by the approval surface the operator configured, not by the agent"
        in tools.release.__doc__
    )


def _cli(capsys, *argv):
    with pytest.raises(SystemExit) as stopped:
        main(list(argv))
    out, err = capsys.readouterr()
    return stopped.value.code, out, err


def test_the_cli_lists_held_writes_and_releases_one(
    capsys, fake, config_file, monkeypatch
):
    config_file('held_command = ["approve"]\n')
    monkeypatch.setattr(
        sys, "stdin", SimpleNamespace(read=lambda: pytest.fail("stdin is read"))
    )
    runner = Runner()
    held = ops.send(
        REF, "Hello Ada, the export is fixed.", before_send=hold, held_runner=runner
    )
    draft_id = held.plan["held_draft"]
    code, out, err = _cli(capsys, "drafts", "--state", "held")
    assert code == 0 and draft_id in out and "held 0h" in out
    code, out, err = _cli(capsys, "release", f"{draft_id}:{'0' * 32}")
    assert code == 1 and "nothing was sent" in err and fake.sent == []
    code, out, err = _cli(capsys, "release", runner.key)
    assert code == 0 and len(fake.sent) == 1 and out.strip() == "m3"
    code, out, err = _cli(capsys, "release", runner.key)
    assert code == 0 and out.strip() == "already sent: m3" and len(fake.sent) == 1
    code, out, err = _cli(capsys, "release", "nonsense")
    assert code == 1 and "not a release key" in err


def test_the_cli_declines_a_held_write_with_draft_mark_abandon(capsys, fake, config_file):
    config_file('held_command = ["approve"]\n')
    runner = Runner()
    held = ops.send(REF, "Hello Ada.", before_send=hold, held_runner=runner)
    code, out, err = _cli(capsys, "draft-mark", held.plan["held_draft"], "--abandon")
    assert code == 0 and "abandoned" in out
    code, out, err = _cli(capsys, "release", runner.key)
    assert code == 1 and "abandoned, not held" in err and fake.sent == []


# ------------------------------------------------------------------ review round two


def test_a_write_held_before_a_held_command_was_set_is_shown_when_held_again(
    world, config_file
):
    """N1: a record with no key (no command then) is shown at its next hold; one with a key never again."""
    first = _send(world)
    record = _only(world.store)
    assert "approval" not in first.plan and world.runner.calls == []
    config_file('held_command = ["approve"]\n')
    shown = _send(world)
    assert shown.plan["held_draft"] == record["id"] and len(world.runner.calls) == 1
    assert world.store[record["id"]]["held"]["key_hash"]
    _send(world)  # it has a key now: no second card, no second key
    assert len(world.runner.calls) == 1
    assert _release(world, world.runner.key).ok and len(world.channel.sent) == 1


def test_a_draft_held_in_place_whose_card_failed_is_shown_at_its_next_hold(
    world, approvals
):
    """N1, for a draft's own send: the failed showing leaves no key, the next hold shows it."""
    made = drafts.draft(REF, "Hello Ada.", store=world.store, registry=world.registry)
    draft_id = made["draft"]["id"]
    world.runner = Runner(returncode=2, stdout="")
    failed = _send_draft(world, draft_id, before_send=hold)
    assert failed.plan["approval_error"] == "the approval command failed (exit 2)"
    assert "key_hash" not in world.store[draft_id]["held"]
    world.runner = Runner()
    shown = _send_draft(world, draft_id, before_send=hold)
    assert shown.plan["approval"] == URL and len(world.runner.calls) == 1
    assert "approval_error" not in world.store[draft_id]["held"]
    assert _release(world, world.runner.key).ok and len(world.channel.sent) == 1


def test_an_operators_own_draft_held_too_long_goes_back_to_drafted(world, approvals):
    """N4: expiry abandons only what a plain send kept; the operator's own draft keeps its text."""
    made = drafts.draft(
        REF, "My own careful draft.", store=world.store, registry=world.registry
    )
    draft_id = made["draft"]["id"]
    _send_draft(world, draft_id, before_send=hold)
    key = world.runner.key
    _send(world, "A plain send, kept.")
    plain = next(r for r in world.store.values() if r["origin"] == "held")
    later = datetime.now(timezone.utc) + timedelta(days=drafts.HELD_DAYS, minutes=1)
    before = json.dumps(world.store, sort_keys=True)
    listed = drafts.drafts(store=world.store, now=later)
    assert {r["id"] for r in listed if r.get("held_expired")} == {draft_id, plain["id"]}
    assert json.dumps(world.store, sort_keys=True) == before  # listing wrote nothing
    refused = _release(world, key, now=later)
    assert not refused.ok and "expired after 7 days" in refused.error
    assert world.channel.sent == []
    own = world.store[draft_id]
    assert own["state"] == "drafted" and own["text"] == "My own careful draft."
    assert "key_hash" not in own["held"] and "binding" not in own["held"]
    assert own["history"][-1]["note"].endswith("back to drafted")
    gone = world.store[plain["id"]]
    assert gone["state"] == "abandoned" and "text" not in gone


@pytest.mark.parametrize(
    "how",
    [
        "upper",
        "prefix",
        "segments",
        "fragment",
        "query",
        "space",
        "long",
        "not-a-link",
        "control",
    ],
)
def test_only_a_clean_link_is_kept_as_the_approval(world, config_file, how):
    """N2, T5: a link keeps its scheme, host and path only; anything else, or a run of the nonce there, reads queued."""
    config_file('held_command = ["approve"]\n')

    class Echo(Runner):
        def __call__(self, argv, **kwargs):
            self.calls.append((argv, kwargs))
            draft_id, nonce = argv[-1].split(":")
            out = {
                "upper": f"https://a.example/?k={nonce.upper()}",
                "prefix": f"https://a.example/{nonce[:20]}",
                "segments": "https://a.example/"
                + "/".join(nonce[i : i + 7] for i in range(0, 32, 7)),
                "fragment": f"https://a.example/{nonce[5:13]}x",
                "query": f"https://a.example/?id={draft_id}&k={nonce[-8:].upper()}",
                "space": "https://a.example/1 ok",
                "long": "https://a.example/" + "x" * 300,
                "not-a-link": "ticket 12 opened",
                "control": "https://a.example/\x1b[31m1",
            }[how]
            return SimpleNamespace(returncode=0, stdout=out + "\n", stderr="")

    echo = Echo()
    result = _send(world, runner=echo)
    nonce = echo.key.split(":")[1]
    host_only = how in ("upper", "query")  # the query is dropped, the rest is clean
    assert result.plan["approval"] == (
        "https://a.example/" if host_only else "queued for the operator's approval"
    )
    kept = json.dumps([world.store, tools._write_result(result)], default=str).lower()
    assert not any(
        nonce[i : i + 8] in kept for i in range(len(nonce) - 7)
    ), "a run of the nonce was kept"


def test_a_failing_command_that_echoes_part_of_the_key_is_worded_without_it(
    world, config_file
):
    config_file('held_command = ["approve"]\n')

    class Echo(Runner):
        def __call__(self, argv, **kwargs):
            self.calls.append((argv, kwargs))
            nonce = argv[-1].split(":")[1]
            return SimpleNamespace(
                returncode=2, stdout="", stderr=f"rejected {nonce[3:12].upper()}\n"
            )

    result = _send(world, runner=Echo())
    assert result.plan["approval_error"] == "the approval command failed (exit 2)"
    clean = _send(world, "Other.", runner=Runner(returncode=2, stderr="no route"))
    assert clean.plan["approval_error"] == "the approval command failed (exit 2): no route"


def test_held_settle_error_names_the_record_never_a_path(fake, tmp_path):
    """Minor 6: an unreadable record in the store is named by its id only."""
    from correspond.stores import draft_store, kind_dir

    store = draft_store()
    store["dok000000001"] = {"id": "dok000000001", "state": "sent", "ref": REF}
    folder = kind_dir("drafts")
    (folder / "dbad00000001.json").write_text("{not json", encoding="utf-8")
    result = correspond.send(REF, "Hello Ada.", before_send=allow)
    assert result.ok
    error = result.plan["held_settle_error"]
    assert "dbad00000001" in error
    assert str(tmp_path) not in error and str(folder) not in error and "/" not in error


def test_a_masked_card_masks_its_title_and_with_lines_too(world, approvals):
    """Minor 7: the check's card_text masks the header too: the masked value appears nowhere in the card."""
    hidden = "made-up-value-0123456789"

    def masking(ref, draft, audience, **context):
        error = NeedsApproval("it holds a key")
        error.card_text = "the key is ****"
        raise error

    _send(
        world,
        f"the key is {hidden}",
        before_send=masking,
        title=f"Key {hidden}",
        native={"labels": [hidden]},
    )
    card = world.runner.card
    assert hidden not in card
    assert f"Title: {drafts.MASKED_HEADER}" in card.splitlines()
    assert f"With: {drafts.MASKED_HEADER}" in card.splitlines()
    replying = drafts.card_text({"ref": REF, "thread": hidden, "held": {}}, "x", masked=True)
    assert hidden not in replying
    assert f"Reply to: {drafts.MASKED_HEADER}" in replying.splitlines()
    untitled = drafts.card_text({"ref": REF, "held": {}}, "x", masked=True)
    assert "Title:" not in untitled and "With:" not in untitled


# ------------------------------------------------------------------ review round three


@pytest.mark.parametrize(
    "error",
    [
        None,
        subprocess.TimeoutExpired("approve", 20),
    ],
)
def test_a_card_withdrawn_after_a_failure_answers_so_and_never_releases(
    world, approvals, error
):
    """T1, T2: the surface may have shown the card before failing; its key answers withdrawn."""
    failing = Runner(returncode=1, stdout="", stderr="db write warning", error=error)
    _send(world, runner=failing)
    record = _only(world.store)
    old = failing.key
    assert record["held"]["revoked"] and "key_hash" not in record["held"]
    refused = _release(world, old)
    assert not refused.ok and world.channel.sent == []
    assert refused.error.startswith(
        "this card was withdrawn because the approval command failed after showing it: "
        "nothing was sent"
    ) and f"approve the newer card for {record['id']}" in refused.error
    newer = Runner()
    _send(world, runner=newer)
    assert len(newer.calls) == 1 and "withdrawn" in _release(world, old).error
    assert _release(world, newer.key).ok and len(world.channel.sent) == 1


def test_expiry_back_to_drafted_clears_the_approval_lines(world, approvals):
    """T4: a draft put back to drafted keeps no approval of the card that expired."""
    made = drafts.draft(REF, "My draft.", store=world.store, registry=world.registry)
    draft_id = made["draft"]["id"]
    _send_draft(world, draft_id, before_send=hold)
    assert world.store[draft_id]["held"]["approval"] == URL
    later = datetime.now(timezone.utc) + timedelta(days=drafts.HELD_DAYS, hours=1)
    assert not _release(world, world.runner.key, now=later).ok
    held = world.store[draft_id]["held"]
    assert world.store[draft_id]["state"] == "drafted"
    assert not {"approval", "approval_error", "key_hash", "binding"} & set(held)
    sent = _send_draft(world, draft_id, before_send=allow)
    assert sent.ok and len(world.channel.sent) == 1


# ------------------------------------------------------------------ the link's anchor and the command's exit codes


@pytest.mark.parametrize(
    "line, kept",
    [
        ("https://example.org/approvals/#approvals/action-0123", "https://example.org/approvals/#approvals/action-0123"),
        ("https://example.org/a/?q=1#card.7_x~y", "https://example.org/a/#card.7_x~y"),
        ("https://example.org/a/#x y", None),
        ("https://example.org/a/#x%20y", "https://example.org/a/"),
        ("https://example.org/a/#x?y", "https://example.org/a/"),
        ("https://example.org/a/#x#y", "https://example.org/a/"),
        ('https://example.org/a/#x"y', "https://example.org/a/"),
        ("https://example.org/a/#x'y", "https://example.org/a/"),
        ("https://example.org/a/#" + "a" * 129, "https://example.org/a/"),
        ("https://example.org/a/#" + "a" * 128, "https://example.org/a/#" + "a" * 128),
    ],
)
def test_the_links_fragment_is_kept_only_when_plainly_safe(line, kept):
    assert drafts._clean_link(line, "f" * 32) == kept


def test_a_link_with_a_newline_in_its_fragment_is_not_kept():
    assert drafts._clean_link("https://example.org/a/#x\ny", "f" * 32) is None


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX shell stand-in")
def test_exit_3_says_settled_and_exit_4_says_it_waits_with_other_text(world, approvals):
    settled = _send(world, runner=Runner(returncode=3, stdout=f"{URL}\n"))
    record = _only(world.store)
    assert record["state"] == "held" and "approval_error" not in settled.plan
    assert settled.plan["approval"] == drafts.SETTLED
    words = tools._write_result(settled)["summary"]
    assert words.endswith(f"; kept as {record['id']}; {drafts.SETTLED}")
    assert "in Approvals" not in words and "not shown" not in words.replace("not shown again", "")
    again = Runner()  # a key was stored: it is not shown a second time
    _send(world, runner=again)
    assert again.calls == []

    waiting = _send(world, "Other text.", runner=Runner(returncode=4, stderr="boom"))
    assert waiting.plan["approval"] == drafts.WAITS_OTHER_TEXT
    summary = tools._write_result(waiting)["summary"]
    assert "waits" in summary and "earlier text" in summary
    assert "not shown for approval" not in summary and "approval_error" not in waiting.plan


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX shell stand-in")
def test_exit_3_and_4_from_a_real_command(tmp_path, config_file, world):
    for code in (3, 4):
        script = tmp_path / f"approve{code}.sh"
        script.write_text(f"#!/bin/sh\ncat >/dev/null\nexit {code}\n")
        script.chmod(0o755)
        config_file(f'held_command = ["{script}"]\n')
        done = drafts._show_for_approval(
            [str(script)], "d1:" + "ab" * 16, "card", run=subprocess.run
        )
        assert done == {"approval": drafts.SETTLED if code == 3 else drafts.WAITS_OTHER_TEXT}


def test_release_says_when_the_platform_failed_and_may_be_tried_again(monkeypatch):
    def down(key):
        raise ChannelError("down", kind="rate_limited", retryable=True, retry_after=5)

    monkeypatch.setattr(drafts, "release", down)
    result = tools.release("d1:" + "0" * 32)
    assert (result["ok"], result["error_kind"]) == (False, "rate_limited")
    assert (result["retryable"], result["retry_after"]) == (True, 5)


def test_release_still_calls_a_bad_key_a_validation_failure():
    result = tools.release("nonsense")
    assert (result["ok"], result["error_kind"]) == (False, "validation")


# ------------------------------------------------------------------ every send of the text is on its card (#247)


def _held_draft(world, own="<one@mail.example.org>", text="Hello Ada."):
    """A draft with a Message-ID of its own, held and shown: no other send settles it."""
    if not isinstance(world.registry["fake"], WithMessageIds):
        world.registry["fake"] = WithMessageIds(None)
    world.registry["fake"].own = own
    made = drafts.draft(REF, text, store=world.store, registry=world.registry)["draft"]["id"]
    world.registry["fake"].own = None
    _send_draft(world, made, before_send=hold)
    return made, world.runner.key


def _latest(world):
    """The key of the last entry of the log: by order, since two can have one time (Windows' clock is coarse)."""
    return [*world.sent_log][-1]


def _posts(world):
    return len(world.registry["fake"].sent)


@pytest.mark.parametrize("key", [None, "case-9"])
def test_a_card_shown_before_a_plain_send_of_its_text_posts_nothing_and_the_next_one_names_it(world, approvals, key):
    draft_id, old = _held_draft(world)
    assert _send(world, "Hello Ada.", before_send=allow, idempotency_key=key).ok
    said = _release(world, old)
    assert not said.ok and "the same text was sent since it was shown" in said.error
    assert _posts(world) == 1 and world.store[draft_id]["state"] == "held"
    _send_draft(world, draft_id, before_send=hold)
    assert "Same text already sent here" in world.runner.card and world.runner.key != old
    assert _release(world, world.runner.key).ok and _posts(world) == 2, "approved with the warning"


def test_the_card_of_a_text_held_after_a_plain_send_names_it(world, approvals):
    assert _send(world, before_send=allow).ok
    _send(world)
    assert "Same text already sent here" in world.runner.card
    assert _release(world, world.runner.key).ok


def test_only_the_same_text_to_the_same_conversation_within_the_days_is_named(world, approvals):
    _, key = _held_draft(world)
    assert _send(world, "Another text.", before_send=allow).ok
    assert _send(world, "Hello Ada.", title="Another title", before_send=allow).ok
    old = datetime.now(timezone.utc) - timedelta(days=drafts.HELD_RESEND_DAYS, hours=1)
    assert _send(world, "Hello Ada.", before_send=allow).ok
    entry = world.sent_log.pop(_latest(world))
    world.sent_log[f"{old:%Y%m%dT%H%M%S%fZ}-x"] = {**entry, "at": old.isoformat()}
    assert _release(world, key).ok


def test_a_plain_send_with_a_file_is_the_same_text_with_the_same_file(world, approvals, tmp_path):
    report = tmp_path / "report.csv"
    report.write_bytes(b"a,b\n1,2\n")

    def file():
        return Attachment(ref=f"file:{report}", media_type="text/csv", name="report.csv", loader=report.read_bytes)

    assert _send(world, before_send=allow, attachments=[file()]).ok
    _send(world, attachments=[file()])
    assert "Same text already sent here" in world.runner.card
    _send(world, runner=(other := Runner()))
    assert "Same text already sent here" not in other.card, "without the file it is another message"


@pytest.mark.parametrize("key", [None, "case-9"])
def test_a_plain_send_that_may_have_gone_is_on_the_card(world, approvals, key):
    draft_id, old = _held_draft(world)
    world.registry["fake"].dies = ChannelError("dropped", kind="network")
    assert not _send(world, "Hello Ada.", before_send=allow, idempotency_key=key).ok
    assert "may have gone out" in _release(world, old).error
    _send_draft(world, draft_id, before_send=hold)
    assert "may already have been sent here" in world.runner.card


@pytest.mark.parametrize("key", [None, "case-9"])
def test_a_plain_send_whose_process_died_or_is_under_way_is_on_the_card(world, approvals, key):
    _, old = _held_draft(world)

    class Killed(BaseException):
        pass

    channel, seen = world.registry["fake"], []
    real = channel.send

    def dying(ref, draft, *, dry_run=False):
        if dry_run:
            return real(ref, draft, dry_run=True)
        real(ref, draft)
        seen.append(_release(world, old))  # approved while the other send is under way
        raise Killed

    channel.send = dying
    with pytest.raises(Killed):
        _send(world, "Hello Ada.", before_send=allow, idempotency_key=key)
    channel.send = real
    assert "may have gone out" in seen[0].error and _posts(world) == 1
    assert "card was withdrawn" in _release(world, old).error and _posts(world) == 1


def test_a_send_without_a_key_leaves_no_mark_once_it_is_in_the_log(world):
    assert _send(world, before_send=allow).ok
    world.channel.fail_next = "permission"
    assert not _send(world, before_send=allow).ok
    assert not _send(world).ok and not _send(world, before_send=allow, dry_run=True).error
    assert world.sends == {}


def test_a_send_that_could_not_be_logged_is_on_the_card_all_the_same(world, approvals):
    class Full(dict):
        def __setitem__(self, key, value):
            raise OSError("no space left")

    _, old = _held_draft(world)
    world.sent_log = Full()
    assert "not recorded" in _send(world, "Hello Ada.", before_send=allow).plan["sent_log"]
    assert "the same text was sent since it was shown" in _release(world, old).error and _posts(world) == 1


def test_a_mark_that_cannot_be_written_stops_no_plain_send(world):
    class Full(dict):
        def __setitem__(self, key, value):
            raise OSError("no space left")

    world.sends = Full()
    assert _send(world, before_send=allow).ok and _texts(world) == ["Hello Ada, the export is fixed."]


def test_a_log_entry_that_cannot_be_read_is_named_once_and_blocks_nothing_for_ever(world, approvals):
    draft_id, old = _held_draft(world)
    name = f"{datetime.now(timezone.utc):%Y%m%dT%H%M%S%fZ}-abc"
    world.sent_log[name] = "damaged"
    assert "cannot be read" in _release(world, old).error and _posts(world) == 0
    _send_draft(world, draft_id, before_send=hold)
    assert name in world.runner.card
    assert _release(world, world.runner.key).ok and _posts(world) == 1


def test_of_two_releases_of_one_text_at_the_same_moment_one_at_most_posts(world, approvals):
    first, key_one = _held_draft(world)
    second, key_two = _held_draft(world, own="<two@mail.example.org>")
    answers = []

    class Racing(dict):
        """The second release runs whole between the first one's look and its claim."""

        def __setitem__(self, key, value):
            if first in key and not answers:
                answers.append(None)
                answers[0] = _release(world, key_two)
            super().__setitem__(key, value)

    world.sends = Racing()
    late = _release(world, key_one)
    assert answers[0].ok and _posts(world) == 1
    assert "the same text was sent since it was shown" in late.error and "withdrawn" in late.error
    assert "key_hash" not in world.store[first]["held"]
    assert world.store[first]["state"] == "held" and world.store[second]["state"] == "sent"
    _send_draft(world, first, before_send=hold)
    assert "Same text already sent here" in world.runner.card
    assert _release(world, world.runner.key).ok, "its key is free again"


def test_two_releases_that_see_each_other_are_both_held_and_shown_anew(world, approvals):
    first, key_one = _held_draft(world)
    second, key_two = _held_draft(world, own="<two@mail.example.org>")
    answers = []

    class Racing(dict):
        """The second release runs whole right after the first one's claim."""

        def __setitem__(self, key, value):
            super().__setitem__(key, value)
            if first in key and not answers:
                answers.append(None)
                answers[0] = _release(world, key_two)

    world.sends = Racing()
    assert _release(world, key_one).ok and _posts(world) == 1
    assert "may have gone out" in answers[0].error and world.store[second]["state"] == "held"


def test_a_look_that_fails_posts_nothing_and_the_key_is_free_again(world, approvals, monkeypatch):
    draft_id, old = _held_draft(world)
    calls, real = [], drafts._not_on_card

    def failing(*args, **kwargs):
        calls.append(1)
        if len(calls) == 2:
            raise OSError("the folder is gone")
        return real(*args, **kwargs)

    monkeypatch.setattr(drafts, "_not_on_card", failing)
    said = _release(world, old)
    assert "could not be read (OSError)" in said.error and _posts(world) == 0
    _send_draft(world, draft_id, before_send=hold)
    assert _release(world, world.runner.key).ok and _posts(world) == 1


def test_two_records_with_one_callers_key_do_not_block_each_other(world, approvals):
    _send(world, idempotency_key="case-9", runner=(one := Runner()))
    _send(world, idempotency_key="case-9", rests_on="msg-1", runner=(two := Runner()))
    assert _release(world, one.key).ok
    assert "nothing was sent again" in str(_release(world, two.key).plan) and len(_texts(world)) == 1


def test_each_withdrawn_card_keeps_its_own_reason(world, approvals):
    draft_id, old = _held_draft(world)
    assert _send(world, "Hello Ada.", before_send=allow).ok
    assert "was sent since" in _release(world, old).error
    world.runner = Runner(returncode=1)
    _send_draft(world, draft_id, before_send=hold)
    assert "was sent since" in _release(world, old).error
    assert "approval command failed" in _release(world, world.runner.key).error


def test_a_reason_kept_by_0_0_129_is_still_said(world, approvals):
    draft_id, old = _held_draft(world)
    held = drafts._withdrawn(world.store[draft_id]["held"], "x")
    world.store[draft_id] = {**world.store[draft_id], "held": {**held, "withdrawn": "the write was retried since"}}
    assert "the write was retried since" in _release(world, old).error


def test_the_card_of_a_failed_release_that_was_held_again_says_it_was_withdrawn(world, approvals):
    draft_id, old = _held_draft(world)
    world.store[draft_id]["state"] = "failed"  # its release may have gone, and the operator looked
    assert _mark(world, draft_id, retry=True)["ok"]
    _send_draft(world, draft_id, before_send=hold)
    assert world.runner.key != old and "withdrawn: the write was retried since" in _release(world, old).error


def _log_again(world, *, days=0.0, **changes):
    """The latest entry of the send log once more, ``days`` ago, with ``changes``."""
    at = datetime.now(timezone.utc) - timedelta(days=days)
    entry = {**world.sent_log[_latest(world)], "at": at.isoformat(), **changes}
    world.sent_log[f"{at:%Y%m%dT%H%M%S%fZ}-{len(world.sent_log)}"] = entry


def _asked_again(world, draft_id):
    """The card that a new hold shows, or None when it shows none."""
    before = len(world.runner.calls)
    _send_draft(world, draft_id, before_send=hold)
    return world.runner.card if len(world.runner.calls) > before else None


def test_a_card_that_names_one_send_is_withdrawn_by_the_next(world, approvals):
    draft_id, _ = _held_draft(world)
    assert _send(world, "Hello Ada.", before_send=allow).ok
    assert "Same text already sent here" in _asked_again(world, draft_id), "a new hold looks too"
    assert _asked_again(world, draft_id) is None, "and shows nothing new when nothing went"
    _log_again(world)  # the same day, the same place
    assert "was sent since" in _release(world, world.runner.key).error and _posts(world) == 1
    _asked_again(world, draft_id)
    assert _release(world, world.runner.key).ok


def test_the_latest_send_that_may_have_gone_is_the_one_a_card_must_name(world, approvals):
    draft_id, _ = _held_draft(world)
    assert _send(world, "Hello Ada.", before_send=allow).ok
    entry = world.sent_log.pop(_latest(world))
    world.sent_log["20300101T000000000000Z-x"] = {**entry, "state": "unconfirmed"}
    _asked_again(world, draft_id)
    _log_again(world, days=2)
    assert _asked_again(world, draft_id) is None, "an older one changes nothing"
    late = (datetime.now(timezone.utc) + timedelta(seconds=5)).isoformat()
    world.sends["k"] = {"key": "k", "state": "attempted", "conversation": REF, "attempted_at": late,
                        "fingerprint": entry["fingerprint"]}  # fmt: skip
    assert "may have gone out" in _release(world, world.runner.key).error


@pytest.mark.parametrize(
    ("days", "changes", "named"),
    [
        (6.9, {}, True),
        (7.1, {}, False),
        (0, {"operation": "upload"}, False),
        (0, {"conversation": "fake:example/other"}, False),
        (0, {"fingerprint": "another"}, False),
        (0, {"fingerprint": "another", "content_hash": "same"}, True),
        (0, {"fingerprint": None}, True),
    ],
)
def test_which_entries_of_the_log_a_card_names(world, approvals, days, changes, named):
    assert _send(world, before_send=allow).ok
    entry = world.sent_log[_latest(world)]
    if "content_hash" in changes:
        changes = {**changes, "content_hash": entry["fingerprint"]}
    _log_again(world, days=days, **changes)
    del world.sent_log[min(world.sent_log, key=lambda k: world.sent_log[k] is not entry)]
    if changes == {"fingerprint": None}:
        del world.sent_log[_latest(world)]["fingerprint"]
    _send(world)
    assert ("already" in world.runner.card) is named, world.runner.card


@pytest.mark.parametrize(
    ("changes", "said"),
    [
        ({}, "may already have been sent"),
        ({"state": "sent"}, "Same text already sent"),
        ({"state": "failed"}, ""),
        ({"conversation": "fake:example/other"}, ""),
        ({"fingerprint": "another"}, ""),
        ({"fingerprint": None}, "may already have been sent"),  # its file could not be read
        ({"attempted_at": "2001-01-01T00:00:00+00:00"}, ""),
        ({"conversation": None}, "cannot be read: k"),
    ],
)
def test_which_keys_a_card_names(world, approvals, changes, said):
    assert _send(world, before_send=allow).ok
    [entry] = world.sent_log.values()
    world.sent_log.clear()
    key = {"key": "k", "state": "attempted", "conversation": REF, "fingerprint": entry["fingerprint"],
           "attempted_at": entry["at"], "result": None}  # fmt: skip
    world.sends["k"] = {**key, **changes}
    _send(world)
    assert (said in world.runner.card) if said else ("already" not in world.runner.card)


@pytest.mark.parametrize("which", ["sends", "sent_log"])
def test_a_store_that_cannot_be_listed_is_named_and_loses_nothing(world, approvals, which):
    draft_id, old = _held_draft(world)

    class Unlisted(dict):
        def __iter__(self):
            raise OSError("no permission")

    setattr(world, which, Unlisted())
    assert "does not say so" in _release(world, old).error and _posts(world) == 0
    assert "these records cannot be read: the " in _asked_again(world, draft_id)
    assert _release(world, world.runner.key).ok and _posts(world) == 1


def test_a_callers_key_that_went_with_another_message_hides_nothing(world, approvals):
    world.registry["fake"] = WithMessageIds(None)
    _send(world, "Hello Ada.", native={"message_id": "<x@mail.example.org>"}, idempotency_key="case-9")
    assert _send(world, "Hello Ada.", before_send=allow, idempotency_key="case-9").ok
    world.sent_log.clear()  # only its key tells
    _held_draft(world)
    assert "Same text already sent here" in world.runner.card


def test_a_held_record_that_points_at_a_log_entry_does_not_hide_it(world, approvals):
    """As 0.0.129 could leave one: settled by another send, then held again."""
    draft_id, _ = _held_draft(world)
    assert _send(world, "Hello Ada.", before_send=allow).ok
    world.store[draft_id]["sent"] = _latest(world)
    assert "Same text already sent here" in _asked_again(world, draft_id)


def test_a_card_no_longer_names_an_entry_that_can_be_read_again(world, approvals):
    draft_id, _ = _held_draft(world)
    name = f"{datetime.now(timezone.utc):%Y%m%dT%H%M%S%fZ}-abc"
    world.sent_log[name] = "damaged"
    assert name in _asked_again(world, draft_id)
    del world.sent_log[name]
    assert _send(world, "Hello Ada.", before_send=allow).ok
    assert name not in _asked_again(world, draft_id)


@pytest.mark.parametrize("died", [True, False])
def test_a_send_with_a_key_and_a_message_id_of_its_own_is_the_same_text(world, approvals, died):
    _, old = _held_draft(world)
    if died:
        world.registry["fake"].dies = KeyboardInterrupt()
    send = lambda: _send(world, "Hello Ada.", before_send=allow, idempotency_key="case-9", native={"message_id": "<x@mail.example.org>"})  # noqa: E731
    if died:
        with pytest.raises(KeyboardInterrupt):
            send()
    else:
        assert send().ok
        world.sends.clear()
    assert "card was withdrawn" in _release(world, old).error and _posts(world) == 1


@pytest.mark.parametrize("key", [None, "case-9"])
def test_a_failure_that_may_come_after_the_post_is_on_the_card(world, approvals, key):
    """GitHub can commit a write and then report an error with no type."""
    _, old = _held_draft(world)
    world.registry["fake"].dies = ChannelError("something went wrong", kind="validation")
    assert not _send(world, "Hello Ada.", before_send=allow, idempotency_key=key).ok
    assert "may have gone out" in _release(world, old).error and _posts(world) == 1


@pytest.mark.parametrize("error", [ChannelError("no", kind="permission"), NotSupported("send", "fake")])
def test_a_refused_send_leaves_no_mark(world, error):
    real = world.channel.send

    def refusing(ref, draft, *, dry_run=False):
        if not dry_run:
            assert [e["state"] for e in world.sends.values()] == ["attempted"]
            raise error
        return real(ref, draft, dry_run=True)

    world.channel.send = refusing
    try:
        assert not _send(world, before_send=allow).ok
    except NotSupported:
        pass
    assert world.sends == {}


def test_a_mark_that_cannot_be_deleted_is_settled(world, approvals):
    class Kept(dict):
        def __delitem__(self, key):
            raise OSError("in use")

    world.sends = Kept()
    world.channel.fail_next = "permission"
    assert not _send(world, before_send=allow).ok
    assert _send(world, before_send=allow).ok
    assert [e["state"] for e in world.sends.values()] == ["failed", "sent"]


def test_no_key_mark_or_log_entry_holds_the_text(world):
    class Full(dict):
        def __setitem__(self, key, value):
            raise OSError("no space left")

    assert _send(world, "Secret words.", before_send=allow).ok
    assert "Secret" not in json.dumps(world.sent_log)
    world.sent_log = Full()
    assert _send(world, "Secret words.", before_send=allow).ok
    [mark] = world.sends.values()
    assert mark["state"] == "sent" and mark["result"]["message_id"] and "Secret" not in json.dumps(mark)


def test_a_data_root_that_cannot_be_used_stops_no_plain_send(world, monkeypatch):
    monkeypatch.setenv("CORRESPOND_DATA_DIR", "relative/dir")
    sent = ops.send(REF, "Hello Ada.", registry=world.registry, before_send=allow)
    assert sent.ok and "not recorded" in sent.plan["sent_log"]


def test_a_file_that_cannot_be_read_fails_as_it_did(world):
    def gone():
        raise FileNotFoundError("report.csv")

    file = Attachment(ref="file:report.csv", media_type="text/csv", name="report.csv", loader=gone)
    assert _send(world, before_send=allow, attachments=[file]).ok, "the fake reads no file"
    assert "content_hash" not in world.sent_log[_latest(world)]


def test_holding_and_releasing_while_others_send_loses_nothing(world, approvals):
    """The real store of the keys: marks come and go while it is listed."""
    from threading import Event, Thread

    from correspond.stores import send_store

    world.sends, done = send_store(), Event()
    for n in range(60):
        world.sends[f"k{n}"] = {"key": f"k{n}", "state": "sent", "conversation": REF, "fingerprint": str(n),
                                "attempted_at": datetime.now(timezone.utc).isoformat()}  # fmt: skip

    def churn(name):
        while not done.is_set():
            world.sends[name] = {"key": name, "state": "attempted", "conversation": "fake:example/other",
                                 "fingerprint": name, "attempted_at": datetime.now(timezone.utc).isoformat()}  # fmt: skip
            del world.sends[name]

    others = [Thread(target=churn, args=(f"unkeyed-{n}",)) for n in range(2)]
    [t.start() for t in others]
    try:
        for n in range(15):
            held = _send(world, f"Hello {n}.")
            assert "held_draft_error" not in held.plan and "cannot be read" not in world.runner.card, held.plan
            assert _release(world, world.runner.key).ok
    finally:
        done.set()
        [t.join() for t in others]


def test_a_damaged_key_file_is_named_once(world, approvals):
    from correspond.stores import kind_dir, send_store

    world.sends = send_store()
    draft_id, old = _held_draft(world)
    world.sends["lost"] = {}
    [file] = [p for p in kind_dir("sends").iterdir() if p.name == world.sends.name("lost")]
    for damage in ("", "[]"):
        file.write_text(damage)
        assert file.name in list(world.sends) and world.sends[file.name]["state"] == "attempted"
    assert "does not say so" in _release(world, old).error and _posts(world) == 0
    assert file.name in _asked_again(world, draft_id)
    assert _release(world, world.runner.key).ok and _posts(world) == 1


def test_a_record_that_another_send_settled_while_its_check_ran_stays_sent(world, approvals):
    _send(world, "Hello Ada.")
    draft_id = _only(world.store)["id"]

    def slow_hold(ref, draft, audience, **context):
        assert _send(world, "Hello Ada.", before_send=allow).ok
        raise NeedsApproval("a public conversation")

    said = _send_draft(world, draft_id, before_send=slow_hold)
    assert said.ok and said.message_id and world.store[draft_id]["state"] == "sent"
    _send(world, "Hello Ada.", rests_on="msg-1")
    assert "Same text already sent here" in world.runner.card
    assert _release(world, world.runner.key).ok and len(_texts(world)) == 2


def test_a_send_with_a_key_the_record_was_tried_with_before_is_seen(world, approvals):
    """The caller's key, free again after a refusal, sends while the card of the next attempt waits."""
    world.registry["fake"] = channel = Unreadable(ChannelError("dropped", kind="network"))
    _send(world, idempotency_key="case-9")
    _release(world, world.runner.key)
    draft_id = _only(world.store)["id"]
    assert _mark(world, draft_id, retry=True)["ok"]
    world.sends["case-9"] = {**world.sends["case-9"], "state": "failed"}
    world.sent_log.clear()
    _send_draft(world, draft_id, before_send=hold)
    assert "already" not in world.runner.card
    channel.dies = ChannelError("dropped", kind="network")
    assert not _send(world, before_send=allow, idempotency_key="case-9").ok
    assert "may have gone out" in _release(world, world.runner.key).error and len(channel.sent) == 2


@pytest.mark.parametrize("left_out", [{"name": None}, {"media_type": ""}, {"size": None}])
def test_a_file_that_leaves_something_out_is_the_same_file(world, approvals, tmp_path, left_out):
    import hashlib

    report = tmp_path / "report.csv"
    report.write_bytes(b"a,b\n1,2\n")
    said = {"name": "report.csv", "media_type": "application/octet-stream", "size": 8,
            "sha256": hashlib.sha256(report.read_bytes()).hexdigest()}  # fmt: skip
    file = Attachment(ref=f"file:{report}", loader=report.read_bytes, **{**said, **left_out})
    _send(world, attachments=[file])
    assert _send(world, before_send=allow, attachments=[file]).plan["held_settled"]
    _send(world, attachments=[dataclasses.replace(file, **said)], rests_on="msg-1")
    assert "Same text already sent here" in world.runner.card


@pytest.mark.parametrize("entry", ["damaged", None])
def test_a_key_that_is_no_entry_or_cannot_be_read_is_named(world, approvals, entry):
    class Broken(dict):
        def get(self, key, default=None):
            if key == "k" and entry is None:
                raise OSError("no permission")
            return super().get(key, default)

    world.sends = Broken(k=entry or {})
    _send(world)
    assert "these records cannot be read: k" in world.runner.card


def test_a_send_that_failed_before_it_wrote_leaves_no_mark(world):
    error = ChannelError("the parent could not be read", kind="network")
    error.nothing_posted = True
    real = world.channel.send

    def failing(ref, draft, *, dry_run=False):
        if dry_run:
            return real(ref, draft, dry_run=True)
        raise error

    world.channel.send = failing
    assert not _send(world, before_send=allow).ok and world.sends == {}


def test_a_mark_that_can_be_neither_deleted_nor_settled_raises_nothing(world):
    class Stuck(dict):
        def __setitem__(self, key, value):
            if key in self:
                raise OSError("in use")
            super().__setitem__(key, value)

        def __delitem__(self, key):
            raise OSError("in use")

    world.sends = Stuck()
    assert _send(world, before_send=allow).ok
    assert [e["state"] for e in world.sends.values()] == ["attempted"], "it still says that it was tried"
