"""WhatsApp, live and read only, as a linked device, through wacli: a separate program, linked to the phone as a device, that keeps the chats in its own local store.

correspond never speaks WhatsApp's protocol and adds no dependency: it runs the ``wacli``
command (https://github.com/openclaw/wacli, MIT, built on whatsmeow) through the ``run=``
seam, always with ``--read-only --json`` except for the one-shot ``sync`` that brings
wacli's store up to date. Nothing is ever sent, deleted, backfilled or downloaded.

The channel is ``whatsapp-linked`` (the platform and how it is reached, so another
program behind the same seam keeps every stored reference). References:
``whatsapp-linked:*`` is every chat; ``whatsapp-linked:<jid>`` is one (``<number>@s.whatsapp.net``
for a person, ``<id>@g.us`` for a group).

A poll is cheap when nothing happened: after the sync, it reads wacli's change journal
(``messages changes --since <checkpoint>``, local, no network), and fetches message
content only for chats the journal names. The cursor is wacli's checkpoint.

Using an unofficial client is against WhatsApp's terms of service (no reverse
engineering), read-only use included; the account can be disabled. The operator decides.
"""

from __future__ import annotations

import json
import re
import subprocess
import time
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from typing import Any

from correspond.errors import ChannelError, InvalidRef, MissingRequirement
from correspond import conversation_audience
from correspond.listening import built
from correspond.model import (
    Attachment,
    Audience,
    Authenticity,
    Capabilities,
    ChannelIdentity,
    ConversationRef,
    Event,
    Grade,
    HistoryDepth,
    Message,
    Scope,
    Support,
    parse_time,
)
from correspond.ops import window, with_final_cursor
from correspond.registry import value

__all__ = ["WhatsAppLinked"]

NAME = "whatsapp-linked"
#: Every chat the linked account has.
ALL_CHATS = "*"
JID_RE = re.compile(
    r"^[0-9A-Za-z._:-]{1,64}@(s\.whatsapp\.net|g\.us|lid|broadcast|newsletter)$"
)
#: Messages per page of ``messages list``, and pages one read or poll walks at most.
PAGE = 200
MAX_PAGES = 25
#: Change records per page of ``messages changes``.
CHANGES_PAGE = 1000
#: How far back a first poll reads.
LISTEN_LOOKBACK = timedelta(days=1)
#: How long one wacli command may take; sync waits for its idle exit first.
TIMEOUT_S = 300
#: A sync this recent is not run again by the same adapter (several subscriptions, one sync).
SYNC_REUSE_S = 300
#: What wacli's error text says when the link is gone.
_AUTH_WORDS = (
    "not authenticated",
    "logged out",
    "logged_out",
    "not paired",
    "wacli auth",
)
#: Above this many changed messages in one chat, a poll lists the chat instead of showing each.
SHOW_AT_MOST = 20

_PLATFORM = Authenticity(
    grade=Grade.PLATFORM,
    evidence={"source": "wacli: WhatsApp, as delivered to a linked device"},
)


def _flag(text: str | None) -> bool:
    return str(text or "").strip().lower() in ("1", "true", "yes", "on")


class WhatsAppLinked:
    """WhatsApp chats read through the ``wacli`` command; nothing is sent."""

    name = NAME

    def __init__(
        self,
        *,
        run: Callable[..., Any] = subprocess.run,
        clock: Callable[[], float] = time.time,
        name: str = NAME,
    ):
        self.name, self.run, self.clock = name, run, clock
        self._synced_at: float | None = None

    @property
    def capabilities(self) -> Capabilities:
        """Read and poll what the linked device received; no writes."""
        return Capabilities(
            channel=self.name,
            read=Support.PARTIAL,
            listen=Support.PARTIAL,
            audience=Support.PARTIAL,
            history_depth=HistoryDepth.SINCE_LINK,
            listen_modes=built("whatsapp-linked"),
            grades=(Grade.PLATFORM,),
            native_fields=("chat_name", "from_me", "media_type", "forwarded", "revoked"),
            notes=(
                "needs wacli installed and linked to the phone (wacli auth): a linked device sees what arrives after linking, plus the history the phone sends at link time (about three months, best effort); import older chats from their exports (the whatsapp channel)",
                "the phone must open WhatsApp at least every 14 days, or WhatsApp logs linked devices out; a logged-out link fails as auth",
                "each read or poll first runs `wacli sync --once --presence-mode quiet` (setting sync = false skips it, for a wacli sync --follow kept running elsewhere); a quiet poll then reads wacli's local change journal and makes no further request",
                "wacli is always run with --read-only --json, except that sync; nothing is sent, deleted, downloaded or backfilled",
                "an unofficial client is against WhatsApp's terms of service (no reverse engineering), read-only use included; the account can be disabled",
            ),
        )

    def parse_ref(self, id: str) -> ConversationRef:
        """``*`` for every chat, or a chat's JID."""
        text = (id or "").strip()
        if text == ALL_CHATS:
            return ConversationRef(channel=self.name, id=ALL_CHATS, kind="account")
        if not JID_RE.match(text):
            raise InvalidRef(
                f"{self.name}:{id}",
                f"a WhatsApp chat through wacli is {self.name}:* (every chat) or {self.name}:<jid>, such as {self.name}:15550000000@s.whatsapp.net or {self.name}:<id>@g.us",
            )
        kind = "group" if text.endswith("@g.us") else "chat"
        return ConversationRef(
            channel=self.name,
            id=text,
            kind=kind,
            audience=conversation_audience.whatsapp(text),
        )

    def audience(self, ref: ConversationRef, *, draft: Any = None) -> Audience:
        """Who reads a chat, from its kind alone: a person's chat is named, a group's a group."""
        group = ref.kind != "chat"
        return Audience(
            ref=ref.encoded,
            scope=Scope.GROUP if group else Scope.NAMED,
            readers=(),
            external=True,
            durability=("copies_pushed",),
            widening=("forwarding",) + (("joiners_read_history",) if group else ()),
            evidence=(
                f"{ref.encoded}: {'a group, or every chat' if group else 'one person'}, from the reference; members are not listed",
            ),
        )

    # ------------------------------------------------------------------ plumbing

    def _setting(self, key: str) -> str | None:
        return value(self.name, key, run=self.run, keychain=False)

    def _command(self, *args: str, read_only: bool = True) -> list[str]:
        command = [self._setting("binary") or "wacli"]
        account = self._setting("account")
        if account:
            command += ["--account", account]
        if read_only:
            command += ["--read-only", "--json"]
        return command + list(args)

    def _call(self, *args: str) -> dict:
        """One read-only wacli command; its ``data``, or its error as correspond's kinds."""
        command = self._command(*args)
        try:
            done = self.run(
                command, capture_output=True, text=True, timeout=TIMEOUT_S, check=False
            )
        except FileNotFoundError:
            raise MissingRequirement(
                self.name,
                f"{command[0]} is not installed",
                fix="install wacli (brew install openclaw/tap/wacli), then link it to the phone: wacli auth",
            ) from None
        except subprocess.TimeoutExpired:
            raise ChannelError(
                f"wacli {args[0]} ran past {TIMEOUT_S}s", kind="network", retryable=True
            ) from None
        try:
            envelope = json.loads(done.stdout or "{}")
        except json.JSONDecodeError:
            envelope = {}
        if done.returncode == 0 and envelope.get("success", True) and "data" in envelope:
            return envelope["data"] or {}
        error = (
            envelope.get("error")
            or (done.stderr or "").strip()
            or f"exit {done.returncode}"
        )
        message = error.get("message") if isinstance(error, dict) else str(error)
        kind = (
            "auth"
            if any(w in str(message).lower() for w in _AUTH_WORDS)
            else "unavailable"
        )
        raise ChannelError(
            f"wacli {' '.join(args[:2])}: {message}",
            kind=kind,
            retryable=kind != "auth",
        )

    def _sync(self) -> None:
        """``wacli sync --once``, unless switched off or run by this adapter a moment ago."""
        if not _flag(self._setting("sync") or "true"):
            return
        now = self.clock()
        if self._synced_at is not None and now - self._synced_at < SYNC_REUSE_S:
            return
        command = self._command(
            "sync",
            "--once",
            "--presence-mode",
            "quiet",
            "--idle-exit",
            self._setting("idle_exit") or "30s",
            read_only=False,
        )
        try:
            done = self.run(
                command, capture_output=True, text=True, timeout=TIMEOUT_S, check=False
            )
        except FileNotFoundError:
            raise MissingRequirement(
                self.name,
                f"{command[0]} is not installed",
                fix="install wacli (brew install openclaw/tap/wacli), then link it to the phone: wacli auth",
            ) from None
        except subprocess.TimeoutExpired:
            raise ChannelError(
                f"wacli sync ran past {TIMEOUT_S}s", kind="network", retryable=True
            ) from None
        said = f"{done.stdout or ''}\n{done.stderr or ''}".lower()
        if "logged_out" in said or "logged out" in said or "not authenticated" in said:
            raise ChannelError(
                "wacli is no longer linked to the phone: run wacli auth again (and open WhatsApp on the phone at least every 14 days)",
                kind="auth",
            )
        if done.returncode != 0:
            tail = (done.stderr or "").strip().splitlines()[-1:] or [
                f"exit {done.returncode}"
            ]
            raise ChannelError(
                f"wacli sync: {tail[0]}", kind="unavailable", retryable=True
            )
        self._synced_at = now

    def _message(self, row: dict) -> Message:
        chat = str(row.get("ChatJID") or "")
        kind = "group" if chat.endswith("@g.us") else "chat"
        conversation = ConversationRef(
            channel=self.name,
            id=chat,
            kind=kind,
            audience=conversation_audience.whatsapp(chat),
        )
        media = row.get("MediaType") or None
        text = row.get("Text") or row.get("DisplayText") or row.get("MediaCaption") or ""
        return Message(
            id=str(row.get("MsgID") or ""),
            conversation=conversation,
            author=ChannelIdentity(
                channel=self.name,
                native_id=str(row.get("SenderJID") or ""),
                display_name=row.get("SenderName") or None,
                is_self=bool(row.get("FromMe")),
            ),
            authenticity=_PLATFORM,
            sent_at=parse_time(row.get("Timestamp"))
            or datetime.fromtimestamp(0, tz=timezone.utc),
            text=str(text),
            reply_to=row.get("quoted_msg_id") or None,
            attachments=(
                (
                    Attachment(
                        ref=f"{self.name}-media:{chat}/{row.get('MsgID')}",
                        media_type=row.get("MimeType") or "application/octet-stream",
                        name=row.get("Filename") or None,
                    ),
                )
                if media
                else ()
            ),
            native={
                "chat_name": row.get("ChatName") or None,
                "from_me": bool(row.get("FromMe")),
                "media_type": media,
                "forwarded": bool(row.get("IsForwarded")),
                "revoked": bool(row.get("Revoked")),
                "edited": bool(row.get("Edited")),
            },
        )

    def _list(
        self, chat: str | None, *, after: datetime | None, newest: int | None = None
    ) -> list[dict]:
        """``messages list`` rows, oldest first: all after ``after``, or the newest ``newest``."""

        def kept(rows):
            return [
                r
                for r in rows
                if r.get("MsgID")
                and not r.get("ReactionToID")
                and not r.get("deleted_at")
            ]

        base = ["messages", "list"]
        if chat:
            base += ["--chat", chat]
        wanted = newest or 50
        if after is not None:
            base += ["--asc", "--after", after.astimezone(timezone.utc).isoformat()]
        rows, cursor = [], None
        for _ in range(MAX_PAGES):
            size = PAGE if after is not None else min(PAGE, wanted)
            data = self._call(
                *base, "--limit", str(size), *(["--cursor", cursor] if cursor else [])
            )
            rows += kept(data.get("messages") or ())
            cursor = (data.get("page") or {}).get("next_cursor")
            if not cursor or (after is None and len(rows) >= wanted):
                break
        return rows if after is not None else rows[:wanted][::-1]

    # ------------------------------------------------------------------ reading

    def read(
        self,
        ref: ConversationRef,
        *,
        since: datetime | None = None,
        limit: int | None = None,
    ) -> list[Message]:
        """The chat's messages (every chat's, for ``*``) in wacli's store, oldest first."""
        self._sync()
        chat = None if ref.id == ALL_CHATS else ref.id
        # with a limit, the newest messages (window then drops those not after since)
        rows = self._list(chat, after=None if limit else since, newest=limit)
        return window([self._message(r) for r in rows], since=since, limit=limit)

    def poll(
        self, ref: ConversationRef, *, cursor: str | None = None, limit: int | None = None
    ):
        """New, changed and deleted messages since ``cursor`` (a wacli checkpoint); a first poll reads back a day."""
        self._sync()
        chat = None if ref.id == ALL_CHATS else ref.id
        if not cursor:
            checkpoint = self._call("messages", "changes", "--checkpoint").get(
                "next_checkpoint"
            )
            since = datetime.now(timezone.utc) - LISTEN_LOOKBACK
            events = [
                self._event(self._message(r)) for r in self._list(chat, after=since)
            ]
            return with_final_cursor(events, checkpoint)
        upserts: dict[str, dict[str, datetime]] = {}
        deletions: list[tuple[str, str]] = []
        position = cursor
        for _ in range(MAX_PAGES):
            page = self._call(
                "messages", "changes", "--since", position, "--limit", str(CHANGES_PAGE)
            )
            for change in page.get("changes") or ():
                operation = change.get("operation")
                old = (change.get("chat_jid"), change.get("msg_id"))
                if operation in ("delete", "identity_move"):
                    deletions.append(old)
                if operation == "identity_move":
                    old = (
                        change.get("new_chat_jid") or old[0],
                        change.get("new_msg_id") or old[1],
                    )
                if operation in ("upsert", "identity_move") and all(old):
                    upserts.setdefault(old[0], {})[old[1]] = _when(
                        change.get("message_time")
                    )
            position = page.get("next_checkpoint") or position
            if not page.get("has_more"):
                break
        events = []
        for jid, wanted in upserts.items():
            if chat and jid != chat:
                continue
            for row in self._changed(jid, wanted):
                events.append(self._event(self._message(row), changed_at=position))
        for jid, message_id in deletions:
            if chat and jid != chat:
                continue
            events.append(
                Event(
                    kind="message.deleted",
                    channel=self.name,
                    delivery_id=f"{self.name}:{jid}:{message_id}:deleted:{position}",
                    payload={
                        "message_id": message_id,
                        "conversation": f"{self.name}:{jid}",
                    },
                )
            )
        # The journal's checkpoint covers every change read, so all of them are delivered
        # (``limit`` cannot cut a journal page without losing the rest).
        events.sort(key=lambda e: e.message.sent_at.timestamp() if e.message else 0)
        return with_final_cursor(events, position if position != cursor else None)

    def _changed(self, jid: str, wanted: dict[str, datetime]) -> list[dict]:
        """The current rows of the messages the journal says changed in one chat.

        A few are shown one by one (``messages show``), so an old message edited in a
        busy chat costs one call; many (a history sync) are listed from the oldest one.
        """
        if len(wanted) <= SHOW_AT_MOST:
            rows = []
            for message_id in wanted:
                try:
                    data = self._call(
                        "messages", "show", "--chat", jid, "--id", message_id
                    )
                except ChannelError as error:
                    if error.kind == "auth":
                        raise
                    continue  # gone since (purged, or moved): its deletion is in the journal
                row = (
                    data.get("message") if isinstance(data.get("message"), dict) else data
                )
                if (
                    row.get("MsgID")
                    and not row.get("ReactionToID")
                    and not row.get("deleted_at")
                ):
                    rows.append(row)
            return rows
        after = min(wanted.values()) - timedelta(seconds=1)
        return [r for r in self._list(jid, after=after) if r.get("MsgID") in wanted]

    def _event(self, message: Message, *, changed_at: str | None = None) -> Event:
        edited = bool(message.native.get("edited")) and changed_at is not None
        key = f"{self.name}:{message.conversation.id}:{message.id}"
        return Event(
            kind="message.updated" if edited else "message.created",
            channel=self.name,
            delivery_id=f"{key}:edited:{changed_at}" if edited else key,
            message=message,
        )


def _when(text: Any) -> datetime:
    """A journal ``message_time`` (ISO text or epoch seconds); now when it cannot be read."""
    try:
        if isinstance(text, (int, float)):
            return datetime.fromtimestamp(float(text), tz=timezone.utc)
        return parse_time(text) or datetime.now(timezone.utc)
    except (TypeError, ValueError, OverflowError):
        return datetime.now(timezone.utc)
