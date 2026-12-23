"""Interrupt rules: conditions, an end, one fixed effect, and an archive. Offline, invented people."""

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
        sent.append((rule.name, len(items), rule.priority))
        return subs.CommandResult(rule=rule.name, items=len(items), ok=True)

    def sync(**kwargs):
        return subs.sync(stores=stores, registry=registry, actions={"notify": notify}, **kwargs)

    def write(text, *, who="ada", id=None, own=False):
        messages = channel.conversations["team/room"]
        at = datetime.now(timezone.utc) + timedelta(seconds=1)
        messages.append(demo_message(conversation="fake:team/room", text=text, handle=who, is_self=own,
                                     message_id=id or f"m{len(messages)}", sent_at=at))  # fmt: skip

    def rule(name="r", said="tell me", **kwargs):
        return interrupts.set_interrupt(name, said, stores=stores, registry=registry, **kwargs)

    sync()
    return types.SimpleNamespace(stores=stores, sync=sync, write=write, rule=rule, sent=sent, judge=said, registry=registry)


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
    assert subs.pending("lease", stores=world.stores) == []


def test_a_judge_that_fails_is_reported_and_the_messages_wait(world):
    world.rule("lease", about="the lease")
    world.write("the lease is ready")
    world.judge.fails = True
    report = world.sync()
    assert [c.ok for c in report.commands] == [False] and world.sent == []
    world.judge.fails = False
    world.sync(now=datetime.now(timezone.utc) + timedelta(minutes=6))
    assert [s[:2] for s in world.sent] == [("lease", 1)]


def test_an_expired_rule_takes_nothing_and_is_kept_as_old(world):
    world.rule("soon", who=["ada"], for_="1 minute")
    record = world.stores["rules"]["soon"]
    world.stores["rules"]["soon"] = {**record, "until": "2026-01-01T00:00:00Z"}
    world.write("too late")
    report = world.sync()
    assert world.sent == [] and report.expired == ["soon"]
    assert interrupts.interrupts(stores=world.stores) == []
    [old] = interrupts.old_interrupts(stores=world.stores)
    assert (old["name"], old["why"], old["said"]) == ("soon", "expired", "tell me")


def test_what_came_before_the_end_still_interrupts_after_it(world):
    world.rule("soon", who=["ada"], for_="1 minute")
    world.write("in time")
    report = world.sync(now=datetime.now(timezone.utc) + timedelta(minutes=2))
    assert [s[0] for s in world.sent] == ["soon"] and report.expired == ["soon"]


def test_changing_and_cancelling_keep_the_earlier_rule(world):
    world.rule("ada", who=["ada"])
    world.rule("ada", said="only until friday", who=["ada"], for_="2 days")
    assert len(interrupts.interrupts(stores=world.stores)) == 1
    interrupts.cancel_interrupt("ada", stores=world.stores)
    old = interrupts.old_interrupts(stores=world.stores)
    assert [o["why"] for o in old] == ["cancelled", "changed"]


def test_only_interrupt_rules_can_be_changed_or_cancelled_here(world):
    subs.set_rule("work", "Read it.", command="true", stores=world.stores)
    with pytest.raises(CorrespondError, match="another kind"):
        world.rule("work", who=["ada"])
    with pytest.raises(CorrespondError, match="no interrupt rule"):
        interrupts.cancel_interrupt("work", stores=world.stores)
    assert world.stores["rules"]["work"]["command"] == "true"


@pytest.mark.parametrize(
    "asked, why",
    [
        ({}, "every message"),
        ({"who": ["*"]}, "who is"),
        ({"who": ["group:family"]}, "name a group"),
        ({"group": "friends"}, "no group"),
        ({"where": "pigeon"}, "no channel"),
        ({"who": ["ada"], "for_": "a while"}, "a number and a unit"),
        ({"who": ["ada"], "until": "2020-01-01"}, "already past"),
        ({"who": ["ada"], "for_": "1 day", "until": "2099-01-01"}, "not both"),
        ({"about": "x" * 500}, "a few words"),
        ({"who": ["ada"], "said": " "}, "said"),
    ],
)
def test_what_cannot_be_meant_is_refused_and_nothing_is_kept(world, asked, why):
    with pytest.raises(CorrespondError, match=why):
        world.rule(**asked)
    assert dict(world.stores["rules"]) == {}


def test_a_trial_run_keeps_nothing_and_changes_nothing(world):
    world.rule("ada", who=["ada"])
    before = dict(world.stores["rules"])
    world.rule("ada", who=["grace"], dry_run=True)
    assert dict(world.stores["rules"]) == before and not world.stores["old_rules"]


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
    rule = subs.dataclasses.replace(rule, priority="high")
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


def test_no_model_facing_server_can_set_or_cancel_one():
    exposed = {*mcp.DEFAULT_EFFECTS, *mcp.SEND_EFFECTS}
    for tool in ("interrupt", "interrupt_cancel"):
        assert tools.SIDE_EFFECTS[tool] not in exposed
