"""A conversation says whether it is one-to-one or a group (#188), read from the platform's own ids."""

import pytest

from correspond import conversation_audience as audience
from correspond.channels.discord import Discord
from correspond.channels.signal import Signal
from correspond.channels.slack import Slack
from correspond.channels.telegram import Telegram
from correspond.channels.wacli import WhatsAppLinked
from correspond.errors import ChannelError, InvalidRef
from correspond.model import ConversationRef

from tests.test_discord import CHANNEL, FakeBackend, _message

ADA = "15550000001@s.whatsapp.net"
GROUP = "120363000000000001@g.us"
FRIEND = "+" + "1555010" + "0002"
T = "2026-09-11T08:00:00+00:00"


@pytest.mark.parametrize(
    "id, expected",
    [
        ("D0123ABCD45", "one"),
        ("C0123ABCD45", "group"),
        ("G0123ABCD45", "group"),
        ("general", "group"),
        ("Dev-notes", "group"),  # a name that starts with D is a channel name, not a DM id
    ],
)
def test_slack_ids_say_a_direct_message(id, expected):
    assert audience.slack(id) == expected


@pytest.mark.parametrize(
    "jid, expected",
    [
        (ADA, "one"),
        ("1234567890@lid", "one"),
        (GROUP, "group"),
        ("1234@newsletter", "unknown"),
        ("1234@broadcast", "unknown"),
        ("book-club", "unknown"),
    ],
)
def test_whatsapp_jids_say_a_person_or_a_group(jid, expected):
    assert audience.whatsapp(jid) == expected


@pytest.mark.parametrize(
    "chat, expected",
    [("-1001234", "group"), ("4001", "one"), ("@some_channel", "unknown"), ("-", "unknown")],
)
def test_telegram_ids_say_a_group_by_their_sign(chat, expected):
    assert audience.telegram(chat) == expected


def test_a_reference_carries_its_audience_through_json_and_defaults_to_unknown():
    ref = ConversationRef(channel="slack", id="D0123ABCD45", kind="channel", audience="one")
    assert ConversationRef.from_dict(ref.to_dict()).audience == "one"
    assert ref.to_dict()["audience"] == "one"
    assert ConversationRef.parse("slack:general").audience == "unknown"
    assert ConversationRef.from_dict({"channel": "x", "id": "y"}).audience == "unknown"
    with pytest.raises(InvalidRef):
        ConversationRef(channel="slack", id="x", audience="everyone")


def test_the_audience_does_not_change_which_conversation_it_is():
    assert ConversationRef(channel="slack", id="x", audience="one") == ConversationRef(
        channel="slack", id="x"
    )


def test_slack_refs_and_threads():
    adapter = Slack()
    assert adapter.parse_ref("D0123ABCD45").audience == "one"
    assert adapter.parse_ref("C0123ABCD45").audience == "group"
    assert adapter.parse_ref("#general").audience == "group"
    assert adapter.parse_ref("D0123ABCD45/1700000000.000100").audience == "one"
    assert adapter.parse_ref("C0123ABCD45/1700000000.000100").audience == "group"
    assert adapter.parse_ref("*").audience == "unknown"  # a workspace is not a conversation


def test_whatsapp_telegram_and_signal_refs():
    linked = WhatsAppLinked(run=lambda *a, **k: None)
    assert (linked.parse_ref(ADA).audience, linked.parse_ref(GROUP).audience) == ("one", "group")
    assert linked.parse_ref("*").audience == "unknown"
    telegram = Telegram()
    assert telegram.parse_ref("4001").audience == "one"
    assert telegram.parse_ref("-1004001").audience == "group"
    assert telegram.parse_ref("-1004001/7").audience == "group"  # a topic is in its group
    assert telegram.parse_ref("4001/7").audience == "one"
    signal = Signal(log={})
    assert signal.parse_ref(FRIEND).audience == "one"
    assert signal.parse_ref("group.QUJDREVGRw==").audience == "group"
    assert signal.parse_ref("").audience == "unknown"


class _Looked(FakeBackend):
    """A backend that answers discorddol's ``channel(id)`` with a record of a given type."""

    def __init__(self, record, messages):
        super().__init__(messages)
        self.record, self.lookups = record, 0

    def channel(self, channel_id):
        self.lookups += 1
        return dict(self.record)


def _read(backend):
    discord = Discord(backend=backend)
    return discord.read(discord.parse_ref(CHANNEL))


def test_a_discord_server_channel_is_a_group_without_a_lookup():
    backend = _Looked({"type": "text"}, [_message(1001, created=T)])
    (message,) = _read(backend)
    assert message.conversation.audience == "group" and backend.lookups == 0


@pytest.mark.parametrize(
    "kind, expected", [("private", "one"), ("group", "group"), ("surprise", "unknown")]
)
def test_a_discord_direct_channel_is_read_by_its_type_once(kind, expected):
    link = {"jump_url": f"https://discord.com/channels/@me/{CHANNEL}/1"}
    backend = _Looked({"type": kind}, [_message(1001, created=T, **link), _message(1002, created=T, **link)])
    messages = _read(backend)
    assert {m.conversation.audience for m in messages} == {expected}
    assert backend.lookups == 1


def test_a_discord_direct_channel_that_cannot_be_looked_up_is_unknown_never_guessed():
    backend = FakeBackend([_message(1001, created=T, jump_url=f"https://discord.com/channels/@me/{CHANNEL}/1")])
    (message,) = _read(backend)
    assert message.conversation.audience == "unknown"


def test_a_stored_audience_from_a_newer_version_reads_as_unknown_not_as_a_failure():
    data = ConversationRef(channel="slack", id="x").to_dict() | {"audience": "organisation"}
    assert ConversationRef.from_dict(data).audience == "unknown"


def test_a_discord_lookup_that_failed_is_not_repeated_for_every_message():
    class Failing(FakeBackend):
        lookups = 0

        def channel(self, channel_id):
            Failing.lookups += 1
            raise ChannelError("no", kind="permission")

    link = {"jump_url": f"https://discord.com/channels/@me/{CHANNEL}/1"}
    messages = _read(Failing([_message(1001, created=T, **link), _message(1002, created=T, **link)]))
    assert {m.conversation.audience for m in messages} == {"unknown"} and Failing.lookups == 1
