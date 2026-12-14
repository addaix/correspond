"""How many people a conversation is between, read from the platform's own ids.

Every platform that has direct messages already says so in its ids, so the answer needs
no lookup: Slack ids start with ``D`` for a direct message, WhatsApp ids end
``@s.whatsapp.net`` for a person and ``@g.us`` for a group, a Telegram group id is
negative. Each function takes the id and returns ``one``, ``group`` or ``unknown``
(:data:`correspond.model.CONVERSATION_AUDIENCES`); an id it cannot place is ``unknown``,
never a guess. The adapters set the answer on the :class:`~correspond.model.ConversationRef`
they build, and it travels in ``to_dict`` so ``read``, ``sync`` and the processing rules
hand it on.

>>> slack("D0123ABCD"), slack("C0123ABCD"), slack("general")
('one', 'group', 'group')
>>> whatsapp("15550000000@s.whatsapp.net"), whatsapp(WHATSAPP_GROUP_SUFFIXES[0]), whatsapp("x@newsletter")
('one', 'group', 'unknown')
>>> telegram("-100123"), telegram("42"), telegram("@some_channel")
('group', 'one', 'unknown')
"""

from __future__ import annotations

from correspond.model import AUDIENCE_GROUP, AUDIENCE_ONE, AUDIENCE_UNKNOWN

#: WhatsApp id suffixes: a person's chat (``lid`` is a person's privacy-preserving id).
WHATSAPP_PERSON_SUFFIXES = ("@s.whatsapp.net", "@lid")
WHATSAPP_GROUP_SUFFIXES = ("@g.us",)


def slack(id: str) -> str:
    """``D…`` is a direct message; any other channel id or a channel name is a channel (a private channel or multi-person DM included)."""
    return AUDIENCE_ONE if id[:1] == "D" and id[1:].isalnum() else AUDIENCE_GROUP


def whatsapp(jid: str) -> str:
    """A person's JID is ``one``, a group's ``group``; a broadcast list, a followed channel or a bare name is ``unknown``."""
    if jid.endswith(WHATSAPP_PERSON_SUFFIXES):
        return AUDIENCE_ONE
    if jid.endswith(WHATSAPP_GROUP_SUFFIXES):
        return AUDIENCE_GROUP
    return AUDIENCE_UNKNOWN


def telegram(chat: str) -> str:
    """A negative chat id is a group, supergroup or channel; a positive one is a person; an ``@name`` could be either."""
    if chat.startswith("-") and chat[1:].isdigit():
        return AUDIENCE_GROUP
    if chat.isdigit():
        return AUDIENCE_ONE
    return AUDIENCE_UNKNOWN
