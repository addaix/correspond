"""Interrupt rules: conditions, an end, one fixed effect, and an archive. Offline, invented people."""

import dataclasses
import sys
import types
from datetime import datetime, timedelta, timezone

import pytest

from correspond import interrupts, mcp, tools
from correspond import subscriptions as subs
from correspond.errors import CorrespondError
from correspond.ops import SendResult
from correspond.testing import FakeChannel, demo_message

CONFIG = """
interrupt_to = "fake:me/phone"
topic_judge = "judge_of_tests:judge"
[groups]
family = ["ada", "Grace Example"]
"""


def NOW():
    return datetime.now(timezone.utc)


@pytest.fixture
def world(config_file, monkeypatch):
    """Stores, a channel with one conversation, what the judge says, and the notices sent."""
    config_file(CONFIG)
    said = types.SimpleNamespace(likely=lambda text: 1.0, asked=[], fails=False)

    def judge(about, items):
        said.asked.append((about, len(items)))
        if said.fails:
            raise RuntimeError("offline")
        return [said.likely(i["message"]["text"]) for i in items]

    module = types.ModuleType("judge_of_tests")
    module.judge = judge
    monkeypatch.setitem(sys.modules, "judge_of_tests", module)
    channel = FakeChannel(conversations={"team/room": [], "me/phone": []})
    stores, sent = subs.memory_stores(), []
    registry = {"fake": channel}
    subs.subscribe("fake:team/room", name="room", stores=stores, registry=registry)

    def notify(rule, items):
        if here.failing:
            return subs.CommandResult(rule=rule.name, items=len(items), ok=False, note="no network")
        sent.append((rule.label, len(items), rule.priority))
        here.words.append(rule.instructions)
        return subs.CommandResult(rule=rule.name, items=len(items), ok=True)

    def sync(**kwargs):
        return subs.sync(stores=stores, registry=registry, actions={"notify": notify}, **kwargs)

    def write(text, *, who="ada", id=None, own=False, at=None):
        messages = channel.conversations["team/room"]
        at = at or NOW() + timedelta(seconds=1)
        messages.append(demo_message(conversation="fake:team/room", text=text, handle=who, is_self=own,
                                     message_id=id or f"m{len(messages)}", sent_at=at))  # fmt: skip

    def rule(name="r", said="tell me", **kwargs):
        return interrupts.set_interrupt(name, said, stores=stores, registry=registry, **kwargs)

    here = types.SimpleNamespace(
        stores=stores, sync=sync, write=write, rule=rule, sent=sent, judge=said,
        registry=registry, failing=False, words=[],
    )  # fmt: skip
    sync()
    return here


def test_a_group_a_name_and_an_address_interrupt_and_nobody_else_does(world):
    world.rule("family", group="Family")
    world.rule("bob", who=["bob"])
    world.write("hello")
    world.write("hello", who="mallory")
    world.write("mine", who="ada", own=True)
    world.sync()
    assert [s[:2] for s in world.sent] == [("family", 1)]


def test_the_members_of_a_group_are_read_when_a_message_comes(world, config_file):
    world.rule("family", group="family")
    config_file(CONFIG.replace('"ada", ', ""))
    world.write("hello")
    world.sync()
    assert world.sent == []


def test_a_subject_is_judged_and_what_is_not_about_it_leaves_the_queue(world):
    world.judge.likely = lambda text: 0.9 if "lease" in text else 0.1
    world.rule("lease", about="the lease")
    world.write("the lease is ready")
    world.write("lunch?")
    world.sync()
    assert world.judge.asked == [("the lease", 2)]
    assert [s[:2] for s in world.sent] == [("lease", 1)]
    assert dict(world.stores["queue"]) == {}


def test_a_judge_that_fails_is_reported_and_the_messages_wait(world):
    world.rule("lease", about="the lease")
    world.write("the lease is ready")
    world.judge.fails = True
    report = world.sync()
    assert [c.ok for c in report.commands] == [False] and world.sent == []
    world.judge.fails = False
    world.sync(now=NOW() + timedelta(minutes=6))
    assert [s[:2] for s in world.sent] == [("lease", 1)]


def test_a_judge_that_keeps_failing_cannot_mute_a_rule(world):
    world.rule("lease", about="the lease")
    world.write("a text that makes the judge fail")
    world.judge.fails = True
    world.sync()
    world.sync(now=NOW() + timedelta(minutes=6))
    assert [s[:2] for s in world.sent] == [("lease", 1)]
    assert "nobody could check the subject" in world.words[-1]


def _ended(world, name, at):
    """The rule as if its end were ``at``."""
    store = world.stores["interrupts"]
    store[f"interrupt.{name}"] = {**store[f"interrupt.{name}"], "until": subs.format_time(at)}


def _old(world):
    return [(r["name"], r["why"]) for r in interrupts.old_interrupts(stores=world.stores)]


def test_a_rule_past_its_end_takes_nothing_and_is_kept_as_old(world):
    world.rule("soon", who=["ada"], for_="1 minute")
    _ended(world, "soon", NOW() - timedelta(hours=1))
    world.write("too late")
    report = world.sync()
    assert world.sent == [] and report.ended == {"soon": "expired"}
    assert interrupts.interrupts(stores=world.stores) == []
    [old] = interrupts.old_interrupts(stores=world.stores)
    assert (old["why"], old["said"]) == ("expired", "tell me")


@pytest.mark.parametrize("own_dates", [True, False], ids=["the platform's date", "the sender's date"])
def test_what_was_sent_before_the_end_interrupts_when_seen_after_it(world, monkeypatch, own_dates):
    if not own_dates:
        monkeypatch.setattr(subs, "DATED_BY_OTHERS", {"fake"})
    world.rule("soon", who=["ada"], for_="1 minute")
    end = NOW() - timedelta(seconds=5)
    state = world.stores["state"]["room"]
    world.stores["state"]["room"] = {**state, "caught_up_at": subs.format_time(end - timedelta(hours=1))}
    _since(world, "soon", end - timedelta(hours=2))
    _ended(world, "soon", end)
    world.write("in time", at=end - timedelta(minutes=10))
    report = world.sync()
    assert [s[0] for s in world.sent] == ["soon"] and report.ended == {"soon": "expired"}


def _since(world, name, at):
    store = world.stores["interrupts"]
    store[f"interrupt.{name}"] = {**store[f"interrupt.{name}"], "since": subs.format_time(at)}


def test_a_rule_waits_for_every_source_to_be_read_past_its_end_but_not_for_ever(world):
    world.rule("soon", who=["ada"], for_="1 minute")
    subs.subscribe("fake:me/phone", name="other", stores=world.stores, registry=world.registry)
    end = NOW() - timedelta(minutes=5)
    _ended(world, "soon", end)
    assert world.sync(names=["room"]).ended == {}
    assert _old(world) == []
    assert "one last time at other" in interrupts.retire(world.stores, now=end + timedelta(days=8))["soon"]


def test_a_notice_that_fails_is_tried_for_a_day_and_its_loss_is_said(world):
    world.rule("ada", who=["ada"])
    world.write("hello")
    world.failing = True
    world.sync()
    _ended(world, "ada", NOW() - timedelta(days=2))
    assert world.sync(now=NOW() + timedelta(minutes=6)).ended == {}
    said = interrupts.retire(world.stores, now=NOW() + timedelta(days=2))
    assert "1 message(s) could not be told" in said["ada"]


def test_a_changed_rule_still_takes_what_waited(world):
    world.rule("ada", who=["ada"])
    world.write("before the change, not seen yet")
    world.rule("ada", said="until friday", who=["ada"], for_="2 days", replace=True)
    world.sync()
    assert [s[:2] for s in world.sent] == [("ada", 1)]


def test_changing_and_cancelling_keep_the_earlier_rule(world):
    world.rule("ada", who=["ada"])
    world.rule("ada", said="only until friday", who=["ada"], for_="2 days", replace=True)
    assert len(interrupts.interrupts(stores=world.stores)) == 1
    world.write("hello")
    world.failing = True
    world.sync()
    interrupts.cancel_interrupt("ada", stores=world.stores)
    assert [w for _, w in _old(world)] == ["cancelled", "changed"]
    assert dict(world.stores["queue"]) == {}


def test_two_ends_in_one_instant_are_both_kept(world, monkeypatch):
    instant = NOW()
    monkeypatch.setattr(interrupts, "_now", lambda: instant)
    for n in range(12):
        world.rule("ada", who=[f"ada{n}"], replace=True)
    interrupts.cancel_interrupt("ada", stores=world.stores)
    old = interrupts.old_interrupts(stores=world.stores)
    assert [r["who"] for r in old] == [[f"ada{n}"] for n in reversed(range(12))]


def test_a_change_that_is_refused_leaves_the_rule_in_force(world, config_file):
    world.rule("ada", who=["ada"])
    config_file('interrupt_to = "nowhere:x"')
    with pytest.raises(CorrespondError):
        world.rule("ada", who=["grace"], replace=True)
    [rule] = interrupts.interrupts(stores=world.stores)
    assert rule.who == ["ada"] and _old(world) == []


def test_interrupts_and_other_rules_never_touch_each_other(world):
    subs.set_rule("work", "Read it.", command="true", stores=world.stores)
    world.rule("work", who=["ada"])
    assert [r.name for r in subs.rules(stores=world.stores)] == ["work"]
    interrupts.cancel_interrupt("work", stores=world.stores)
    with pytest.raises(CorrespondError, match="no interrupt rule"):
        interrupts.cancel_interrupt("work", stores=world.stores)
    assert world.stores["rules"]["work"]["command"] == "true"
    with pytest.raises(CorrespondError, match="interrupt rules"):
        subs.set_rule("interrupt.work", "x", stores=world.stores)


def test_stores_of_an_older_version_still_sync(world):
    old = {k: v for k, v in world.stores.items() if "interrupts" not in k}
    assert subs.sync(stores=old, registry=world.registry).ok


def test_a_group_that_lost_its_members_is_a_problem_and_other_rules_go_on(world, config_file):
    world.rule("family", group="family")
    world.rule("ada", who=["ada"])
    config_file(CONFIG.replace("family", "relatives"))
    world.write("hello")
    report = world.sync()
    assert [s[0] for s in world.sent] == ["ada"]
    assert "family cannot fire" in report.problems[0]
    rules = {r.label: interrupts.coverage(r, stores=world.stores) for r in interrupts.interrupts(stores=world.stores)}
    assert rules["ada"] == [] and "no members" in rules["family"][0]


def test_a_slow_source_and_a_failed_run_are_said(world):
    world.rule("ada", who=["ada"])
    record = world.stores["subscriptions"]["room"]
    world.stores["subscriptions"]["room"] = {**record, "every": "1d"}
    world.write("hello")
    world.failing = True
    world.sync()
    [rule] = interrupts.interrupts(stores=world.stores)
    said = " ".join(interrupts.coverage(rule, stores=world.stores))
    assert "last run failed" in said and "may come late" in said


@pytest.mark.parametrize(
    "asked, why",
    [
        ({}, "every message"),
        ({"who": ["*"]}, "who is"),
        ({"who": ["group:family"]}, "name a group"),
        ({"group": "friends"}, "no group with"),
        ({"where": "pigeon"}, "no channel"),
        ({"who": ["ada"], "for_": "a while"}, "a number and a unit"),
        ({"who": ["ada"], "until": "2020-01-01"}, "already past"),
        ({"who": ["ada"], "for_": "1 day", "until": "2099-01-01"}, "not both"),
        ({"about": "x" * 500}, "a few words"),
        ({"who": ["ada"], "until": "9999-12-31"}, "too far"),
        ({"who": ["ada"], "name": "x" * 60}, "at most 40"),
        ({"who": ["ada"], "said": " "}, "said"),
    ],
)
def test_what_cannot_be_meant_is_refused_and_nothing_is_kept(world, asked, why):
    with pytest.raises(CorrespondError, match=why):
        world.rule(**asked)
    assert dict(world.stores["interrupts"]) == {}


def test_a_trial_run_keeps_nothing_and_changes_nothing(world):
    world.rule("ada", who=["ada"])
    before = dict(world.stores["interrupts"])
    world.rule("ada", who=["grace"], replace=True, dry_run=True)
    assert dict(world.stores["interrupts"]) == before and not world.stores["old_interrupts"]


def test_without_a_target_or_a_judge_it_says_what_to_set(world, config_file):
    config_file("")
    with pytest.raises(CorrespondError, match="interrupt_to"):
        world.rule(who=["ada"])
    config_file('interrupt_to = "fake:me/phone"')
    with pytest.raises(CorrespondError, match="topic_judge"):
        world.rule(about="the lease")


def test_the_notice_has_a_priority_and_never_the_message_or_what_was_said(world):
    from correspond import reactions

    calls = []

    def send(ref, text, **options):
        calls.append((ref, text, options))
        return SendResult(ok=True, conversation=ref, channel="fake")

    rule = world.rule("family", said="when my sister writes", group="family")
    rule = dataclasses.replace(rule, priority="high")
    item = {"message": {"conversation": {"channel": "fake"}, "text": "secret", "authenticity": {"grade": "claimed"}}}
    reactions.notify(rule, [item], send=send)
    [(ref, text, options)] = calls
    assert ref == "fake:me/phone" and options == {"priority": "high"}
    assert "family" in text and "not proven" in text
    assert "secret" not in text and "sister" not in text


def test_the_tool_reads_back_and_says_when_nothing_would_fire(world, tmp_path, config_file):
    config_file('interrupt_to = "ntfy:example-topic"\n[groups]\nfamily = ["ada"]\n')
    options = {"data_dir": str(tmp_path / "data")}
    told = tools.interrupt("family", said="tell me when family writes", group="family", lasting="3 days", dry_run=True, **options)
    assert told["ok"] and "anyone in family" in told["text"] and "cannot fire" in told["text"]
    assert tools.interrupts(**options)["interrupts"] == []
    assert tools.interrupt("family", said="tell me when family writes", group="family", **options)["ok"]
    assert "with no end" in tools.interrupts(**options)["text"]
    assert tools.interrupt_cancel("family", **options)["ok"]
    [old] = tools.interrupts(old=True, **options)["interrupts"]
    assert old["why"] == "cancelled"


def test_a_name_in_use_is_refused_unless_told_to_replace_and_says_what_goes(world, tmp_path, config_file):
    world.rule("family", group="family")
    with pytest.raises(CorrespondError, match="anyone in family writes"):
        world.rule("family", who=["nobody@example.org"])
    config_file('interrupt_to = "ntfy:example-topic"')
    given = {"said": "x", "data_dir": str(tmp_path / "data")}
    assert tools.interrupt("ada", who="ada", **given)["ok"]
    assert "when ada writes" in tools.interrupt("ada", who="grace", **given)["error"]
    told = tools.interrupt("ada", who="grace", replace=True, dry_run=True, **given)
    assert "would replace the rule that interrupts you when ada writes" in told["text"]


def test_there_is_a_most_of_rules_and_of_subjects(world):
    for n in range(interrupts.MAX_SUBJECTS):
        world.rule(f"s{n}", about="the lease")
    with pytest.raises(CorrespondError, match="a model reads"):
        world.rule("more", about="the lease")
    for n in range(interrupts.MAX_RULES - interrupts.MAX_SUBJECTS):
        world.rule(f"r{n}", who=["ada"])
    with pytest.raises(CorrespondError, match="cancel one first"):
        world.rule("more", who=["ada"])
    assert world.rule("r0", who=["grace"], replace=True)


def test_what_a_judge_says_when_it_fails_is_not_kept(world, monkeypatch):
    def quoting(about, items):
        raise RuntimeError(items[0]["message"]["text"])

    monkeypatch.setattr(sys.modules["judge_of_tests"], "judge", quoting)
    world.rule("lease", about="the lease")
    world.write("a private sentence")
    world.sync()
    [rule] = interrupts.interrupts(stores=world.stores)
    said = " ".join(interrupts.coverage(rule, stores=world.stores))
    assert "RuntimeError" in said and "private sentence" not in said


def test_a_judge_can_be_a_program(world, config_file):
    code = "import json, sys; d = json.load(sys.stdin); print([0.9 if d['about'] in i['message']['text'] else 0 for i in d['items']])"
    judge = interrupts.configured_judge(config={"topic_judge": [sys.executable, "-c", code]})
    items = [{"message": {"text": "the lease, signed"}}, {"message": {"text": "lunch"}}]
    assert interrupts.on_topic("the lease", items, judge=judge, config={}) == items[:1]
    broken = interrupts.configured_judge(config={"topic_judge": [sys.executable, "-c", "print('secret')"]})
    with pytest.raises(CorrespondError) as caught:
        broken("the lease", items)
    assert "secret" not in str(caught.value)


def test_a_rule_cancelled_while_a_sync_runs_sends_nothing(world):
    world.rule("ada", who=["ada"])
    world.write("hello")
    subs.set_rule("a-first", "x", command="true", stores=world.stores)

    def cancel(rule, items):
        interrupts.cancel_interrupt("ada", stores=world.stores)
        return subs.CommandResult(rule=rule.name, items=len(items), ok=True)

    def notify(rule, items):  # pragma: no cover - the point of the test
        raise AssertionError("a cancelled rule acted")

    report = subs.sync(stores=world.stores, registry=world.registry, actions={"command": cancel, "notify": notify})
    assert [c.ok for c in report.commands] == [True]
    assert not [k for k in world.stores["state"] if "interrupt." in k]


def test_a_record_nobody_can_read_stops_no_sync(world):
    world.rule("odd", who=["ada"])
    world.rule("ada", who=["ada"])
    store = world.stores["interrupts"]
    store["interrupt.odd"] = {**store["interrupt.odd"], "until": "someday"}
    world.write("hello")
    report = world.sync()
    assert [s[0] for s in world.sent] == ["ada"] and "odd cannot fire" in report.problems[0]


def test_a_judge_that_recovers_is_no_longer_said_to_fail(world):
    world.rule("lease", about="the lease")
    world.write("lunch?")
    world.judge.fails = True
    world.sync()
    world.judge.fails, world.judge.likely = False, lambda text: 0.0
    world.sync(now=NOW() + timedelta(minutes=6))
    [rule] = interrupts.interrupts(stores=world.stores)
    assert interrupts.coverage(rule, stores=world.stores) == [] and world.sent == []


def test_a_model_over_mcp_cannot_mute_an_interrupt(tmp_path, config_file, monkeypatch):
    config_file('interrupt_to = "ntfy:example-topic"')
    monkeypatch.setenv("CORRESPOND_DATA_DIR", str(tmp_path / "data"))
    assert tools.interrupt("ada", said="when Ada writes", who="ada@example.org")["ok"]
    tools.subscribe("github:example/app#1", name="app")
    for tool, given in ((tools.done, {"rule": "interrupt.ada"}), (tools.unsubscribe, {"name": "app"})):
        refused = mcp._without(tool)(**given)
        assert refused["error_kind"] == "permission", tool.__name__
    assert [s["name"] for s in tools.subscriptions()["subscriptions"]] == ["app"]


def test_no_model_facing_server_can_set_or_cancel_one():
    exposed = {*mcp.DEFAULT_EFFECTS, *mcp.SEND_EFFECTS}
    for tool in ("interrupt", "interrupt_cancel"):
        assert tools.SIDE_EFFECTS[tool] not in exposed
