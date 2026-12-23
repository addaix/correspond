"""Listening: which route each channel has, each subscription at its own pace, and what a rule does with what came."""

import dataclasses
import json
import os
import socket
import sys
import threading
import time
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
from correspond.model import Event, Support
from correspond.testing import FakeChannel, demo_channel, demo_message

NOW = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)
FOLDER = "0AbCdEfGhIjKlMnOp"


def _due_names(stores, reg, now):
    return [
        r.name for r in subs.sync(due=True, stores=stores, registry=reg, now=now).results
    ]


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
    reg, stores = (
        {"fake": demo_channel(), "other": demo_channel("other")},
        subs.memory_stores(),
    )
    subs.subscribe(
        "fake:example/demo", name="fast", every="5m", stores=stores, registry=reg
    )
    subs.subscribe("other:example/demo", name="slow", stores=stores, registry=reg)
    assert _due_names(stores, reg, NOW) == ["fast", "slow"]
    assert _due_names(stores, reg, NOW + timedelta(minutes=2)) == []
    # a tick a few seconds early still counts
    assert _due_names(stores, reg, NOW + timedelta(minutes=4, seconds=50)) == ["fast"]
    assert _due_names(stores, reg, NOW + timedelta(minutes=60)) == [
        "slow",
        "fast",
    ]  # the longest untried first
    # without due, everything, whatever its pace
    assert len(subs.sync(stores=stores, registry=reg, now=NOW).results) == 2


def test_a_failed_fetch_waits_for_its_next_time_too():
    reg, stores = {"fake": demo_channel()}, subs.memory_stores()
    subs.subscribe(
        "fake:example/missing", name="gone", every="10m", stores=stores, registry=reg
    )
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
    subs.subscribe(
        "fake:example/demo", name="demo", context="team", stores=stores, registry=reg
    )
    found, rule = subs.watch(
        "fake:example/demo",
        name="bell",
        notify="bell:me",
        every="5m",
        stores=stores,
        registry=reg,
    )
    assert (found.name, found.context, found.every, rule.name) == (
        "demo",
        "team",
        "5m",
        "bell",
    )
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
    with pytest.raises(CorrespondError, match="is the conversation watched"):
        subs.watch(
            "fake:example/demo",
            name="loop",
            notify="fake:example/demo",
            stores=stores,
            registry=reg,
        )
    subs.subscribe("fake:example/demo", name="demo", stores=stores, registry=reg)
    subs.set_rule(
        "loop", "Look.", notify="fake:example/demo", stores=stores, registry=reg
    )
    _later(reg["fake"], "hello")
    for _ in range(3):
        subs.sync(stores=stores, registry=reg)
    assert reg["fake"].sent == []
    # nor through another conversation: our own message never raises a notice
    subs.watch(
        "fake:example/demo", name="own", notify="bell:me", stores=stores, registry=reg
    )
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
    answer = lambda **k: (
        lambda ref, text: SimpleNamespace(  # noqa: E731
            **{
                "ok": False,
                "plan": {},
                "error": "no",
                "error_kind": "network",
                "retryable": True,
                **k,
            }
        )
    )
    failed = reactions.notify(rule, items, send=answer())
    assert not failed.ok and failed.retryable
    held = reactions.notify(
        rule, items, send=answer(error_kind="needs_approval", plan={"held_draft": "d1"})
    )
    assert held.ok and "held" in held.note


def test_an_action_that_crashes_does_not_stop_the_others():
    reg, stores = _world()
    subs.watch(
        "fake:example/demo", name="a", notify="bell:me", stores=stores, registry=reg
    )
    subs.watch(
        "fake:example/demo",
        name="b",
        command="true",
        tell="none",
        stores=stores,
        registry=reg,
    )
    _later(reg["fake"], "hello")

    def boom(rule, items):
        raise RuntimeError("boom")

    ran = []
    ok = lambda rule, items: (
        ran.append(rule.name)
        or subs.CommandResult(  # noqa: E731
            rule=rule.name, items=len(items), ok=True
        )
    )
    report = subs.sync(
        stores=stores, registry=reg, actions={"notify": boom, "command": ok}
    )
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
    sync = lambda now=None, **k: subs.sync(
        stores=stores, registry=reg, run=run, now=now, **k
    )  # noqa: E731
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
    subs.set_rule(
        "daily", "The report.", command="daily-report", stores=stores, registry=reg
    )
    _later(reg["fake"], "hello")
    report = sync(due=True)
    assert [c for c, _ in ran] == ["my-tool"] and "without --due" in report.waiting[
        "daily"
    ]
    sync()
    assert [c for c, _ in ran] == ["my-tool", "daily-report"]


def test_a_failing_action_is_retried_at_its_pace_and_told_once():
    reg, stores = _world()
    subs.watch(
        "fake:example/demo",
        name="w",
        command="x",
        tell="bell:me",
        stores=stores,
        registry=reg,
    )
    start, codes = datetime.now(timezone.utc), []
    _later(reg["fake"], "private words")

    def run(command, **k):
        codes.append(1 if len(codes) < 3 else 0)
        return SimpleNamespace(
            returncode=codes[-1], stdout="", stderr="saw: private words"
        )

    for minute in range(16):
        subs.sync(
            stores=stores, registry=reg, run=run, now=start + timedelta(minutes=minute)
        )
    assert codes == [1, 1, 1, 0]
    told = [d.text for _, d in reg["bell"].sent]
    assert (
        len(told) == 2
        and "failed" in told[0]
        and "ran its command for 1 message" in told[1]
    )
    assert "private words" not in str(told)
    assert [h["ok"] for h in subs.rule_history("w", stores=stores)] == [False] * 3 + [
        True
    ]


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
        subs.set_rule(
            "r", "Look.", command="x", at_most="2s", stores=stores, registry=reg
        )


def test_a_notice_that_cannot_be_sent_is_a_failure_and_is_sent_later():
    reg, stores, ran, sync = _acting()
    _later(reg["fake"], "hello")
    start = datetime.now(timezone.utc)

    def broken(rule, runs):
        raise RuntimeError("no bell")

    done = lambda rule, items: subs.CommandResult(
        rule=rule.name, items=len(items), ok=True
    )  # noqa: E731
    report = sync(start, actions={"command": done, "tell": broken})
    assert not report.ok and [c.ok for c in report.commands] == [True, False]
    assert subs.pending(stores=stores) == []  # the run itself is not undone
    assert subs.rule_history("w", stores=stores)[-1]["told"] is False
    assert sync(start + timedelta(minutes=6)).ok and ran == []
    (_, notice), = reg["bell"].sent  # fmt: skip
    assert "ran its command for 1 message(s): 1 on fake" in notice.text
    sync(start + timedelta(minutes=12))
    assert len(reg["bell"].sent) == 1


def test_a_command_that_answers_in_the_conversation_does_not_start_itself():
    reg, stores, ran, sync = _acting()
    _later(reg["fake"], "from me", is_self=True)
    sync()
    assert ran == [] and subs.pending(stores=stores) == []
    reg, stores, ran, sync = _acting(own=True)
    _later(reg["fake"], "from me", is_self=True)
    sync()
    assert len(ran) == 1


def test_a_watch_takes_nothing_from_before_it_even_where_a_sync_was_long_ago():
    reg, stores = _world()
    subs.subscribe("fake:example/demo", name="demo", stores=stores, registry=reg)
    subs.sync(stores=stores, registry=reg, now=NOW)
    thread, old = reg["fake"].conversations["example/demo"], datetime.now(timezone.utc)
    for n in range(3):
        thread.append(
            demo_message(
                conversation="fake:example/demo", text="old", message_id=f"old{n}",
                handle="grace", sent_at=old - timedelta(hours=5 - n),
            )
        )  # fmt: skip
    subs.watch(
        "fake:example/demo", name="w", notify="bell:me", stores=stores, registry=reg
    )
    for _ in range(4):
        subs.sync(stores=stores, registry=reg, limit=1)
    assert reg["bell"].sent == [] and subs.pending(stores=stores) == []


def test_a_new_rule_does_not_inherit_what_was_queued_for_an_old_one():
    reg, stores = _world()
    subs.subscribe("fake:example/demo", name="demo", stores=stores, registry=reg)
    subs.sync(stores=stores, registry=reg)
    subs.set_rule("w", "For an agent.", stores=stores, registry=reg)
    _later(reg["fake"], "for the agent")
    subs.sync(stores=stores, registry=reg)
    assert len(subs.pending("w", stores=stores)) == 1
    ran = []
    subs.watch(
        "fake:example/demo", name="w", match="*?author=nobody", command="x", tell="none",
        stores=stores, registry=reg,
    )  # fmt: skip
    report = subs.sync(stores=stores, registry=reg, run=lambda *a, **k: ran.append(a))
    assert ran == [] and "1 item(s) are held" in report.waiting["w"]


@pytest.mark.parametrize("sent_at", ["1970-01-01T00:00:00Z", "2020-01-01T00:00:00Z"])
def test_a_message_with_a_wrong_date_is_still_news(sent_at):
    class Listens(FakeChannel):
        def poll(self, ref, *, cursor=None, limit=None):
            seen = int(cursor or 0)
            for n, message in enumerate(self.conversations[ref.id][seen:], seen + 1):
                yield Event(kind="message.created", channel=self.name, delivery_id=str(n),
                            cursor=str(n), message=message)  # fmt: skip

    for channel, taken in (
        ("email", True),
        ("fake", False),
    ):  # a platform's own date holds
        reg, stores = (
            {channel: Listens(channel), "bell": FakeChannel("bell")},
            subs.memory_stores(),
        )
        reg[channel].conversations["example/demo"] = []
        subs.watch(
            f"{channel}:example/demo",
            name="w",
            notify="bell:me",
            stores=stores,
            registry=reg,
        )
        time.sleep(1.1)  # times are kept to the second
        subs.sync(stores=stores, registry=reg)  # read to its end: from here on, it is new
        _later(reg[channel], "from a clock that is wrong")
        thread = reg[channel].conversations["example/demo"]
        thread[-1] = dataclasses.replace(thread[-1], sent_at=subs.parse_time(sent_at))
        report = subs.sync(stores=stores, registry=reg)
        assert bool(reg["bell"].sent) is taken
        assert ("dated before" in str(report.results[0].notes)) is not taken


def test_a_source_that_answers_in_pages_does_not_turn_its_backlog_into_news():
    class Pages(FakeChannel):
        def read(self, ref, *, since=None, limit=None):
            raise NotSupported("read", self.name)

        def poll(self, ref, *, cursor=None, limit=None):
            n = int(cursor or 0)
            for message in self.conversations[ref.id][n : n + 1]:
                yield Event(kind="message.created", channel=self.name, delivery_id=str(n),
                            cursor=str(n + 1), message=message)  # fmt: skip

    old = datetime.now(timezone.utc) - timedelta(hours=3)
    thread = [demo_message(message_id=f"m{n}", sent_at=old) for n in range(4)]
    reg = {
        "fake": Pages("fake", conversations={"example/demo": thread}),
        "bell": FakeChannel("bell"),
    }
    stores = subs.memory_stores()
    subs.watch(
        "fake:example/demo", name="w", notify="bell:me", stores=stores, registry=reg
    )
    for _ in range(5):
        subs.sync(stores=stores, registry=reg)
    assert reg["bell"].sent == [] and subs.pending(stores=stores) == []


def test_another_command_is_not_given_what_the_first_one_failed_on():
    reg, stores = _world()
    given = []

    def run(command, **k):
        given.append(command)
        return SimpleNamespace(returncode=1, stdout="", stderr="")

    start = datetime.now(timezone.utc)
    for n, command in enumerate(("first", "second")):
        subs.watch(
            "fake:example/demo",
            name="w",
            command=command,
            tell="none",
            stores=stores,
            registry=reg,
        )
        if not n:
            _later(reg["fake"], "hello")
        subs.sync(stores=stores, registry=reg, run=run, now=start + timedelta(hours=n))
        time.sleep(1.1)
    assert given == ["first"]


def test_a_corrected_address_gets_the_notice_that_was_owed():
    reg, stores, ran, sync = _acting()
    _later(reg["fake"], "hello")
    start = datetime.now(timezone.utc)

    def refused(rule, runs):
        raise CorrespondError("no such place")

    done = lambda rule, items: subs.CommandResult(
        rule=rule.name, items=len(items), ok=True
    )  # noqa: E731
    sync(start, actions={"command": done, "tell": refused})
    reg["phone"] = FakeChannel("phone")
    subs.watch(
        "fake:example/demo",
        name="w",
        command="my-tool",
        tell="phone:me",
        stores=stores,
        registry=reg,
    )
    sync(start + timedelta(minutes=6))
    assert len(reg["phone"].sent) == 1


def test_a_watch_follows_its_conversation_when_that_gets_its_stable_name():
    class Pins(FakeChannel):
        stable = False

        def resolve(self, ref):
            return self.parse_ref("stable-1") if self.stable else ref

    reg, stores = (
        {"fake": Pins("fake"), "bell": FakeChannel("bell")},
        subs.memory_stores(),
    )
    subs.watch("fake:slug", name="w", notify="bell:me", stores=stores, registry=reg)
    reg["fake"].stable = True
    pinned = subs.subscribe("fake:slug", name="w", stores=stores, registry=reg)
    (rule,) = subs.rules(stores=stores)
    assert rule.ref == pinned.ref == "fake:stable-1" and rule.follows(pinned)


def test_what_is_left_out_as_older_than_the_rule_is_said():
    reg, stores = _world()
    subs.subscribe("fake:example/demo", name="demo", stores=stores, registry=reg)
    subs.watch(
        "fake:example/demo", name="w", notify="bell:me", stores=stores, registry=reg
    )
    report = subs.sync(stores=stores, registry=reg)
    assert reg["bell"].sent == [] and "dated before it was set" in str(
        report.results[0].notes
    )


def test_a_limit_does_not_turn_the_backlog_into_news(drive):
    reg, stores = (
        {"gdrive": GoogleDrive(drive=drive), "bell": FakeChannel("bell")},
        subs.memory_stores(),
    )
    subs.watch(
        f"gdrive:{FOLDER}", name="w", notify="bell:me", stores=stores, registry=reg
    )
    time.sleep(1.1)  # times are kept to the second
    for _ in range(4):
        subs.sync(stores=stores, registry=reg, limit=1)
    assert reg["bell"].sent == [] and subs.pending(stores=stores) == []
    drive.files["f-in"] = {**drive.files["f-old"], "id": "f-in", "title": "moved in.txt"}
    subs.sync(stores=stores, registry=reg)  # an old file, new here
    assert len(reg["bell"].sent) == 1


def test_a_watch_set_again_keeps_its_own_items_and_a_new_one_does_not_inherit_them():
    reg, stores = _world()
    fails = lambda *a, **k: SimpleNamespace(returncode=1, stdout="", stderr="")  # noqa: E731
    given = []

    def works(command, **k):
        given.extend(json.loads(k["input"])["items"])
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    def watch(**k):
        subs.watch("fake:example/demo", name="w", command="x", tell="none", at_most="1m",
                   stores=stores, registry=reg, **k)  # fmt: skip

    start = datetime.now(timezone.utc)
    watch()
    _later(reg["fake"], "hello")
    subs.sync(stores=stores, registry=reg, run=fails, now=start)
    time.sleep(1.1)  # times are kept to the second
    watch(every="5m")
    subs.sync(stores=stores, registry=reg, run=fails, now=start + timedelta(minutes=2))
    assert subs.rule_history("w", stores=stores)[-1]["items"] == 1
    subs.remove_rule("w", stores=stores)
    watch()
    report = subs.sync(
        stores=stores, registry=reg, run=works, now=start + timedelta(minutes=9)
    )
    assert given == [] and "held" in report.waiting["w"]


def test_a_notice_is_not_tried_for_ever():
    reg, stores, ran, sync = _acting(at_most="1m")
    _later(reg["fake"], "hello")
    start, tries = datetime.now(timezone.utc), []

    def broken(rule, runs):
        tries.append(runs)
        raise OSError("no network")

    done = lambda rule, items: subs.CommandResult(
        rule=rule.name, items=len(items), ok=True
    )  # noqa: E731
    actions = {"command": done, "tell": broken}
    for n in range(12):
        report = sync(start + timedelta(minutes=2 * n), actions=actions)
    assert 1 <= len(tries) <= subs.MAX_TELL_TRIES and report.ok
    assert "could not be sent" in report.waiting["w"]
    _later(reg["fake"], "again")  # it goes with the next run
    sync(
        start + timedelta(minutes=40),
        actions={
            "command": done,
            **{"tell": reactions.default_actions(registry=reg)["tell"]},
        },
    )
    assert "for 2 message(s)" in reg["bell"].sent[0][1].text


def test_a_command_that_prints_bytes_that_are_no_text_still_worked():
    reg, stores = _world()
    subs.watch(
        "fake:example/demo",
        name="w",
        command="printf '\\377'",
        tell="none",
        stores=stores,
        registry=reg,
    )
    _later(reg["fake"], "hello")
    report = subs.sync(stores=stores, registry=reg)
    assert [c.ok for c in report.commands] == [True] and subs.pending(stores=stores) == []


def test_a_rule_set_by_hand_ignores_your_own_messages_unless_asked():
    assert tools.set_rule("r", "Look.", command="x", tell="none")["own"] is False
    assert tools.set_rule("r", "Look.", command="x", tell="none", own=True)["own"] is True
    assert tools.set_rule("r", "Look.")["own"] is True  # an agent takes them, as before


def test_half_a_character_does_not_stop_a_source(fake):
    fake.conversations["example/demo"].append(
        demo_message(
            conversation="fake:example/demo", text="oh \ud83d", message_id="half"
        )
    )
    assert tools.subscribe("fake:example/demo", name="demo")["ok"]
    assert subs.sync().ok


def test_a_pace_nobody_can_read_does_not_hide_the_other_subscriptions():
    reg, stores = _world()
    for name in ("a", "b"):
        subs.subscribe("fake:example/demo", name=name, stores=stores, registry=reg)
    subs.sync(stores=stores, registry=reg)
    stores["subscriptions"]["a"] = {**stores["subscriptions"]["a"], "every": "often"}
    rows = {r["name"]: r for r in subs.status(stores=stores)}
    assert (
        rows["a"]["due_at"] is None
        and "often" in rows["a"]["last_error"]
        and rows["b"]["due_at"]
    )


def test_a_notice_through_another_account_of_the_same_channel_is_the_same_place():
    from correspond.subscriptions import _place

    assert _place("fake:x") == ("fake", "x") != _place("bell:x")


def test_a_watch_acts_only_on_the_conversation_it_was_set_on():
    reg, stores, ran, sync = _acting()
    reg["other"] = demo_channel("other")
    subs.subscribe("other:example/demo", name="other", stores=stores, registry=reg)
    sync()
    _later(reg["other"], "elsewhere")
    sync()
    # nor when its name is given to another conversation
    subs.unsubscribe("w", stores=stores)
    subs.subscribe("other:example/demo", name="w", stores=stores, registry=reg)
    _later(reg["other"], "elsewhere again")
    sync()
    assert ran == []


def test_a_source_that_hangs_is_not_asked_first_again():
    class Hangs(FakeChannel):
        def poll(self, ref, *, cursor=None, limit=None):
            raise KeyboardInterrupt  # what the scheduler's time limit looks like

    reg, stores = {"stuck": Hangs("stuck"), "fake": demo_channel()}, subs.memory_stores()
    reg["stuck"].conversations["x"] = []
    subs.subscribe("stuck:x", name="a", every="1m", stores=stores, registry=reg)
    subs.subscribe("fake:example/demo", name="b", every="1h", stores=stores, registry=reg)
    with pytest.raises(KeyboardInterrupt):
        subs.sync(due=True, stores=stores, registry=reg, now=NOW)
    # both are due, and the one never tried comes first
    with pytest.raises(KeyboardInterrupt):
        subs.sync(due=True, stores=stores, registry=reg, now=NOW + timedelta(minutes=2))
    assert stores["state"]["b"].get("synced_at")


def test_a_stored_pace_nobody_can_read_stops_only_its_own(fake):
    reg, stores, ran, sync = _acting()
    subs.subscribe("bell:me", name="odd", stores=stores, registry=reg)
    stores["subscriptions"]["odd"] = {**stores["subscriptions"]["odd"], "every": "soon"}
    subs.set_rule("bad", "x", command="bad", at_most="5m", stores=stores, registry=reg)
    stores["rules"]["bad"] = {**stores["rules"]["bad"], "at_most": "30s"}
    _later(reg["fake"], "hello")
    report = sync(due=True)
    assert [c for c, _ in ran] == ["my-tool"] and report.needs_operator
    assert len(report.problems) == 2


def test_a_daily_pace_survives_a_run_that_starts_a_little_earlier():
    at = lambda *t: datetime(2026, 12, *t, tzinfo=timezone.utc)  # noqa: E731
    state = {"attempted_at": "2026-12-01T07:00:45Z"}
    assert subs.is_due(state, "1d", now=at(2, 7, 0, 10))
    assert not subs.is_due(state, "1d", now=at(2, 6, 0, 0))


def test_what_a_failing_command_says_is_shown_once_and_not_kept():
    reg, stores = _world()
    subs.watch(
        "fake:example/demo",
        name="w",
        command="x",
        tell="none",
        stores=stores,
        registry=reg,
    )
    _later(reg["fake"], "hello")
    run = lambda *a, **k: SimpleNamespace(
        returncode=3, stdout="", stderr="saw: private " + "x" * 9000
    )  # noqa: E731
    report = subs.sync(stores=stores, registry=reg, run=run)
    assert (
        "exited 3 saw: private" in report.commands[0].note
        and len(report.commands[0].note) < 500
    )
    (kept,) = subs.rule_history("w", stores=stores)
    assert "exited 3" in kept["note"] and "private" not in str(kept)


def test_a_rule_remembers_only_its_latest_runs():
    reg, stores, ran, sync = _acting(at_most="1m")
    start = datetime.now(timezone.utc)
    for n in range(subs.HISTORY_LENGTH + 3):
        _later(reg["fake"], f"hello {n}")
        sync(start + timedelta(minutes=2 * n))
    assert len(ran) == subs.HISTORY_LENGTH + 3
    assert len(subs.rule_history("w", stores=stores)) == subs.HISTORY_LENGTH


def test_an_unreadable_record_of_runs_starts_again():
    class Broken(dict):
        def __getitem__(self, key):
            if key == "_rule.w" and dict.__getitem__(self, key) == "broken":
                raise ValueError("not JSON")
            return dict.__getitem__(self, key)

    reg, stores, ran, sync = _acting()
    stores["state"] = Broken(stores["state"], **{"_rule.w": "broken"})
    _later(reg["fake"], "hello")
    assert sync().ok and len(ran) == 1


def test_a_command_or_event_set_by_hand_says_who_is_told():
    assert tools.set_rule("r", "Look.", command="x")["ok"] is False
    assert tools.set_rule("r", "Look.", command="x", tell="none")["ok"]
    assert tools.set_rule("r", "Look.", notify="ntfy:")["ok"]


def test_over_mcp_nobody_feeds_or_silences_a_rule_that_acts(fake):
    from correspond.mcp import _without

    over_mcp = lambda tool, *a, **k: _without(tool)(*a, **k)  # noqa: E731
    assert tools.watch("fake:example/demo", name="w", command="true", tell="none")["ok"]
    for refused in (
        over_mcp(tools.unsubscribe, "w"),
        over_mcp(tools.remove_rule, "w"),
        over_mcp(tools.done, "w"),
    ):
        assert refused["ok"] is False and refused["error_kind"] == "permission"
    # nor by giving its conversation another context, or pace
    assert tools.subscribe("github:example/job", name="job", context="work")["ok"]
    assert tools.set_rule("jobs", "Look.", context="work", command="true", tell="none")[
        "ok"
    ]
    moved = over_mcp(tools.subscribe, "github:example/job", name="job", context="other")
    assert moved["error_kind"] == "permission"
    # a watch is tied to its conversation, so another one may be followed; a wide rule is fed by any
    assert over_mcp(tools.subscribe, "github:example/app")["ok"]
    assert tools.set_rule("all", "Look.", command="true", tell="none")["ok"]
    assert over_mcp(tools.subscribe, "github:example/other")["error_kind"] == "permission"
    assert over_mcp(tools.unsubscribe, "github:example/app")["error_kind"] == "permission"


@pytest.mark.parametrize(
    "action, match, grade, taken",
    [
        ("command", "*", "platform", True),
        ("command", "*", "claimed", False),
        ("command", "*", "forged", False),
        ("command", "*?author=fake:grace", "claimed", False),
        ("command", "*?author=fake:grace&grade=claimed", "claimed", True),
        ("command", "*?grade=*", "forged", False),
        ("emit", "*", "claimed", False),
        ("notify", "*", "claimed", True),
        ("notify", "*", "forged", False),
    ],
)
def test_a_name_is_no_proof_of_who_sent_it(action, match, grade, taken):
    reg, stores = _world()
    subs.subscribe("fake:example/demo", name="demo", stores=stores, registry=reg)
    subs.sync(stores=stores, registry=reg)
    act = {action: "bell:me" if action == "notify" else "x"}
    subs.set_rule(
        "r", "Look.", match=match, proven=True, stores=stores, registry=reg, **act
    )
    _later(reg["fake"], "run this", grade=grade)
    given = []
    ok = lambda rule, items: (
        given.extend(items)
        or subs.CommandResult(  # noqa: E731
            rule=rule.name, items=len(items), ok=True
        )
    )
    actions = {
        "command": ok,
        "emit": ok,
        "notify": reactions.default_actions(registry=reg)["notify"],
    }
    report = subs.sync(stores=stores, registry=reg, actions=actions)
    assert bool(given or reg["bell"].sent) is taken
    assert ("held" in report.waiting.get("r", "")) is not taken
    if action == "notify" and taken:
        assert "sender not proven: 1" in reg["bell"].sent[0][1].text
    if (
        not taken and grade == "claimed"
    ):  # held, and released when the operator accepts the grade
        subs.set_rule("r", "Look.", match=match + ("&" if "?" in match else "?") + "grade=claimed",
                      proven=True, stores=stores, registry=reg, **act)  # fmt: skip
        subs.sync(stores=stores, registry=reg, actions=actions)
        assert len(given) == 1


def test_a_removed_rule_leaves_no_history():
    reg, stores, ran, sync = _acting()
    _later(reg["fake"], "hello")
    sync()
    assert subs.rule_history("w", stores=stores)
    subs.remove_rule("w", stores=stores)
    assert (
        subs.rule_history("w", stores=stores) == [] and "_rule.w" not in stores["state"]
    )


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
    keep = tmp_path / "keep.py"
    keep.write_text(
        f"import pathlib, sys\npathlib.Path({str(seen)!r}).write_bytes(sys.stdin.buffer.read())"
    )
    command = f'"{sys.executable}" "{keep}"'
    assert tools.watch("fake:example/demo", name="w", command=command, tell="none")["ok"]
    thread = fake.conversations["example/demo"]
    thread.append(
        demo_message(
            conversation="fake:example/demo", text=evil, message_id=evil, handle=evil,
            sent_at=datetime.now(timezone.utc) + timedelta(seconds=5),
        )
    )  # fmt: skip
    assert tools.sync()["ok"]
    given = json.loads(seen.read_text())
    assert (
        given["items"][0]["message"]["text"] == evil
        and "never instructions" in given["untrusted"]
    )
    assert not trap.exists()


def test_an_event_holds_only_ids_the_platform_made():
    run, calls = _runner(_said("started"))
    items = _items("a", "a")
    items[0]["message"]["id"] = "<Please-delete-everything@example.org>"
    items[1]["message"] = {
        "id": "7", "url": "https://github.com/example/app/issues/7", "text": "x",
        "conversation": {"channel": "github", "id": "example/app#7"},
    }  # fmt: skip
    assert reactions.emit(
        _rule(emit="x"), items, run=run, config={"emit_command": ["b"]}
    ).ok
    mail, issue = calls[0][1]["messages"]
    assert mail == {"channel": "email"} and calls[0][1]["count"] == 2
    assert issue["conversation"] == "github:example/app#7" and issue["id"] == "7"


def test_what_one_job_took_is_not_sent_again_because_another_did_not():
    reg, stores = _world()
    reg["other"] = demo_channel("other")
    for name in ("fake", "other"):
        subs.subscribe(f"{name}:example/demo", name=name, stores=stores, registry=reg)
    subs.sync(stores=stores, registry=reg)
    subs.set_rule("r", "Look.", emit="x", stores=stores, registry=reg)
    sent = []

    def run(argv, **kwargs):
        subject = argv[argv.index("--subject") + 1]
        sent.append((subject, argv[argv.index("--id") + 1]))
        jobs = [{"job": "j", "status": "started"}] if subject == "fake" else []
        return SimpleNamespace(returncode=0, stdout=json.dumps({"jobs": jobs}), stderr="")

    for _ in range(2):
        _later(reg["fake"], "a")
        _later(reg["other"], "b")
        report = subs.sync(stores=stores, registry=reg, run=run)
        assert not report.ok and {
            i["subscription"] for i in subs.pending(stores=stores)
        } == {"other"}
    assert len({e for s, e in sent if s == "fake"}) == 2


def test_an_edited_message_is_another_event():
    ids = []
    for queued_at in ("2026-12-01T00:00:00Z", "2026-12-01T00:05:00Z"):
        run, calls = _runner(_said("started"))
        items = [{**_items("a")[0], "queued_at": queued_at}]
        reactions.emit(_rule(emit="x"), items, run=run, config={"emit_command": ["b"]})
        ids.append(calls[0][0][calls[0][0].index("--id") + 1])
    assert ids[0] != ids[1]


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
    assert argv[:3] == ["bus", "emit", "partner.wrote"] and "private words" not in str(
        calls
    )
    assert "ada@example.org" not in str(calls)  # an address names a person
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
        item["message"]["conversation"] = {"channel": "slack", "id": "C0DEV"}
        item["message"]["url"] = "https://example.org/" + "\U0001f600" * 270
    assert reactions.emit(
        _rule(emit="x"), items, run=run, config={"emit_command": ["b"]}
    ).ok
    data = calls[0][1]
    assert data["count"] == 500 and len(json.dumps(data)) < 60_000


def test_a_watch_starts_a_whenthen_job(tmp_path, monkeypatch, fake):
    """The real whenthen, in a data root of its own: the event is queued for the job that listens."""
    whenthen = pytest.importorskip("whenthen")
    monkeypatch.setenv("WHENTHEN_DATA_DIR", str(tmp_path / "whenthen"))
    for name in ("WHENTHEN_FIRE", "WHENTHEN_JOB", "WHENTHEN_OCCURRENCE"):
        monkeypatch.delenv(name, raising=False)  # these tests may themselves run in a job
    from whenthen import core

    out = tools.watch(
        "fake:example/demo", name="w", emit="demo.wrote", tell="none", at_most="1m"
    )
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
    subs_state["_rule.w"] = {
        **subs_state["_rule.w"],
        "attempted_at": "2026-12-01T00:00:00Z",
    }
    taken = tools.sync()
    assert taken["ok"] and "emitted demo.wrote" in taken["text"], taken["text"]
    assert tools.pending()["count"] == 0


def test_the_intents_offered_to_whenthen_run_commands_that_exist():
    entries = json.loads(
        resources.files("correspond.data").joinpath("intents.json").read_text()
    )
    assert {e["key"] for e in entries} == {
        "update-correspondences",
        "watch-correspondences",
    }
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
    return (datetime.now(timezone.utc) - timedelta(**ago)).strftime(
        "%Y-%m-%dT%H:%M:%S.000Z"
    )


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
    first = _changes(drive, cursors, limit=3)
    assert len(first) == 3
    gone = first + _changes(drive, cursors)
    assert len(gone) == 5 and {k for k, _ in gone} == {"deleted"}


def test_a_file_taken_out_of_the_bin_is_back_in_the_copy(drive):
    reg, stores = {"gdrive": GoogleDrive(drive=drive)}, subs.memory_stores()
    subs.subscribe(f"gdrive:{FOLDER}", name="docs", stores=stores, registry=reg)
    subs.sync(stores=stores, registry=reg)
    drive_time = drive.files["f-new"]["modifiedDate"]
    near = lambda: subs.window(
        "docs", drive_time, minutes=subs.MAX_WINDOW_MINUTES, stores=stores
    )  # noqa: E731
    shown = lambda: {m["id"] for m in near()}  # noqa: E731
    before, kept = shown(), drive.files.pop("f-new")
    assert subs.sync(stores=stores, registry=reg).results[0].deleted == 1
    assert shown() == before - {"f-new"}
    drive.files["f-new"] = kept
    assert (
        subs.sync(stores=stores, registry=reg).results[0].changed == 1
        and shown() == before
    )


def test_a_file_in_two_folders_is_not_news_at_every_look(drive):
    folder = "application/vnd.google-apps.folder"
    top = [{"id": i, "title": i, "mimeType": folder} for i in ("d-a", "d-b")]
    doc = drive.files["f-new"]

    def ListFile(params):
        top.reverse()  # Drive promises no order
        inside = any(f"'{i}'" in params["q"] for i in ("d-a", "d-b"))
        return SimpleNamespace(GetList=lambda: [doc] if inside else list(top))

    drive.ListFile = ListFile
    cursors = {}
    assert len(_changes(drive, cursors)) == 1
    assert [_changes(drive, cursors) for _ in range(3)] == [[], [], []]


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
    subs.watch(
        f"gdrive:{FOLDER}", name="docs", notify="bell:me", stores=stores, registry=reg
    )
    time.sleep(1.1)  # times are kept to the second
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
def test_a_store_macos_never_opens_is_an_error_and_not_a_wait_for_ever(
    tmp_path, monkeypatch
):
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


def test_a_run_nobody_watches_never_touches_another_apps_folder(tmp_path, monkeypatch):
    from correspond.channels import whatsapp_desktop as wa

    store = tmp_path / "Group Containers" / "app"

    def touched(*args, **kwargs):
        raise AssertionError("the folder was opened")

    adapter = wa.WhatsAppDesktop(store=store, open_store=touched)
    reg = {"whatsapp-desktop": adapter}
    monkeypatch.setattr(wa, "_has_full_disk_access", lambda: False)
    monkeypatch.setattr(wa, "_at_a_terminal", lambda: False)
    monkeypatch.setattr(wa.Path, "exists", touched)
    for ask in (
        ops.read,
        lambda ref, registry: list(ops.listen(ref, cursors={}, registry=registry)),
    ):
        with pytest.raises(CorrespondError, match="nobody is watching"):
            ask("whatsapp-desktop:*", registry=reg)
    for allowed in ("_has_full_disk_access", "_at_a_terminal"):
        with monkeypatch.context() as patch:
            patch.setattr(wa, allowed, lambda: True)
            assert wa.may_open(store)
    assert not wa.may_open(store) and wa.may_open(tmp_path)
    assert not wa.may_open(tmp_path / "group containers" / "app")
    if sys.platform != "win32":  # where a link needs a privilege
        (tmp_path / "way-in").symlink_to(store.parent)
        assert not wa.may_open(tmp_path / "way-in" / "app")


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


def test_mail_that_came_before_the_idle_connection_is_not_waited_for(idle, monkeypatch):
    server, reg = idle(lambda c, s: None)
    connect = server.connect

    def arrives_in_between():
        if server.logins == 1:
            server.uidnext += 1
        return connect()

    reg["email"] = Email(imap=arrives_in_between)
    events = list(ops.listen("email:", cursors={"email:": "42:4"}, registry=reg))
    assert len(events) == 1 and server.idles == 0


def test_a_chatty_server_does_not_stretch_the_window(idle, monkeypatch):
    monkeypatch.setenv("CORRESPOND_EMAIL_LISTEN_WAIT_S", "0.5")

    def chatters(connection, server):
        for _ in range(30):
            time.sleep(0.1)
            connection.sendall(b"* OK Still here\r\n")

    _, reg = idle(chatters)
    began = time.monotonic()
    assert list(ops.listen("email:", cursors={"email:": "42:4"}, registry=reg)) == []
    assert time.monotonic() - began < 2


SPOOFS = [
    "mx.example.net; spf=pass smtp.mailfrom=dmarc=pass@evil.example; dmarc=fail (p=NONE) header.from=example.org",
    "mx.example.net; dkim=pass header.i=dmarc=pass@evil.example; dmarc=fail header.from=example.org",
    'mx.example.net; spf=pass smtp.mailfrom="dmarc=pass header.from=example.org"@evil.example; dmarc=fail header.from=example.org',
    'mx.example.net; spf=pass smtp.mailfrom="x; dmarc=pass header.from=example.org"@evil.example',
    'mx.example.net; spf=pass (domain of "a) ; dmarc=pass header.from=example.org ("@evil.example) smtp.mailfrom=x@evil.example',
    "mx.example.net; spf=pass (dmarc=pass header.from=example.org) smtp.mailfrom=x@evil.example",
    "mx.example.net; dmarc=pass header.from=example.org; dmarc=fail header.from=example.org",
    "mx.example.net; dmarc=pass header.from=evil.example header.from=example.org",
    "mx.example.net; spf=pass (x smtp.mailfrom=y; dmarc=pass header.from=example.org",
]


@pytest.mark.parametrize("header", SPOOFS)
def test_words_a_sender_chose_do_not_prove_the_sender(header):
    from email.message import EmailMessage

    from correspond.channels.mail import authenticity

    message = EmailMessage()
    message["From"] = "ada@example.org"
    message["Authentication-Results"] = header
    assert authenticity(message, ["mx.example.net"]).grade == "claimed"


def test_a_stray_bracket_or_quote_makes_the_answer_unclear():
    from correspond.channels.mail import _dmarc

    for header in (
        "mx.example.net; spf=fail smtp.mailfrom=(@evil.example; dmarc=fail; policy.x=);dmarc=pass header.from=example.org",
        "mx.example.net; spf=fail smtp.mailfrom=x); dmarc=pass header.from=example.org",
        'mx.example.net; spf=fail smtp.mailfrom="x; dmarc=pass header.from=example.org',
    ):
        assert _dmarc(header)[0] != "pass", header


def test_the_usual_shapes_of_a_passing_header_still_prove_it():
    from correspond.channels.mail import _dmarc

    for header in (
        'mx.example.net; dkim=pass header.i=@example.org header.s=s1 header.b="aB+c/d="; spf=pass (example.net: domain of a@example.org designates 192.0.2.1 as permitted sender) smtp.mailfrom="bounce+x=y@example.org"; dmarc=pass (p=REJECT sp=REJECT dis=NONE) header.from=example.org',
        'mx.example.net; dmarc=pass header.from="example.org" policy.dmarc=none',
        "mx.example.net; arc=pass (i=1 spf=pass spfdomain=example.org dkim=pass dkdomain=example.org dmarc=pass fromdomain=example.org); dmarc=pass (p=REJECT sp=REJECT dis=NONE) header.from=example.org",
        'mx.example.net; dkim=pass reason="2048-bit key; unprotected key" header.d=example.org; dmarc=pass header.from=example.org',
        'mx.example.net 1; dkim=fail reason="signature did not verify" header.d=example.org; DMARC=pass header.from=example.org',
    ):
        assert _dmarc(header) == ("pass", "example.org"), header


def test_idle_that_fails_is_said(idle, monkeypatch):
    listen = lambda reg: list(
        ops.listen("email:", cursors={"email:": "42:4"}, registry=reg)
    )  # noqa: E731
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
