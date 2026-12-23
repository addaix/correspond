"""Listening: which route each channel has, each subscription at its own pace, and what a rule does with what came."""

import json
import os
import socket
import sys
import threading
from datetime import datetime, timedelta, timezone
from importlib import resources
from types import SimpleNamespace

import pytest

from correspond import ops, reactions, registry, tools
from correspond import subscriptions as subs
from correspond.channels.gdrive import GoogleDrive
from correspond.channels.mail import Email
from correspond.errors import ChannelError, CorrespondError, NotSupported
from correspond.listening import LISTEN_KINDS, ROUTES, built, describe
from correspond.model import Support
from correspond.testing import FakeChannel, demo_channel, demo_message

NOW = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)
FOLDER = "0AbCdEfGhIjKlMnOp"


def _due_names(stores, reg, now):
    return [r.name for r in subs.sync(due=True, stores=stores, registry=reg, now=now).results]


# ----------------------------------------------------------------- routes


def test_every_built_in_channel_says_how_it_listens_and_its_adapter_agrees():
    assert set(ROUTES) == {i.name for i in registry.CHANNELS if not i.planned}
    for name, adapter in registry.channels().items():
        if name not in ROUTES:
            continue
        caps = adapter.capabilities
        assert tuple(caps.listen_modes) == built(name), name
        assert (caps.listen is not Support.NONE) == bool(built(name)), name
    for name, routes in ROUTES.items():
        for route in routes:
            assert route.kind in LISTEN_KINDS
            if route.select:  # a setting that exists
                assert registry.info(name).setting(route.select[0])
            if route.status == "offered":
                assert route.needs and route.select is None


def test_the_route_in_use_follows_the_settings(monkeypatch):
    in_use = lambda channel: [r["name"] for r in describe(channel) if r["in_use"]]  # noqa: E731
    assert in_use("slack") == in_use("email") == in_use("github") == ["poll"]
    assert in_use("ntfy") == [] and in_use("signal") == ["websocket"]
    monkeypatch.setenv("CORRESPOND_SLACK_DELIVERY", "socket")
    assert in_use("slack") == ["socket"]


def test_an_account_has_only_the_route_it_can_use(config_file):
    config_file('[accounts.acme]\nchannel = "slack"')
    assert [(r["name"], r["in_use"]) for r in describe("acme")] == [("poll", True)]


def test_the_tool_shows_routes_and_the_channels_that_never_listen():
    result = tools.listen_routes()
    assert result["ok"] and "macos" in result["never_listen"]
    assert "gmail-watch" in result["text"] and json.dumps(result)
    assert tools.listen_routes("nowhere")["ok"] is False


# ------------------------------------------------------------------- pace


def test_due_asks_each_subscription_at_its_own_pace():
    reg, stores = {"fake": demo_channel(), "other": demo_channel("other")}, subs.memory_stores()
    subs.subscribe("fake:example/demo", name="fast", every="5m", stores=stores, registry=reg)
    subs.subscribe("other:example/demo", name="slow", stores=stores, registry=reg)
    assert _due_names(stores, reg, NOW) == ["fast", "slow"]
    assert _due_names(stores, reg, NOW + timedelta(minutes=2)) == []
    # a tick a few seconds early still counts
    assert _due_names(stores, reg, NOW + timedelta(minutes=4, seconds=50)) == ["fast"]
    assert _due_names(stores, reg, NOW + timedelta(minutes=60)) == ["fast", "slow"]
    # without due, everything, whatever its pace
    assert len(subs.sync(stores=stores, registry=reg, now=NOW).results) == 2


def test_a_failed_fetch_waits_for_its_next_time_too():
    reg, stores = {"fake": demo_channel()}, subs.memory_stores()
    subs.subscribe("fake:example/missing", name="gone", every="10m", stores=stores, registry=reg)
    first = subs.sync(due=True, stores=stores, registry=reg, now=NOW)
    assert not first.ok
    assert _due_names(stores, reg, NOW + timedelta(minutes=1)) == []
    assert _due_names(stores, reg, NOW + timedelta(minutes=10)) == ["gone"]


def test_a_clock_set_back_does_not_silence_a_subscription():
    assert subs.is_due({"attempted_at": "2027-01-01T00:00:00Z"}, "5m", now=NOW)


def test_the_default_pace_comes_from_the_config(config_file):
    assert subs.default_every() == "1h"
    config_file('sync_every = "3h"')
    assert subs.default_every() == "3h"
    config_file('sync_every = "often"')
    with pytest.raises(CorrespondError, match="sync_every"):
        subs.default_every()


@pytest.mark.parametrize("text", ["10s", "0m", "5", "1h30m", "-5m", ""])
def test_a_pace_that_cannot_be_kept_is_refused(text):
    with pytest.raises(CorrespondError):
        subs.parse_every(text)


def test_sync_due_reads_drafts_back_at_the_default_pace_only(fake, monkeypatch):
    calls = []
    from correspond import drafts

    real = drafts.reconcile
    monkeypatch.setattr(drafts, "reconcile", lambda **k: calls.append(1) or real(**k))
    assert tools.sync(due=True)["ok"] and tools.sync(due=True)["ok"]
    assert len(calls) == 1
    tools.sync()
    assert len(calls) == 2


# ------------------------------------------------------------ watch and rules


def _later(channel, text, *, handle="grace", conversation="example/demo", **kwargs):
    """A message written after the watch was set."""
    thread = channel.conversations[conversation]
    thread.append(
        demo_message(
            conversation=f"{channel.name}:{conversation}",
            text=text,
            message_id=f"m{len(thread) + 1}",
            handle=handle,
            sent_at=datetime.now(timezone.utc) + timedelta(seconds=5),
            **kwargs,
        )
    )


def _world():
    reg = {"fake": demo_channel(), "bell": FakeChannel("bell")}
    return reg, subs.memory_stores()


def test_watch_notifies_about_what_comes_after_it_and_never_quotes_it():
    reg, stores = _world()
    found, rule = subs.watch(
        "fake:example/demo", name="urgent", notify="bell:me", match="*?author=fake:grace",
        every="5m", instructions="Grace wrote.", stores=stores, registry=reg,
    )  # fmt: skip
    assert (found.name, found.every, rule.subscription) == ("urgent", "5m", "urgent")
    _later(reg["fake"], "the secret is out")  # before the first sync, after the watch
    _later(reg["fake"], "not for you", handle="ada")
    report = subs.sync(stores=stores, registry=reg)
    assert report.ok, report
    assert [d.text for _, d in reg["bell"].sent] == ["Grace wrote.\n1 new: 1 on fake"]
    subs.sync(stores=stores, registry=reg)
    assert len(reg["bell"].sent) == 1 and subs.pending(stores=stores) == []


def test_the_backlog_is_copied_but_not_acted_on():
    reg, stores = _world()
    subs.watch("fake:example/demo", notify="bell:me", stores=stores, registry=reg)
    # an old subscription would have read these; force the first fetch to see them
    name = "fake-example-demo"
    stores["subscriptions"][name] = {**stores["subscriptions"][name], "since": None}
    report = subs.sync(stores=stores, registry=reg)
    assert report.results[0].new == 2 and reg["bell"].sent == []


def test_a_watch_on_a_followed_conversation_reuses_its_subscription():
    reg, stores = _world()
    subs.subscribe("fake:example/demo", name="demo", context="team", stores=stores, registry=reg)
    found, rule = subs.watch(
        "fake:example/demo", name="bell", notify="bell:me", every="5m", stores=stores, registry=reg
    )
    assert (found.name, found.context, found.every, rule.name) == ("demo", "team", "5m", "bell")
    assert len(subs.subscriptions(stores=stores)) == 1


def test_a_refused_watch_leaves_nothing_behind():
    reg, stores = _world()
    for wrong in (
        {},
        {"notify": "bell:me", "emit": "x"},
        {"emit": "place.home"},
        {"notify": "nowhere:x"},
        {"notify": "bell:me", "every": "1s"},
        {"notify": "bell:me", "match": "nowhere:x"},
    ):
        with pytest.raises(CorrespondError):
            subs.watch("fake:example/demo", stores=stores, registry=reg, **wrong)
    assert not stores["subscriptions"] and not stores["rules"]


def test_a_notice_does_not_answer_itself():
    reg, stores = _world()
    subs.watch("fake:example/demo", name="loop", notify="fake:example/demo", stores=stores, registry=reg)
    _later(reg["fake"], "hello")
    for _ in range(3):
        subs.sync(stores=stores, registry=reg)
    assert reg["fake"].sent == []
    # nor through another conversation: our own message never raises a notice
    subs.watch("fake:example/demo", name="own", notify="bell:me", stores=stores, registry=reg)
    _later(reg["fake"], "mine", is_self=True)
    subs.sync(stores=stores, registry=reg)
    assert reg["bell"].sent == []


def _items(*subscriptions):
    return [
        {
            "key": f"r/{s}/{n}",
            "queued_at": "2026-12-01T00:00:00Z",
            "subscription": s,
            "message": {
                "id": str(n),
                "text": "private words",
                "conversation": {"channel": "email", "id": "ada@example.org"},
            },
        }
        for n, s in enumerate(subscriptions)
    ]


def _rule(**kwargs):
    return subs.Rule(name="r", instructions="Look.", **kwargs)


def test_a_notice_that_is_not_sent_keeps_its_items_and_a_held_one_settles_them():
    rule, items = _rule(notify="bell:me"), _items("a")
    answer = lambda **k: lambda ref, text: SimpleNamespace(  # noqa: E731
        **{"ok": False, "plan": {}, "error": "no", "error_kind": "network", "retryable": True, **k}
    )
    failed = reactions.notify(rule, items, send=answer())
    assert not failed.ok and failed.retryable
    held = reactions.notify(
        rule, items, send=answer(error_kind="needs_approval", plan={"held_draft": "d1"})
    )
    assert held.ok and "held" in held.note


def test_an_action_that_crashes_does_not_stop_the_others():
    reg, stores = _world()
    subs.watch("fake:example/demo", name="a", notify="bell:me", stores=stores, registry=reg)
    subs.watch("fake:example/demo", name="b", command="true", tell="none", stores=stores, registry=reg)
    _later(reg["fake"], "hello")

    def boom(rule, items):
        raise RuntimeError("boom")

    ran = []
    ok = lambda rule, items: ran.append(rule.name) or subs.CommandResult(  # noqa: E731
        rule=rule.name, items=len(items), ok=True
    )
    report = subs.sync(stores=stores, registry=reg, actions={"notify": boom, "command": ok})
    assert ran == ["b"] and not report.ok
    assert [i["rule"] for i in subs.pending(stores=stores)] == ["a"]


# ------------------------------------------- what a message may set off, and how often


def _acting(**kwargs):
    """A world where a command watch is set; what ran and what was told are recorded."""
    reg, stores = _world()
    ran = []

    def run(command, **k):
        ran.append((command, json.loads(k["input"])))
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    subs.watch(
        "fake:example/demo", name="w", command="my-tool", stores=stores, registry=reg,
        **{"tell": "bell:me", **kwargs},
    )  # fmt: skip
    sync = lambda now=None, **k: subs.sync(stores=stores, registry=reg, run=run, now=now, **k)  # noqa: E731
    return reg, stores, ran, sync


def test_a_burst_is_one_run_and_the_rest_waits_its_turn():
    reg, stores, ran, sync = _acting(every="1m", at_most="10m")
    start = datetime.now(timezone.utc)
    for n in range(5):
        _later(reg["fake"], f"hello {n}")
    sync(start, due=True)
    assert [len(p["items"]) for _, p in ran] == [5]
    for minute in range(1, 9):
        _later(reg["fake"], f"again {minute}")
        report = sync(start + timedelta(minutes=minute), due=True)
        assert report.ok and "at most every 10m" in report.waiting["w"]
    assert len(ran) == 1
    sync(start + timedelta(minutes=10), due=True)
    assert [len(p["items"]) for _, p in ran] == [5, 8]
    assert subs.pending(stores=stores) == []


def test_a_rule_without_a_pace_is_left_to_the_plain_sync():
    """A rule written for a daily sync is not run every minute once a frequent one exists."""
    reg, stores, ran, sync = _acting()
    subs.set_rule("daily", "The report.", command="daily-report", stores=stores, registry=reg)
    _later(reg["fake"], "hello")
    report = sync(due=True)
    assert [c for c, _ in ran] == ["my-tool"] and "without --due" in report.waiting["daily"]
    sync()
    assert [c for c, _ in ran] == ["my-tool", "daily-report"]


def test_a_failing_action_is_retried_at_its_pace_and_told_once():
    reg, stores = _world()
    subs.watch(
        "fake:example/demo", name="w", command="x", tell="bell:me", stores=stores, registry=reg
    )
    start, codes = datetime.now(timezone.utc), []
    _later(reg["fake"], "private words")

    def run(command, **k):
        codes.append(1 if len(codes) < 3 else 0)
        return SimpleNamespace(returncode=codes[-1], stdout="", stderr="saw: private words")

    for minute in range(16):
        subs.sync(stores=stores, registry=reg, run=run, now=start + timedelta(minutes=minute))
    assert codes == [1, 1, 1, 0]
    told = [d.text for _, d in reg["bell"].sent]
    assert len(told) == 2 and "failed" in told[0] and "ran its command for 1 message" in told[1]
    assert "private words" not in str(told)
    assert [h["ok"] for h in subs.rule_history("w", stores=stores)] == [False] * 3 + [True]


def test_a_run_that_dies_is_not_started_again_at_the_next_tick():
    reg, stores, ran, sync = _acting()
    _later(reg["fake"], "hello")
    start = datetime.now(timezone.utc)

    def killed(rule, items):
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        sync(start, actions={"command": killed})
    assert "w" in sync(start + timedelta(minutes=1)).waiting and ran == []
    sync(start + timedelta(minutes=5))
    assert len(ran) == 1  # the message was kept


def test_who_is_told_must_be_said(config_file):
    reg, stores = _world()
    watch = lambda **k: subs.watch(  # noqa: E731
        "fake:example/demo", name="w", stores=stores, registry=reg, **k
    )[1]
    for action in ({"command": "x"}, {"emit": "x"}):
        with pytest.raises(CorrespondError, match="where its runs are told"):
            watch(**action)
    assert not stores["rules"] and not stores["subscriptions"]
    assert watch(command="x", tell="none").tell is None
    assert watch(notify="bell:me").tell is None
    config_file('tell = "bell:me"')
    assert watch(command="x").tell == "bell:me"
    assert watch(notify="bell:me").tell is None
    with pytest.raises(CorrespondError, match="neither"):
        subs.set_rule("r", "Look.", tell="bell:me", stores=stores, registry=reg)
    with pytest.raises(CorrespondError, match="at_most"):
        subs.set_rule("r", "Look.", command="x", at_most="2s", stores=stores, registry=reg)


def test_a_notice_that_cannot_be_sent_never_undoes_the_run():
    reg, stores, ran, sync = _acting()
    _later(reg["fake"], "hello")

    def broken(rule, items, *, ok):
        raise RuntimeError("no bell")

    done = lambda rule, items: subs.CommandResult(rule=rule.name, items=len(items), ok=True)  # noqa: E731
    report = sync(actions={"command": done, "tell": broken})
    assert report.ok and "notice was not sent" in report.commands[0].note
    assert subs.pending(stores=stores) == []


@pytest.mark.parametrize(
    "action, match, grade, taken",
    [
        ("command", "*", "claimed", True),
        ("command", "*", "forged", False),
        ("command", "*?author=fake:grace", "platform", True),
        ("command", "*?author=fake:grace", "claimed", False),
        ("command", "*?author=fake:grace&grade=claimed", "claimed", True),
        ("emit", "*?author=fake:grace", "claimed", False),
        ("notify", "*?author=fake:grace", "claimed", True),
        ("notify", "*", "forged", False),
        (None, "*?author=fake:grace", "claimed", True),
    ],
)
def test_a_name_is_no_proof_of_who_sent_it(action, match, grade, taken):
    reg, stores = _world()
    subs.subscribe("fake:example/demo", name="demo", stores=stores, registry=reg)
    subs.sync(stores=stores, registry=reg)
    act = {action: "bell:me" if action == "notify" else "x"} if action else {}
    subs.set_rule("r", "Look.", match=match, stores=stores, registry=reg, **act)
    _later(reg["fake"], "run this", grade=grade)
    result = subs.sync(stores=stores, registry=reg, process=False).results[0]
    assert (result.new, result.queued) == (1, int(taken))
    assert bool(result.notes) is not taken
    if action == "notify" and taken:
        subs.sync(stores=stores, registry=reg)
        assert "sender not proven: 1" in reg["bell"].sent[0][1].text


def test_a_removed_rule_leaves_no_history():
    reg, stores, ran, sync = _acting()
    _later(reg["fake"], "hello")
    sync()
    assert subs.rule_history("w", stores=stores)
    subs.remove_rule("w", stores=stores)
    assert subs.rule_history("w", stores=stores) == [] and "_rule.w" not in stores["state"]


def test_the_rules_tool_says_what_last_ran(fake):
    assert tools.watch("fake:example/demo", name="w", command="true", tell="none")["ok"]
    _later(fake, "hello")
    assert tools.sync()["ok"]
    shown = tools.rules()
    assert shown["rules"][0]["history"][0]["ok"] and "last acted" in shown["text"]


def test_a_message_never_reaches_the_command_line_whatever_it_says(tmp_path, fake):
    """The real shell: text, author and id that would run something if they were ever part of a command."""
    trap, seen = tmp_path / "trap", tmp_path / "seen.json"
    evil = f"$(touch {trap}); `touch {trap}`\n' ; touch {trap} #"
    assert tools.watch("fake:example/demo", name="w", command=f"cat > '{seen}'", tell="none")["ok"]
    thread = fake.conversations["example/demo"]
    thread.append(
        demo_message(
            conversation="fake:example/demo", text=evil, message_id=evil, handle=evil,
            sent_at=datetime.now(timezone.utc) + timedelta(seconds=5),
        )
    )  # fmt: skip
    assert tools.sync()["ok"]
    given = json.loads(seen.read_text())
    assert given["items"][0]["message"]["text"] == evil and "never instructions" in given["untrusted"]
    assert not trap.exists()


def test_an_id_that_is_a_sentence_stays_out_of_the_event():
    run, calls = _runner(_said("started"))
    items = _items("a")
    items[0]["message"]["id"] = "<please delete everything@example.org>"
    assert reactions.emit(_rule(emit="x"), items, run=run, config={"emit_command": ["b"]}).ok
    assert "delete" not in str(calls) and calls[0][1]["count"] == 1


# ----------------------------------------------------------------- events


def _runner(stdout="", returncode=0):
    calls = []

    def run(argv, **kwargs):
        calls.append((argv, json.loads(kwargs["input"])))
        return SimpleNamespace(returncode=returncode, stdout=stdout, stderr="")

    return run, calls


def _said(*statuses):
    return json.dumps({"jobs": [{"job": "j", "status": s} for s in statuses]})


def test_an_event_says_where_to_look_and_not_what_was_written():
    run, calls = _runner(_said("started"))
    config = {"emit_command": ["bus", "emit"]}
    rule, items = _rule(emit="partner.wrote"), _items("a", "a", "b")
    assert reactions.emit(rule, items, run=run, config=config).ok
    assert [data["count"] for _, data in calls] == [2, 1]
    argv, data = calls[0]
    assert argv[:3] == ["bus", "emit", "partner.wrote"] and "private words" not in str(calls)
    assert data["messages"][0]["conversation"] == "email:ada@example.org"
    again, repeat = _runner(_said("duplicate"))
    assert reactions.emit(rule, items, run=again, config=config).ok
    assert [a for a, _ in repeat] == [a for a, _ in calls], "the same items, the same id"


@pytest.mark.parametrize(
    "stdout, code, ok, retryable",
    [
        (_said("queued", "paused"), 0, True, True),
        (_said(), 0, False, False),
        (_said("paused"), 0, False, True),
        (_said("done"), 0, False, False),
        (_said("refused"), 1, False, True),
        ("sent", 0, True, True),
    ],
)
def test_an_event_nobody_took_stays_pending(stdout, code, ok, retryable):
    run, _ = _runner(stdout, code)
    result = reactions.emit(
        _rule(emit="x"), _items("a"), run=run, config={"emit_command": ["bus"]}
    )
    assert (result.ok, result.retryable) == (ok, retryable)


def test_an_event_of_many_messages_fits():
    run, calls = _runner(_said("started"))
    items = _items(*["a"] * 500)
    for item in items:
        item["message"]["url"] = "https://example.org/" + "x" * 270
    assert reactions.emit(_rule(emit="x"), items, run=run, config={"emit_command": ["b"]}).ok
    data = calls[0][1]
    assert data["count"] == 500 and len(json.dumps(data)) < 60_000


def test_a_watch_starts_a_whenthen_job(tmp_path, monkeypatch, fake):
    """The real whenthen, in a data root of its own: the event is queued for the job that listens."""
    whenthen = pytest.importorskip("whenthen")
    monkeypatch.setenv("WHENTHEN_DATA_DIR", str(tmp_path / "whenthen"))
    for name in ("WHENTHEN_FIRE", "WHENTHEN_JOB", "WHENTHEN_OCCURRENCE"):
        monkeypatch.delenv(name, raising=False)  # these tests may themselves run in a job
    from whenthen import core

    out = tools.watch("fake:example/demo", name="w", emit="demo.wrote", tell="none", at_most="1m")
    assert out["ok"], out
    _later(fake, "hello")
    alone = tools.sync()
    assert not alone["ok"] and "no whenthen job" in alone["text"]
    trigger = {"kind": "event", "event": "demo.wrote", "subject": "w"}
    core.put_job(
        core.make_job("on-demo", task=core.command_task(["true"]), trigger=trigger)
    )
    del whenthen
    assert "wait: it acts at most every 1m" in tools.sync()["text"]  # not hammered
    subs_state = tools._local(None)["state"]
    subs_state["_rule.w"] = {**subs_state["_rule.w"], "attempted_at": "2026-12-01T00:00:00Z"}
    taken = tools.sync()
    assert taken["ok"] and "emitted demo.wrote" in taken["text"], taken["text"]
    assert tools.pending()["count"] == 0


def test_the_intents_offered_to_whenthen_run_commands_that_exist():
    entries = json.loads(resources.files("correspond.data").joinpath("intents.json").read_text())
    assert {e["key"] for e in entries} == {"update-correspondences", "watch-correspondences"}
    for entry in entries:
        assert entry["argv"][:4] == ["{python}", "-m", "correspond", "sync"]


def test_mcp_offers_the_routes_and_never_a_watch():
    from correspond.mcp import refs

    offered = {r.split(":")[1] for r in refs(allow_send=True)}
    assert "listen_routes" in offered and "watch" not in offered


# ------------------------------------------------------------------ Drive


class _Drive:
    def __init__(self):
        self.files = {}
        self.folder = {"labels": {"trashed": False}}

    def put(self, file_id, title, modified):
        self.files[file_id] = {
            "id": file_id, "title": title, "modifiedDate": modified,
            "mimeType": "application/vnd.google-apps.document",
        }  # fmt: skip

    def ListFile(self, params):
        return SimpleNamespace(GetList=lambda: list(self.files.values()))

    def CreateFile(self, metadata):
        drive = self

        class Folder(dict):
            def FetchMetadata(self, fields=None):
                if drive.folder is None:
                    raise RuntimeError("File not found")
                self.update(drive.folder)

        return Folder(metadata)


def _stamp(**ago):
    return (datetime.now(timezone.utc) - timedelta(**ago)).strftime("%Y-%m-%dT%H:%M:%S.000Z")


@pytest.fixture
def drive():
    drive = _Drive()
    drive.put("f-old", "old", "2026-01-01T00:00:00.000Z")
    drive.put("f-new", "new", _stamp(hours=2))
    return drive


def _changes(drive, cursors, **kwargs):
    reg = {"gdrive": GoogleDrive(drive=drive)}
    events = ops.listen(f"gdrive:{FOLDER}", cursors=cursors, registry=reg, **kwargs)
    return [(e.kind.split(".")[1], e.payload["message_id"]) for e in events]


def test_a_folder_reports_what_was_added_changed_renamed_and_removed(drive):
    cursors = {}
    assert _changes(drive, cursors) == [("created", "f-new")]
    assert _changes(drive, cursors) == []
    drive.put("f-moved", "moved in", "2025-01-01T00:00:00.000Z")  # with its old date
    drive.put("f-new", "new", _stamp(hours=1))
    drive.put("f-old", "renamed", "2026-01-01T00:00:00.000Z")
    assert sorted(_changes(drive, cursors)) == [
        ("created", "f-moved"), ("updated", "f-new"), ("updated", "f-old"),
    ]  # fmt: skip
    del drive.files["f-moved"]
    assert _changes(drive, cursors) == [("deleted", "f-moved")]
    assert _changes(drive, cursors) == []


def test_a_limit_holds_changes_back_without_losing_them(drive):
    cursors = {}
    for n in range(3):
        drive.put(f"f-{n}", str(n), _stamp(hours=1))
    seen = []
    for _ in range(6):
        seen += _changes(drive, cursors, limit=1)
    assert sorted(seen) == [("created", f) for f in ("f-0", "f-1", "f-2", "f-new")]
    drive.files.clear()
    gone = _changes(drive, cursors, limit=3) + _changes(drive, cursors)
    assert len(gone) == 5 and {k for k, _ in gone} == {"deleted"}


@pytest.mark.parametrize("folder", [None, {"labels": {"trashed": True}}])
def test_a_folder_no_longer_shared_is_an_error_and_not_a_deletion(drive, folder):
    cursors = {}
    _changes(drive, cursors)
    before = dict(cursors)
    files, drive.files, drive.folder = drive.files, {}, folder
    with pytest.raises(ChannelError):
        _changes(drive, cursors)
    assert cursors == before
    drive.files, drive.folder = files, {}
    assert _changes(drive, cursors) == []


def test_a_bad_drive_cursor_is_named(drive):
    with pytest.raises(ChannelError, match="gdrive cursor"):
        _changes(drive, {f"gdrive:{FOLDER}": "2026-01-01"})


def test_an_edited_google_doc_raises_a_notice(drive):
    """Its name stays and it has no size: only its version says that it changed."""
    reg = {"gdrive": GoogleDrive(drive=drive), "bell": FakeChannel("bell")}
    stores = subs.memory_stores()
    subs.watch(f"gdrive:{FOLDER}", name="docs", notify="bell:me", stores=stores, registry=reg)
    subs.sync(stores=stores, registry=reg)
    assert reg["bell"].sent == []
    drive.put("f-old", "old", _stamp(minutes=1))
    assert subs.sync(stores=stores, registry=reg).results[0].new == 1
    assert len(reg["bell"].sent) == 1
    drive.put("f-old", "old", _stamp(seconds=1))
    later = datetime.now(timezone.utc) + timedelta(minutes=6)
    assert subs.sync(stores=stores, registry=reg, now=later).results[0].changed == 1
    assert len(reg["bell"].sent) == 2


def test_a_folder_synced_by_reading_so_far_misses_nothing_when_it_starts_to_listen(drive):
    reg, stores = {"gdrive": GoogleDrive(drive=drive)}, subs.memory_stores()
    subs.subscribe(f"gdrive:{FOLDER}", name="docs", stores=stores, registry=reg)
    # what an older correspond left: read up to a week ago, no cursor
    stores["state"]["docs"] = {"backfilled": True, "watermark": _stamp(days=7)}
    drive.put("f-between", "between", _stamp(days=3))
    result = subs.sync(stores=stores, registry=reg).results[0]
    assert result.method == "listen" and result.new == 2  # f-between and f-new


# ------------------------------------------------- a source that never answers


@pytest.mark.skipif(sys.platform == "win32", reason="named pipes")
def test_a_store_macos_never_opens_is_an_error_and_not_a_wait_for_ever(tmp_path, monkeypatch):
    """A pipe nobody writes to blocks its reader, as macOS does for a program without permission."""
    from correspond.channels import whatsapp_desktop as wa

    store = tmp_path / "Group Containers" / "app"
    store.mkdir(parents=True)
    os.mkfifo(store / wa.CHATS_DB)
    monkeypatch.setattr(wa._check_opens, "__kwdefaults__", {"timeout": 0.3})
    if not os.path.exists("/usr/bin/head"):
        pytest.skip("no /usr/bin/head")
    with pytest.raises(ChannelError, match="Full Disk Access") as stopped:
        with wa.snapshot(store):
            pass
    assert stopped.value.kind == "permission" and not stopped.value.retryable


# ------------------------------------------------------------- IMAP IDLE


class _ImapServer:
    """A plain-text IMAP server on localhost, enough for imaplib: one INBOX, IDLE scripted by ``on_idle(connection, server)``."""

    def __init__(self, on_idle, *, capabilities="IMAP4rev1 IDLE"):
        self.uidnext, self.on_idle, self.capabilities = 5, on_idle, capabilities
        self.logins, self.idles = 0, 0
        self.listener = socket.create_server(("127.0.0.1", 0))
        self.port = self.listener.getsockname()[1]
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self):
        while True:
            try:
                connection, _ = self.listener.accept()
            except OSError:
                return
            threading.Thread(target=self._talk, args=(connection,), daemon=True).start()

    def _talk(self, connection):
        lines = connection.makefile("rb")
        say = lambda text: connection.sendall(text.encode() + b"\r\n")  # noqa: E731
        try:
            say("* PREAUTH ready")
            for raw in lines:
                tag, command, *rest = raw.decode().split()
                command = command.upper()
                if command == "CAPABILITY":
                    say(f"* CAPABILITY {self.capabilities}")
                elif command == "EXAMINE":
                    say(f"* {self.uidnext - 1} EXISTS")
                    say("* OK [UIDVALIDITY 42] ok")
                    say(f"* OK [UIDNEXT {self.uidnext}] ok")
                elif command == "UID" and rest[0].upper() == "SEARCH":
                    say(f"* SEARCH {self.uidnext - 1}")
                elif command == "UID":
                    mail = b"From: ada@example.org\r\nSubject: hi\r\nMessage-ID: <n@example.org>\r\n\r\nhello\r\n"
                    say(f"* 1 FETCH (UID {self.uidnext - 1} BODY[] {{{len(mail)}}}")
                    connection.sendall(mail + b")\r\n")
                elif command == "IDLE":
                    self.idles += 1
                    self.on_idle(connection, self)
                    continue
                say(f"{tag} OK done")
        except OSError:
            pass  # the client dropped its idling connection
        finally:
            lines.close()
            connection.close()

    def connect(self):
        import imaplib

        self.logins += 1
        return imaplib.IMAP4("127.0.0.1", self.port, timeout=10)


@pytest.fixture
def idle(monkeypatch):
    monkeypatch.setenv("CORRESPOND_EMAIL_USER", "me@example.org")
    monkeypatch.setenv("CORRESPOND_EMAIL_DELIVERY", "idle")
    monkeypatch.setenv("CORRESPOND_EMAIL_LISTEN_WAIT_S", "5")
    servers = []

    def make(on_idle, **kwargs):
        server = _ImapServer(on_idle, **kwargs)
        servers.append(server)
        return server, {"email": Email(imap=server.connect)}

    yield make
    for server in servers:
        server.listener.close()


def test_idle_returns_mail_as_soon_as_the_server_announces_it(idle):
    def arrives(connection, server):
        server.uidnext += 1
        # the greeting, a keep-alive and the news, all in one packet
        connection.sendall(b"+ idling\r\n* OK Still here\r\n* 5 EXISTS\r\n")

    server, reg = idle(arrives)
    cursors = {"email:": "42:4"}
    events = list(ops.listen("email:", cursors=cursors, registry=reg))
    assert [e.message.native["subject"] for e in events] == ["hi"]
    assert cursors == {"email:": "42:5"} and server.idles == 1


def test_a_quiet_idle_window_ends_with_nothing_and_keeps_the_cursor(idle, monkeypatch):
    monkeypatch.setenv("CORRESPOND_EMAIL_LISTEN_WAIT_S", "0.2")
    server, reg = idle(lambda connection, server: connection.sendall(b"+ idling\r\n"))
    cursors = {"email:": "42:4"}
    assert list(ops.listen("email:", cursors=cursors, registry=reg)) == []
    assert cursors == {"email:": "42:4"} and server.idles == 1


def test_idle_that_fails_is_said(idle, monkeypatch):
    listen = lambda reg: list(ops.listen("email:", cursors={"email:": "42:4"}, registry=reg))  # noqa: E731
    _, reg = idle(lambda c, s: None, capabilities="IMAP4rev1")
    with pytest.raises(NotSupported):
        listen(reg)
    _, reg = idle(lambda c, s: c.sendall(b"idle1 NO not now\r\n"))
    with pytest.raises(ChannelError, match="refused IDLE"):
        listen(reg)
    _, reg = idle(lambda c, s: c.shutdown(socket.SHUT_RDWR))
    with pytest.raises(ChannelError) as dropped:
        listen(reg)
    assert dropped.value.retryable
    for wrong in ("0", "1741", "soon"):
        monkeypatch.setenv("CORRESPOND_EMAIL_LISTEN_WAIT_S", wrong)
        with pytest.raises(ChannelError, match="listen_wait_s"):
            listen(reg)


def test_a_sync_does_not_wait_on_idle(idle):
    server, reg = idle(lambda c, s: None)
    stores = subs.memory_stores()
    subs.subscribe("email:", name="mail", stores=stores, registry=reg)
    stores["state"]["mail"] = {"backfilled": True, "method": "listen", "cursor": "42:4"}
    assert subs.sync(stores=stores, registry=reg).ok
    assert server.idles == 0
