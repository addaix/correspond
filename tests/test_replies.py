"""``correspond.replies`` (addaix/correspond#151): the answers to a message correspond sent, by thread first, then by a quoted code. Fake channel, nothing leaves the process."""

from datetime import timedelta

import pytest

import correspond
from correspond import registry
from correspond.errors import CorrespondError
from correspond.testing import _EPOCH, FakeChannel, demo_message

REF = "fake:example/demo"
LONG_AGO = (_EPOCH - timedelta(days=1)).isoformat()


@pytest.fixture
def room():
    channel = FakeChannel("fake", conversations={"example/demo": []})
    registry.register_channel(channel, replace=True)
    yield channel
    registry.unregister_channel("fake")


def _say(room, text, message_id, *, handle="ada", minutes=1, reply_to=None, is_self=False):
    room.conversations["example/demo"].append(
        demo_message(
            conversation=REF,
            text=text,
            message_id=message_id,
            handle=handle,
            reply_to=reply_to,
            is_self=is_self,
            sent_at=_EPOCH + timedelta(minutes=minutes),
        )
    )


def _ask(room):
    log = {}
    result = correspond.send(REF, "Can you open the page? [ADA-12]", sent_log=log, sends={})
    assert result.ok
    return log, result.message_id


def test_a_reply_in_the_thread_is_found_by_thread_and_a_quoted_code_by_code(room):
    log, sent_id = _ask(room)
    _say(room, "yes, done", "m10", reply_to=sent_id, minutes=5)
    _say(room, "re [ada-12]: not yet", "m11", handle="bram", minutes=6)
    _say(room, "unrelated chat", "m12", handle="bram", minutes=7)
    _say(room, "my own note [ADA-12]", "m13", handle="fake-bot", minutes=8, is_self=True)
    found = correspond.replies(REF, code="ADA-12", since=LONG_AGO, sent_log=log)
    assert [(f["found_by"], f["message"]["id"]) for f in found] == [
        ("thread", "m10"),
        ("code", "m11"),
    ]


def test_a_code_is_a_whole_token_and_older_messages_do_not_count(room):
    log, sent_id = _ask(room)
    _say(room, "ADA-123 is another thing", "m10", minutes=5)
    _say(room, "quoted before the send [ADA-12]", "m0", handle="bram", minutes=-5)
    assert correspond.replies(REF, code="ADA-12", since=LONG_AGO, sent_log=log) == []


def test_to_picks_the_send_by_its_message_id_or_rests_on(room):
    log = {}
    first = correspond.send(REF, "first", sent_log=log, sends={}, rests_on="issue:example/demo#1")
    correspond.send(REF, "second", sent_log=log, sends={})
    _say(room, "answer", "m10", reply_to=first.message_id, minutes=9)
    by_id = correspond.replies(REF, to=first.message_id, since=LONG_AGO, sent_log=log)
    by_rests_on = correspond.replies(REF, to="issue:example/demo#1", since=LONG_AGO, sent_log=log)
    assert [f["message"]["id"] for f in by_id] == [f["message"]["id"] for f in by_rests_on] == ["m10"]
    assert correspond.replies(REF, since=LONG_AGO, sent_log=log) == []  # the newest send has no answer


def test_nothing_recorded_or_an_unknown_to_is_an_error(room):
    with pytest.raises(CorrespondError, match="no recorded send"):
        correspond.replies(REF, sent_log={})
    log, _ = _ask(room)
    with pytest.raises(CorrespondError, match="matches 'nope'"):
        correspond.replies(REF, to="nope", sent_log=log)


def test_the_tool_is_in_the_one_list_every_surface_is_made_from():
    from correspond import tools

    assert tools.replies in tools.TOOLS
