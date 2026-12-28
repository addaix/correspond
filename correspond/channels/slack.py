"""Slack: drafts in Slack's own formatting; reading, polling and posting with a token; posting through a webhook.

Reference: ``slack:<channel>``, a Slack channel by its name (``#`` optional, lower-cased;
1-80 of ``a-z``, ``0-9``, ``-`` and ``_``) or by its id (``C024BE91L``, kept as Slack
writes it). A post goes through the channel's **incoming webhook**, which Slack ties to one
channel when it is created: ``$CORRESPOND_SLACK_WEBHOOK_<CHANNEL>`` (upper case, ``-`` as
``_`` and ``_`` as ``__``, so no two channels share a variable), else on macOS the Keychain
item ``correspond-slack-webhook-<channel>``. The webhook URL is a credential: it never
appears in a reference, a plan or an error.

Three uses, one channel, each needing a little more set up:

- **A draft the operator sends.** ``send(..., dry_run=True)`` needs nothing configured: the
  plan holds the text rendered as Slack ``mrkdwn`` (:func:`to_mrkdwn`), its length against
  Slack's limit, and says nothing was sent. That is the whole interaction when an agent
  writes the reply and a person pastes it, including on a workspace where no app will
  ever be installed.
- **A post through a webhook.** With the channel's webhook, ``send`` posts the same text
  there, as the app that owns the webhook. A webhook cannot reply in a thread.
- **The Web API, with a token** (``CORRESPOND_SLACK_TOKEN``: a bot token ``xoxb-`` acts as
  the app, a user token ``xoxp-`` as the person). ``read`` returns a channel's latest
  top-level messages (``conversations.history``), ``listen`` polls for newer ones (the
  cursor is a message ``ts``), and ``send`` posts with ``chat.postMessage``, replying in a
  thread when ``reply_to`` is a message's ``ts``. A channel given by name is looked up
  once with ``conversations.list``. Install the app in your own workspace: Slack limits a
  commercially distributed app outside its Marketplace to one history request a minute.
  :meth:`Slack.verify` checks a request Slack sends (``X-Slack-Signature``, with the
  signing secret), graded ``crypto``. A GovSlack workspace sets ``api_base`` to
  ``https://slack-gov.com/api`` (``CORRESPOND_SLACK_API_BASE``); the token then goes only
  to ``*.slack-gov.com`` hosts, Socket Mode included.

Slack's ``mrkdwn`` is not Markdown: ``*bold*``, ``_italic_``, ``~strike~``, ``<url|text>``
links, no headings, no tables, and ``&``, ``<`` and ``>`` escaped. :func:`to_mrkdwn`
converts the common Markdown into it, so a draft written as GitHub Markdown does not paste
as literal asterisks and pipes. Because every ``<`` in the text is escaped, a draft cannot
carry a Slack mention (``<!channel>``, ``<@U...>``) that would notify people.

Messages read are ``platform``: Slack authenticated the account, and correspond fetched
them itself. Neither the token nor a webhook URL appears in a plan or an error.

>>> to_mrkdwn("**Fixed** in [#12](https://example.org/12) & shipped")
'*Fixed* in <https://example.org/12|#12> &amp; shipped'
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import subprocess
import threading
import time
from collections.abc import Callable, Iterator, Mapping, MutableMapping
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any
from urllib.parse import parse_qs, urlencode, urlsplit

from correspond import settings as _settings
from correspond.channels._http import retry_after_seconds, unknown_account, urllib_http
from correspond.channels._slack_archive import ARCHIVE_KIND, SlackArchive
from correspond.channels._slack_hosts import API_BASE, api_base, on_slack_host
from correspond.channels._slack_socket import socket_window
from correspond.errors import (
    ChannelError,
    InvalidRef,
    MissingRequirement,
    NotSupported,
    nothing_posted_yet,
)
from correspond import conversation_audience
from correspond.files import MAX_BYTES, SharedFile, plain
from correspond.listening import built
from correspond.model import (
    AUDIENCE_ONE,
    Account,
    Attachment,
    Audience,
    Authenticity,
    Capabilities,
    ChannelIdentity,
    ConversationRef,
    Draft,
    Event,
    Grade,
    HistoryDepth,
    Message,
    Scope,
    SendResult,
    Support,
)
from correspond.ops import window, with_final_cursor
from correspond.registry import SLACK_GUEST, info, require, value

__all__ = ["MAX_TEXT_CHARS", "Slack", "to_mrkdwn", "webhook_env"]

NAME = "slack"
#: A Slack channel name (lower case; Slack allows letters, digits, - and _).
NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,79}$")
#: A Slack conversation id: a public (C), private (G) or direct (D) channel.
CHANNEL_ID_RE = re.compile(r"^[CGD][A-Z0-9]{8,20}$")
#: Slack truncates a message's text past this many characters.
MAX_TEXT_CHARS = 40_000
#: An incoming webhook: Slack's host (or GovSlack's), then a path of letters, digits, / _ and -.
WEBHOOK_RE = re.compile(r"^https://hooks\.slack(?:-gov)?\.com/[A-Za-z0-9/_-]{1,500}\Z")
#: What Slack answers a webhook with, as correspond's error kinds.
_WEBHOOK_ERRORS = {
    400: "validation",
    403: "permission",
    404: "not_found",
    410: "not_found",
    429: "rate_limited",
}

_FENCE_RE = re.compile(r"^(```|~~~)[^\n]*\n(.*?)^\1[ \t]*$", re.M | re.S)
_CODE_RE = re.compile(r"`([^`\n]{1,2000})`")
#: Link text has no brackets, so a run of ``[`` is scanned once; a URL may hold one level of parentheses.
_IMAGE_OR_LINK_RE = re.compile(
    r"!?\[([^\[\]\n]{0,1000})\]\(([^()\s<>]{1,2000}(?:\([^()\s<>]{0,200}\)[^()\s<>]{0,2000})*)(?:\s+\"[^\"\n]{0,200}\")?\)"
)
_AUTOLINK_RE = re.compile(r"<((?:https?://|mailto:)[^<>\s]{1,2000})>")
#: Link targets Slack is given as links; anything else (``!channel``, ``@U123``, ``#C1``) stays text.
_LINK_SCHEME_RE = re.compile(r"^(?:https?://|mailto:)", re.I)
_BACKSLASH_RE = re.compile(r"\\([\\`*_{}\[\]()#+\-.!~|>])")
_HEADING_RE = re.compile(r"^#{1,6}[ \t]+([^\n]{1,1000}?)[ \t]*#*[ \t]*$", re.M)
_BOLD_ITALIC_RE = re.compile(r"\*\*\*(?=\S)([^*\n]{1,1000}?)(?<=\S)\*\*\*")
_BOLD_RE = re.compile(r"(\*\*|__)(?=\S)([^\n]{1,1000}?)(?<=\S)\1")
_ITALIC_RE = re.compile(r"(?<![\w*])\*(?=\S)([^*\n]{1,1000}?)(?<=\S)\*(?![\w*])")
_STRIKE_RE = re.compile(r"~~(?=\S)([^\n]{1,1000}?)(?<=\S)~~")
_RULE_RE = re.compile(
    r"^[ \t]*(?:(?:-[ \t]*){3,}|(?:\*[ \t]*){3,}|(?:_[ \t]*){3,})$", re.M
)
_BULLET_RE = re.compile(r"^([ \t]*)[-*+][ \t]+", re.M)
_TABLE_ROW_RE = re.compile(r"^[ \t]*\|.*\|[ \t]*$")
_TABLE_SEPARATOR_RE = re.compile(
    r"^[ \t]*\|?[ \t]*:?-{3,}:?[ \t]*(?:\|[ \t]*:?-{3,}:?[ \t]*)*\|?[ \t]*$"
)
_SLOT_RE = re.compile("\x00(\\d+)\x00")


def _escape(text: str) -> str:
    """Slack's three control characters escaped; an entity already written (``&amp;``) is read as its character first."""
    text = text.replace("&lt;", "<").replace("&gt;", ">").replace("&amp;", "&")
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _url(url: str) -> str:
    """A link target safe inside ``<...|...>``: ``<``, ``>``, ``|`` and spaces percent-encoded."""
    return (
        url.replace("|", "%7C")
        .replace("<", "%3C")
        .replace(">", "%3E")
        .replace(" ", "%20")
    )


def to_mrkdwn(markdown: str) -> str:
    """Common Markdown as Slack ``mrkdwn``: bold, italic, strike, links, headings, lists, code, quotes, tables as code.

    Only ``http``, ``https`` and ``mailto`` targets become links: a Markdown link to
    ``!channel`` or ``@U123`` stays text, so no draft can notify a channel or a person.

    >>> to_mrkdwn("# Release\\n- **new**: _faster_ export\\n- ~~old~~ gone")
    '*Release*\\n• *new*: _faster_ export\\n• ~old~ gone'
    >>> to_mrkdwn("> quoted <b> & `a < b`")
    '> quoted &lt;b&gt; &amp; `a &lt; b`'
    >>> to_mrkdwn("[ping](!channel)")
    'ping (!channel)'
    """
    slots: list[str] = []

    def keep(text: str) -> str:
        slots.append(text)
        return f"\x00{len(slots) - 1}\x00"

    def resolve(text: str) -> str:
        # A slot refers only to slots made before it, so this ends.
        for _ in range(len(slots) + 1):
            if "\x00" not in text:
                return text
            text = _SLOT_RE.sub(lambda m: slots[int(m.group(1))], text)
        return text.replace("\x00", "")

    def link(m: re.Match) -> str:
        label, target = m.group(1), m.group(2)
        if not _LINK_SCHEME_RE.match(target):
            return keep(_escape(f"{label} ({target})" if label else target))
        return keep(
            f"<{_url(target)}|{_escape(label)}>" if label else f"<{_url(target)}>"
        )

    def table(lines: list[str]) -> str:
        return keep("```\n" + _escape("\n".join(lines)) + "\n```")

    text = markdown.replace("\x00", "").replace("\r\n", "\n").replace("\r", "\n")
    text = _FENCE_RE.sub(lambda m: keep(f"```\n{_escape(m.group(2))}```"), text)
    lines, out, i = text.split("\n"), [], 0
    while i < len(lines):  # a table is a header row, a separator row, then rows
        if (
            i + 1 < len(lines)
            and _TABLE_ROW_RE.match(lines[i])
            and _TABLE_SEPARATOR_RE.match(lines[i + 1])
        ):
            j = i + 2
            while j < len(lines) and _TABLE_ROW_RE.match(lines[j]):
                j += 1
            out.append(table(lines[i:j]))
            i = j
        else:
            out.append(lines[i])
            i += 1
    text = "\n".join(out)
    text = _CODE_RE.sub(lambda m: keep(f"`{_escape(m.group(1))}`"), text)
    text = _BACKSLASH_RE.sub(lambda m: keep(_escape(m.group(1))), text)
    text = _AUTOLINK_RE.sub(lambda m: keep(f"<{_url(m.group(1))}>"), text)
    text = _IMAGE_OR_LINK_RE.sub(link, text)
    quoted = bool(
        re.search(r"^[ \t]*>", text, re.M)
    )  # Slack quotes a line starting with ">"
    text = _escape(text)
    if quoted:
        text = re.sub(r"^([ \t]*)&gt;", r"\1>", text, flags=re.M)
    text = _RULE_RE.sub(lambda m: keep("──────────"), text)

    def heading(m: re.Match) -> str:
        inner = _BOLD_RE.sub(lambda b: b.group(2), m.group(1))
        inner = _ITALIC_RE.sub(lambda it: f"_{it.group(1)}_", inner)
        return keep(f"*{inner}*")

    text = _HEADING_RE.sub(heading, text)
    text = _BOLD_ITALIC_RE.sub(lambda m: keep(f"*_{m.group(1)}_*"), text)
    text = _BOLD_RE.sub(lambda m: keep(f"*{m.group(2)}*"), text)
    text = _STRIKE_RE.sub(lambda m: keep(f"~{m.group(1)}~"), text)
    text = _ITALIC_RE.sub(lambda m: f"_{m.group(1)}_", text)
    text = _BULLET_RE.sub(r"\1• ", text)
    return resolve(text)


def webhook_env(name: str) -> str:
    """The environment variable holding one name's webhook URL.

    >>> webhook_env("team-alerts"), webhook_env("team_alerts")
    ('CORRESPOND_SLACK_WEBHOOK_TEAM_ALERTS', 'CORRESPOND_SLACK_WEBHOOK_TEAM__ALERTS')
    """
    return "CORRESPOND_SLACK_WEBHOOK_" + name.upper().replace("_", "__").replace("-", "_")


def webhook_keychain_service(name: str) -> str:
    """The macOS Keychain item holding one name's webhook URL.

    >>> webhook_keychain_service("team-alerts")
    'correspond-slack-webhook-team-alerts'
    """
    return f"correspond-{NAME}-webhook-{name}"


#: Why Slack refuses a guest, and what a guest can do instead (one sentence, kept in the channel table).
GUEST_HINT = SLACK_GUEST
#: Slack's errors that mean the person is a guest (from OAuth and from methods a guest may not call).
GUEST_ERRORS = frozenset({"user_is_restricted", "user_is_ultra_restricted"})

#: Slack Web API errors, as correspond's error kinds.
_API_ERRORS = {
    "user_is_restricted": "permission",
    "user_is_ultra_restricted": "permission",
    "invalid_auth": "auth",
    "not_authed": "auth",
    "account_inactive": "auth",
    "token_revoked": "auth",
    "token_expired": "auth",
    "missing_scope": "permission",
    "not_allowed_token_type": "permission",
    "not_in_channel": "permission",
    "restricted_action": "permission",
    "is_archived": "permission",
    "channel_not_found": "not_found",
    "thread_not_found": "not_found",
    "message_not_found": "not_found",
    "file_not_found": "not_found",
    "file_deleted": "not_found",
    "user_not_found": "not_found",
    "ratelimited": "rate_limited",
    "msg_too_long": "validation",
    "no_text": "validation",
    "invalid_arguments": "validation",
    "invalid_cursor": "validation",
    "invalid_ts_oldest": "validation",
}
PAGE_SIZE = 200
READ_DEFAULT = 50
LISTEN_LOOKBACK_S = 24 * 3600
#: How far behind the clock a quiet first poll sets its cursor (this clock may run ahead of Slack's).
CLOCK_SKEW_S = 60
#: The polling walk: the first window's width, the narrowest, the widest, and how many
#: history requests one poll makes at most. A window comes back whole (narrowing when one
#: is full), so each poll moves the cursor forward whatever the rate limit.
WINDOW_START_S = 3600.0
WINDOW_MIN_S = 1.0
WINDOW_MAX_S = float(LISTEN_LOOKBACK_S)
MAX_REQUESTS_PER_POLL = 24
#: How long a poll waits out a rate limit met partway through its pages, and how many times.
RATE_WAIT_MAX_S = 60
RATE_WAIT_TRIES = 3
#: Message subtypes that are someone writing (others, like channel_join, are Slack's own notices).
MESSAGE_SUBTYPES = (None, "bot_message", "thread_broadcast", "file_share", "me_message")
#: How old a signed request may be before :meth:`Slack.verify` calls it a replay.
SIGNATURE_MAX_AGE_S = 300
#: Digits a Unix timestamp in seconds can plausibly have; longer is refused before parsing.
TIMESTAMP_MAX_DIGITS = 12
TS_RE = re.compile(r"^[0-9]{1,12}\.[0-9]{1,9}$")
#: A file's id as Slack writes it, alone or in a file's link (``/files/U…/F…/name``, ``/files-pri/T…-F…/name``).
#: A digit is asked for, so that a capitalised word (``FORECAST``) stays a word.
FILE_ID_RE = re.compile(r"^F(?=[A-Z0-9]*[0-9])[A-Z0-9]{6,20}$")
_FILE_PATH_RE = re.compile(
    r"^/files(?:-pri|-tmb)?/([A-Z0-9]+)[/-](F[A-Z0-9]{6,20})(?:[/-]|$)"
)
#: A link as Slack writes it in a message: ``<url|label>``.
_ANGLED_RE = re.compile(r"^<(https?://[^|>\s]+)(?:\|[^>]*)?>$", re.I)
_BARE_LINK_RE = re.compile(r"^[a-z0-9.-]+\.slack(?:-gov)?\.com/", re.I)
#: A message's link: its conversation, then its ts without the dot.
_MESSAGE_PATH_RE = re.compile(
    r"^/archives/([CGD][A-Z0-9]{8,20})/p([0-9]{10})([0-9]{6})/?$"
)
#: How many pages of ``files.list`` a search reads, of :data:`FILES_PAGE` each.
FILES_PAGE, MAX_FILES_PAGES = 200, 5
#: A user's id as Slack writes it (``U...`` or ``W...``), the only ids ``users.info`` is asked about.
USER_ID_RE = re.compile(r"^[UW][A-Z0-9]{2,20}$")
#: How long a channel name's id is trusted before ``conversations.list`` is asked again (a rename shows within it).
CHANNEL_CACHE_TTL_S = 300
#: How long a user's handle and display name are trusted before ``users.info`` is asked again.
USER_CACHE_TTL_S = 3600
#: How long a failed ``users.info`` (other than a refusal or an unknown user) waits before it is asked again.
USER_RETRY_S = 60
#: Pages of ``conversations.replies`` read for one thread at most (a read past them walks back from the newest reply).
MAX_THREAD_PAGES = 20
#: The narrowest window a long thread's walk back looks at: Slack's ts resolution, so it holds one reply at most.
THREAD_TAIL_MIN_WINDOW_S = 0.000001
#: How much an empty or sparse window widens the next one as a long thread's walk goes back.
THREAD_TAIL_GROWTH = 8
#: Workspaces (tokens) one adapter keeps caches for; the least recently used is dropped past it.
MAX_WORKSPACES = 8
#: How listen learns of new messages: by polling the Web API, from the Events API receiver, or over Socket Mode.
DELIVERIES = ("poll", "events", "socket")
#: The reference id of a whole workspace: every conversation the token can see.
WORKSPACE = "*"
#: The conversations a workspace walk reads (``users.conversations``).
WALK_TYPES = "public_channel,private_channel,mpim,im"
#: What the walk lists when the token may not list every kind of conversation.
PUBLIC_ONLY = "public_channel"
#: Matches per page of ``search.messages`` (its maximum).
SEARCH_PAGE = 100
#: Pages a workspace search reads at most in one poll (newest first).
SEARCH_MAX_PAGES = 20
#: Messages younger than this wait for the next sweep: search indexes with a lag.
SEARCH_SETTLE_S = 600.0
#: Slack's ``after:`` takes a day in the searcher's time zone: search from this far before the cursor.
SEARCH_OVERLAP_S = 2 * 24 * 3600.0
#: With delivery = socket, how many quiet seconds a listen keeps the socket open by default, and at most.
LISTEN_WAIT_S = 5.0
MAX_LISTEN_WAIT_S = 60.0
#: An app-level token, the only kind Socket Mode accepts.
APP_TOKEN_PREFIX = "xapp-"
EVENT_ID_RE = re.compile(r"^Ev[A-Za-z0-9]{1,40}$")
#: The data-root folder the Events API receiver stores events in.
EVENTS_KIND = "slack-events"
#: A stored event's key: ``<arrival ns, 20 digits>-<event id>.json``, so keys sort by arrival.
RECEIVED_KEY_RE = re.compile(
    r"^(?P<stamp>[0-9]{20})-(?P<event>Ev[A-Za-z0-9]{1,40})\.json$"
)
#: An events listen's cursor: ``e<arrival ns>`` of the last stored event it passed.
EVENTS_CURSOR = "e"
#: How far back a first events listen looks, and how long stored events are kept.
EVENTS_LOOKBACK_NS = 24 * 3600 * 10**9
EVENTS_RETENTION_NS = 7 * 24 * 3600 * 10**9
#: A listen cursor: the ts reached, and the window width the walk was using.
CURSOR_RE = re.compile(
    r"^(?P<ts>[0-9]{1,12}\.[0-9]{1,9})(?:/(?P<width>[0-9]{1,9}(?:\.[0-9]{1,6})?))?$"
)
_PLATFORM = Authenticity(
    grade=Grade.PLATFORM, evidence={"attested_by": "the Slack Web API"}
)


def received_key(stamp_ns: int, event_id: str) -> str:
    """The store key of an event that arrived at ``stamp_ns``: sorts by arrival.

    >>> received_key(5, "Ev01")
    '00000000000000000005-Ev01.json'
    """
    return f"{stamp_ns:020d}-{event_id}.json"


def _cursor(position: str, width: float) -> str:
    """A listen cursor: where the walk got to, and the width it will try next.

    >>> _cursor("1760000000.000100", 900.0)
    '1760000000.000100/900.000'
    """
    return f"{position}/{width:.3f}"


def _posts_as(token: str) -> str:
    """Whose name a token posts under, as far as its shape says (a real send asks Slack).

    >>> _posts_as("xoxb-1"), _posts_as("xoxe.xoxb-1"), _posts_as("xoxp-1")
    ('the app (a bot token)', 'the app (a bot token)', 'the person whose token it is (a user token)')
    """
    if "xoxb-" in token:
        return "the app (a bot token)"
    if "xoxp-" in token:
        return "the person whose token it is (a user token)"
    return "whoever the token belongs to (checked when sending)"


def event_record(payload: Any) -> dict | None:
    """What is kept of an ``event_callback``: its id, the channel, the ``message`` event. ``None`` for anything else.

    The Events API receiver and a Socket Mode listen both store events in this shape.

    >>> event_record({"event_id": "Ev1", "event": {"type": "message", "channel": "C0123ABCD"}})["channel"]
    'C0123ABCD'
    >>> event_record({"event_id": "Ev1", "event": {"type": "reaction_added", "channel": "C0123ABCD"}}) is None
    True
    """
    if not isinstance(payload, dict):
        return None
    event = payload.get("event")
    event_id = payload.get("event_id")
    if (
        not isinstance(event, dict)
        or event.get("type") != "message"
        or not isinstance(event_id, str)
        or not EVENT_ID_RE.fullmatch(event_id)
    ):
        return None
    channel = event.get("channel")
    if not isinstance(channel, str) or not CHANNEL_ID_RE.fullmatch(channel):
        return None
    return {
        "event_id": event_id,
        "team_id": str(payload.get("team_id") or ""),
        "channel": channel,
        "event": event,
    }


def kept_channels(raw: Any) -> frozenset[str] | None:
    """The channel ids the ``keep_channels`` setting names, or ``None`` (unset: every channel's events are kept).

    >>> sorted(kept_channels("C0123ABCD, G0123ABCD"))
    ['C0123ABCD', 'G0123ABCD']
    >>> kept_channels("") is None
    True
    """
    names = [n for n in re.split(r"[\s,]+", str(raw or "")) if n]
    if not names:
        return None
    wrong = [n for n in names if not CHANNEL_ID_RE.fullmatch(n)]
    if wrong:
        raise ChannelError(
            f"slack keep_channels is a comma-separated list of channel ids (C..., G...: a channel's id is at the bottom of its details), not names such as {wrong[0]!r}",
            kind="validation",
        )
    return frozenset(names)


def configured_kept_channels(
    *, run: Callable[..., Any] = subprocess.run
) -> frozenset[str] | None:
    """The ``keep_channels`` setting, parsed (see :func:`kept_channels`)."""
    return kept_channels(value(NAME, "keep_channels", run=run, keychain=False))


def _token_key(token: str) -> str:
    """The key a token's caches are kept under: a digest, so no cache holds the token itself.

    >>> _token_key("xoxb-1") == _token_key("xoxb-1") != _token_key("xoxb-2")
    True
    """
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


@dataclass
class _Workspace:
    """What one token has learned of its workspace: channel names, authors, whose token it is.

    A listing of channel names that stopped once the name it looked for appeared keeps
    the cursor it stopped at (``channels_next``), so the next name not yet seen resumes
    there instead of listing from scratch; ``None`` there means the listing is whole.
    ``lock`` guards these caches when one adapter is shared across threads.
    """

    channel_ids: dict[str, str] = field(default_factory=dict)
    channel_names: dict[str, str] = field(default_factory=dict)  # id: name
    team_url: str | None = None  # https://<workspace>.slack.com/, from auth.test
    team_ids: frozenset[str] = frozenset()  # its T... id, and its Enterprise Grid's E...
    channels_listed_at: float | None = None
    channels_next: str | None = None
    users: dict[str, tuple[float, dict | None]] = field(
        default_factory=dict
    )  # id: (until, user)
    users_refused_until: float = 0.0
    account_refused_until: float = (
        0.0  # a failed auth.test is not asked again before this
    )
    account: Account | None = None
    #: The ids this token's posts carry (``auth.test`` user and bot id), to tell its own messages.
    own_ids: frozenset[str] = frozenset()
    lock: threading.RLock = field(
        default_factory=threading.RLock, repr=False, compare=False
    )

    def remember_user(
        self, user_id: str, entry: tuple[float, dict | None], *, now: float
    ) -> None:
        """Keep ``entry`` for ``user_id``, dropping the entries that expired (the cache only grows with live ones)."""
        with self.lock:
            for gone in [k for k, (until, _) in self.users.items() if until <= now]:
                del self.users[gone]
            self.users[user_id] = entry


def _drained(events: Iterator[Event]) -> tuple[list[Event], str | None]:
    """The events a :func:`~correspond.ops.with_final_cursor` generator yields, and its final cursor.

    >>> from correspond.ops import with_final_cursor
    >>> _drained(with_final_cursor([], "e1"))
    ([], 'e1')
    """
    found: list[Event] = []
    while True:
        try:
            found.append(next(events))
        except StopIteration as done:
            return found, done.value


def _parent_of(messages: list[dict], thread: str) -> dict | None:
    """The thread's parent among ``messages`` (ts compared as numbers: ``1.5`` is ``1.500000``).

    >>> _parent_of([{"ts": "1.500000"}, {"ts": "2.000000"}], "1.5")
    {'ts': '1.500000'}
    """
    return next((m for m in messages if float(m["ts"]) == float(thread)), None)


def _previous(message: Mapping[str, Any]) -> dict:
    """What an edit or a deletion says the message was: its text and its author's id, when given.

    >>> _previous({"text": "first", "user": "U0123ABCD", "ts": "1.2"})
    {'previous_text': 'first', 'previous_author': 'U0123ABCD'}
    >>> _previous({"ts": "1.2"})
    {}
    """
    found = {
        "previous_text": message.get("text"),
        "previous_author": message.get("user") or message.get("bot_id"),
    }
    return {key: str(value) for key, value in found.items() if value is not None}


def _ts_time(ts: str | None) -> datetime | None:
    try:
        return datetime.fromtimestamp(float(ts), tz=timezone.utc) if ts else None
    except (TypeError, ValueError, OverflowError):
        return None


def _is_own(data: dict, own: frozenset[str]) -> bool:
    """Whether a message was posted under one of ``own`` (the token's ``auth.test`` user and bot id).

    A message from an app carries a ``bot_id``, and then only that decides: an app can post
    under a person's ``user`` id, and a person's token must not claim it.

    >>> _is_own({"user": "U1", "bot_id": "B9"}, frozenset({"U1"}))
    False
    >>> _is_own({"user": "U1", "bot_id": "B9"}, frozenset({"U2", "B9"}))
    True
    >>> _is_own({"user": "U1"}, frozenset({"U1"}))
    True
    """
    bot = data.get("bot_id")
    return str(bot) in own if bot else bool(data.get("user")) and str(data["user"]) in own


class Slack:
    """Slack: drafts in Slack's own formatting; reading, polling and posting with a token; posting through a webhook."""

    name = NAME

    def __init__(
        self,
        *,
        http: Callable[..., Any] = urllib_http,
        keychain: Callable[[str], str] | None = None,
        run: Callable[..., Any] = subprocess.run,
        clock: Callable[[], float] = time.time,
        sleep: Callable[[float], None] = time.sleep,
        events: MutableMapping[str, Any] | None = None,
        socket: Callable[..., list[dict]] = socket_window,
        stamps: Any = None,
        archive: MutableMapping[str, str] | None = None,
        name: str = NAME,
    ):
        self.name = name  # another name is an account: a second workspace's settings
        self.http = http
        self.socket = socket
        self._stamps = stamps
        self._archive_store = archive  # a store given here switches the archive on
        self._archive_built: SlackArchive | None = None
        self._socket_ended_at: float | None = None
        self._events = events
        self.run = run
        self.clock = clock
        self.sleep = sleep
        self._keychain = keychain
        self._workspaces: dict[str, _Workspace] = {}  # token digest: what it learned
        self._workspaces_lock = threading.Lock()
        self._server_now: float | None = None

    @property
    def capabilities(self) -> Capabilities:
        """With a token: read, poll, post and reply in threads; with a webhook: post; with nothing: a draft."""
        return Capabilities(
            channel=self.name,
            read=Support.PARTIAL,
            listen=Support.PARTIAL,
            send=Support.FULL,
            audience=Support.PARTIAL,
            verify=Support.FULL,
            initiate=Support.FULL,
            reply=Support.FULL,
            history_depth=HistoryDepth.FULL,
            listen_modes=built("slack"),
            grades=(Grade.PLATFORM, Grade.CRYPTO, Grade.FORGED),
            max_text_length=MAX_TEXT_CHARS,
            formats=("mrkdwn",),
            native_fields=(
                "ts",
                "thread_ts",
                "channel_id",
                "channel_name",
                "reply_count",
                "subtype",
                "bot_id",
            ),
            rate_limits=(
                "conversations.history: about 50 requests a minute for an internal app; a commercially distributed app outside the Marketplace gets 1 a minute and 15 messages",
                "chat.postMessage: about one message per second per channel",
            ),
            notes=(
                "a dry run renders the text as Slack mrkdwn (bold *x*, italic _x_, links <url|text>, no headings or tables) and needs nothing configured: it is the draft the operator can paste, a reply included (paste it in the thread)",
                "with a token (CORRESPOND_SLACK_TOKEN) read, listen and send use the Web API, and send replies in a thread with reply_to = the message's ts; a bot token posts as the app, a user token as the person, and the plan says which",
                "a channel with its own incoming webhook (CORRESPOND_SLACK_WEBHOOK_<CHANNEL>, or the Keychain) posts through it, a reply excepted (a webhook cannot thread); a channel without one posts with the token",
                "the text cannot mention anyone: every < is escaped and only http, https and mailto targets become links, so <!channel>, <@U...> or [x](!here) arrive as text",
                "read and listen see a channel's top-level messages, thread parents and replies also sent to the channel; the other replies are read through the thread's own reference, slack:<channel>/<thread ts> (conversations.replies), which listen polls and send replies in; reading a thread too long for 20 pages of replies (about 4,000) returns its newest ones (it walks back from the latest reply); Slack's own notices (someone joined, the topic changed) are left out; listen polls over the Web API and sees new messages, not edits",
                "an author's handle and display name come from users.info (the token needs users:read), kept an hour per token (as are channel names), so two workspaces never share them; without the scope the author is the user id alone",
                "with delivery = events, listen reads what the Events API receiver (correspond-slack-events, behind your HTTPS reverse proxy) stored instead of polling, and also reports edits (message.updated) and deletions (message.deleted); the receiver verifies every request's signature and answers Slack's url_verification",
                "with delivery = socket (the slack extra, an app-level xapp- token in app_token, Socket Mode on in the app's settings), listen opens Slack's Socket Mode for a window of listen_wait_s quiet seconds (60 s at most), stores every message event as the receiver does (every channel's, or only those keep_channels names; kept a week) before acknowledging it, and reports this reference's (listens to several references in a row share one window; writers on one machine take turns through a lock, so several listening processes and the receiver may share the store): no public URL needed, but what arrives while no listen has the socket open reaches it only through Slack's own retries",
                "install the app in your own workspace (a commercially distributed app outside Slack's Marketplace gets one history request a minute); listen walks forward through time windows, delivering each whole before the next, so a poll a rate limit cuts short keeps what it delivered and the next one resumes there, and a backlog drains a little each poll; the newest minute waits for the next poll (this clock may run ahead of Slack's)",
                "a file is fetched with the token only from Slack's own hosts (the token needs files:read); a file hosted elsewhere is not fetched",
                "GovSlack: set api_base = https://slack-gov.com/api; the Web API, Socket Mode and file fetches then go to slack-gov.com hosts only (and slack.com ones are refused), and incoming webhooks on hooks.slack-gov.com work either way",
                "a channel named rather than given by id is looked up with conversations.list (the token needs channels:read, and groups:read for a private one); a name is trusted five minutes, so a renamed channel answers to its new name within them",
                "verify checks a request's X-Slack-Signature with the signing secret, and refuses one older than 5 minutes",
            ),
        )

    def parse_ref(self, id: str) -> ConversationRef:
        """A channel's id as Slack writes it, or its name, ``#`` optional, lower-cased; ``/<thread ts>`` after it names one thread."""
        text = (id or "").strip()
        if text == WORKSPACE:
            return ConversationRef(channel=self.name, id=WORKSPACE, kind="workspace")
        if "/" in text:
            channel, _, thread = text.partition("/")
            if not TS_RE.match(thread):
                raise InvalidRef(
                    f"a Slack thread is slack:<channel>/<thread ts> (the parent message's ts, such as 1700000000.000100), not slack:{id}"
                )
            parent = self.parse_ref(channel)
            return ConversationRef(
                channel=self.name,
                id=f"{parent.id}/{thread}",
                kind="thread",
                audience=parent.audience,
                parent=parent,
            )
        if CHANNEL_ID_RE.match(text):
            return self._channel_ref(text)
        name = text[1:] if text.startswith("#") else text
        name = name.lower()
        if not NAME_RE.match(name):
            raise InvalidRef(
                f"slack references are slack:<channel name> (1-80 of a-z, 0-9, - and _) or slack:<channel id>, then /<thread ts> for one thread, never a webhook URL, not slack:{id}"
            )
        return self._channel_ref(name)

    def _channel_ref(self, id: str) -> ConversationRef:
        """A channel's reference, with its audience read from the id (``D…`` is a direct message)."""
        return ConversationRef(
            channel=self.name,
            id=id,
            kind="channel",
            audience=conversation_audience.slack(id),
        )

    # ------------------------------------------------------------------ plumbing

    @property
    def events(self) -> MutableMapping[str, Any]:
        """What the Events API receiver stored (read when ``delivery`` is ``events``)."""
        if self._events is None:
            from correspond.channels._webhook import configured_store

            self._events = configured_store(NAME, EVENTS_KIND)
        return self._events

    @property
    def stamps(self) -> Any:
        """Where a Socket Mode listen takes arrival stamps: shared with the Events API receiver (:func:`correspond.stores.arrival_stamps`)."""
        if self._stamps is None:
            from correspond.stores import arrival_stamps

            self._stamps = arrival_stamps(EVENTS_KIND)
        return self._stamps

    @property
    def archive(self) -> SlackArchive | None:
        """The local archive, when this workspace opted in (``archive = true``, or a ``store=`` given); else ``None``."""
        if self._archive_built is None:
            if self._archive_store is None:
                on = str(value(self.name, "archive", run=self.run, keychain=False) or "")
                if on.strip().lower() not in ("1", "true", "yes", "on"):
                    return None
                from correspond.stores import text_store

                self._archive_store = text_store(ARCHIVE_KIND)
            self._archive_built = SlackArchive(self._archive_store, account=self.name)
        return self._archive_built

    def _archive_messages(self, found: list[tuple[ConversationRef, dict]]) -> None:
        """Keep what a read or a sweep showed (nothing when the archive is off)."""
        archive = self.archive
        for conversation, data in found if archive else ():
            if data.get("subtype") in MESSAGE_SUBTYPES and TS_RE.match(
                str(data.get("ts"))
            ):
                archive.append_message(conversation.id, data)

    def _delivery(self) -> str:
        delivery = (
            str(value(self.name, "delivery", run=self.run, keychain=False) or "poll")
            .strip()
            .lower()
        )
        if delivery not in DELIVERIES:
            raise ChannelError(
                f"slack delivery is one of {DELIVERIES}, not {delivery!r}",
                kind="validation",
            )
        if delivery != "poll" and self.name != NAME:
            raise ChannelError(
                f"{self.name} is an account of slack, and an account polls: events and socket delivery serve the slack channel itself",
                kind="validation",
            )
        return delivery

    def _api_base(self) -> str:
        """The Web API base the ``api_base`` setting names: commercial Slack's, or GovSlack's."""
        return api_base(value(self.name, "api_base", run=self.run, keychain=False))

    def _token(self, *, dry_run: bool = False) -> str | None:
        """The Web API token, or ``None``; a dry run reads only the environment."""
        if dry_run:
            return value(self.name, "token", run=self.run, keychain=False)
        return value(self.name, "token", run=self.run)

    def _api(self, method: str, params: dict[str, Any], *, token: str) -> dict:
        """One Web API call (form-encoded); ``ok: false`` and HTTP failures as correspond's error kinds."""
        try:
            reply = self.http(
                "POST",
                f"{self._api_base()}/{method}",
                headers={
                    "Authorization": f"Bearer {token}",
                    "Content-Type": "application/x-www-form-urlencoded",
                },
                body=urlencode({k: v for k, v in params.items() if v is not None}).encode(
                    "utf-8"
                ),
            )
        except ChannelError as error:
            raise ChannelError(
                f"Slack {method}: {error}".replace(token, "<token>"),
                kind=error.kind,
                retryable=error.retryable,
            ) from None
        try:  # Slack's own clock, which bounds how far a listen walks
            self._server_now = parsedate_to_datetime(reply.headers["date"]).timestamp()
        except (KeyError, TypeError, ValueError):
            pass
        if reply.status == 429:
            wait = retry_after_seconds(reply.headers)
            raise ChannelError(
                f"Slack {method}: rate limited",
                kind="rate_limited",
                retryable=True,
                retry_after=wait,
            )
        data = reply.json() if reply.status == 200 else None
        if not isinstance(data, dict):
            raise ChannelError(
                f"Slack {method}: HTTP {reply.status}",
                kind="unavailable" if reply.status >= 500 else "validation",
                retryable=reply.status >= 500,
            )
        if not data.get("ok"):
            error = str(data.get("error") or "unknown_error")
            kind = _API_ERRORS.get(error, "unavailable")
            raise ChannelError(
                f"Slack {method}: {error}"
                + (f" (needed: {data['needed']})" if data.get("needed") else "")
                + (f": {GUEST_HINT}" if error in GUEST_ERRORS else ""),
                kind=kind,
                retryable=kind == "rate_limited",
            )
        return data

    def probe_requirements(self) -> dict:
        """Ask Slack who the token is (``auth.test``, then ``users.info``): a guest's token, or a refused one, said before it is relied on.

        Returns ``{"problems": [...], "warnings": [...]}``; with no token there is nothing
        to ask, and the token's setup line already says what a guest cannot do.
        """
        token = self._token()
        if not token:
            return {"problems": [], "warnings": []}
        try:
            data = self._api("auth.test", {}, token=token)
        except ChannelError as error:
            return {"problems": [f"Slack refused the token: {error}"], "warnings": []}
        if data.get("bot_id") or not data.get("user_id"):
            return {
                "problems": [],
                "warnings": [],
            }  # a bot acts as the app, whoever installed it
        try:
            user = (
                self._api("users.info", {"user": data["user_id"]}, token=token).get(
                    "user"
                )
                or {}
            )
        except ChannelError as error:
            return {
                "problems": [],
                "warnings": [
                    f"cannot tell whether the token's user is a guest ({error}; users.info needs users:read)"
                ],
            }
        role = (
            "a single-channel guest"
            if user.get("is_ultra_restricted")
            else "a multi-channel guest"
            if user.get("is_restricted")
            else None
        )
        if role is None:
            return {"problems": [], "warnings": []}
        return {
            "problems": [],
            "warnings": [
                f"the token's user is {role} of the workspace: it reads only the channels that guest is in, and {GUEST_HINT}"
            ],
        }

    def _require_token(self, what: str) -> str:
        token = self._token()
        if not token:
            raise MissingRequirement(
                self.name,
                f"no Slack token to {what}",
                fix=(
                    "create a Slack app installed in your workspace (internal, not distributed), give its bot "
                    "channels:history, channels:read and chat:write (groups:* for private channels), invite it to "
                    f"the channel, and set {info(self.name).setting('token').env} to its xoxb- token (or keep it in the Keychain)"
                ),
            )
        return token

    def _workspace(self, token: str) -> _Workspace:
        """The caches of the workspace ``token`` belongs to: two tokens never share one.

        At most :data:`MAX_WORKSPACES` are kept; the least recently used goes first (a
        listener whose token rotates leaves its old ones behind).
        """
        key = _token_key(token)
        with self._workspaces_lock:
            known = self._workspaces.pop(key, None) or _Workspace()
            self._workspaces[key] = known  # most recently used last
            while len(self._workspaces) > MAX_WORKSPACES:
                del self._workspaces[next(iter(self._workspaces))]
        return known

    @staticmethod
    def _where(ref: ConversationRef) -> tuple[str, str | None]:
        """The reference's channel (a name or an id) and its thread's ts, if it names one."""
        channel, _, thread = ref.id.partition("/")
        return channel, thread or None

    def _channel_id(self, ref: ConversationRef, token: str) -> str:
        """The channel's id: the reference's own, or a name looked up with ``conversations.list``.

        Names are kept per token and trusted for :data:`CHANNEL_CACHE_TTL_S` seconds; after
        that, or for a name a whole listing did not have, the list is read again from
        scratch, so a renamed channel's old name stops resolving and its new one starts.
        A listing stops at the page that has the name; a later name it has not reached
        resumes from there, and a resumed listing that fails or ends without the name
        (a channel created on a page already read) is read once more from the start.
        Threads sharing the adapter look names up one at a time (the workspace's lock).
        """
        name = self._where(ref)[0]
        if CHANNEL_ID_RE.match(name):
            return name
        known = self._workspace(token)
        with known.lock:
            return self._locked_channel_id(known, name, token)

    def _locked_channel_id(self, known: _Workspace, name: str, token: str) -> str:
        """:meth:`_channel_id` for a name, with ``known.lock`` held."""
        now = self.clock()
        listed_at = known.channels_listed_at
        fresh = listed_at is not None and now - listed_at < CHANNEL_CACHE_TTL_S
        if not (fresh and name in known.channel_ids):
            resumed = fresh and bool(known.channels_next)
            if not resumed:
                known.channel_ids, known.channels_listed_at = {}, now
                known.channels_next = ""
            try:
                self._list_channels(known, name, token)
            except ChannelError:
                if not resumed:
                    raise
                known.channels_next = None  # a stale cursor: start over below
            if resumed and name not in known.channel_ids:
                known.channel_ids, known.channels_listed_at = {}, now
                known.channels_next = ""
                self._list_channels(known, name, token)
        if name not in known.channel_ids:
            raise ChannelError(
                f"no channel #{name} that the token can see (invite the app, or give its id)",
                kind="not_found",
            )
        return known.channel_ids[name]

    def _list_channels(self, known: _Workspace, name: str, token: str) -> None:
        """Read ``conversations.list`` pages into ``known`` from its cursor, until ``name`` shows or the list ends.

        A resumed listing joins pages read apart in time, so a later page wins: a name
        another channel took in between resolves to that channel, not the older one.
        """
        while known.channels_next is not None and name not in known.channel_ids:
            data = self._api(
                "conversations.list",
                {
                    "types": "public_channel,private_channel",
                    "exclude_archived": "true",
                    "limit": PAGE_SIZE,
                    "cursor": known.channels_next or None,
                },
                token=token,
            )
            for channel in data.get("channels") or ():
                if channel.get("name"):
                    known.channel_ids[channel["name"]] = channel["id"]
                    known.channel_names[channel["id"]] = channel["name"]
            following = (data.get("response_metadata") or {}).get("next_cursor")
            known.channels_next = following or None

    def _user(self, user_id: str, token: str) -> dict | None:
        """``users.info`` for one user, kept :data:`USER_CACHE_TTL_S` seconds; ``None`` when Slack will not say.

        An unknown user is remembered as ``None`` for as long. A refused token (no
        ``users:read``) stops every lookup for as long, so a read costs one failed call,
        not one per author. Any other failure (a rate limit, a 5xx) is remembered for
        :data:`USER_RETRY_S` seconds (or the rate limit's own wait), so a read does not
        repeat it for every message.
        """
        if not USER_ID_RE.match(user_id):
            return None
        workspace = self._workspace(token)
        now = self.clock()
        if now < workspace.users_refused_until:
            return None
        known = workspace.users.get(user_id)
        if known and now < known[0]:
            return known[1]
        try:
            found = self._api("users.info", {"user": user_id}, token=token).get("user")
        except ChannelError as error:
            if error.kind in ("auth", "permission"):
                workspace.users_refused_until = now + USER_CACHE_TTL_S
                return None
            if error.kind != "not_found":
                wait = min(USER_CACHE_TTL_S, error.retry_after or USER_RETRY_S)
                stale = known[1] if known else None
                workspace.remember_user(user_id, (now + wait, stale), now=now)
                return stale
            found = None
        user = found if isinstance(found, dict) else None
        workspace.remember_user(user_id, (now + USER_CACHE_TTL_S, user), now=now)
        return user

    def _history(
        self,
        channel: str,
        token: str,
        *,
        oldest: str | None,
        limit: int | None,
        latest: str | None = None,
    ) -> list[dict]:
        """``conversations.history``, newest first, every page up to ``limit`` messages.

        Only messages someone wrote (:data:`MESSAGE_SUBTYPES`) count toward ``limit``, so
        Slack's own notices, dropped by :meth:`read`, do not leave it short.
        """
        found: list[dict] = []
        cursor = None
        while True:
            params = {
                "channel": channel,
                "oldest": oldest,
                "latest": latest,
                "limit": min(PAGE_SIZE, limit) if limit else PAGE_SIZE,
                "cursor": cursor,
            }
            for attempt in range(RATE_WAIT_TRIES + 1):
                try:
                    data = self._api("conversations.history", params, token=token)
                    break
                except ChannelError as error:
                    # Pages already read would be lost: wait a rate limit out, a few times.
                    wait = error.retry_after or RATE_WAIT_MAX_S
                    if (
                        error.kind != "rate_limited"
                        or not found
                        or attempt == RATE_WAIT_TRIES
                        or wait > RATE_WAIT_MAX_S
                    ):
                        raise
                    self.sleep(wait)
            found += list(data.get("messages") or ())
            written = [
                i for i, m in enumerate(found) if m.get("subtype") in MESSAGE_SUBTYPES
            ]
            if limit and len(written) >= limit:
                return found[: written[limit - 1] + 1]
            cursor = (data.get("response_metadata") or {}).get("next_cursor")
            if not cursor or not data.get("has_more"):
                return found

    def _replies(
        self,
        channel: str,
        thread: str,
        token: str,
        *,
        oldest: str | None,
        newest: int | None = None,
    ) -> list[dict]:
        """``conversations.replies``: the thread's parent and replies after ``oldest``, oldest first.

        A thread is read from its start, at most :data:`MAX_THREAD_PAGES` pages; a rate
        limit after the first page keeps what was read. A read that wants the ``newest``
        replies of a thread longer than those pages (as its parent's ``reply_count`` says
        on the first page, or as the pages running out show) walks back from the thread's
        latest reply instead (:meth:`_thread_tail`); a listen (no ``newest``) moves on from
        its cursor, so the oldest pages are the ones it wants.
        """
        found: list[dict] = []
        cursor = None
        unread = False
        for page in range(MAX_THREAD_PAGES):
            params = {
                "channel": channel,
                "ts": thread,
                "oldest": oldest,
                "limit": PAGE_SIZE,
                "cursor": cursor,
            }
            try:
                data = self._api("conversations.replies", params, token=token)
            except ChannelError as error:
                if error.kind != "rate_limited" or not found:
                    raise
                break
            found += list(data.get("messages") or ())
            cursor = (data.get("response_metadata") or {}).get("next_cursor")
            if not cursor or not data.get("has_more"):
                break
            if newest and page == 0 and oldest is None:
                parent = _parent_of(found, thread)
                replies = parent.get("reply_count") if parent else None
                if isinstance(replies, int) and replies >= MAX_THREAD_PAGES * PAGE_SIZE:
                    unread = True  # too long to page through: straight to its newest end
                    break
        else:
            unread = True
        found.sort(key=lambda m: float(m["ts"]))
        if unread and newest and found:
            found = self._thread_tail(channel, thread, token, head=found, count=newest)
        if oldest is not None:
            found = [m for m in found if float(m["ts"]) > float(oldest)]
        return found

    def _api_waiting(self, method: str, params: dict[str, Any], *, token: str) -> dict:
        """:meth:`_api`, waiting a rate limit out a few times (when the wait is short) before giving up."""
        for attempt in range(RATE_WAIT_TRIES + 1):
            try:
                return self._api(method, params, token=token)
            except ChannelError as error:
                wait = error.retry_after or RATE_WAIT_MAX_S
                if (
                    error.kind != "rate_limited"
                    or attempt == RATE_WAIT_TRIES
                    or wait > RATE_WAIT_MAX_S
                ):
                    raise
                self.sleep(wait)
        raise AssertionError("unreachable")  # pragma: no cover

    def _thread_tail(
        self, channel: str, thread: str, token: str, *, head: list[dict], count: int
    ) -> list[dict]:
        """The newest ``count`` replies of a thread too long to page through, oldest first.

        ``head`` is what was read from the start (oldest first). The walk goes back from the
        thread's latest reply (its parent's ``latest_reply``, else the later of Slack's clock
        and this one) one time window ``(low, high]`` at a time, the first sized from the
        thread's average pace. A window holding more than a page is narrowed (to the newer of
        its half and what its first page did not reach) and asked again; an empty or sparse
        one widens the next :data:`THREAD_TAIL_GROWTH`-fold. The walk stops with ``count``
        replies, on reaching ``head`` (the two then join without a gap), or after
        ``2 * MAX_THREAD_PAGES`` calls; a short rate limit is waited out.
        """
        floor = float(head[-1]["ts"])
        parent = _parent_of(head, thread)
        top = str(parent.get("latest_reply") or "") if parent else ""
        if not TS_RE.match(top) or float(top) <= floor:
            top = (
                f"{max(self.clock(), self._server_now or 0.0, floor) + CLOCK_SKEW_S:.6f}"
            )
        replies = parent.get("reply_count") if parent else None
        if isinstance(replies, int) and replies > 0:
            pace = (float(top) - float(thread)) / replies  # seconds per reply, on average
        else:
            others = [m for m in head if m is not parent]
            span = floor - float(others[0]["ts"]) if others else 0.0
            pace = span / len(others) if span > 0 else 1.0
        width = max(THREAD_TAIL_MIN_WINDOW_S, pace * min(count, PAGE_SIZE // 2))
        collected: list[dict] = []
        wanted = 0
        high = top
        for _ in range(2 * MAX_THREAD_PAGES):
            if wanted >= count or float(high) <= floor:
                break
            low = f"{max(floor, float(high) - width):.6f}"
            data = self._api_waiting(
                "conversations.replies",
                {
                    "channel": channel,
                    "ts": thread,
                    "oldest": low,
                    "latest": high,
                    "inclusive": "true",
                    "limit": PAGE_SIZE,
                },
                token=token,
            )
            page = [
                m
                for m in data.get("messages") or ()
                if float(low) < float(m["ts"]) <= float(high)
                and m is not parent
                and float(m["ts"]) != float(thread)
            ]
            if data.get("has_more") and page:
                # The page is the window's oldest replies: the rest lie after its last one.
                reached = max(float(m["ts"]) for m in page)
                narrower = max(reached, float(high) - width / 2)
                width = max(THREAD_TAIL_MIN_WINDOW_S, float(high) - narrower)
                continue
            collected = page + collected
            wanted += sum(1 for m in page if m.get("subtype") in MESSAGE_SUBTYPES)
            high = low
            if len(page) < PAGE_SIZE // 4:
                width *= THREAD_TAIL_GROWTH
        collected.sort(key=lambda m: float(m["ts"]))
        if float(high) <= floor:  # the walk met the head: nothing in between is missing
            return head + collected
        return ([parent] if parent else []) + collected

    def _poll_thread(
        self,
        ref: ConversationRef,
        channel: str,
        thread: str,
        token: str,
        *,
        position: str,
        wanted: int | None,
    ):
        """New replies in one thread after ``position`` (a ts), oldest first; the cursor is the last one passed.

        As in a channel's poll, the newest minute (by Slack's clock when it gave one)
        waits for the next poll, so a reply that shows up late is not passed over.
        """
        events = []
        started = position
        self._server_now = None
        found = self._replies(channel, thread, token, oldest=position)
        now = self.clock()
        if self._server_now is not None:
            now = min(now, self._server_now)
        for item in found:
            if wanted and len(events) >= wanted:
                break
            if float(item["ts"]) > now - CLOCK_SKEW_S:
                break
            position = str(item["ts"])
            if item.get("subtype") not in MESSAGE_SUBTYPES:
                continue  # Slack's own notices: passed, not reported
            events.append(
                Event(
                    kind="message.created",
                    channel=self.name,
                    delivery_id=f"{self.name}:{channel}:{position}",
                    cursor=position,
                    message=self._message(ref, item, token),
                )
            )
        return with_final_cursor(events, position if position != started else None)

    def _file_attachment(
        self, f: Mapping[str, Any], token: str, *, max_bytes: int | None = None
    ) -> Attachment:
        """One of Slack's file records as an attachment, fetched with ``token`` from Slack's own hosts only.

        ``max_bytes`` stops the download one byte past it, for a caller that refuses a larger file.
        """
        most = {} if max_bytes is None else {"max_body": max_bytes + 1}

        def loader(url: str, mime: str):
            def load() -> bytes:
                parts = urlsplit(url)
                if parts.scheme != "https" or not on_slack_host(
                    parts.hostname, self._api_base()
                ):
                    raise ChannelError(
                        f"this file is hosted outside Slack, or on another Slack cloud than api_base names ({parts.hostname}); open its link: the token is never sent there",
                        kind="permission",
                    )
                reply = self.http(
                    "GET", url, headers={"Authorization": f"Bearer {token}"}, **most
                )
                if reply.status != 200:
                    raise ChannelError(
                        f"Slack answered {reply.status} for a file", kind="unavailable"
                    )
                kind = reply.headers.get("content-type", "")
                if kind.startswith("text/html") and not mime.startswith("text/html"):
                    raise ChannelError(
                        "Slack answered with a sign-in page, not the file: the token needs the files:read scope",
                        kind="permission",
                    )
                return reply.body

            return load

        mime = f.get("mimetype") or "application/octet-stream"
        return Attachment(
            ref=f"slack-file:{f.get('id')}",
            media_type=mime,
            name=f.get("name"),
            size=f.get("size"),
            loader=loader(f["url_private"], mime) if f.get("url_private") else None,
        )

    def _message(self, conversation: ConversationRef, data: dict, token: str) -> Message:
        ts = str(data["ts"])
        thread = data.get("thread_ts")
        parent = thread if thread and thread != ts else None
        user = (
            self._user(str(data["user"]), token)
            if data.get("user") and not data.get("bot_id")
            else None
        ) or {}
        profile = user.get("profile") or {}
        channel_id, channel_name = self._channel_label(conversation, token)
        own = self._own_ids(token)
        return Message(
            id=ts,
            conversation=conversation,
            author=ChannelIdentity(
                channel=self.name,
                native_id=str(data.get("user") or data.get("bot_id") or ""),
                handle=user.get("name") or None,
                display_name=(data.get("bot_profile") or {}).get("name")
                or profile.get("display_name")
                or profile.get("real_name")
                or user.get("real_name")
                or data.get("username")
                or None,
                is_bot=bool(data.get("bot_id") or user.get("is_bot")),
                is_self=_is_own(data, own),
            ),
            authenticity=_PLATFORM,
            sent_at=_ts_time(ts) or datetime.fromtimestamp(0, tz=timezone.utc),
            edited_at=_ts_time((data.get("edited") or {}).get("ts")),
            text=data.get("text") or "",
            body_format="mrkdwn",
            reply_to=parent,
            thread_root=parent,
            url=data.get("permalink")
            or self._permalink(token, channel_id, ts, thread=parent),
            attachments=tuple(
                self._file_attachment(f, token) for f in data.get("files") or ()
            ),
            native={
                "ts": ts,
                "thread_ts": thread,
                "channel_id": channel_id,
                "channel_name": channel_name,
                "reply_count": data.get("reply_count"),
                "subtype": data.get("subtype"),
                "bot_id": data.get("bot_id"),
            },
            raw=dict(data),
        )

    def _channel_label(
        self, conversation: ConversationRef, token: str
    ) -> tuple[str | None, str | None]:
        """The conversation's channel id and name, as far as this token has learned them (no request)."""
        where = self._where(conversation)[0]
        known = self._workspace(token)
        if CHANNEL_ID_RE.match(where):
            return where, known.channel_names.get(where)
        return known.channel_ids.get(where), where

    def _permalink(
        self, token: str, channel_id: str | None, ts: str, *, thread: str | None
    ) -> str | None:
        """``https://<workspace>.slack.com/archives/<channel>/p<ts>``: the workspace's address asked once (``auth.test``)."""
        if not channel_id:
            return None
        known = self._workspace(token)
        if known.team_url is None and known.account is None:
            self._account(token)
        if not known.team_url:
            return None
        link = (
            f"{known.team_url.rstrip('/')}/archives/{channel_id}/p{ts.replace('.', '')}"
        )
        return link + (f"?thread_ts={thread}&cid={channel_id}" if thread else "")

    # ------------------------------------------------------------------ reading

    def read(
        self,
        ref: ConversationRef,
        *,
        since: datetime | None = None,
        limit: int | None = None,
    ) -> list[Message]:
        """The channel's latest top-level messages (``limit``, else 50), oldest first; for a thread, its parent and replies.

        A message posted under the token's own user or bot id is ``is_self`` (asked once, with
        ``auth.test``). With a user token that includes what the person typed in Slack
        themselves, so ``seen_through`` and the Claude Code channel treat it as theirs, not news.
        """
        token = self._require_token("read a channel")
        if ref.id == WORKSPACE:
            position = since.timestamp() if since else self.clock() - LISTEN_LOOKBACK_S
            found = self._sweep(token, position)[0]
            count = max(1, int(limit)) if limit else None
            return [self._message(c, d, token) for c, d in found][
                -count if count else 0 :
            ]
        channel = self._channel_id(ref, token)
        oldest = f"{since.timestamp():.6f}" if since is not None else None
        count = max(1, int(limit)) if limit else READ_DEFAULT
        thread = self._where(ref)[1]
        if thread:
            found = self._replies(channel, thread, token, oldest=oldest, newest=count)
        else:
            found = self._history(channel, token, oldest=oldest, limit=count)
        self._archive_messages([(self._channel_ref(channel), d) for d in found])
        messages = [
            self._message(ref, data, token)
            for data in found
            if data.get("subtype") in MESSAGE_SUBTYPES
        ]
        return window(messages, since=since, limit=count)

    # ------------------------------------------------------------------ files

    def find_file(self, locator: str) -> list[SharedFile] | None:
        """The file a link or an id names, or the files of the message a link names; ``None`` for anything else.

        A link of another workspace than the token's is refused by name: the token is sent
        to Slack's API only, never to the address in the link.
        """
        if FILE_ID_RE.match(locator):
            try:
                return [self._file(locator)]
            except ChannelError as error:
                if error.kind != "not_found":
                    raise
                return None  # a word that looks like an id
        if angled := _ANGLED_RE.match(locator):
            locator = angled[1]
        elif _BARE_LINK_RE.match(locator):
            locator = f"https://{locator}"
        if not re.match(r"https?://", locator, re.I):
            return None
        try:
            parts = urlsplit(locator)
            host = (parts.hostname or "").lower()
        except ValueError:
            raise InvalidRef("that link is malformed") from None
        if not on_slack_host(host, self._api_base()):
            raise InvalidRef(f"not a Slack link: it is on {plain(host)}")
        file = _FILE_PATH_RE.match(parts.path)
        self._refuse_other_workspace(host, file[1] if file else "")
        if file:
            return [self._file(file[2])]
        if message := _MESSAGE_PATH_RE.match(parts.path):
            ts = f"{message[2]}.{message[3]}"
            thread = (parse_qs(parts.query).get("thread_ts") or [ts])[0]
            return self._files_of(message[1], ts, thread if TS_RE.match(thread) else ts)
        raise InvalidRef("give a Slack link to a file, or to the message that carries it")

    def _files_of(self, channel: str, ts: str, thread: str) -> list[SharedFile]:
        """The files of one message, asked for alone however long its thread is."""
        token = self._require_token("read a file")
        data = self._api(
            "conversations.replies",
            {
                "channel": channel,
                "ts": thread,
                "oldest": ts,
                "latest": ts,
                "inclusive": "true",
                "limit": 2,  # Slack always adds the thread's parent
            },
            token=token,
        )
        files = [
            f
            for m in data.get("messages") or ()
            if m.get("ts") == ts
            for f in m.get("files") or ()
            if f.get("id")
        ]
        if not files:
            raise ChannelError(
                "that message is not there, or carries no file", kind="not_found"
            )
        # a file from another organisation (Slack Connect) comes as its id alone
        return [
            self._shared_file(f, token) if f.get("name") else self._file(f["id"])
            for f in files
        ]

    def list_files(
        self, conversation: ConversationRef | None = None
    ) -> tuple[list[SharedFile], bool]:
        """The files shared in ``conversation`` (or anywhere the token sees), newest first (``files.list``), and whether that is all."""
        token = self._require_token("list files")
        channel = self._channel_id(conversation, token) if conversation else None
        found: list[dict] = []
        pages = page = 1
        while page <= min(pages, MAX_FILES_PAGES):
            data = self._api(
                "files.list",
                {"channel": channel, "count": FILES_PAGE, "page": page},
                token=token,
            )
            found += data.get("files") or ()
            pages = int((data.get("paging") or {}).get("pages") or 1)
            page += 1
        found.sort(key=lambda f: float(f.get("created") or 0), reverse=True)
        return [self._shared_file(f, token) for f in found], pages <= MAX_FILES_PAGES

    def _file(self, file_id: str) -> SharedFile:
        token = self._require_token("read a file")
        data = self._api("files.info", {"file": file_id, "count": 1}, token=token)
        return self._shared_file(data.get("file") or {}, token)

    def _shared_file(self, f: Mapping[str, Any], token: str) -> SharedFile:
        author = str(f.get("user") or "")

        def author_name() -> str:
            user = self._user(author, token) or {}
            profile = user.get("profile") or {}
            return (
                profile.get("real_name")
                or user.get("real_name")
                or profile.get("display_name")
                or user.get("name")
                or ""
            )

        names = self._workspace(token).channel_names
        where = [
            c for key in ("channels", "groups", "ims") for c in f.get(key) or () if c
        ]
        return SharedFile(
            id=str(f.get("id") or ""),
            attachment=self._file_attachment(f, token, max_bytes=MAX_BYTES),
            title=f.get("title") or "",
            author_id=author,
            author_name=author_name,
            shared_at=_ts_time(str(f["created"])) if f.get("created") else None,
            places={
                c: f"#{names[c]}"
                if c in names
                else "a direct message"
                if c[0] == "D"
                else c
                for c in where
            },
            url=f.get("permalink") or "",
        )

    def _refuse_other_workspace(self, host: str, team: str) -> None:
        """Refuse a link of a workspace the token does not belong to, naming the one it does.

        ``team`` is what stands before the file's id in its link: a user, or the workspace's id.
        """
        token = self._require_token("read a file")
        if self._account(token) is None:
            raise ChannelError(
                "Slack does not say which workspace this account belongs to, so the link cannot be checked; try again, or give the file's name",
                kind="unavailable",
                retryable=True,
            )
        known = self._workspace(token)
        mine = (urlsplit(known.team_url or "").hostname or "").lower()
        if host in ("files.slack.com", "files.slack-gov.com", "app.slack.com"):
            fits = not team.startswith(("T", "E")) or team in known.team_ids
        else:  # an Enterprise Grid's own address stands for each of its workspaces
            grid = any(i.startswith("E") for i in known.team_ids)
            fits = host == mine or (grid and host.endswith(".enterprise.slack.com"))
        if not fits:
            raise ChannelError(
                f"that link is of another workspace ({plain(host)}); this account "
                f"({self.name}) reads {mine or 'its own'} only",
                kind="permission",
            )

    def poll(
        self,
        ref: ConversationRef,
        *,
        cursor: str | None = None,
        limit: int | None = None,
    ):
        """Top-level messages newer than ``cursor``, oldest first; a first poll looks back a day.

        Slack returns history newest first, so a poll walks forward through time windows
        (``oldest`` = the cursor's ``ts``, ``latest`` = it plus a width, both included):
        each window comes back whole and is delivered before the next, and the cursor moves
        to its end, never past Slack's own clock (its ``Date``) less a minute. A window
        holding a full page is narrowed, from that page's own spread, and asked again; an
        empty one widens the next. The cursor is ``<ts>/<width>``, so a poll that only
        narrowed or widened still moves forward, and a plain ``ts`` (an older cursor) is
        read too. A poll stops after :data:`MAX_REQUESTS_PER_POLL` requests, at ``limit``
        events, or at a rate limit, keeping what it delivered: the next resumes there.
        """
        token = self._require_token("listen to a channel")
        match = CURSOR_RE.match(str(cursor)) if cursor else None
        if cursor and not match and not str(cursor).startswith(EVENTS_CURSOR):
            raise ChannelError(
                f"a Slack cursor is <ts>/<width> or a message ts, not {cursor!r}",
                kind="validation",
            )
        if ref.id == WORKSPACE:
            return self._poll_workspace(token, cursor, limit)
        channel = self._channel_id(ref, token)
        thread = self._where(ref)[1]
        delivery = self._delivery()
        if delivery in ("events", "socket"):
            kept = configured_kept_channels(run=self.run)
            if kept is not None and channel not in kept:
                raise ChannelError(
                    f"slack keep_channels does not name {channel}, so no event of it is kept: add it to listen to slack:{ref.id}",
                    kind="validation",
                )
        failed = None
        if delivery == "socket":
            try:
                self._receive_socket()
            except ChannelError as error:
                if not error.retryable:
                    raise
                failed = error  # the store may already hold this reference's events
        if delivery in ("events", "socket"):
            received = self._poll_received(ref, channel, thread, token, cursor, limit)
            if failed is None:
                return received
            events, final = _drained(received)
            if not events:
                raise failed
            return with_final_cursor(events, final)
        now = self.clock()
        position = match["ts"] if match else f"{now - LISTEN_LOOKBACK_S:.6f}"
        if thread:
            return self._poll_thread(
                ref,
                channel,
                thread,
                token,
                position=position,
                wanted=max(1, int(limit)) if limit else None,
            )
        width = float(match["width"]) if match and match["width"] else WINDOW_START_S
        width = min(WINDOW_MAX_S, max(WINDOW_MIN_S, width))
        started = (float(position), width)
        end = now - CLOCK_SKEW_S
        wanted = max(1, int(limit)) if limit else None
        requests, events = 0, []
        self._server_now = None

        def deliverable(item: Mapping[str, Any], latest: float) -> bool:
            return float(position) < float(item["ts"]) <= latest

        while float(position) < end and requests < MAX_REQUESTS_PER_POLL:
            latest = min(float(position) + width, end)
            params = {
                "channel": channel,
                "oldest": position,
                "latest": f"{latest:.6f}",
                "inclusive": "true",
                "limit": PAGE_SIZE,
            }
            try:
                data = self._api("conversations.history", params, token=token)
            except ChannelError as error:
                if error.kind != "rate_limited" or not requests:
                    raise
                break  # what was read stands; the next poll resumes after it
            requests += 1
            if (
                self._server_now is not None
            ):  # Slack's clock bounds the walk, not this one
                end = min(end, self._server_now - CLOCK_SKEW_S)
            found = list(data.get("messages") or ())
            if data.get("has_more"):
                if width > WINDOW_MIN_S:
                    # Too full: narrow to what this page suggests holds less than a page
                    # (its own messages span ``span`` seconds), so one request finds it.
                    stamps = sorted(float(m["ts"]) for m in found)
                    span = stamps[-1] - stamps[0] if len(stamps) > 1 else 0.0
                    width = max(
                        WINDOW_MIN_S, min(width / 2, span * 0.8 if span else width / 2)
                    )
                    continue
                try:  # more than a page within the narrowest window: read its pages
                    found = self._window(channel, token, params, found, data)
                except ChannelError as error:
                    if error.kind != "rate_limited":
                        raise
                    break
            found = sorted(
                (m for m in found if deliverable(m, latest)),
                key=lambda m: float(m["ts"]),
            )
            for item in found:
                if wanted and len(events) >= wanted:
                    break
                position = str(item["ts"])
                if item.get("subtype") in MESSAGE_SUBTYPES:  # Slack's own notices pass
                    events.append(
                        Event(
                            kind="message.created",
                            channel=self.name,
                            delivery_id=f"{self.name}:{channel}:{position}",
                            cursor=_cursor(position, width),
                            message=self._message(ref, item, token),
                        )
                    )
            else:
                # The whole window was read: move to its end, never past Slack's own now.
                reached = min(latest, end)
                if reached > float(position):
                    position = f"{reached:.6f}"
                if not found:
                    width = min(WINDOW_MAX_S, width * 2)
                continue
            break  # the limit stopped it inside a window
        moved = (float(position), width) != started
        return with_final_cursor(events, _cursor(position, width) if moved else None)

    # ------------------------------------------------------- a whole workspace

    def _poll_workspace(self, token: str, cursor: str | None, limit: int | None):
        """New messages in every conversation the token sees, oldest first; the cursor is a ``ts``."""
        if cursor and not TS_RE.match(str(cursor).partition("/")[0]):
            raise ChannelError(
                f"a Slack workspace cursor is a ts, not {cursor!r}", kind="validation"
            )
        position = (
            float(str(cursor).partition("/")[0])
            if cursor
            else self.clock() - LISTEN_LOOKBACK_S
        )
        found, end = self._sweep(token, position)
        if limit and len(found) > limit:
            found, end = found[: max(1, int(limit))], None
        events = []
        for conversation, data in found:
            ts = str(data["ts"])
            events.append(
                Event(
                    kind="message.created",
                    channel=self.name,
                    delivery_id=f"{self.name}:{conversation.id}:{ts}",
                    cursor=ts,
                    message=self._message(conversation, data, token),
                )
            )
        if end is None:  # cut by the limit: resume after the last one delivered
            return with_final_cursor(events, None)
        return with_final_cursor(events, f"{end:.6f}" if end > position else None)

    def _sweep(self, token: str, position: float) -> tuple[list, float]:
        """:meth:`_sweep_unarchived`, keeping what it found in the archive when there is one."""
        found, end = self._sweep_unarchived(token, position)
        self._archive_messages(found)
        return found, end

    def _sweep_unarchived(self, token: str, position: float) -> tuple[list, float]:
        """``([(conversation, message), ...], end)``: messages after ``position`` up to ``end``, oldest first.

        With ``sweep = search`` and a token with ``search:read``: one ``search.messages``
        request when nothing happened (thread replies and direct messages included).
        Otherwise (the default) a walk of every conversation's history
        (``users.conversations``, then one ``conversations.history`` each), which misses
        thread replies not sent to the channel.
        """
        sweep = str(value(self.name, "sweep", run=self.run, keychain=False) or "walk")
        if sweep.strip().lower() == "search":
            try:
                found = self._search_since(token, position)
            except ChannelError as error:
                if error.kind != "permission":
                    raise
            else:
                if found is not None:
                    return found
        return self._walk_since(token, position)

    def _search_since(self, token: str, position: float) -> tuple[list, float] | None:
        """What search finds after ``position``; None when more arrived than a poll pages through (then the walk runs)."""
        after = datetime.fromtimestamp(
            max(0.0, position - SEARCH_OVERLAP_S), tz=timezone.utc
        ).date()
        self._server_now = None
        matches: list[dict] = []
        for page in range(1, SEARCH_MAX_PAGES + 1):
            data = self._api_waiting(
                "search.messages",
                {
                    "query": f"after:{after.isoformat()}",
                    "sort": "timestamp",
                    "sort_dir": "desc",
                    "count": SEARCH_PAGE,
                    "page": page,
                    "highlight": "false",
                },
                token=token,
            )
            block = data.get("messages") or {}
            found = list(block.get("matches") or ())
            matches += found
            pages = int((block.get("paging") or {}).get("pages") or 1)
            if not found or float(found[-1]["ts"]) <= position or page >= pages:
                break
        else:  # the page cap came before the cursor: older matches would be lost
            return None
        end = (self._server_now or self.clock()) - SEARCH_SETTLE_S
        kept = {}
        for match in matches:
            channel = (match.get("channel") or {}).get("id")
            ts = str(match.get("ts") or "")
            if not channel or not TS_RE.match(ts) or not position < float(ts) <= end:
                continue
            thread = parse_qs(urlsplit(match.get("permalink") or "").query).get(
                "thread_ts", [None]
            )[0]
            kept[(channel, ts)] = {**match, "thread_ts": thread or match.get("thread_ts")}
        ordered = sorted(kept.items(), key=lambda item: float(item[0][1]))
        return [(self._channel_ref(c), d) for (c, _), d in ordered], end

    def _walk_since(self, token: str, position: float) -> tuple[list, float]:
        conversations, cursor = [], None
        self._server_now = None
        types = WALK_TYPES
        while True:
            try:
                data = self._api_waiting(
                    "users.conversations",
                    {
                        "types": types,
                        "exclude_archived": "true",
                        "limit": PAGE_SIZE,
                        "cursor": cursor,
                    },
                    token=token,
                )
            except ChannelError as error:
                # a token without the scopes for every kind (a bot with channels:read only)
                # still walks the public channels
                if error.kind != "permission" or types == PUBLIC_ONLY or cursor:
                    raise
                types = PUBLIC_ONLY
                continue
            listed = [c for c in data.get("channels") or () if c.get("id")]
            conversations += [c["id"] for c in listed]
            known = self._workspace(token)
            for c in listed:
                if c.get("name"):
                    known.channel_names[c["id"]] = c["name"]
            cursor = (data.get("response_metadata") or {}).get("next_cursor")
            if not cursor:
                break
        end = (self._server_now or self.clock()) - CLOCK_SKEW_S
        threads = str(
            value(self.name, "sweep_threads", run=self.run, keychain=False) or "true"
        ).strip().lower() not in ("0", "false", "no", "off")
        found = []
        for channel in conversations:
            for attempt in range(RATE_WAIT_TRIES + 1):
                try:
                    history = self._history(
                        channel,
                        token,
                        oldest=f"{position:.6f}",
                        latest=f"{end:.6f}",
                        limit=None,
                    )
                    break
                except ChannelError as error:
                    if error.kind in ("not_found", "permission"):
                        history = []  # gone, or not readable by this token: skipped
                        break
                    wait = error.retry_after or RATE_WAIT_MAX_S
                    if error.kind != "rate_limited" or attempt == RATE_WAIT_TRIES:
                        raise
                    self.sleep(min(wait, RATE_WAIT_MAX_S))
            ref = self._channel_ref(channel)
            seen = {str(m["ts"]) for m in history}
            found += [
                (ref, m)
                for m in history
                if m.get("subtype") in MESSAGE_SUBTYPES
                and position < float(m["ts"]) <= end
            ]
            if threads:
                found += [
                    (ref, m)
                    for m in self._thread_replies_since(
                        channel, history, token, position=position, end=end
                    )
                    if str(m["ts"]) not in seen
                ]
        found.sort(key=lambda item: float(item[1]["ts"]))
        return found, end

    def _thread_replies_since(
        self,
        channel: str,
        history: list[dict],
        token: str,
        *,
        position: float,
        end: float,
    ) -> list[dict]:
        """The replies inside the threads of ``history`` that are newer than ``position`` (up to ``end``).

        Only a thread whose parent says it has replies, the latest after ``position``, is
        asked (one ``conversations.replies`` each, paged and waiting short rate limits out
        as the history walk does). A thread that is gone or unreadable is skipped. Replies
        also sent to the channel are in ``history`` already; the caller drops them.
        """
        found: list[dict] = []
        for parent in history:
            ts = str(parent["ts"])
            if not parent.get("reply_count") or parent.get("thread_ts") not in (None, ts):
                continue
            latest = str(parent.get("latest_reply") or "")
            if TS_RE.match(latest) and float(latest) <= position:
                continue
            for attempt in range(RATE_WAIT_TRIES + 1):
                try:
                    thread = self._replies(channel, ts, token, oldest=f"{position:.6f}")
                    break
                except ChannelError as error:
                    if error.kind in ("not_found", "permission"):
                        thread = []
                        break
                    wait = error.retry_after or RATE_WAIT_MAX_S
                    if error.kind != "rate_limited" or attempt == RATE_WAIT_TRIES:
                        raise
                    self.sleep(min(wait, RATE_WAIT_MAX_S))
            found += [
                m
                for m in thread
                if str(m["ts"]) != ts
                and m.get("subtype") in MESSAGE_SUBTYPES
                and position < float(m["ts"]) <= end
            ]
        return found

    def _receive_socket(self) -> int:
        """One Socket Mode window: the ``message`` events Slack pushes, stored as the Events API receiver stores them.

        Each event is stored before Slack is told it arrived, so one that could not be
        stored is sent again. Every event is stored, whichever channel it is in, so a listen
        to one channel never loses another's; each reference's listen then reads the store
        from its own cursor. An event already stored (Slack's retry) is not stored twice.
        Listens to several references in a row share one window: a window that ended less
        than ``listen_wait_s`` ago is not opened again. With ``keep_channels`` set, only
        those channels' events are stored (the others are acknowledged and dropped).
        Writers take turns: each event is stamped and stored under the lock of
        :func:`correspond.stores.arrival_stamps`, which the Events API receiver and other
        listening processes on this machine share, so none stores an event below a cursor
        another already passed. Returns how many events were stored.
        """
        app_token = require(self.name, "app_token", run=self.run)
        if not app_token.startswith(APP_TOKEN_PREFIX):
            raise ChannelError(
                "slack app_token is the app-level token (xapp-...) made under Basic Information, App-Level Tokens, with connections:write; a bot or user token cannot open Socket Mode",
                kind="validation",
            )
        raw = value(self.name, "listen_wait_s", run=self.run, keychain=False)
        try:
            wait = float(raw) if raw not in (None, "") else LISTEN_WAIT_S
        except ValueError:
            wait = -1.0
        if not 0 < wait <= MAX_LISTEN_WAIT_S:
            raise ChannelError(
                f"slack listen_wait_s is a number of seconds above 0 and at most {MAX_LISTEN_WAIT_S:g}, not {raw!r}",
                kind="validation",
            )
        if (
            self._socket_ended_at is not None
            and 0 <= self.clock() - self._socket_ended_at < wait
        ):
            return 0  # the last window just closed: its events are in the store
        kept = configured_kept_channels(run=self.run)
        events = self.events
        stamps, seen = [0], set()
        for key in list(events):
            if match := RECEIVED_KEY_RE.match(key):
                stamps.append(int(match["stamp"]))
                seen.add(match["event"])
        last = [max(stamps)]
        stored = [0]

        def keep(payload: dict) -> None:
            record = (
                event_record(payload) if payload.get("type") == "event_callback" else None
            )
            if record is None or record["event_id"] in seen:
                return
            if kept is not None and record["channel"] not in kept:
                return  # acknowledged, not kept
            # strictly increasing, and stored before any other writer takes a stamp
            with self.stamps.issue(int(self.clock() * 10**9), floor=last[0]) as stamp:
                events[received_key(stamp, record["event_id"])] = {
                    **record,
                    "received_ns": stamp,
                }
            last[0] = stamp
            seen.add(record["event_id"])
            stored[0] += 1

        base = self._api_base()
        # GovSlack's base only when set, so a socket= taking (token, *, wait, sink) still fits
        extra = {} if base == API_BASE else {"api_base": base}
        try:
            self.socket(app_token, wait=wait, sink=keep, **extra)
        finally:
            self._socket_ended_at = self.clock()
        return stored[0]

    def _poll_received(
        self,
        ref: ConversationRef,
        channel: str,
        thread: str | None,
        token: str,
        cursor: str | None,
        limit: int | None,
    ):
        """What the Events API receiver stored after ``cursor`` (``e<arrival ns>``) for this channel (or thread), in arrival order.

        New messages are ``message.created``, edits ``message.updated`` and deletions
        ``message.deleted``, the last two with the original wording in their payload
        (``previous_text``, ``previous_author``) when Slack sends it. A first listen, or one whose cursor came from polling, looks
        back a day; stored events older than a week are deleted on the way.
        """
        now_ns = int(self.clock() * 10**9)
        text = str(cursor or "")
        if text.startswith(EVENTS_CURSOR) and text[1:].isdigit():
            after = int(text[1:])
        elif not text or CURSOR_RE.match(text):
            after = now_ns - EVENTS_LOOKBACK_NS
        else:
            raise ChannelError(
                f"a Slack events cursor is {EVENTS_CURSOR}<arrival ns>, not {cursor!r}",
                kind="validation",
            )
        wanted = max(1, int(limit)) if limit else None
        with self.stamps.hold():  # no writer is midway: every listed event is whole
            keys = list(self.events)
        received = sorted(
            (int(match["stamp"]), key)
            for key in keys
            if (match := RECEIVED_KEY_RE.match(key))
        )
        events: list[Event] = []
        reached = None
        for stamp, key in received:
            if stamp <= after:
                if stamp < now_ns - EVENTS_RETENTION_NS:
                    self.events.pop(key, None)
                continue
            if wanted and len(events) >= wanted:
                break
            reached = stamp
            record = self.events.get(key)
            if not isinstance(record, Mapping) or record.get("channel") != channel:
                continue
            event = record.get("event")
            if not isinstance(event, Mapping):
                continue
            try:
                self._archive_event(channel, event)
                found = self._received_event(ref, channel, thread, event, token)
            except (AttributeError, TypeError, ValueError, KeyError):
                continue  # a record this receiver never writes (a foreign store): passed
            if found is not None:
                events.append(replace(found, cursor=f"{EVENTS_CURSOR}{stamp}"))
        return with_final_cursor(
            events, f"{EVENTS_CURSOR}{reached}" if reached is not None else None
        )

    def _archive_event(self, channel: str, event: Mapping[str, Any]) -> None:
        """Keep one stored ``message`` event in the archive: a message, an edit or a deletion (nothing when it is off)."""
        archive = self.archive
        if archive is None:
            return
        subtype = event.get("subtype")
        if subtype == "message_deleted":
            previous = event.get("previous_message")
            previous = previous if isinstance(previous, Mapping) else {}
            deleted = str(event.get("deleted_ts") or previous.get("ts") or "")
            archive.append_delete(channel, deleted, previous=previous)
        elif subtype == "message_changed":
            data = event.get("message")
            if isinstance(data, Mapping) and data.get("subtype") in MESSAGE_SUBTYPES:
                at = str(
                    (data.get("edited") or {}).get("ts") or event.get("event_ts") or ""
                )
                archive.append_edit(channel, data, at=at)
        elif subtype in MESSAGE_SUBTYPES:
            archive.append_message(channel, event)

    def _received_event(
        self,
        ref: ConversationRef,
        channel: str,
        thread: str | None,
        event: Mapping[str, Any],
        token: str,
    ) -> Event | None:
        """One stored ``message`` event as listen reports it, or ``None`` when it is not for ``ref``.

        An edit's and a deletion's payload carry what Slack says the message was before
        (``previous_message``), when it says: ``previous_text`` and ``previous_author``
        (the author's Slack user id), so an audit can keep the original wording.
        """
        subtype = event.get("subtype")
        previous = event.get("previous_message")
        before = _previous(previous) if isinstance(previous, Mapping) else {}
        if subtype == "message_deleted":
            previous = previous if isinstance(previous, Mapping) else {}
            deleted = str(event.get("deleted_ts") or previous.get("ts") or "")
            if not deleted or (
                thread and thread not in (deleted, previous.get("thread_ts"))
            ):
                return None
            return Event(
                kind="message.deleted",
                channel=self.name,
                delivery_id=f"{self.name}:{channel}:{deleted}:deleted",
                payload={
                    "message_id": deleted,
                    "conversation": ref.encoded,
                    **before,
                },
            )
        edited = subtype == "message_changed"
        data = event.get("message") if edited else event
        if not isinstance(data, Mapping) or not data.get("ts"):
            return None
        if not edited and subtype not in MESSAGE_SUBTYPES:
            return None  # Slack's own notices
        if edited and data.get("subtype") not in MESSAGE_SUBTYPES:
            return None
        if thread and thread not in (str(data["ts"]), data.get("thread_ts")):
            return None
        if (
            not thread
            and data.get("thread_ts") not in (None, data["ts"])
            and (data.get("subtype") != "thread_broadcast")
        ):
            return None  # a reply inside a thread: its thread's reference reports it
        ts = str(data["ts"])
        edit_ts = (data.get("edited") or {}).get("ts") or event.get("event_ts")
        return Event(
            kind="message.updated" if edited else "message.created",
            channel=self.name,
            delivery_id=(
                f"{self.name}:{channel}:{ts}:edited:{edit_ts}"
                if edited
                else f"{self.name}:{channel}:{ts}"
            ),
            message=self._message(ref, dict(data), token),
            payload=before if edited else {},
        )

    def _window(
        self, channel: str, token: str, params: dict, first: list, data: dict
    ) -> list[dict]:
        """Every page of one window (newest first, as Slack pages), without waiting out a rate limit."""
        found = list(first)
        while data.get("has_more"):
            page_cursor = (data.get("response_metadata") or {}).get("next_cursor")
            if not page_cursor:
                break
            data = self._api(
                "conversations.history", {**params, "cursor": page_cursor}, token=token
            )
            found += list(data.get("messages") or ())
        return found

    # ----------------------------------------------------------------- audience

    def audience(self, ref: ConversationRef, *, draft: Draft | None = None) -> Audience:
        """The two people of a direct message (a ``D…`` id); else the channel's members, never listed (a shared channel reaches other workspaces).

        The other person of a direct message is not looked up: they are listed under the
        conversation's own id, so that a policy sees a reader nobody has identified. A
        direct message with a webhook set for it stays a group: a webhook posts to the
        conversation it was made for, whatever its name here.
        """
        if ref.id == WORKSPACE:
            raise InvalidRef(
                f"{self.name}:* is every conversation, for reading; write to one: {self.name}:<channel>"
            )
        if ref.audience == AUDIENCE_ONE and not self._goes_by_webhook(ref):
            return Audience(
                ref=ref.encoded,
                scope=Scope.NAMED,
                readers=(
                    ChannelIdentity(channel=self.name, native_id=self._where(ref)[0]),
                ),
                complete=False,
                classes=(
                    "the other person of the direct message, whom correspond does not look up",
                ),
                durability=(
                    "copies_pushed",
                    "archived_by_others",
                    "edit_history_visible",
                ),
                # "Add people" can take the history along, to a new group conversation
                widening=("joiners_read_history", "forwarding"),
                evidence=(
                    "a Slack direct message, from its id: two members; the reader listed is the conversation's id, not a person's",
                ),
            )
        return Audience(
            ref=ref.encoded,
            scope=Scope.GROUP,
            complete=False,
            classes=(
                "the members of the channel (anyone in the workspace, for a public channel)",
                "guests and members of other organisations, when the channel is shared (Slack Connect)",
                "apps and integrations installed in the channel",
            ),
            durability=("copies_pushed", "archived_by_others", "edit_history_visible"),
            widening=("joiners_read_history", "forwarding", "visibility_flip"),
            evidence=("a Slack channel's members are not listed by correspond",),
        )

    # ----------------------------------------------------------------- verifying

    def verify(self, headers: Mapping[str, str], body: bytes) -> Authenticity:
        """``crypto`` when ``X-Slack-Signature`` matches the signing secret over a fresh timestamp, ``forged`` otherwise.

        Raises :class:`~correspond.errors.MissingRequirement` when the signing secret is
        unset (a configuration error, never a verdict on the request). Anything that is not
        a well-formed signed request (headers that are not a mapping, a body that is not
        bytes, a timestamp that is not a short run of digits) is graded ``forged``, never
        raised. Replay protection is the five-minute window only: act idempotently on an
        event's id.
        """
        secret = require(self.name, "signing_secret", run=self.run)

        def forged(reason: str) -> Authenticity:
            return Authenticity(grade=Grade.FORGED, evidence={"signature": reason})

        if not isinstance(headers, Mapping):
            return forged("no headers")
        if not isinstance(body, (bytes, bytearray, memoryview)):
            return forged("body is not bytes")
        try:
            lowered = {str(k).lower(): str(v).strip() for k, v in headers.items()}
        except Exception:  # a hostile mapping or value: never a valid request
            return forged("no headers")
        stamp = lowered.get("x-slack-request-timestamp", "")
        received = lowered.get("x-slack-signature", "")
        if not (
            stamp.isascii() and stamp.isdigit() and len(stamp) <= TIMESTAMP_MAX_DIGITS
        ):
            return forged("no timestamp")
        if not received:
            return forged("missing")
        base = b"v0:" + stamp.encode() + b":" + bytes(body)
        expected = "v0=" + hmac.new(secret.encode(), base, hashlib.sha256).hexdigest()
        if not (received.isascii() and hmac.compare_digest(received, expected)):
            return forged("mismatch")
        # Checked after the signature, so a stale verdict is never given to a forgery.
        if abs(self.clock() - int(stamp)) > SIGNATURE_MAX_AGE_S:
            return forged("stale (a replay?)")
        return Authenticity(grade=Grade.CRYPTO, evidence={"signature": "valid"})

    # ------------------------------------------------------------------ writing

    def _webhook(self, name: str) -> str | None:
        if self.name != NAME:  # webhooks are named per channel of the slack channel only
            return None
        url = os.environ.get(webhook_env(name), "").strip()
        if not url:
            url = (self._keychain or _settings.keychain_get)(
                webhook_keychain_service(name)
            ).strip()
        if url and not WEBHOOK_RE.match(url):
            raise ChannelError(
                f"the webhook for slack:{name} is not a Slack incoming webhook (https://hooks.slack.com/ then its path)",
                kind="validation",
            )
        return url or None

    def _goes_by_webhook(self, ref: ConversationRef) -> bool:
        """Whether a message there may go through a webhook, as :meth:`send` decides: one in the environment, or one in the Keychain when there is no token."""
        name = self._where(ref)[0]
        if os.environ.get(webhook_env(name), "").strip():
            return True
        if self._token(dry_run=True) or self._token():
            return False
        try:
            return self._webhook(name) is not None
        except ChannelError:  # one is there, and it is not one
            return True

    def send(
        self, ref: ConversationRef, draft: Draft, *, dry_run: bool = False
    ) -> SendResult:
        """Render ``draft`` as mrkdwn, then post it with the token (``chat.postMessage``), else through the channel's webhook.

        ``draft.reply_to`` (a message's ``ts``) posts in that thread with a token; through a
        webhook, which cannot thread, it renders in a dry run for the operator to paste.
        """
        if ref.id == WORKSPACE:
            raise InvalidRef(
                f"{self.name}:* is every conversation, for reading; write to one: {self.name}:<channel>"
            )
        if draft.notify:
            raise NotSupported(
                "notify",
                self.name,
                alternatives=("the text cannot mention anyone; name them in it",),
            )
        name, thread = self._where(ref)
        if thread and draft.reply_to and draft.reply_to != thread:
            raise ChannelError(
                f"slack:{ref.id} names thread {thread}; reply_to {draft.reply_to!r} names another (leave it out, or send to the channel)",
                kind="validation",
            )
        if thread:
            draft = replace(draft, reply_to=thread)
        if draft.reply_to and not TS_RE.match(draft.reply_to):
            raise ChannelError(
                f"reply_to is a Slack message ts such as 1700000000.000100, not {draft.reply_to!r}",
                kind="validation",
            )
        if len(draft.text) > MAX_TEXT_CHARS:
            raise ChannelError(
                f"the text is {len(draft.text)} characters; Slack keeps {MAX_TEXT_CHARS}",
                kind="validation",
            )
        body = to_mrkdwn(draft.text)
        text = (
            f"*{to_mrkdwn(' '.join(draft.title.split()))}*\n{body}"
            if draft.title
            else body
        )
        if len(text) > MAX_TEXT_CHARS:
            raise ChannelError(
                f"the rendered text is {len(text)} characters; Slack keeps {MAX_TEXT_CHARS}",
                kind="validation",
            )
        token = self._token(dry_run=dry_run)
        webhook_set = bool(os.environ.get(webhook_env(name), "").strip())
        # A channel's own webhook is the operator's explicit choice for it, a reply excepted.
        via_webhook = webhook_set and not draft.reply_to
        plan: dict[str, Any] = {
            "action": (
                "post through the channel's incoming webhook"
                if via_webhook
                else (
                    "post with the token (chat.postMessage)"
                    if token
                    else "post with the token if one is found when sending, else through the channel's incoming webhook"
                )
            ),
            "channel": name,
            "format": "mrkdwn",
            "text": text,
            "characters": len(text),
            "max_characters": MAX_TEXT_CHARS,
        }
        if token and not via_webhook:
            plan["posts_as"] = _posts_as(token)
        if draft.reply_to:
            plan["in_thread_of" if token else "paste_in_thread_of"] = draft.reply_to
        if not token and not webhook_set:
            plan["looked_up_when_sending"] = [
                f"{info(self.name).setting('token').env} (or the Keychain)",
                f"{webhook_env(name)} (or the Keychain item {webhook_keychain_service(name)})",
            ]
        if dry_run:
            return SendResult(
                ok=True,
                channel=self.name,
                conversation=ref.encoded,
                dry_run=True,
                plan=plan,
            )
        if via_webhook:
            return self._post_webhook(ref, text, plan)
        if token is None and not draft.reply_to and self._webhook(name):
            return self._post_webhook(ref, text, plan)
        if token:
            return self._post(ref, text, draft.reply_to, token, plan)
        if draft.reply_to:
            raise NotSupported(
                "reply",
                self.name,
                alternatives=(
                    "a webhook cannot thread: set a token, or paste the dry run's text in the thread",
                ),
            )
        return self._post_webhook(ref, text, plan)

    def _post(
        self,
        ref: ConversationRef,
        text: str,
        thread: str | None,
        token: str,
        plan: dict,
    ) -> SendResult:
        with nothing_posted_yet():  # a named channel is looked up first
            channel = self._channel_id(ref, token)
        data = self._api(
            "chat.postMessage",
            {
                "channel": channel,
                "text": text,
                "thread_ts": thread,
                "unfurl_links": "false",
            },
            token=token,
        )
        posted = data.get("message") or {}
        return SendResult(
            ok=True,
            channel=self.name,
            conversation=ref.encoded,
            message_id=str(data.get("ts") or posted.get("ts") or "") or None,
            account=self._account(token),
            plan={**plan, "channel_id": channel},
        )

    def _own_ids(self, token: str) -> frozenset[str]:
        """The user and bot ids this token posts under (asked once, ``auth.test``).

        Raises when Slack could not answer, and the next call asks again: a reading that took
        that for "not mine" would give the account's own messages as somebody else's.
        """
        self._ask_account(token)
        return self._workspace(token).own_ids

    def _account(self, token: str) -> Account | None:
        """:meth:`_ask_account`, or ``None`` when Slack would not say, then not asked for a while: a write that went out stands."""
        workspace = self._workspace(token)
        if workspace.account is None and self.clock() < workspace.account_refused_until:
            return None
        try:
            return self._ask_account(token)
        except ChannelError:
            workspace.account_refused_until = self.clock() + USER_RETRY_S
            return None

    def _ask_account(self, token: str) -> Account:
        """Whose name the token posts under, asked of Slack once (``auth.test``): a bot or a person."""
        workspace = self._workspace(token)
        if workspace.account is None:
            try:
                data = self._api("auth.test", {}, token=token)
                if not (data.get("user_id") or data.get("bot_id")):
                    raise ChannelError("Slack named no user", kind="unavailable")
            except ChannelError as error:
                raise unknown_account(error) from error
            workspace.team_url = str(data.get("url") or "") or None
            workspace.team_ids = frozenset(
                str(data[key]) for key in ("team_id", "enterprise_id") if data.get(key)
            )
            workspace.own_ids = frozenset(
                str(data[key]) for key in ("user_id", "bot_id") if data.get(key)
            )
            workspace.account = Account(
                channel=self.name,
                id=str(data.get("user_id") or data.get("bot_id") or ""),
                acts_as="bot" if data.get("bot_id") else "user",
            )
        return workspace.account

    def _post_webhook(self, ref: ConversationRef, text: str, plan: dict) -> SendResult:
        url = self._webhook(self._where(ref)[0])
        if url is None:
            raise MissingRequirement(
                self.name,
                f"no Slack token and no incoming webhook for slack:{self._where(ref)[0]}",
                fix=(
                    f"set {info(self.name).setting('token').env}, or create an incoming webhook for the channel (Slack app settings, "
                    f"Incoming Webhooks) and set {webhook_env(self._where(ref)[0])} or the Keychain item "
                    f"{webhook_keychain_service(self._where(ref)[0])}; without either, a dry run gives the text to paste"
                ),
                kind="validation",
            )
        try:
            reply = self.http(
                "POST",
                url,
                headers={"Content-Type": "application/json"},
                body=json.dumps({"text": text}).encode("utf-8"),
            )
        except ChannelError as error:  # the transport's message names only the host
            raise ChannelError(
                f"could not post to slack:{self._where(ref)[0]}: {error}",
                kind=error.kind,
                retryable=error.retryable,
            ) from None
        if reply.status != 200:
            answer = reply.body.decode("utf-8", "replace").strip()[:200]
            kind = _WEBHOOK_ERRORS.get(
                reply.status, "unavailable" if reply.status >= 500 else "validation"
            )
            raise ChannelError(
                f"Slack refused the post to slack:{self._where(ref)[0]} ({reply.status}: {answer or 'no reason given'})",
                kind=kind,
                retryable=kind == "rate_limited" or reply.status >= 500,
            )
        return SendResult(
            ok=True,
            channel=self.name,
            conversation=ref.encoded,
            plan={**plan, "via": "webhook"},
        )
