"""Gmail over its own API, read only: a mailbox read with a key that cannot send, delete or mark anything.

The ``email`` channel reads Gmail too, over IMAP; but Google's IMAP takes only the full-mail
scope, so whatever holds that login can also send and delete. This channel asks for
``gmail.readonly`` and nothing else. It reads and listens; it never writes. Several
mailboxes are several accounts: ``[accounts.<name>]`` with ``channel = "gmail"``.

References:

- ``gmail:``: the whole mailbox, whatever its label (archived mail and your own sent mail
  included; spam, trash and drafts are not).
- ``gmail:<address>``: every message that address is in, both ways: what it sent, and what was
  sent to it (To or Cc).
- ``?q=<search>`` after either narrows it with Gmail's own search syntax, ``+`` for a space (a
  plus sign is ``%2B``): ``gmail:?q=category:primary+-from:me``, ``gmail:?q=label:clients``,
  ``gmail:?q=in:spam``. On a command line, quote a reference with ``?``.

A message is parsed as the ``email`` channel parses it (same ids, threading headers, body and
attachments), so a reader need not care which of the two it came through. ``native`` adds
Gmail's own ``labels``, ``thread_id`` and ``gmail_id``. The topmost ``Authentication-Results``
header of a message Gmail received is Google's, so a sender whose domain passes DMARC is
graded ``domain``. A message put in the mailbox another way (copied in over IMAP, or migrated)
carries whatever header it came with: for a mailbox filled like that, set
``trusted_authserv_ids`` to ``none``, and no sender is graded ``domain``.

``listen`` asks for the mail received since the last look, going back
:data:`OVERLAP_S` more seconds and skipping what it already delivered, by the time Google
received each message (never the sender's date). A search whose answer changes later
(``is:starred``, a label added by hand) misses mail that comes to match after that.

>>> Gmail().parse_ref("Ada@Example.org").encoded
'gmail:ada@example.org'
>>> Gmail().parse_ref("?q=label:clients  is:unread").encoded
'gmail:?q=label:clients+is:unread'
"""

from __future__ import annotations

import base64
import binascii
import json
import re
import subprocess
import time
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from typing import Any
from urllib.parse import quote, unquote, urlencode

from correspond.channels._google import RATE_WAIT_S, refusal
from correspond.channels._http import classify, urllib_http
from correspond.channels._oauth import OAuthClient, TokenSource
from correspond.channels.mail import ADDRESS_RE, _csv, parse_message
from correspond.errors import ChannelError, InvalidRef
from correspond.listening import built
from correspond.model import (
    Audience,
    Capabilities,
    ConversationRef,
    Event,
    Grade,
    HistoryDepth,
    Message,
    Support,
)
from correspond.ops import window, with_final_cursor
from correspond.registry import require, value

__all__ = ["Gmail", "READONLY_SCOPE"]

NAME = "gmail"
API = "https://gmail.googleapis.com/gmail/v1/users/me"
#: Reads messages, labels and settings; cannot send, change or delete.
READONLY_SCOPE = "https://www.googleapis.com/auth/gmail.readonly"
#: The characters a search keeps unescaped in a canonical reference; a space is written ``+``.
_QUERY_SAFE = ':/[]._-@!$()*,;"<>{}|~^='
_ADDRESS_SAFE = "!#$*+-/=^_`{|}~.@"
#: What Gmail leaves out unless told otherwise, and the words that ask for it.
HIDDEN = ("spam", "trash")
_HIDDEN_RE = re.compile(r"(?:in|label|is):(spam|trash|anywhere)", re.I)
_TERM_RE = re.compile(r'"[^"]*"|-?[({]|[)}]|[^\s(){}"]+')
#: Always left out: a draft is nobody's message yet.
_NOT_DRAFTS = "-in:drafts"
DEFAULT_READ_LIMIT = 50
PAGE_SIZE = 500
#: Pages of ids one look follows before it refuses, rather than answer with part.
MAX_PAGES = 40
LOOKBACK_S = 24 * 3600
#: How far before the last message a resumed listen looks again: mail Google files a little late is not lost.
OVERLAP_S = 600
#: The ``trusted_authserv_ids`` that trusts no server (never a server's name: it could be forged).
TRUST_NOBODY = "none"
#: Delivered ids are remembered this much longer than they can be listed again.
MEMORY_MARGIN_S = 60
HTTP_TIMEOUT_S = 60
#: The waits, in turn, while Gmail says its quota per minute is used up; after the last, the error is raised.
RATE_WAITS_S = (5.0, 20.0, 45.0)
#: What one read or listen may wait in all: whoever asked, and whatever is polled next, waits too.
MAX_WAIT_S = 180.0


@dataclass(frozen=True)
class _Scope:
    """What a reference selects: an address (or none, the mailbox) and a search."""

    address: str = ""
    q: str = ""

    @property
    def encoded(self) -> str:
        query = quote(self.q, safe=_QUERY_SAFE).replace("%20", "+")
        return quote(self.address, safe=_ADDRESS_SAFE) + (f"?q={query}" if query else "")

    def search(self, after: int | None = None) -> str:
        """The Gmail search: the person's in brackets, so an ``OR`` in it cannot escape the rest."""
        parts = [f"({self.q})"] if self.q else []
        if self.address:
            parts.append(
                f'{{from:"{self.address}" to:"{self.address}" cc:"{self.address}"}}'
            )
        if after is not None:
            parts.append(f"after:{after}")
        asked = _hidden_asked(self.q)
        if asked:  # Gmail opens both at once: close the one nobody asked for
            parts += [f"-in:{name}" for name in HIDDEN if name not in asked]
        return " ".join([*parts, _NOT_DRAFTS])

    def keeps(self, message: Message) -> bool:
        """Whether the message is with the address exactly (Gmail matches parts of one, and its aliases)."""
        if not self.address:
            return True
        people = (message.author.native_id, *message.native["to"], *message.native["cc"])
        return self.address in {p.lower() for p in people}


def _scope(id: str) -> _Scope:
    raw_address, _, query = (id or "").partition("?")
    fields = {}
    try:
        address = unquote(raw_address, errors="strict").strip().lower()
        for item in query.split("&") if query else ():
            key, equals, raw = item.partition("=")
            if key != "q" or not equals or key in fields:
                raise InvalidRef(
                    f"a gmail reference takes one ?q=<search>, not {item!r} (in gmail:{id})"
                )
            fields[key] = " ".join(
                unquote(raw.replace("+", " "), errors="strict").split()
            )
    except UnicodeDecodeError:
        raise InvalidRef(f"gmail:{id} has a %-escape that is not UTF-8") from None
    if address and not ADDRESS_RE.match(address):
        raise InvalidRef(
            f"gmail references are gmail: (the mailbox), gmail:<address> or gmail:?q=<search>, not gmail:{id}"
        )
    q = fields.get("q", "")
    if "q" in fields and (not q or any(ord(c) < 0x20 or c == "\x7f" for c in q)):
        raise InvalidRef(f"q is empty or holds a control character in gmail:{id}")
    if not _balanced(q):
        raise InvalidRef(f"the search in gmail:{id} has unbalanced brackets or quotes")
    return _Scope(address=address, q=q)


def _balanced(q: str) -> bool:
    """Whether brackets and quotes close, so that wrapping the search in brackets keeps its meaning.

    >>> _balanced('(a OR b) "c ) d"'), _balanced("a) OR (b"), _balanced('"a')
    (True, False, False)
    """
    closing, stack, quoted = {"(": ")", "{": "}"}, [], False
    for char in q:
        if char == '"':
            quoted = not quoted
        elif quoted:
            continue
        elif char in closing:
            stack.append(closing[char])
        elif char in ")}" and (not stack or stack.pop() != char):
            return False
    return not stack and not quoted


def _hidden_asked(q: str) -> set[str]:
    """Which of :data:`HIDDEN` a search asks for: a quoted word or an excluded term asks for nothing.

    >>> sorted(_hidden_asked("in:anywhere a")), _hidden_asked("from:ada -in:trash")
    (['spam', 'trash'], set())
    >>> _hidden_asked('"in:spam" -(in:trash OR a)'), _hidden_asked("(in:spam OR a)")
    (set(), {'spam'})
    """
    asked: set[str] = set()
    excluded = [False]
    for term in _TERM_RE.findall(q):
        if term[-1] in "({":
            excluded.append(excluded[-1] or term.startswith("-"))
        elif term in ")}":
            excluded.pop()
        elif not excluded[-1] and (match := _HIDDEN_RE.fullmatch(term)):
            name = match[1].lower()
            asked |= set(HIDDEN) if name == "anywhere" else {name}
    return asked


@dataclass(frozen=True)
class _Cursor:
    """Where a listen is: never before ``floor`` (its first look), up to ``until``, and what it delivered lately."""

    floor: int
    until: int
    seen: Mapping[str, int]

    @classmethod
    def decode(cls, text: str | None) -> _Cursor | None:
        """The cursor, or ``None`` when ``text`` is not one of ours."""
        try:
            data = json.loads(text or "null")
            seen = {str(k): int(v) for k, v in data["seen"].items()}
            return cls(int(data["from"]), int(data["t"]), seen)
        except (ValueError, TypeError, KeyError, AttributeError):
            return None

    @property
    def start(self) -> int:
        """The earliest a message may have been received to be new."""
        return max(self.floor, self.until - OVERLAP_S)

    def after(self, id: str, received: int, now: int) -> _Cursor:
        """The cursor once ``id`` is dealt with; a date in the future never moves it past ``now``."""
        until = max(self.until, min(received, now))
        return _Cursor(self.floor, until, {**self.seen, id: received})

    def encode(self) -> str:
        oldest = self.start - MEMORY_MARGIN_S
        seen = {k: v for k, v in self.seen.items() if v >= oldest}
        data = {"from": self.floor, "t": self.until, "seen": seen}
        return json.dumps(data, separators=(",", ":"), sort_keys=True)


class Gmail:
    """A Gmail mailbox over the Gmail API, read only."""

    def __init__(
        self,
        *,
        name: str = NAME,
        http: Callable[..., Any] = urllib_http,
        run: Callable[..., Any] = subprocess.run,
        clock: Callable[[], float] = time.time,
        tokens: Any = None,
        sleep: Callable[[float], Any] = time.sleep,
        max_wait_s: float = MAX_WAIT_S,
    ):
        """``max_wait_s``: how long one read or listen may wait, in all, for a quota per minute (0: not at all)."""
        self.name = name  # another name is an account: a second mailbox's settings
        self.http, self.run, self.clock = http, run, clock
        self._tokens, self.sleep = tokens, sleep
        self.max_wait_s = self._wait_left = max_wait_s

    # ----------------------------------------------------------------- plumbing

    def _access_token(self) -> str:
        if self._tokens is None:
            client = OAuthClient.load(require(self.name, "oauth_client", run=self.run))
            refresh = require(self.name, "refresh_token", run=self.run)
            self._tokens = TokenSource(client, refresh, http=self.http, clock=self.clock)
        return self._tokens.access_token()

    def _get(self, path: str, query: Mapping[str, Any]) -> Mapping[str, Any]:
        """One API read, waiting out a quota per minute; a failure names the call, never the token or the search."""
        for wait in RATE_WAITS_S:
            try:
                return self._get_once(path, query)
            except ChannelError as error:
                # A long read would lose every message it already has.
                asked = error.retry_after or 0
                if (
                    error.kind != "rate_limited"
                    or asked > RATE_WAIT_S
                    or wait > self._wait_left
                ):
                    raise
            self._wait_left -= wait
            self.sleep(wait)
        return self._get_once(path, query)

    def _get_once(self, path: str, query: Mapping[str, Any]) -> Mapping[str, Any]:
        what = path.partition("/")[0]
        response = self.http(
            "GET",
            f"{API}/{path}?{urlencode(query)}",
            headers={"Authorization": f"Bearer {self._access_token()}"},
            timeout=HTTP_TIMEOUT_S,
        )
        if response.status >= 400:
            answer = response.json()
            known = refusal(
                answer.get("error") if isinstance(answer, Mapping) else None,
                api="Gmail",
                scope="gmail.readonly",
                headers=response.headers,
            )
            if known is not None:
                raise known
            raise classify(
                response.status,
                f"Gmail refused to read {what} ({response.status})",
                response.headers,
            )
        answer = response.json()
        if not isinstance(answer, Mapping):
            raise ChannelError(
                f"Gmail answered {what} with something other than an object",
                kind="unavailable",
            )
        return answer

    def _ids(self, scope: _Scope, after: int | None) -> Iterator[str]:
        """The ids the scope matches, newest first."""
        query: dict[str, Any] = {"q": scope.search(after), "maxResults": PAGE_SIZE}
        if _hidden_asked(scope.q):
            query["includeSpamTrash"] = "true"
        for _ in range(MAX_PAGES):
            page = self._get("messages", query)
            yield from (str(m["id"]) for m in page.get("messages") or ())
            if not page.get("nextPageToken"):
                return
            query["pageToken"] = page["nextPageToken"]
        raise ChannelError(
            f"more than {MAX_PAGES * PAGE_SIZE} messages match: narrow the search or the period",
            kind="validation",
        )

    def _trusted(self) -> set[str]:
        """The servers whose verdict on a sender counts; none at all when the setting says ``none``."""
        names = {n.lower() for n in _csv(value(self.name, "trusted_authserv_ids"))}
        return set() if TRUST_NOBODY in names else names

    def _fetch(self, id: str, format: str) -> tuple[Mapping[str, Any], int] | None:
        """``(the API's message, received at)``, or ``None`` when it was deleted since it was listed."""
        try:
            data = self._get(f"messages/{quote(id, safe='')}", {"format": format})
        except ChannelError as error:
            if error.kind == "not_found":
                return None
            raise
        try:
            return data, int(data["internalDate"]) // 1000
        except (KeyError, ValueError):
            raise ChannelError(
                "Gmail returned a message without its date", kind="unavailable"
            ) from None

    def _oldest(self, ids: list[str], count: int) -> list[str]:
        """The ``count`` ids received first: asked of Gmail, which promises no order for its list."""
        dated = [(got[1], id) for id in ids if (got := self._fetch(id, "minimal"))]
        return [id for _, id in sorted(dated, key=lambda pair: pair[0])[:count]]

    def _message(self, id: str) -> tuple[Message, int] | None:
        """``(message, received at)``, or ``None`` when it was deleted since it was listed."""
        fetched = self._fetch(id, "raw")
        if fetched is None:
            return None
        data, received = fetched
        try:
            raw = base64.urlsafe_b64decode(str(data["raw"]) + "==")
        except (KeyError, ValueError, binascii.Error):
            raise ChannelError(
                "Gmail returned a message without its content", kind="unavailable"
            ) from None
        labels = [str(label) for label in data.get("labelIds") or ()]
        message = parse_message(
            raw,
            channel=self.name,
            parse_ref=self.parse_ref,
            user="",
            trusted=self._trusted(),
            fallback_id=f"<gmail-{id}@correspond.invalid>",
            attachment_prefix=f"gmail:{id}",
            is_self="SENT" in labels,  # Gmail knows; a From header can be forged
            native={
                "gmail_id": id,
                "thread_id": str(data.get("threadId") or ""),
                "labels": labels,
            },
        )
        if message.sent_at.timestamp() == 0:  # no usable Date: Google's is the next best
            at = datetime.fromtimestamp(received, tz=timezone.utc)
            message = replace(message, sent_at=at)
        return message, received

    # --------------------------------------------------------------------- shape

    @property
    def capabilities(self) -> Capabilities:
        """Read and listen; nothing is ever written."""
        return Capabilities(
            channel=self.name,
            read=Support.FULL,
            listen=Support.FULL,
            listen_modes=built(NAME),
            audience=Support.PARTIAL,
            history_depth=HistoryDepth.FULL,
            grades=(Grade.DOMAIN, Grade.CLAIMED),
            native_fields=(
                "subject",
                "to",
                "cc",
                "labels",
                "thread_id",
                "gmail_id",
                "references",
                "html",
                "inline_images",
                "list_id",
                "list_unsubscribe",
                "list_post",
            ),
            notes=(
                "read only: it asks for the gmail.readonly scope, which cannot send, mark, move or delete; to write, use the email channel",
                "gmail: is the whole mailbox, archived and sent mail included, never spam, trash or drafts (?q=in:spam reads spam)",
                "gmail:<address> is every message that address is in, both ways; the address is checked exactly, in From, To and Cc",
                "?q=<search> is Gmail's search syntax, + for a space; quote the reference on a command line",
                "listen goes by when Google received a message, not by the sender's date; a search whose answer changes later (is:starred, a label added by hand) misses mail that comes to match afterwards",
                "a mailbox that another one forwards to holds the same message twice across the two accounts, under one Message-ID",
            ),
        )

    def parse_ref(self, id: str) -> ConversationRef:
        """``""`` for the mailbox, or an address; either may add ``?q=<search>``."""
        scope = _scope(id)
        if not scope.address:
            return ConversationRef(channel=self.name, id=scope.encoded, kind="folder")
        return ConversationRef(
            channel=self.name,
            id=scope.encoded,
            kind="address",
            parent=ConversationRef(channel=self.name, id="", kind="folder"),
        )

    def audience(self, ref: ConversationRef, *, draft: Any = None) -> Audience:
        """Unknown: nothing is sent from here, so nobody can be named as its reader."""
        return Audience.unknown(
            ref.encoded,
            "gmail is read only: who read a message is in its To and Cc; to write, use the email channel",
        )

    # ------------------------------------------------------------------- reading

    def read(
        self,
        ref: ConversationRef,
        *,
        since: datetime | None = None,
        limit: int | None = None,
    ) -> list[Message]:
        """The reference's messages, oldest first: the last ``limit`` (50 unless said)."""
        self._wait_left = self.max_wait_s
        scope = _scope(ref.id)
        after = int(since.timestamp()) - 1 if since is not None else None
        wanted, kept = limit or DEFAULT_READ_LIMIT, []
        for id in self._ids(scope, after):
            found = self._message(id)
            if not found or (since is not None and found[0].sent_at < since):
                continue  # dated before `since` by its sender, though it arrived later
            if scope.keeps(found[0]):
                kept.append(found[0])
                if len(kept) >= wanted:
                    break
        return window(kept, since=since, limit=limit)

    def poll(
        self, ref: ConversationRef, *, cursor: str | None = None, limit: int | None = None
    ) -> Iterator[Event]:
        """Mail received since ``cursor``; a first poll looks back a day."""
        self._wait_left = self.max_wait_s
        scope, now = _scope(ref.id), int(self.clock())
        at = _Cursor.decode(cursor) or _Cursor(now - LOOKBACK_S, now - LOOKBACK_S, {})
        start = at.start
        fresh = [id for id in self._ids(scope, start - 1) if id not in at.seen]
        if limit and len(fresh) > limit:
            fresh = self._oldest(fresh, limit)
        found = [(id, *got) for id in fresh if (got := self._message(id))]
        found.sort(key=lambda item: item[2])
        events = []
        for id, message, received in found:
            at = at.after(id, received, now)
            if received >= start and scope.keeps(message):
                events.append(
                    Event(
                        kind="message.created",
                        channel=self.name,
                        delivery_id=f"{self.name}:{id}",
                        cursor=at.encode(),
                        message=message,
                        payload={"gmail_id": id, "labels": message.native["labels"]},
                    )
                )
        return with_final_cursor(events, at.encode())
