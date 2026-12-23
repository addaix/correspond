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

Permission: macOS shows a window ("... would like to access data from other apps") the first
time a program opens this folder. Only a person at a terminal is ever shown it: any other run
(a schedule, an agent, a server) needs Full Disk Access beforehand, and without it is refused
here before the folder is touched (:func:`may_open`).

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

import dataclasses
import hashlib
import json
import logging
import mimetypes
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unicodedata
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from correspond.errors import ChannelError, InvalidRef, MissingRequirement
from correspond import conversation_audience
from correspond.listening import built
from correspond.model import (
    AUDIENCE_GROUP,
    AUDIENCE_ONE,
    AUDIENCE_UNKNOWN,
    Attachment,
    Audience,
    Authenticity,
    Capabilities,
    ChannelIdentity,
    ConversationRef,
    ConversationSummary,
    Event,
    Grade,
    HistoryDepth,
    Message,
    Scope,
    Support,
)
from correspond.ops import run_scope, window, with_final_cursor

__all__ = ["NAME", "WhatsAppDesktop", "slug", "snapshot"]

NAME = "whatsapp-desktop"
_log = logging.getLogger(__name__)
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
#: The folder whose files macOS opens only for programs with permission, and how long to
#: wait for it to say so (see :func:`_check_opens`).
_PROTECTED, OPEN_TIMEOUT_S = "Group Containers", 60
#: Only a program with Full Disk Access can open this; macOS refuses the others without a window.
_NEEDS_FULL_ACCESS = "~/Library/Application Support/com.apple.TCC/TCC.db"
#: A temporary copy older than this was left by a process that died: it is removed.
STALE_COPY = timedelta(hours=1)
COPY_PREFIX = "correspond-wa-"
#: How far back a first poll reads.
LISTEN_LOOKBACK = timedelta(days=1)
#: How long after it was sent a message is watched for an edit or a deletion for everyone.
EDIT_WINDOW = timedelta(days=3)
#: The most messages a cursor remembers a signature for (the newest ones), which bounds its size.
EDIT_WATCH_MAX = 2000
JID_RE = re.compile(
    r"^[0-9A-Za-z._:-]{1,64}@(s\.whatsapp\.net|g\.us|lid|broadcast|newsletter)$"
)
#: How many messages a search returns when no limit is given.
SEARCH_LIMIT = 20
#: ZWACHATSESSION.ZSESSIONTYPE: 0 a person, 1 a group, 2 status, 3 status, 5 a channel.
GROUP_SESSION = 1
#: What each of those sessions is between: a person's chat is one-to-one, a group is a group;
#: status posts and followed channels are neither.
_SESSION_AUDIENCE = {0: AUDIENCE_ONE, GROUP_SESSION: AUDIENCE_GROUP}


def _chat_audience(session: int, jid: str | None) -> str:
    """What a stored chat is between: its session type says a person or a group, unless its JID says it is a broadcast list or a followed channel."""
    if jid and conversation_audience.whatsapp(jid) == AUDIENCE_UNKNOWN and "@" in jid:
        return AUDIENCE_UNKNOWN
    return _SESSION_AUDIENCE.get(session, AUDIENCE_UNKNOWN)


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


def _has_full_disk_access() -> bool:
    try:
        with open(Path(_NEEDS_FULL_ACCESS).expanduser(), "rb"):
            return True
    except OSError:
        return False


def _at_a_terminal() -> bool:
    try:
        return sys.stdin.isatty() and sys.stderr.isatty()
    except (AttributeError, ValueError):  # no such stream, or a closed one
        return False


def _is_protected(path: Path, *, links: int = 8) -> bool:
    """Whether ``path`` leads into another app's folder, by its names and links alone (nothing there is looked at)."""
    path = Path(os.path.abspath(path))
    here = Path(path.anchor)
    for n, part in enumerate(path.parts[1:], 2):
        if part.casefold() == _PROTECTED.casefold():
            return True
        here = here / part
        if os.path.islink(here):
            if not links:
                return True
            target = here.parent / os.readlink(here)
            return _is_protected(target.joinpath(*path.parts[n:]), links=links - 1)
    return False


def may_open(store: Path) -> bool:
    """Whether opening ``store`` can raise no window that nobody asked for.

    True outside other apps' folders, with Full Disk Access, or for a person at a terminal.
    """
    return not _is_protected(store) or _has_full_disk_access() or _at_a_terminal()


def _check_opens(source: Path, *, timeout: float = OPEN_TIMEOUT_S) -> None:
    """An error when macOS leaves the opening of ``source`` waiting for a permission.

    To a process nobody granted access (a scheduled job, say), macOS does not refuse: the
    ``open`` waits for an answer on screen, for ever. Asked in a child process, which can be
    stopped, so that one source never holds up the others of a sync.
    """
    try:
        subprocess.run(
            ["/usr/bin/head", "-c", "1", str(source)],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        raise ChannelError(
            f"macOS did not let this process open WhatsApp's data within {timeout:g} s: it is waiting for a permission. System Settings, Privacy & Security, Full Disk Access: turn it on for the program that starts correspond (for a scheduled job, the scheduler's), then start that program again",
            kind="permission",
        ) from None
    except OSError:
        return  # no such program here: the copy itself will tell


def _copy(sources: list[Path], root: Path) -> tuple[Path, tuple]:
    """A consistent copy of *sources* in a fresh folder under *root*, with the files'
    signature it was made at; copied again while the app writes, a
    :class:`ChannelError` if it never holds still."""
    if _is_protected(sources[0]):
        _check_opens(sources[0])
    for attempt in range(COPY_ATTEMPTS):
        # each attempt in a fresh folder, so a write-ahead log from an earlier
        # attempt can never be replayed over a newer database
        folder = root / str(attempt)
        folder.mkdir()
        before = _signature(sources)
        for source in sources:
            try:
                shutil.copyfile(source, folder / source.name)
            except FileNotFoundError:
                continue  # no log, or removed as we copied: the signatures tell
        if _signature(sources) == before:
            return folder, before
    raise ChannelError(
        "WhatsApp kept writing its store while it was copied; try again",
        kind="unavailable",
        retryable=True,
    )


@contextmanager
def _connected(copy: Path) -> Iterator[sqlite3.Connection]:
    connection = sqlite3.connect(copy / CHATS_DB)
    try:
        if (copy / CONTACTS_DB).exists():
            connection.execute("attach database ? as c", (str(copy / CONTACTS_DB),))
        yield connection
    finally:
        connection.close()


def _sources(store: Path) -> list[Path]:
    return [
        store / n
        for n in (CHATS_DB, CHATS_DB + "-wal", CONTACTS_DB, CONTACTS_DB + "-wal")
    ]


@contextmanager
def snapshot(store: Path) -> Iterator[sqlite3.Connection]:
    """A connection to a private copy of the app's store (contacts attached as ``c``).

    The live files are only read (``shutil.copyfile``): never opened by SQLite, so never
    locked or written. A copy made while the app was writing is made again.

    Outside a run the copy is removed on exit. Inside :func:`correspond.ops.one_run`
    (``subscriptions.sync`` opens one around its fetches), the copy is kept and reused
    while the store's files keep the size and modification time they had when it was
    made; a store that changed is copied again and the older copy removed at once, so a
    run holds one copy of a store at most; it is removed when the run ends (#159).
    """
    sources = _sources(store)
    scope = run_scope()
    if scope is None:
        _sweep_stale_copies()
        with tempfile.TemporaryDirectory(prefix=COPY_PREFIX) as root:
            with _connected(_copy(sources, Path(root))[0]) as connection:
                yield connection
        return
    key = (NAME, "snapshot", str(store))
    held = scope.shared.get(key)
    if held is None:
        _sweep_stale_copies()

        def release() -> None:  # the run's last copy of this store
            if last := scope.shared.pop(key, None):
                last[2].cleanup()

        scope.stack.callback(release)
    if (
        held is None
        or held[0] != _signature(sources)
        or not (held[1] / CHATS_DB).exists()
    ):
        # first use, a store that changed, or a copy another process swept as stale
        folder = tempfile.TemporaryDirectory(
            prefix=COPY_PREFIX, ignore_cleanup_errors=True
        )
        try:
            copy, signature = _copy(sources, Path(folder.name))
        except BaseException:
            folder.cleanup()
            raise
        if held is not None:
            held[2].cleanup()  # one copy of a store at most, even while it changes
        scope.shared[key] = held = (signature, copy, folder)
    with _connected(held[1]) as connection:
        yield connection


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
            conversations=Support.FULL,
            search=Support.PARTIAL,
            history_depth=HistoryDepth.FULL,
            listen_modes=built("whatsapp-desktop"),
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
                "each read copies the store (tens of MB) to a temporary folder and deletes it after; within one subscriptions sync one copy serves every subscription, is made again only when the store changes, and is deleted before any rule's command runs; the live store is never opened",
                "listen also reports a message edited (message.updated, edited_at the time the poll saw it) or deleted for everyone (message.deleted: a stored copy keeps the original words) within three days of being sent (the cursor keeps a short signature of each recent message); subscribing by a chat's name stores the chat's JID, so a renamed chat is still followed",
                "system rows (group events, notices) are left out unless the system setting is true",
                "conversations lists every person's and group's chat, most recently active first, with its unread count and its last message a person wrote; search finds messages whose text holds every word (a substring match, case ignored for ASCII letters), newest first",
                'exclude_chats (JIDs or names as slugs, comma-separated) hides chats from every read, listing and search, as if they did not exist; declare an account (`[accounts.<name>] channel = "whatsapp-desktop"`) to give one audience its own list',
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
            return ConversationRef(
                channel=self.name,
                id=text,
                kind=kind,
                audience=conversation_audience.whatsapp(text),
            )
        return ConversationRef(channel=self.name, id=text, kind="chat")

    def resolve(self, ref: ConversationRef) -> ConversationRef:
        """``ref`` with a chat's name replaced by its JID, so a subscription survives the chat being renamed.

        A name that matches no chat, or several, is refused now (``InvalidRef``) rather than at
        every later sync. A JID or ``*`` is returned as it is; so is a name when the store
        cannot be opened (the sync says why then).
        """
        if ref.id == ALL_CHATS or JID_RE.match(ref.id):
            return ref
        try:
            with self._open() as db:
                (chat,) = self._chats(db, ref)
        except (MissingRequirement, ChannelError):
            return ref
        jid = chat[1]
        return ConversationRef(
            channel=self.name,
            id=jid,
            kind="group" if jid.endswith("@g.us") else "chat",
            audience=conversation_audience.whatsapp(jid),
        )

    @contextmanager
    def _open(self) -> Iterator[sqlite3.Connection]:
        store = self.store
        if not may_open(
            store
        ):  # before anything there is looked at, even whether it exists
            raise self._blocked()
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
            f"this process has no permission to read {_shown(self.store)}, and correspond does not make macOS ask for it from a run nobody is watching",
            fix="System Settings > Privacy & Security > Full Disk Access: turn it on for the terminal (or app) that runs correspond, then restart it; every program that app starts gets it too. Or run the command yourself in a terminal",
            kind="auth",
        )

    @property
    def excluded(self) -> frozenset[str]:
        """The chats this channel (or account) never reads: JIDs and name slugs, from ``exclude_chats``.

        A list (the config file's form) or a comma-separated string (the environment's).
        Anything else raises rather than read every chat.
        """
        value = self._setting("exclude_chats") or ""
        if isinstance(value, str):
            value = value.split(",")
        if not isinstance(value, (list, tuple)) or not all(
            isinstance(p, str) for p in value
        ):
            raise ChannelError(
                f"exclude_chats must be a list of chat ids or name slugs, not {value!r}",
                kind="validation",
            )
        return frozenset(p.strip() for p in value if p.strip())

    def _chats(self, db: sqlite3.Connection, ref: ConversationRef) -> list[tuple]:
        """``(Z_PK, jid, name, session type)`` of the chats ``ref`` names; an excluded chat is not there.

        A name (``*``, a slug, part of one) finds only one-to-one and group chats; a JID finds
        the session it names. Exclusions fail closed: an ``exclude_chats`` entry that names no
        chat (a renamed group, a typo) stops every read rather than let that chat through
        under its new name.
        """
        excluded = self.excluded
        every = db.execute(
            "select Z_PK, ZCONTACTJID, ZPARTNERNAME, ZSESSIONTYPE from ZWACHATSESSION"
            " where coalesce(ZREMOVED, 0) = 0"
        ).fetchall()
        if excluded:
            known = {r[1] for r in every} | {slug(r[2] or "") for r in every}
            if missing := sorted(excluded - known):
                raise ChannelError(
                    f"exclude_chats names {len(missing)} chat(s) that no chat on this Mac has"
                    " (renamed, or mistyped); nothing is read until the list is fixed."
                    " Prefer JIDs, which a rename does not change",
                    kind="permission",
                )
        rows = [
            r for r in every if r[1] not in excluded and slug(r[2] or "") not in excluded
        ]
        named = [r for r in rows if r[3] in PERSON_AND_GROUP_SESSIONS]
        if ref.id == ALL_CHATS:
            return named
        if JID_RE.match(ref.id):
            found = [r for r in rows if r[1] == ref.id]
        else:
            found = [r for r in named if slug(r[2]) == ref.id] or [
                r for r in named if ref.id in slug(r[2])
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
            # The store's own session type says whether a chat is a group.
            audience=_chat_audience(session, chat_jid),
            parent=asked
            or _named(
                chat_name,
                conversation_kind=("group" if group else "chat"),
                channel=self.name,
            ),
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
        if not may_open(self.store):
            raise self._blocked()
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
        up_to_pk: int | None = None,
        newest: int | None = None,
        first: int | None = None,
        words: Iterable[str] = (),
        people_only: bool = False,
    ) -> list[tuple]:
        where = [f"m.ZCHATSESSION in ({','.join('?' * len(chats))})"]
        params: list[Any] = [c[0] for c in chats]
        if not chats:
            return []
        for word in words:
            escaped = word.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            where.append("m.ZTEXT like ? escape '\\'")
            params.append(f"%{escaped}%")
        if since is not None:
            where.append("m.ZMESSAGEDATE >= ?")
            params.append(since.timestamp() - APPLE_EPOCH)
        if after_pk is not None:
            where.append("m.Z_PK > ?")
            params.append(after_pk)
        if up_to_pk is not None:
            where.append("m.Z_PK <= ?")
            params.append(up_to_pk)
        if people_only or not self.system:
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

    def list_conversations(
        self, *, limit: int | None = None
    ) -> list[ConversationSummary]:
        """Every person's and group's chat (the excluded ones left out), most recently active first, each with its last message a person wrote."""
        with self._open() as db:
            chats = self._chats(db, self.parse_ref(ALL_CHATS))
            names = self._names(db)
            unread = _unread_counts(db)
            found = []
            for chat in chats:
                rows = self._rows(db, [chat], newest=1, people_only=True)
                last = self._message(rows[0], names) if rows else None
                pk, jid, title, session = chat
                found.append(
                    ConversationSummary(
                        ref=ConversationRef(
                            channel=self.name,
                            id=jid or str(pk),
                            kind="group" if session == GROUP_SESSION else "chat",
                            audience=_chat_audience(session, jid),
                        ),
                        title=title or None,
                        last_at=last.sent_at if last else None,
                        unread=unread.get(pk),
                        last=last,
                    )
                )
        never = datetime.fromtimestamp(0, tz=timezone.utc)
        found.sort(key=lambda s: s.last_at or never, reverse=True)
        return found[:limit] if limit else found

    def search(
        self,
        ref: ConversationRef,
        query: str,
        *,
        since: datetime | None = None,
        limit: int | None = None,
    ) -> list[Message]:
        """Messages of ``ref`` (every chat for ``*``) whose text holds every word of ``query``, newest first."""
        words = query.split()
        with self._open() as db:
            chats = self._chats(db, ref)
            names = self._names(db)
            rows = self._rows(
                db, chats, since=since, newest=limit or SEARCH_LIMIT, words=words
            )
            return [self._message(r, names, asked=_asked(ref)) for r in rows]

    def poll(
        self, ref: ConversationRef, *, cursor: str | None = None, limit: int | None = None
    ):
        """Messages stored since ``cursor``, and recent ones that were edited or deleted since; a first poll reads back a day.

        The cursor holds the store's last row number seen and a short signature of every
        message of the last :data:`EDIT_WINDOW` (at most :data:`EDIT_WATCH_MAX`), so a message
        whose text, type or caption changed after it was polled comes again: as
        ``message.updated`` with ``edited_at`` set, or, deleted for everyone (WhatsApp
        rewrites the row as type ``deleted``), as ``message.deleted``. A bare row number,
        the older cursor, is accepted; it reports no edits until the next poll has
        recorded the signatures. A cursor that cannot be read is logged and the poll
        reads back a day.
        """
        with self._open() as db:
            chats = self._chats(db, ref)
            names = self._names(db)
            after, known = _decode_cursor(cursor)
            if after is not None:
                rows = self._rows(db, chats, after_pk=after, first=limit)
            else:
                since = datetime.now(timezone.utc) - LISTEN_LOOKBACK
                rows = self._rows(db, chats, since=since)
            if limit and len(rows) >= limit and after is not None:
                top = rows[-1][0]  # cut short: the next poll goes on from here
            else:
                top = db.execute("select max(Z_PK) from ZWAMESSAGE").fetchone()[0]
            watched = (
                self._rows(
                    db,
                    chats,
                    since=datetime.now(timezone.utc) - EDIT_WINDOW,
                    up_to_pk=top,
                )
                if top is not None
                else []
            )[-EDIT_WATCH_MAX:]
            signatures = {str(r[0]): _signature_of(r) for r in watched}
            created = {r[0] for r in rows}
            changed = [
                r
                for r in watched
                if r[0] not in created
                and str(r[0]) in known
                and known[str(r[0])] != signatures[str(r[0])]
            ]
            asked = _asked(ref)
            seen_at = datetime.now(timezone.utc)
            events = [
                # a row already deleted for everyone when first seen is a deletion too:
                # never an empty message, and never one that replaces a kept copy (#161)
                self._deleted(message)
                if (message := self._message(r, names, asked=asked)).native.get("revoked")
                else self._event("message.created", message)
                for r in rows
            ] + [
                self._changed_event(
                    self._message(r, names, asked=asked),
                    signatures[str(r[0])],
                    seen_at=seen_at,
                )
                for r in changed
            ]
        final = _encode_cursor(top, signatures) if top is not None else None
        return with_final_cursor(events, final if final != cursor else None)

    def _changed_event(
        self, message: Message, signature: str, *, seen_at: datetime
    ) -> Event:
        """A message changed since it was polled: deleted for everyone (WhatsApp rewrites
        the row as type ``deleted``, its words gone) as ``message.deleted`` with no new
        text, so a stored copy keeps the original as Slack's deletions do; otherwise
        ``message.updated``, its ``edited_at`` the time this poll saw the change (the
        store keeps no time for an edit)."""
        if message.native.get("revoked"):
            return self._deleted(message)
        return self._event(
            "message.updated", dataclasses.replace(message, edited_at=seen_at), signature
        )

    def _deleted(self, message: Message) -> Event:
        """``message.deleted`` for a row WhatsApp rewrote as deleted for everyone: its id and
        conversation, the words a stored copy keeps."""
        return Event(
            kind="message.deleted",
            channel=self.name,
            delivery_id=f"{self.name}:{message.conversation.id}:{message.id}:deleted",
            payload={
                "message_id": message.id,
                "conversation": message.conversation.encoded,
            },
        )

    def _event(self, kind: str, message: Message, signature: str = "") -> Event:
        """``kind`` for ``message``; an update's delivery id carries the signature it changed to, so each edit is its own."""
        suffix = f":{signature}" if signature else ""
        return Event(
            kind=kind,
            channel=self.name,
            delivery_id=f"{self.name}:{message.conversation.id}:{message.id}{suffix}",
            message=message,
        )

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


def _unread_counts(db: sqlite3.Connection) -> dict[int, int]:
    """Each chat's unread count as the app keeps it, when its store has the column."""
    columns = {r[1] for r in db.execute("pragma table_info(ZWACHATSESSION)")}
    if "ZUNREADCOUNT" not in columns:
        return {}
    return {
        pk: int(count or 0)
        for pk, count in db.execute("select Z_PK, ZUNREADCOUNT from ZWACHATSESSION")
    }


def _signature_of(row: tuple) -> str:
    """A short fingerprint of what a message says (its text, type and caption): it changes when the message is edited or deleted for everyone."""
    _pk, _stanza, _when, _me, type_, _event, text, *_rest = row
    caption = row[14]
    text_form = json.dumps([type_, text, caption], ensure_ascii=False)
    return hashlib.sha1(text_form.encode()).hexdigest()[:8]


def _decode_cursor(cursor: str | None) -> tuple[int | None, dict[str, str]]:
    """``(last row number seen, {row number: signature})``; a bare row number (the earlier form) has no signatures."""
    if not cursor:
        return None, {}
    if cursor.isascii() and cursor.isdigit():
        return int(cursor), {}
    try:
        data = json.loads(cursor)
        return int(data["pk"]), {
            str(k): str(v) for k, v in (data.get("sig") or {}).items()
        }
    except (ValueError, KeyError, TypeError, AttributeError, OverflowError) as error:
        _log.warning(
            "whatsapp-desktop: a cursor that cannot be read (%s): reading back %s instead",
            type(error).__name__,
            LISTEN_LOOKBACK,
        )
        return None, {}


def _encode_cursor(top: int, signatures: Mapping[str, str]) -> str:
    return json.dumps({"pk": top, "sig": dict(signatures)}, separators=(",", ":"))


def _named(
    chat_name: str | None, *, conversation_kind: str, channel: str
) -> ConversationRef | None:
    """The chat's current name as a slug reference, kept as a message's parent when the chat was asked for by its JID, so rules written against the slug still match."""
    name = slug(chat_name or "")
    if not name:
        return None
    return ConversationRef(channel=channel, id=name, kind=conversation_kind)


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
