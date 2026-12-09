"""``send(seen_through=...)`` and the record of every real send (addaix/correspond#123), on fake channels: nothing leaves the process."""

import json
from datetime import timedelta

import pytest

import correspond
from correspond import registry
from correspond.__main__ import main as cli
from correspond.errors import ChannelError, NotSupported
from correspond.model import ConversationRef
from correspond.testing import _EPOCH, FakeChannel, demo_channel, demo_message

REF = "fake:example/demo"
# the demo conversation: ada at _EPOCH, an unnamed sender at +5 minutes
SEEN_ALL = (_EPOCH + timedelta(minutes=5)).isoformat()
SEEN_ONE = (_EPOCH + timedelta(minutes=1)).isoformat()


def _send(text="on it", **kwargs):
    kwargs.setdefault("sent_log", {})
    kwargs.setdefault("sends", {})
    return correspond.send(REF, text, **kwargs)


# ------------------------------------------------------------------ the precondition


def test_a_conversation_that_moved_is_not_sent_to_and_the_newer_messages_come_back(fake):
    result = _send(seen_through=SEEN_ONE)
    assert (result.ok, result.error_kind) == (False, "conversation_moved")
    [newer] = result.plan["newer_messages"]
    assert newer["id"] == "m2" and "CSV export" in newer["text"]
    assert fake.sent == []


def test_a_conversation_that_has_not_moved_is_sent_to(fake):
    assert _send(seen_through=SEEN_ALL).ok and len(fake.sent) == 1


def test_the_dry_run_checks_the_precondition_too(fake):
    result = _send(seen_through=SEEN_ONE, dry_run=True)
    assert result.error_kind == "conversation_moved" and result.dry_run


def test_the_senders_own_messages_do_not_count_as_moving_it(fake):
    fake.conversations["example/demo"].append(
        demo_message(
            message_id="m3",
            handle="fake-bot",
            is_self=True,
            sent_at=_EPOCH + timedelta(hours=1),
        )
    )
    assert _send(seen_through=SEEN_ALL).ok


def test_a_conversation_that_cannot_be_read_is_not_shown_unmoved(fake):
    class Blind(FakeChannel):
        def read(self, ref, *, since=None, limit=None):
            raise NotSupported("read", self.name)

    registry.register_channel(Blind("blind", conversations={"a": []}), replace=True)
    try:
        result = correspond.send("blind:a", "hi", seen_through=SEEN_ALL, sent_log={})
    finally:
        registry.unregister_channel("blind")
    assert (result.ok, result.error_kind) == (False, "validation")


def test_a_read_failure_is_the_channels_own_error(fake):
    class Broken(FakeChannel):
        def read(self, ref, *, since=None, limit=None):
            raise ChannelError("down", kind="network", retryable=True)

    registry.register_channel(Broken("broken", conversations={"a": []}), replace=True)
    try:
        result = correspond.send("broken:a", "hi", seen_through=SEEN_ALL, sent_log={})
    finally:
        registry.unregister_channel("broken")
    assert (result.ok, result.error_kind, result.retryable) == (False, "network", True)


def test_a_thread_is_also_stopped_by_news_in_its_parent_channel():
    class Threads(FakeChannel):
        def parse_ref(self, id):
            ref = super().parse_ref(id)
            if "/" in id:
                return ConversationRef(
                    channel=self.name,
                    id=id,
                    kind="thread",
                    parent=ConversationRef(channel=self.name, id=id.split("/")[0]),
                )
            return ref

    channel = Threads(
        "threads",
        conversations={
            "room": [
                demo_message(
                    conversation="threads:room",
                    message_id="p1",
                    sent_at=_EPOCH + timedelta(hours=2),
                )
            ],
            "room/t1": [demo_message(conversation="threads:room/t1", sent_at=_EPOCH)],
        },
    )
    registry.register_channel(channel, replace=True)
    try:
        moved = correspond.send(
            "threads:room/t1", "hi", seen_through=SEEN_ONE, sent_log={}
        )
        fine = correspond.send(
            "threads:room/t1",
            "hi",
            seen_through=(_EPOCH + timedelta(hours=3)).isoformat(),
            sent_log={},
        )
    finally:
        registry.unregister_channel("threads")
    assert moved.error_kind == "conversation_moved"
    assert moved.plan["newer_messages"][0]["conversation"] == "threads:room"
    assert fine.ok


def test_the_command_line_exits_3_and_prints_the_newer_messages(fake, capsys):
    with pytest.raises(SystemExit) as done:
        cli(["send", REF, "on it", "--seen-through", SEEN_ONE, "--json"])
    assert done.value.code == 3
    assert json.loads(capsys.readouterr().out)["error_kind"] == "conversation_moved"


# ------------------------------------------------------------------ the record


def test_every_real_send_is_recorded_without_its_text_and_with_or_without_a_key(fake):
    log = {}
    keyed = _send(
        "first words",
        sent_log=log,
        idempotency_key="k1",
        approval="ok-1",
        rests_on="fake:example/demo#m2",
    )
    plain = _send("second words", sent_log=log)
    assert keyed.ok and plain.ok and len(log) == 2
    # the clock may tick coarsely (Windows), so the two are told apart by what they hold
    first, second = sorted(
        correspond.sent(REF, sent_log=log), key=lambda r: r["idempotency_key"] is None
    )
    assert (first["approval"], first["rests_on"], first["idempotency_key"]) == (
        "ok-1",
        "fake:example/demo#m2",
        "k1",
    )
    assert second["idempotency_key"] is None and second["message_id"] == plain.message_id
    assert first["fingerprint"] != second["fingerprint"]
    assert "words" not in json.dumps(list(log.values()))


def test_a_dry_run_a_refused_send_and_a_replay_are_not_recorded(fake):
    log = {}
    _send(sent_log=log, dry_run=True)
    _send(sent_log=log, seen_through=SEEN_ONE)
    assert log == {}
    sends = {}
    _send(sent_log=log, sends=sends, idempotency_key="k")
    again = _send(sent_log=log, sends=sends, idempotency_key="k")
    assert again.ok and len(log) == 1


def test_sent_filters_by_conversation_and_time(fake):
    log = {}
    _send(sent_log=log)
    other = correspond.send("fake:other/room", "hi", sent_log=log)
    assert other.ok
    assert len(correspond.sent(sent_log=log)) == 2
    assert [r["conversation"] for r in correspond.sent(REF, sent_log=log)] == [REF]
    assert correspond.sent(REF, since="2999-01-01T00:00:00Z", sent_log=log) == []


def test_the_default_record_is_under_the_data_root_and_the_tool_lists_it(fake, isolated):
    assert correspond.send(REF, "hello").ok
    assert any((isolated / "data" / "sent").rglob("*.json"))
    from correspond import tools

    listed = tools.sent(REF)
    assert listed["ok"] and len(listed["sent"]) == 1


def test_a_record_that_cannot_be_written_never_undoes_the_send(fake):
    class Unwritable(dict):
        def __setitem__(self, key, value):
            raise OSError("disk full")

    result = _send(sent_log=Unwritable())
    assert result.ok and "not recorded" in result.plan["sent_log"]


# ------------------------------------------------------------------ from the review


def _channel_with_parent(kind):
    class Kinded(FakeChannel):
        def parse_ref(self, id):
            if "/" in id:
                return ConversationRef(
                    channel=self.name,
                    id=id,
                    kind=kind,
                    parent=ConversationRef(channel=self.name, id=id.split("/")[0]),
                )
            return super().parse_ref(id)

    return Kinded(
        "kinded",
        conversations={
            "repo": [
                demo_message(
                    conversation="kinded:repo",
                    message_id="p1",
                    sent_at=_EPOCH + timedelta(hours=2),
                )
            ],
            "repo/12": [demo_message(conversation="kinded:repo/12", sent_at=_EPOCH)],
        },
    )


def test_only_a_thread_counts_news_in_its_parent_not_an_issue_of_a_busy_repository():
    registry.register_channel(_channel_with_parent("issue"), replace=True)
    try:
        result = correspond.send(
            "kinded:repo/12", "hi", seen_through=SEEN_ONE, sent_log={}
        )
    finally:
        registry.unregister_channel("kinded")
    assert result.ok


def test_a_message_this_account_sent_does_not_move_the_conversation_even_when_the_channel_cannot_say_is_self(
    fake,
):
    log = {}
    first = _send("one", sent_log=log)
    assert first.ok
    posted = fake.conversations["example/demo"][-1]
    # a channel that does not set is_self: the message reads as someone else's
    fake.conversations["example/demo"][-1] = demo_message(
        message_id=posted.id,
        handle="someone",
        is_self=False,
        sent_at=_EPOCH + timedelta(hours=1),
        text="one",
    )
    assert _send("two", sent_log=log, seen_through=SEEN_ALL).ok
    assert (
        _send("three", sent_log={}, seen_through=SEEN_ALL).error_kind
        == "conversation_moved"
    )


def test_the_precondition_is_checked_again_right_before_the_write(fake):
    reads = []
    original = fake.read

    def read(ref, *, since=None, limit=None):
        reads.append(1)
        found = original(ref, since=since, limit=limit)
        if len(reads) > 1:  # the conversation moves between the two checks
            found = [
                *found,
                demo_message(
                    message_id="m9", handle="late", sent_at=_EPOCH + timedelta(hours=9)
                ),
            ]
        return found

    fake.read = read
    result = _send(seen_through=SEEN_ALL)
    assert (result.ok, result.error_kind) == (
        False,
        "conversation_moved",
    ) and fake.sent == []


def test_a_send_that_may_have_gone_out_is_recorded_unconfirmed_and_one_that_did_not_is_not(
    fake,
):
    class Flaky(FakeChannel):
        def send(self, ref, draft, *, dry_run=False):
            if dry_run:
                return super().send(ref, draft, dry_run=True)
            raise ChannelError("connection dropped", kind=self.kind)

    log = {}
    for kind, recorded in (("network", True), ("auth", False)):
        flaky = Flaky("flaky", conversations={"a": []})
        flaky.kind = kind
        registry.register_channel(flaky, replace=True)
        try:
            result = correspond.send("flaky:a", "hi", sent_log=log)
        finally:
            registry.unregister_channel("flaky")
        assert result.ok is False and result.error_kind == kind
        assert bool(log) == recorded
        log.clear()


def test_a_bad_time_or_a_reference_that_is_text_fails_before_anything_else(fake):
    with pytest.raises(Exception, match="time|date|ISO|parse"):
        _send(seen_through="yesterday-ish")
    with pytest.raises(ValueError, match="not text"):
        _send(approval="x" * 500)


def test_a_busy_conversation_is_read_past_the_default_page_and_a_cut_list_is_said(fake):
    """The precondition asks for more than a channel's default page, and a read that fills it is not shown as unmoved."""
    from correspond import ops

    asked = []
    original = fake.read

    def read(ref, *, since=None, limit=None):
        asked.append(limit)
        return original(ref, since=since, limit=limit)

    fake.read = read
    assert _send(seen_through=SEEN_ALL).ok
    assert asked and set(asked) == {ops.SEEN_THROUGH_READ_LIMIT}

    own = [
        demo_message(message_id=f"s{i}", handle="fake-bot", is_self=True, sent_at=_EPOCH + timedelta(hours=1, seconds=i))
        for i in range(ops.SEEN_THROUGH_READ_LIMIT)
    ]
    fake.conversations["example/demo"].extend(own)
    result = _send(seen_through=SEEN_ALL)
    assert (result.ok, result.error_kind) == (False, "conversation_moved")
    assert "was cut" in result.error and len(fake.sent) == 1  # only the earlier, passing send


def test_a_send_stopped_by_the_recheck_before_the_write_is_not_recorded(fake):
    class Flaky(FakeChannel):
        reads = 0

        def read(self, ref, *, since=None, limit=None):
            Flaky.reads += 1
            if Flaky.reads > 1:
                raise ChannelError("down", kind="network", retryable=True)
            return super().read(ref, since=since, limit=limit)

    registry.register_channel(Flaky("flaky", conversations={"a": []}), replace=True)
    log = {}
    try:
        result = correspond.send("flaky:a", "hi", seen_through=SEEN_ALL, sent_log=log)
    finally:
        registry.unregister_channel("flaky")
    assert (result.ok, result.error_kind) == (False, "network")
    assert Flaky.reads == 2 and dict(log) == {}
