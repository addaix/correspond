"""WhatsApp, read only, from the WhatsApp app on this Mac: its own local store, copied, never touched.

The official WhatsApp app for macOS keeps every chat it shows in a Core Data SQLite store
(``ChatStorage.sqlite``, with names in ``ContactsV2.sqlite``) in its group container. This
channel copies those files (with their write-ahead logs) into a temporary folder and reads
the copy, so the live store is never opened, locked or written, and WhatsApp can keep
running. No protocol is spoken, no device is linked and nothing is sent: the data is what
the app already holds on this machine.

Reference: ``whatsapp-desktop:<chat>``, where ``<chat>`` is a chat's JID
(``<number>@s.whatsapp.net`` for a person, ``<id>@g.us`` for a group) or its name as a slug:
lower case, every run of spaces and punctuation written ``-`` (a chat shown as "Book Club!"
is ``whatsapp-desktop:book-club``); a part of the slug works when only one chat has it.
``whatsapp-desktop:*`` is every chat.

Who sent a message: a group member is an ``@lid`` or phone JID; its name comes from the
address book (``ContactsV2.sqlite``, by LID or JID), else the profile name the member set
(``ZWAPROFILEPUSHNAME``, shown with a leading ``~`` as the app does), else the first name
the group row keeps, else the JID itself. (The group row's ``ZCONTACTNAME`` is empty in
current stores, which is why a join on it alone finds no names.)

System rows (group events, security notices, call records: message types 6 and 10) are left
out unless the ``system`` setting is true. Media come as attachments whose ``ref`` is
``whatsapp-desktop-media:<path inside the app's media folder>`` (never an absolute path, which
would name the home folder), read in place only when asked for, never copied.

Times: Core Data counts seconds from 2001-01-01 UTC (:data:`APPLE_EPOCH`).

The schema was read from a current store; WhatsApp-Chat-Exporter
(MIT, on GitHub and PyPI as whatsapp-chat-exporter) reads the same iOS-family store and
is the reference for the message types.

>>> WhatsAppDesktop(store="/nonexistent").parse_ref("120363000000000001@g.us").kind
'group'
>>> slug("Book Club!  2026")
'book-club-2026'
"""

from __future__ import annotations

import mimetypes
import re
import shutil
import sqlite3
import tempfile
import unicodedata
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from correspond.errors import ChannelError, InvalidRef, MissingRequirement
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
)
from correspond.ops import window, with_final_cursor

__all__ = ["NAME", "WhatsAppDesktop", "slug", "snapshot"]

NAME = "whatsapp-desktop"
#: Every chat the app holds.
ALL_CHATS = "*"
#: Where WhatsApp for Mac keeps its store.
DEFAULT_STORE = "~/Library/Group Containers/group.net.whatsapp.WhatsApp.shared"
CHATS_DB = "ChatStorage.sqlite"
CONTACTS_DB = "ContactsV2.sqlite"
#: Media paths in the store are relative to this folder of it.
MEDIA_ROOT = "Message"
#: Core Data's epoch (2001-01-01 UTC) as Unix seconds.
APPLE_EPOCH = 978307200
#: How many times a copy is retried when the app wrote to the store while it was copied.
COPY_ATTEMPTS = 3
#: A temporary copy older than this was left by a process that died: it is removed.
STALE_COPY = timedelta(hours=1)
COPY_PREFIX = "correspond-wa-"
#: How far back a first poll reads.
LISTEN_LOOKBACK = timedelta(days=1)
JID_RE = re.compile(
    r"^[0-9A-Za-z._:-]{1,64}@(s\.whatsapp\.net|g\.us|lid|broadcast|newsletter)$"
)
#: ZWACHATSESSION.ZSESSIONTYPE: 0 a person, 1 a group, 2 status, 3 status, 5 a channel.
GROUP_SESSION = 1
#: The sessions ``*`` reads: people and groups (not status posts or followed channels).
PERSON_AND_GROUP_SESSIONS = frozenset({0, GROUP_SESSION})
#: ZWAMESSAGE.ZMESSAGETYPE values with a known meaning; any other is ``type-<n>``.
MESSAGE_TYPES: Mapping[int, str] = {
    0: "text",
    1: "image",
    2: "video",
    3: "audio",
    4: "contact",
    5: "location",
    6: "group-event",
    7: "link",
    8: "document",
    10: "system",
    11: "gif",
    14: "deleted",
    15: "sticker",
}
#: Types that are the app's own notices, not something a person wrote.
SYSTEM_TYPES = frozenset({6, 10})

_PLATFORM = Authenticity(
    grade=Grade.PLATFORM,
    evidence={
        "source": "WhatsApp for Mac's local store: the sender's account as WhatsApp delivered it; display names are the address book's or self-chosen"
    },
)

_MESSAGES_SQL = f"""
select m.Z_PK, m.ZSTANZAID, m.ZMESSAGEDATE + {APPLE_EPOCH}, m.ZISFROMME, m.ZMESSAGETYPE,
       m.ZGROUPEVENTTYPE, m.ZTEXT, m.ZFROMJID, m.ZSTARRED,
       s.ZCONTACTJID, s.ZPARTNERNAME, s.ZSESSIONTYPE,
       gm.ZMEMBERJID, gm.ZFIRSTNAME,
       mi.ZTITLE, mi.ZMEDIALOCALPATH, mi.ZFILESIZE, s.Z_PK
from ZWAMESSAGE m
join ZWACHATSESSION s on s.Z_PK = m.ZCHATSESSION
left join ZWAGROUPMEMBER gm on gm.Z_PK = m.ZGROUPMEMBER
left join ZWAMEDIAITEM mi on mi.Z_PK = m.ZMEDIAITEM
"""


_SLUG_RE = re.compile(r"[\W_]+")


def slug(name: str) -> str:
    """A chat name as a reference writes it: lower case, accents dropped, runs of anything but letters and digits as ``-``."""
    folded = unicodedata.normalize("NFKD", (name or "").casefold())
    plain = "".join(c for c in folded if not unicodedata.combining(c))
    return _SLUG_RE.sub("-", plain).strip("-")


# --------------------------------------------------------------------- snapshot


def _signature(paths: list[Path]) -> tuple:
    def one(path: Path):
        try:
            found = path.stat()
        except FileNotFoundError:
            return None
        return (found.st_size, found.st_mtime_ns)

    return tuple(one(p) for p in paths)


def _sweep_stale_copies() -> None:
    """Remove copies a killed process left in the temporary folder (they hold every chat)."""
    cutoff = datetime.now().timestamp() - STALE_COPY.total_seconds()
    for folder in Path(tempfile.gettempdir()).glob(COPY_PREFIX + "*"):
        try:
            if folder.is_dir() and folder.stat().st_mtime < cutoff:
                shutil.rmtree(folder, ignore_errors=True)
        except OSError:
            continue


@contextmanager
def snapshot(store: Path) -> Iterator[sqlite3.Connection]:
    """A connection to a private copy of the app's store (contacts attached as ``c``), removed on exit.

    The live files are only read (``shutil.copyfile``): never opened by SQLite, so never
    locked or written. A copy made while the app was writing is made again.
    """
    names = [CHATS_DB, CHATS_DB + "-wal", CONTACTS_DB, CONTACTS_DB + "-wal"]
    sources = [store / n for n in names]
    _sweep_stale_copies()
    with tempfile.TemporaryDirectory(prefix=COPY_PREFIX) as root:
        copy = None
        for attempt in range(COPY_ATTEMPTS):
            # each attempt in a fresh folder, so a write-ahead log from an earlier
            # attempt can never be replayed over a newer database
            folder = Path(root) / str(attempt)
            folder.mkdir()
            before = _signature(sources)
            for source in sources:
                try:
                    shutil.copyfile(source, folder / source.name)
                except FileNotFoundError:
                    continue  # no log, or removed as we copied: the signatures tell
            if _signature(sources) == before:
                copy = folder
                break
        if copy is None:
            raise ChannelError(
                "WhatsApp kept writing its store while it was copied; try again",
                kind="unavailable",
                retryable=True,
            )
        connection = sqlite3.connect(copy / CHATS_DB)
        try:
            if (copy / CONTACTS_DB).exists():
                connection.execute("attach database ? as c", (str(copy / CONTACTS_DB),))
            yield connection
        finally:
            connection.close()


# ---------------------------------------------------------------------- adapter


class WhatsAppDesktop:
    """WhatsApp chats read from the Mac app's local store; nothing is sent."""

    name = NAME

    def __init__(
        self,
        *,
        store: str | Path | None = None,
        open_store: Callable[[Path], Any] = snapshot,
        system: bool | None = None,
        name: str = NAME,
    ):
        self.name = name
        self.open_store = open_store
        self._store, self._system = store, system

    # ------------------------------------------------------------------ settings

    def _setting(self, key: str) -> str | None:
        from correspond.registry import value

        return value(self.name, key, keychain=False)

    @property
    def store(self) -> Path:
        """The app's group container (the ``store=`` seam, else the ``store`` setting)."""
        chosen = self._store or self._setting("store") or DEFAULT_STORE
        return Path(chosen).expanduser()

    @property
    def system(self) -> bool:
        """Whether system rows (group events, notices) are read too."""
        if self._system is not None:
            return self._system
        return str(self._setting("system") or "").strip().lower() in ("1", "true", "yes")

    @property
    def capabilities(self) -> Capabilities:
        """Read and poll what the app on this Mac holds; no writes."""
        return Capabilities(
            channel=self.name,
            read=Support.FULL,
            listen=Support.PARTIAL,
            audience=Support.PARTIAL,
            history_depth=HistoryDepth.FULL,
            listen_modes=("poll",),
            grades=(Grade.PLATFORM,),
            native_fields=(
                "chat_name",
                "chat_jid",
                "from_me",
                "message_type",
                "starred",
                "revoked",
                "media_path",
            ),
            notes=(
                "reads a copy of WhatsApp for Mac's local store: WhatsApp installed and signed in on this Mac; it holds what the app has synced from the phone",
                "the process running correspond needs macOS's permission to read another app's data (System Settings, Privacy & Security, Full Disk Access or App Management, for the terminal or app running it)",
                "each read copies the store (tens of MB) to a temporary folder and deletes it after; the live store is never opened",
                "system rows (group events, notices) are left out unless the system setting is true",
                "what is read includes other people's messages, names and numbers: an agent reading it sends them to its model provider; name one chat rather than * unless every chat is wanted",
                "the store's schema is WhatsApp's private, undocumented format and can change with an app update; no protocol is spoken and no device is linked",
            ),
        )

    # ------------------------------------------------------------------ references

    def parse_ref(self, id: str) -> ConversationRef:
        """``*``, a chat's JID, or a chat's name as a slug (see :func:`slug`)."""
        text = (id or "").strip()
        if (
            not text
            or len(text) > 200
            or not (text == ALL_CHATS or JID_RE.match(text) or slug(text) == text)
        ):
            raise InvalidRef(
                f"{self.name}:{id}",
                f"a WhatsApp chat on this Mac is {self.name}:* (every chat), {self.name}:<jid> (such as 15550000000@s.whatsapp.net or <id>@g.us) or {self.name}:<the chat's name as a slug, such as book-club>",
            )
        if text == ALL_CHATS:
            return ConversationRef(channel=self.name, id=ALL_CHATS, kind="account")
        if JID_RE.match(text):
            kind = "group" if text.endswith("@g.us") else "chat"
            return ConversationRef(channel=self.name, id=text, kind=kind)
        return ConversationRef(channel=self.name, id=text, kind="chat")

    @contextmanager
    def _open(self) -> Iterator[sqlite3.Connection]:
        store = self.store
        try:  # Python before 3.13 raises here when macOS refuses; 3.13 says False
            present, folder = (store / CHATS_DB).exists(), store.exists()
        except PermissionError:
            raise self._blocked() from None
        if not present:
            if folder:
                raise MissingRequirement(
                    self.name,
                    f"{_shown(store)} exists but shows no {CHATS_DB}: macOS may have refused this process, or WhatsApp is not signed in",
                    fix="System Settings > Privacy & Security > Full Disk Access: turn it on for the terminal (or app) that runs correspond, then restart it; otherwise open WhatsApp for Mac and sign in",
                    kind="auth",
                )
            raise MissingRequirement(
                self.name,
                f"no WhatsApp store at {_shown(store)}",
                fix="install WhatsApp for Mac and sign in (https://www.whatsapp.com/download), or set the store setting to the folder holding ChatStorage.sqlite",
            )
        try:
            with self.open_store(store) as connection:
                yield connection
        except PermissionError:
            raise self._blocked() from None
        except FileNotFoundError:
            raise ChannelError(
                "WhatsApp's store changed while it was copied; try again",
                kind="unavailable",
                retryable=True,
            ) from None
        except sqlite3.DatabaseError as error:
            raise ChannelError(
                f"the copied WhatsApp store could not be read ({error}); try again",
                kind="unavailable",
                retryable=True,
            ) from None

    def _blocked(self) -> MissingRequirement:
        return MissingRequirement(
            self.name,
            f"macOS did not let this process read {_shown(self.store)}",
            fix="System Settings > Privacy & Security > Full Disk Access: turn it on for the terminal (or app) that runs correspond, then restart it",
            kind="auth",
        )

    def _chats(self, db: sqlite3.Connection, ref: ConversationRef) -> list[tuple]:
        """``(Z_PK, jid, name, session type)`` of the chats ``ref`` names."""
        rows = db.execute(
            "select Z_PK, ZCONTACTJID, ZPARTNERNAME, ZSESSIONTYPE from ZWACHATSESSION"
            " where coalesce(ZREMOVED, 0) = 0"
        ).fetchall()
        if ref.id == ALL_CHATS:
            return [r for r in rows if r[3] in PERSON_AND_GROUP_SESSIONS]
        if JID_RE.match(ref.id):
            found = [r for r in rows if r[1] == ref.id]
        else:
            found = [r for r in rows if slug(r[2]) == ref.id] or [
                r for r in rows if ref.id in slug(r[2])
            ]
        if not found:
            raise InvalidRef(ref.encoded, "no chat on this Mac has that JID or name")
        if len(found) > 1:
            choices = ", ".join(f"{self.name}:{r[1]}" for r in found[:10])
            raise InvalidRef(
                ref.encoded,
                f"{len(found)} chats match that name; name one by its JID: {choices}",
            )
        return found

    # ------------------------------------------------------------------ names

    def _names(self, db: sqlite3.Connection) -> dict[str, str]:
        """JID → display name: profile names first, then the address book over them."""
        names: dict[str, str] = {}
        for jid, first in db.execute(
            "select ZMEMBERJID, ZFIRSTNAME from ZWAGROUPMEMBER where coalesce(ZFIRSTNAME, '') != ''"
        ):
            names.setdefault(jid, first)
        for jid, push in db.execute(
            "select ZJID, ZPUSHNAME from ZWAPROFILEPUSHNAME where coalesce(ZPUSHNAME, '') != ''"
        ):
            names[jid] = f"~{push}"
        if _attached(db, "c"):
            for full, lid, jid in db.execute(
                "select ZFULLNAME, ZLID, ZWHATSAPPID from c.ZWAADDRESSBOOKCONTACT"
                " where coalesce(ZFULLNAME, '') != ''"
            ):
                for key in (lid, jid):
                    if key:
                        names[key] = full
        return names

    # ------------------------------------------------------------------ messages

    def _message(
        self,
        row: tuple,
        names: Mapping[str, str],
        *,
        asked: ConversationRef | None = None,
    ) -> Message:
        (
            pk, stanza, when, from_me, type_, event, text, from_jid, starred,
            chat_jid, chat_name, session, member_jid, _first, title, path, size,
            session_pk,
        ) = row  # fmt: skip
        group = session == GROUP_SESSION
        conversation = ConversationRef(
            channel=self.name,
            id=chat_jid or str(session_pk),
            kind="group" if group else "chat",
            parent=asked,
        )
        if from_me:
            sender = "me"
            display = None
        elif group:
            sender = member_jid or ""
            display = names.get(sender) or (sender.split("@")[0] if sender else None)
        else:
            sender = from_jid or chat_jid or ""
            known = names.get(sender)
            # the address book, then the name the app shows, then the self-chosen name
            display = (
                (known if known and not known.startswith("~") else None)
                or chat_name
                or known
                or None
            )
        label = MESSAGE_TYPES.get(type_, f"type-{type_}")
        attachments = ()
        media_path = path or None
        if path:
            attachments = (
                Attachment(
                    ref=f"{self.name}-media:{path}",
                    media_type=mimetypes.guess_type(path)[0]
                    or "application/octet-stream",
                    name=Path(path).name,
                    size=size or None,
                    loader=lambda p=path: self._media(p),
                ),
            )
        body = text or title or ""
        native = {
            "chat_name": chat_name or None,
            "chat_jid": chat_jid,
            "from_me": bool(from_me),
            "message_type": label,
            "starred": bool(starred),
            "revoked": type_ == 14,
            "media_path": media_path,
        }
        if type_ in SYSTEM_TYPES:
            native["group_event"] = event
        return Message(
            id=stanza or str(pk),
            conversation=conversation,
            author=ChannelIdentity(
                channel=self.name,
                native_id=sender,
                display_name=display,
                is_self=bool(from_me),
            ),
            authenticity=_PLATFORM,
            sent_at=datetime.fromtimestamp(float(when or APPLE_EPOCH), tz=timezone.utc),
            text=str(body),
            attachments=attachments,
            native=native,
        )

    def _media(self, path: str) -> bytes:
        """A media file's bytes, read in place from the app's store; never outside its media folder."""
        root = (self.store / MEDIA_ROOT).resolve()
        target = (root / path).resolve()
        if not target.is_relative_to(root):
            raise InvalidRef(path, "a media path outside the app's media folder")
        return target.read_bytes()

    def _rows(
        self,
        db: sqlite3.Connection,
        chats: list[tuple],
        *,
        since: datetime | None = None,
        after_pk: int | None = None,
        newest: int | None = None,
        first: int | None = None,
    ) -> list[tuple]:
        where = [f"m.ZCHATSESSION in ({','.join('?' * len(chats))})"]
        params: list[Any] = [c[0] for c in chats]
        if not chats:
            return []
        if since is not None:
            where.append("m.ZMESSAGEDATE >= ?")
            params.append(since.timestamp() - APPLE_EPOCH)
        if after_pk is not None:
            where.append("m.Z_PK > ?")
            params.append(after_pk)
        if not self.system:
            where.append(f"m.ZMESSAGETYPE not in ({','.join(map(str, SYSTEM_TYPES))})")
        sql = _MESSAGES_SQL + (" where " + " and ".join(where) if where else "")
        if newest:
            sql += " order by m.ZMESSAGEDATE desc limit ?"
            params.append(newest)
        elif first:
            sql += " order by m.Z_PK limit ?"
            params.append(first)
        else:
            sql += " order by m.ZMESSAGEDATE"
        return db.execute(sql, params).fetchall()

    def read(
        self,
        ref: ConversationRef,
        *,
        since: datetime | None = None,
        limit: int | None = None,
    ) -> list[Message]:
        """The chat's messages (every chat's, for ``*``), oldest first."""
        with self._open() as db:
            chats = self._chats(db, ref)
            names = self._names(db)
            rows = self._rows(db, chats, since=since, newest=limit)
            messages = [self._message(r, names, asked=_asked(ref)) for r in rows]
        return window(messages, since=since, limit=limit)

    def poll(
        self, ref: ConversationRef, *, cursor: str | None = None, limit: int | None = None
    ):
        """Messages stored since ``cursor`` (the store's last row number seen); a first poll reads back a day."""
        with self._open() as db:
            chats = self._chats(db, ref)
            names = self._names(db)
            if cursor and cursor.isdigit():
                rows = self._rows(db, chats, after_pk=int(cursor), first=limit)
            else:
                since = datetime.now(timezone.utc) - LISTEN_LOOKBACK
                rows = self._rows(db, chats, since=since)
            if limit and len(rows) >= limit and cursor and cursor.isdigit():
                top = rows[-1][0]  # cut short: the next poll goes on from here
            else:
                top = db.execute("select max(Z_PK) from ZWAMESSAGE").fetchone()[0]
            events = [
                Event(
                    kind="message.created",
                    channel=self.name,
                    delivery_id=f"{self.name}:{m.conversation.id}:{m.id}",
                    message=m,
                )
                for m in (self._message(r, names, asked=_asked(ref)) for r in rows)
            ]
        final = str(top) if top is not None and str(top) != cursor else None
        return with_final_cursor(events, final)

    def audience(self, ref: ConversationRef, *, draft: Any = None) -> Audience:
        """Who reads a chat: a person's chat is named; a group's members, as the store lists them."""
        with self._open() as db:
            chats = self._chats(db, ref)
            names = self._names(db)
            if ref.id == ALL_CHATS or len(chats) != 1 or chats[0][3] != GROUP_SESSION:
                return Audience(
                    ref=ref.encoded,
                    scope=Scope.GROUP if ref.id == ALL_CHATS else Scope.NAMED,
                    readers=(),
                    external=True,
                    durability=("copies_pushed",),
                    widening=("forwarding",),
                    evidence=(f"{ref.encoded}: from the chat's kind in the store",),
                )
            members = db.execute(
                "select ZMEMBERJID from ZWAGROUPMEMBER where ZCHATSESSION = ?"
                " and coalesce(ZISACTIVE, 1) = 1",
                (chats[0][0],),
            ).fetchall()
        readers = tuple(
            ChannelIdentity(channel=self.name, native_id=j, display_name=names.get(j))
            for (j,) in members
            if j
        )
        return Audience(
            ref=ref.encoded,
            scope=Scope.GROUP,
            readers=readers,
            external=True,
            durability=("copies_pushed",),
            widening=("forwarding", "joiners_read_history"),
            evidence=(
                f"{len(readers)} active member(s) of the group in the app's store",
            ),
        )


def _asked(ref: ConversationRef) -> ConversationRef | None:
    """The reference asked for, kept as a message's parent when it is not the chat's JID (a slug, or ``*``), so rules written against it match."""
    return None if JID_RE.match(ref.id) else ref


def _shown(path: Path) -> str:
    """A path for a message: the home folder written ``~``, so a pasted error names no user."""
    home = str(Path.home())
    text = str(path)
    return "~" + text[len(home) :] if text.startswith(home) else text


def _attached(db: sqlite3.Connection, schema: str) -> bool:
    return any(row[1] == schema for row in db.execute("pragma database_list"))
