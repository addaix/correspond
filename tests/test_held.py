"""Held writes: a send the before_send check holds is kept, shown for the operator's approval, and released by the operator. All offline: dict stores, fake channels, fake runners."""

import dataclasses
import json
import subprocess
import sys
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

import correspond
from correspond import drafts, ops, policies, rulebook, tools
from correspond.__main__ import main
from correspond.channels.mail import Email
from correspond.errors import CorrespondError, NeedsApproval, Refused
from correspond.mcp import refs
from correspond.model import Attachment, Support
from correspond.testing import FakeChannel, demo_channel

REF = "fake:example/demo"
NOW = datetime(2030, 1, 2, 3, 4, tzinfo=timezone.utc)
URL = "https://approvals.example.org/a/7"


class Rich(FakeChannel):
    """The demo channel, with priorities, copies, files and one native field."""

    @property
    def capabilities(self):
        return dataclasses.replace(
            super().capabilities,
            priority=Support.FULL,
            cc=Support.FULL,
            upload=Support.FULL,
            max_attachments=5,
            max_upload_bytes=10_000,
            draft_fields=("labels",),
        )


class Runner:
    """A fake ``subprocess.run``: records each call, answers as told (or raises ``error``)."""

    def __init__(self, *, returncode=0, stdout="", stderr="", error=None):
        self.calls, self.answer, self.error = [], (returncode, stdout, stderr), error

    def __call__(self, argv, **kwargs):
        self.calls.append((argv, kwargs))
        if self.error is not None:
            raise self.error
        code, out, err = self.answer
        return SimpleNamespace(returncode=code, stdout=out, stderr=err)


def hold(ref, draft, audience, **context):
    raise NeedsApproval("a public conversation", ticket="t-1")


@pytest.fixture
def channel():
    return Rich("fake", conversations=demo_channel().conversations)


@pytest.fixture
def world(channel):
    """The stores a send and a release share, as dicts."""
    return SimpleNamespace(
        registry={"fake": channel}, store={}, sends={}, sent_log={}, channel=channel
    )


def _send(world, text="Hello Ada, the export is fixed.", *, runner=None, **kw):
    kw.setdefault("before_send", hold)
    return ops.send(
        REF,
        text,
        registry=world.registry,
        sends=world.sends,
        sent_log=world.sent_log,
        drafts_store=world.store,
        held_runner=runner or Runner(),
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
        audience=None,
        require_check=True,
        seen_through=NOW,
        rests_on="m2",
        idempotency_key="case-7/reply",
        override={"conversation.moved": "anything"},
        reason="the operator said so",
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
    assert record["override"] == {"conversation.moved": "anything"}
    assert record["held"]["reason"] == "a public conversation"
    assert record["held"]["details"] == {"ticket": "t-1"} and record["held"]["at"]
    assert record["platform_draft_id"] is None and record["message_id"] is None
    assert len(record["body_hash"]) == 64
    assert [d["id"] for d in drafts.drafts(store=world.store, state="held")] == [
        record["id"]
    ]
    assert "text" not in drafts.drafts(store=world.store, state="held")[0]


def test_a_dry_run_keeps_nothing_and_runs_nothing(world, config_file):
    config_file('held_command = ["approve"]\n')
    runner = Runner()
    result = _send(world, dry_run=True, runner=runner)
    assert result.error_kind == "needs_approval" and "held_draft" not in result.plan
    assert world.store == {} and runner.calls == []


def test_refused_rulebook_policy_and_moved_stops_keep_nothing(world, config_file):
    config_file('held_command = ["approve"]\n')
    runner = Runner()

    def refuse(ref, draft, audience, **context):
        raise Refused("a token")

    assert _send(world, before_send=refuse, runner=runner).error_kind == "refused"
    assert _send(world, "TODO: write it", runner=runner).error_kind == "rulebook"
    assert _send(world, audience="owner-only", runner=runner).error_kind == "refused"
    moved = _send(
        world, seen_through=datetime(1990, 1, 1, tzinfo=timezone.utc), runner=runner
    )
    assert moved.error_kind == "conversation_moved"
    assert world.store == {} and runner.calls == []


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


def test_the_same_write_held_twice_is_one_record_shown_once(world, config_file):
    config_file('held_command = ["approve", "--card"]\n')
    runner = Runner(stdout=f"\n{URL}\nmore\n")
    first, second = _send(world, runner=runner), _send(world, runner=runner)
    assert len(world.store) == 1 and len(runner.calls) == 1
    assert first.plan["held_draft"] == second.plan["held_draft"]
    assert first.plan["approval"] == second.plan["approval"] == URL
    other = _send(world, "Hello Ada, another text.", runner=runner)
    assert len(world.store) == 2 and other.plan["held_draft"] != first.plan["held_draft"]


def test_a_keep_that_fails_still_answers_needs_approval(world):
    loaded = Attachment(
        ref="mem:x", name="x.txt", media_type="text/plain", loader=lambda: b"x"
    )
    result = _send(world, attachments=[loaded])
    assert (result.ok, result.error_kind) == (False, "needs_approval")
    assert "not a local file" in result.plan["held_draft_error"] and world.store == {}
    assert "not kept" in tools._write_result(result)["summary"]


# ------------------------------------------------------------------ showing it: held_command


def test_held_command_runs_with_the_key_and_the_card_and_its_answer_is_kept(
    world, config_file
):
    config_file('held_command = ["approve", "--card"]\n')
    runner = Runner(stdout=f"{URL}\n")
    result = _send(world, title="Export", runner=runner)
    record = _only(world.store)
    [(argv, kwargs)] = runner.calls
    key = f"{record['id']}:{record['body_hash'][:16]}"
    assert argv == ["approve", "--card", key] and drafts.release_key(record) == key
    assert kwargs["timeout"] == drafts.HELD_COMMAND_TIMEOUT_S and "shell" not in kwargs
    assert kwargs["input"] == drafts.card_text(record, record["text"])
    assert kwargs["input"].startswith(
        f"Post to {REF}\nHeld: a public conversation\nTitle: Export\n"
    )
    assert result.plan["approval"] == URL and record["held"]["approval"] == URL
    words = tools._write_result(result)["summary"]
    assert words.endswith(
        f"a public conversation; kept as {record['id']}; in Approvals: {URL}"
    )


def test_held_command_that_prints_nothing_or_a_line_is_worded_so(world, config_file):
    config_file('held_command = ["approve"]\n')
    quiet = _send(world, runner=Runner())
    assert quiet.plan["approval"] == "queued for the operator's approval"
    assert tools._write_result(quiet)["summary"].endswith(
        "; queued for the operator's approval"
    )
    said = _send(world, "Another text.", runner=Runner(stdout="ticket 12 opened\n"))
    assert tools._write_result(said)["summary"].endswith("; ticket 12 opened")


@pytest.mark.parametrize(
    "runner, words",
    [
        (Runner(returncode=3, stderr="no route\nmore"), "exited with status 3: no route"),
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
def test_a_held_command_that_fails_leaves_the_write_kept(
    world, config_file, runner, words
):
    config_file('held_command = ["approve"]\n')
    result = _send(world, runner=runner)
    record = _only(world.store)
    assert record["state"] == "held" and words in result.plan["approval_error"]
    assert "\n" not in result.plan["approval_error"] and "approval" not in result.plan
    assert (
        f"; not shown for approval: {result.plan['approval_error']}"
        in tools._write_result(result)["summary"]
    )
    again = Runner(stdout=f"{URL}\n")  # held again: shown again, since it never was
    assert _send(world, runner=again).plan["approval"] == URL and len(again.calls) == 1
    assert "approval_error" not in _only(world.store)["held"]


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
    runner = Runner()
    result = _send(world, runner=runner)
    assert words in result.plan["approval_error"] and runner.calls == []
    assert _only(world.store)["state"] == "held"


def test_without_held_command_nothing_runs(world):
    runner = Runner()
    result = _send(world, runner=runner)
    assert (
        runner.calls == []
        and "approval" not in result.plan
        and "approval_error" not in result.plan
    )
    assert tools._write_result(result)["summary"].endswith(
        f"; kept as {result.plan['held_draft']}"
    )


# ------------------------------------------------------------------ the card


def test_the_card_with_and_without_title_and_fields():
    record = {"ref": REF, "held": {"reason": "public\n  audience"}}
    assert (
        drafts.card_text(record, "Hi.") == f"Post to {REF}\nHeld: public audience\n\nHi."
    )
    full = {**record, "subject": "Export", "native": {"labels": ["bug"], "milestone": 3},
            "cc": ["grace@example.org"], "notify": ["ada", "bob"], "attachments": [{"name": "a.csv"}]}  # fmt: skip
    assert drafts.card_text(full, "Hi.").splitlines()[2:4] == [
        "Title: Export",
        'With: labels: ["bug"]; milestone: 3; cc: grace@example.org; notify: ada, bob; attachments: a.csv',
    ]
    assert drafts.card_text(full, "Hi.") == drafts.card_text(dict(full), "Hi.")


def test_the_card_shows_masked_text_and_clips_a_long_one():
    record = {"ref": REF, "held": {"reason": "a secret"}}
    masked = drafts.card_text(record, "token ****", masked=True)
    assert masked.splitlines()[2:] == [
        "Shown with parts masked by the check; the original is what will be sent.",
        "",
        "token ****",
    ]
    long = "x" * (drafts.CARD_TEXT_MAX + 5)
    card = drafts.card_text(record, long)
    assert (
        card.splitlines()[-1]
        == "(cut: 5 more characters are not shown; the whole text is sent)"
    )
    assert card.split("\n\n", 1)[1].splitlines()[0] == "x" * drafts.CARD_TEXT_MAX


def test_the_checks_masked_text_is_shown_and_never_in_the_result(world, config_file):
    secret = "the key is sk-live-0123456789"

    def masking(ref, draft, audience, **context):
        error = NeedsApproval("it holds a key")
        error.card_text = "the key is sk-****"
        raise error

    config_file('held_command = ["approve"]\n')
    runner = Runner(stdout=f"{URL}\n")
    result = _send(world, secret, before_send=masking, runner=runner)
    card = runner.calls[0][1]["input"]
    assert "the key is sk-****" in card and secret not in card
    assert (
        "Shown with parts masked by the check; the original is what will be sent." in card
    )
    shown = json.dumps(tools._write_result(result), default=str)
    assert "sk-****" not in shown and "card_text" not in shown
    assert "sk-****" not in json.dumps(world.store, default=str)
    assert _only(world.store)["text"] == secret  # what will be sent is the original


def test_card_text_survives_the_checks_rewrap_of_an_unknown_kind():
    from correspond.outbound import check

    class Odd(NeedsApproval):
        error_kind = "invented"

    def odd(ref, draft, audience, **context):
        error = Odd("odd")
        error.card_text = "masked"
        raise error

    from correspond.model import ConversationRef, Draft

    lines, stopped = check(ConversationRef.parse(REF), Draft(text="x"), before_send=odd,
                           registry={"fake": demo_channel()})  # fmt: skip
    assert stopped.error_kind == "before_send_failed" and stopped.card_text == "masked"
    assert "masked" not in json.dumps(lines)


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
    """The config's before_send is a check that holds every write and counts its calls."""
    (tmp_path / f"{CHECKS_MODULE}.py").write_text(CHECKS)
    monkeypatch.syspath_prepend(str(tmp_path))
    sys.modules.pop(CHECKS_MODULE, None)
    config_file(f'before_send = "{CHECKS_MODULE}:hold"\n')
    import importlib

    return importlib.import_module(CHECKS_MODULE)


def test_release_sends_without_asking_the_check_again(world, configured_hold):
    held = _send(world, before_send=None)
    assert held.error_kind == "needs_approval" and len(configured_hold.calls) == 1
    record = _only(world.store)
    result = _release(world, drafts.release_key(record))
    assert result.ok, result
    assert len(configured_hold.calls) == 1, "the check is not asked again"
    assert [d.text for _, d in world.channel.sent] == [record["text"]]
    assert "_released_by_the_operator" in result.plan["before_send_check"]
    after = world.store[record["id"]]
    assert after["state"] == "sent" and "text" not in after and after["released"]
    [entry] = world.sent_log.values()
    assert entry["approval"] == f"released by the operator: {drafts.release_key(record)}"
    assert entry["idempotency_key"] == f"draft-{record['id']}"


def test_release_still_applies_the_stored_audience_policy(world, monkeypatch):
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
    assert record["audience"] == "not-public"
    allowing = False
    result = _release(world, drafts.release_key(record))
    assert (result.ok, result.error_kind) == (False, "refused") and seen == [
        "not-public"
    ] * 2
    assert world.channel.sent == [] and world.store[record["id"]]["state"] == "held"


def test_release_still_runs_the_rulebook(world):
    _send(world, "Hey Ada, it is fixed.", rulebook=[])
    record = _only(world.store)
    greeting = rulebook.loads(
        """
[[rule]]
id = "local.greeting"
version = 1
description = "No 'Hey'."
message = "{match!r} is too casual"
check = { type = "regex", pattern = '\\bHey\\b' }
severity = "block"
examples.fire = ["Hey Ada"]
examples.pass = ["Hello Ada"]
"""
    ).get("local.greeting")
    result = _release(world, drafts.release_key(record), rulebook=[greeting])
    assert (result.ok, result.error_kind) == (
        False,
        "rulebook",
    ) and world.channel.sent == []
    assert world.store[record["id"]]["state"] == "held"
    assert _release(world, drafts.release_key(record), rulebook=[]).ok


def test_a_wrong_hash_or_a_changed_write_sends_nothing(world, tmp_path):
    _send(world)
    record = _only(world.store)
    wrong = f"{record['id']}:{'0' * 16}"
    result = _release(world, wrong)
    assert (
        not result.ok and "changed since it was shown: nothing was sent" in result.error
    )
    world.store[record["id"]] = {**record, "text": "Hello Ada, something else."}
    assert not _release(world, drafts.release_key(record)).ok
    assert world.channel.sent == []


def test_an_unknown_id_or_a_malformed_key_raises(world):
    with pytest.raises(CorrespondError, match="no held write"):
        _release(world, f"d0123:{'a' * 16}")
    with pytest.raises(CorrespondError, match="not a release key"):
        _release(world, "d0123")
    assert world.channel.sent == []


def test_releasing_a_sent_write_again_posts_nothing(world):
    _send(world)
    record = _only(world.store)
    key = drafts.release_key(record)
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


def test_the_callers_idempotency_key_is_the_one_the_release_uses(world):
    _send(world, idempotency_key="case-7")
    record = _only(world.store)
    assert _release(world, drafts.release_key(record)).ok
    # the caller sending it again with its key gets the release's send, not a second post
    replay = _send(world, idempotency_key="case-7")
    assert (
        replay.ok
        and len(world.channel.sent) == 1
        and "already sent" in replay.plan["idempotency"]
    )


def test_an_abandoned_held_write_is_declined_and_never_released(world):
    _send(world)
    record = _only(world.store)
    marked = drafts.mark(record["id"], abandon=True, store=world.store)
    assert marked["ok"] and marked["draft"]["state"] == "abandoned"
    result = _release(world, drafts.release_key(record))
    assert (
        not result.ok
        and "abandoned, not held" in result.error
        and world.channel.sent == []
    )


def test_send_draft_on_a_held_record_answers_needs_approval_and_posts_nothing(world):
    calls = []

    def allow(ref, draft, audience, **context):
        calls.append(1)

    _send(world)
    record = _only(world.store)
    result = drafts.send_draft(record["id"], store=world.store, registry=world.registry,
                               sends=world.sends, sent_log=world.sent_log, before_send=allow)  # fmt: skip
    assert (result.ok, result.error_kind) == (False, "needs_approval")
    assert (
        result.plan["held_draft"] == record["id"]
        and calls == []
        and world.channel.sent == []
    )


def test_a_draft_its_check_holds_becomes_held_and_is_released(world, config_file):
    config_file('held_command = ["approve"]\n')
    runner = Runner(stdout=f"{URL}\n")
    made = drafts.draft(
        REF, "Hello Ada, the export is fixed.", store=world.store, registry=world.registry
    )
    draft_id = made["draft"]["id"]
    result = drafts.send_draft(draft_id, store=world.store, registry=world.registry, sends=world.sends,
                               sent_log=world.sent_log, before_send=hold, held_runner=runner)  # fmt: skip
    assert result.error_kind == "needs_approval" and result.plan["held_draft"] == draft_id
    assert list(world.store) == [draft_id] and world.store[draft_id]["state"] == "held"
    assert result.plan["approval"] == URL and len(runner.calls) == 1
    released = _release(world, drafts.release_key(world.store[draft_id]))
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


def test_the_cli_lists_held_writes_and_releases_one(capsys, fake, monkeypatch):
    monkeypatch.setattr(
        sys, "stdin", SimpleNamespace(read=lambda: pytest.fail("stdin is read"))
    )
    held = correspond.send(REF, "Hello Ada, the export is fixed.", before_send=hold)
    draft_id = held.plan["held_draft"]
    code, out, err = _cli(capsys, "drafts", "--state", "held")
    assert code == 0 and draft_id in out
    record = drafts.get(draft_id)
    key = drafts.release_key(record)
    code, out, err = _cli(capsys, "release", f"{draft_id}:{'0' * 16}")
    assert code == 1 and "nothing was sent" in err and fake.sent == []
    code, out, err = _cli(capsys, "release", key)
    assert code == 0 and len(fake.sent) == 1 and out.strip() == "m3"
    code, out, err = _cli(capsys, "release", key)
    assert code == 0 and out.strip() == "already sent: m3" and len(fake.sent) == 1
    code, out, err = _cli(capsys, "release", "nonsense")
    assert code == 1 and "not a release key" in err


def test_the_cli_declines_a_held_write_with_draft_mark_abandon(capsys, fake):
    held = correspond.send(REF, "Hello Ada.", before_send=hold)
    draft_id = held.plan["held_draft"]
    code, out, err = _cli(capsys, "draft-mark", draft_id, "--abandon")
    assert code == 0 and "abandoned" in out
    code, out, err = _cli(capsys, "release", drafts.release_key(drafts.get(draft_id)))
    assert code == 1 and "abandoned, not held" in err and fake.sent == []
