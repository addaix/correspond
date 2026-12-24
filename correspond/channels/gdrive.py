"""Google Drive: a shared folder, read only, where files that a conversation announces arrive.

A message often says "uploaded, it's the one dated Tuesday" about a file that is not
attached to it: the folder is the payload and the message is the notification. This
channel lets one facade read both ends. It reads and listens; it never writes.

Reference: ``gdrive:<folder id>`` (a folder's URL, ``https://drive.google.com/drive/folders/<id>``,
is accepted and normalised to its id).

``read`` returns one :class:`~correspond.model.Message` per file in the folder and its
subfolders: the text is the file's path in the folder, ``sent_at`` its last modification,
the author Drive's last modifying user, and the file itself the message's one
:class:`~correspond.model.Attachment`, fetched only on ``content()``. So ``since`` and
``limit`` mean what they mean everywhere, and "the file Ada mentioned on Tuesday" lines up
with "the file modified on Tuesday". A Google Docs, Sheets or Slides file has no bytes of its
own; its attachment says so when fetched.

``listen`` lists the folder and compares it with the last listing, which the cursor holds
(one short fingerprint per file). So it also sees what a modification time cannot show: a
file moved in or uploaded with its old date (``message.created``), a rename
(``message.updated``), and a file trashed or moved out (``message.deleted``). A first listen
reports what was modified in the last day. Drive can push too (``changes.watch``), but only
to a public HTTPS address, on a channel that ends within a week, and without saying what
changed, so a listing would follow anyway (:mod:`correspond.listening`). The author is who
last changed the file, not who made it: do not let a rule trust a file because of its author.

Credentials are the host's: a service-account key file named by ``service_account_file``,
used with the read-only Drive scope (share the folder with the account's ``client_email``),
your own consent (``auth = "oauth"``, then ``correspond auth gdrive``: it reads every folder
you can open, with the same read-only scope), or an authenticated PyDrive2 ``GoogleDrive``
passed as ``drive=``. Needs the ``gdrive``
extra (pydrivedol), imported on first use, not when the channel is listed.

>>> GoogleDrive().parse_ref("https://drive.google.com/drive/folders/0AbCdEfGhIjKlMnOp?usp=sharing").encoded
'gdrive:0AbCdEfGhIjKlMnOp'
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
from collections.abc import Callable, Iterator
from datetime import datetime, timedelta, timezone
from typing import Any

from correspond.channels._google import RATE_WAIT_S, refusal
from correspond.channels._oauth import OAuthClient
from correspond.errors import (
    ChannelError,
    CorrespondError,
    InvalidRef,
    MissingRequirement,
)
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
from correspond.registry import info, require, value

__all__ = ["GoogleDrive", "READONLY_SCOPE"]

NAME = "gdrive"
FOLDER_ID_RE = re.compile(r"^[A-Za-z0-9_-]{10,128}$")
FOLDER_URL_RE = re.compile(
    r"^https://drive\.google\.com/(?:drive/(?:u/\d+/)?)?folders/(?P<id>[A-Za-z0-9_-]{10,128})(?:[/?#].*)?$"
)
#: The only scope correspond asks for: it never writes to Drive.
READONLY_SCOPE = "https://www.googleapis.com/auth/drive.readonly"
FOLDER_MIME = "application/vnd.google-apps.folder"
SHORTCUT_MIME = "application/vnd.google-apps.shortcut"
#: Google-native files (Docs, Sheets, Slides...) have no bytes of their own to download.
NATIVE_MIME_PREFIX = "application/vnd.google-apps."
#: How far back a first listen reports.
LISTEN_LOOKBACK = timedelta(days=1)
#: How deep ``read`` follows subfolders.
MAX_DEPTH = 5
#: The Drive API's HTTP codes, as correspond's error kinds.
_ERROR_KINDS = {401: "auth", 403: "permission", 404: "not_found", 429: "rate_limited"}
_PLATFORM = Authenticity(
    grade=Grade.PLATFORM,
    evidence={"attested_by": "the Google Drive API (the file's last modifying user)"},
)


def _error_kind(error: BaseException) -> str:
    """The kind of a Drive API failure, from its HTTP code (PyDrive2's ``ApiRequestError.error``, or an ``HttpError``'s status)."""
    if any(cls.__name__ == "RefreshError" for cls in type(error).__mro__):
        return (
            "auth"  # google-auth's: the consent expired or was withdrawn; it has no code
        )
    detail = getattr(error, "error", None)
    code = detail.get("code") if isinstance(detail, dict) else None
    if code is None:
        code = getattr(getattr(error, "resp", None), "status", None)
    try:
        code = int(code)
    except (TypeError, ValueError):
        return "unavailable"
    return _ERROR_KINDS.get(code, "unavailable")


def _failure(what: str, error: BaseException, channel: str) -> ChannelError:
    """The :class:`ChannelError` of a Drive API failure: a quota per minute is a rate limit, not a refusal."""
    known = refusal(
        getattr(error, "error", None), api="Google Drive", scope="drive.readonly"
    )
    if known is not None:
        return ChannelError(
            f"{what}: {known}",
            kind=known.kind,
            retryable=known.retryable,
            retry_after=known.retry_after,
        )
    kind = _error_kind(error)
    limited = kind == "rate_limited"
    return ChannelError(
        f"{what}: {_reason(error, channel)}",
        kind=kind,
        retryable=limited,
        retry_after=RATE_WAIT_S if limited else None,
    )


def _reason(error: BaseException, channel: str) -> str:
    """What went wrong, and what to run when it is your own consent that no longer works."""
    if any(cls.__name__ == "RefreshError" for cls in type(error).__mro__):
        account = "" if channel == NAME else f" --account {channel}"
        return f"your consent expired or was withdrawn: run `correspond auth gdrive{account}` again"
    return str(error)


def _time(item: Any, *keys: str) -> datetime:
    """The first of ``keys`` that parses as a time, else the epoch: one odd date does not break a read."""
    for key in keys:
        try:
            moment = parse_time(item.get(key))
        except CorrespondError:
            continue
        if moment is not None:
            return moment
    return datetime.fromtimestamp(0, tz=timezone.utc)


def _folder_id(id: str) -> str:
    """A folder id from an id or a folder URL; :class:`InvalidRef` otherwise."""
    text = (id or "").strip()
    if FOLDER_ID_RE.match(text):
        return text
    match = FOLDER_URL_RE.match(text)
    if match:
        return match["id"]
    raise InvalidRef(
        f"gdrive references are gdrive:<folder id> (or a drive.google.com folder URL), not gdrive:{id}"
    )


class GoogleDrive:
    """A Drive folder, read only: its files as messages, each carrying the file as an attachment."""

    def __init__(
        self,
        *,
        name: str = NAME,
        drive: Any = None,
        run: Callable[..., Any] = subprocess.run,
        max_depth: int = MAX_DEPTH,
    ):
        self.name = name  # another name is an account: its own settings
        self.run = run
        self.max_depth = max_depth
        self._drive = drive

    @property
    def drive(self) -> Any:
        """The authenticated PyDrive2 ``GoogleDrive``: the one passed in, else one built with the read-only scope from ``service_account_file``, or from your own consent with ``auth = oauth``."""
        if self._drive is None:
            mode = (value(self.name, "auth", run=self.run) or "").strip().lower()
            if mode == "oauth":
                self._drive = self._own_drive()
                return self._drive
            if mode != "service_account":
                raise ChannelError(
                    f"[{self.name}] auth is service_account or oauth, not {mode!r}",
                    kind="validation",
                )
            key_file = value(self.name, "service_account_file", run=self.run)
            if not key_file:
                raise MissingRequirement(
                    self.name,
                    "no service_account_file: the path of a Google service-account key (JSON)",
                    fix=(
                        "create a service account with the Drive API enabled, download its key, "
                        f"set {self._key_env} to its path, and share the "
                        "folder with the account's client_email (Viewer)"
                    ),
                )
            try:
                from pydrivedol import drive_from_service_account
            except ImportError:
                raise MissingRequirement(
                    self.name,
                    "pydrivedol is not installed",
                    fix="pip install 'correspond[gdrive]'",
                ) from None
            if not os.path.isfile(key_file):
                raise MissingRequirement(
                    self.name,
                    f"no service-account key at {key_file}",
                    fix=f"point {self._key_env} at the key's JSON file",
                    kind="validation",
                )
            try:
                self._drive = drive_from_service_account(
                    key_file, scopes=(READONLY_SCOPE,)
                )
            except Exception as error:  # pydrive2 raises its own auth errors
                raise ChannelError(
                    f"Google refused the service-account key at {key_file}: {error}",
                    kind="auth",
                ) from None
        return self._drive

    @property
    def _key_env(self) -> str:
        return info(self.name).setting("service_account_file").env

    def _own_drive(self) -> Any:
        """A drive that reads as the person who ran ``correspond auth gdrive``."""
        client = OAuthClient.load(require(self.name, "oauth_client", run=self.run))
        refresh = require(self.name, "refresh_token", run=self.run)
        try:
            from google.oauth2.credentials import Credentials
            from pydrivedol.base import drive_from_google_credentials
        except ImportError:
            raise MissingRequirement(
                self.name,
                "pydrivedol is not installed, or too old for auth = oauth",
                fix="pip install -U 'correspond[gdrive]'",
            ) from None
        credentials = Credentials(
            None,
            refresh_token=refresh,
            token_uri=client.token_uri,
            client_id=client.client_id,
            client_secret=client.client_secret or None,
            scopes=[READONLY_SCOPE],
        )
        return drive_from_google_credentials(credentials)

    @property
    def capabilities(self) -> Capabilities:
        """Read a folder's files, and say what changed in it."""
        return Capabilities(
            channel=self.name,
            read=Support.FULL,
            listen=Support.FULL,
            listen_modes=built(NAME),
            audience=Support.PARTIAL,
            history_depth=HistoryDepth.FULL,
            grades=(Grade.PLATFORM,),
            native_fields=(
                "path",
                "path_parts",
                "mime_type",
                "file_id",
                "md5",
                "google_native",
                "shortcut",
                "version",
            ),
            notes=(
                f"read lists the folder and its subfolders (up to {self.max_depth} deep): one message per file, its text the path in the folder (native path_parts keeps a title holding /), sent_at its last modification, the file as its attachment; a file in several of these folders is listed once",
                "a shortcut is read as the file it points to (native shortcut: true); a shortcut to a folder is followed like a subfolder",
                "listen compares the folder with the last listing, kept in the cursor: a file added (whatever its date), changed, renamed, and one trashed or moved out (message.deleted); a file changed twice between two listens is reported once",
                "read sees only what is in the folder now: a file deleted or moved out is gone, and a file's earlier versions are not read",
                "a Google Docs, Sheets or Slides file has no bytes of its own: its attachment refuses to download (export is not supported)",
                "read only: correspond asks for the drive.readonly scope and never writes to Drive",
                "audience is the folder's sharing: anyone (with the link) is public, a domain is org, otherwise the people it is shared with; never complete (a group's members and a shared drive's members are not listed, and Drive may cut the sharing list); an account that may not list the sharing gets public, defaulted",
            ),
        )

    def parse_ref(self, id: str) -> ConversationRef:
        """A folder id, or a folder URL normalised to its id."""
        return ConversationRef(channel=self.name, id=_folder_id(id), kind="folder")

    # ----------------------------------------------------------------- audience

    def audience(self, ref: ConversationRef, *, draft: Any = None) -> Audience:
        """Who can read the folder: its sharing permissions, asked of Drive now.

        ``anyone`` (with or without the link) makes it public; a domain, the organisation;
        otherwise the users it is shared with, by address, and each group as a class whose
        members are not listed. Anyone who can read a file can download and keep a copy.
        """
        try:
            permissions = self.drive.CreateFile({"id": ref.id}).GetPermissions()
        except Exception as error:
            return Audience.unknown(
                ref.encoded, f"Drive did not list the folder's sharing: {error}"
            )
        readers, classes, evidence = [], [], []
        scope = Scope.NAMED
        for permission in permissions or ():
            kind, role = permission.get("type"), permission.get("role")
            evidence.append(f"shared with {kind} as {role}")
            if kind == "anyone":
                scope = Scope.PUBLIC
                classes.append(
                    "anyone with the link"
                    if permission.get("withLink")
                    else "anyone (the folder is searchable)"
                )
            elif kind == "domain":
                if scope is not Scope.PUBLIC:
                    scope = Scope.ORG
                classes.append(f"everyone at {permission.get('domain')}")
            elif kind == "group":
                classes.append(
                    f"the members of the group {permission.get('emailAddress')}"
                )
            else:
                readers.append(
                    ChannelIdentity(
                        channel=self.name,
                        native_id=str(permission.get("id") or ""),
                        handle=permission.get("emailAddress") or None,
                        display_name=permission.get("name") or None,
                    )
                )
        return Audience(
            ref=ref.encoded,
            scope=scope,
            readers=readers,
            complete=False,
            classes=classes,
            external=True if scope is Scope.PUBLIC else None,
            durability=("archived_by_others",),
            widening=("visibility_flip", "forwarding"),
            evidence=evidence or ("Drive listed no sharing on the folder",),
        )

    # ------------------------------------------------------------------ reading

    def _list(self, folder_id: str, since: datetime | None) -> list[Any]:
        query = f"'{folder_id}' in parents and trashed=false"
        if since is not None:
            # Folders and shortcuts are listed whatever their date: what is inside them may be new.
            stamp = since.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")
            query += (
                f" and (mimeType = '{FOLDER_MIME}' or mimeType = '{SHORTCUT_MIME}'"
                f" or modifiedDate >= '{stamp}')"
            )
        try:
            return list(self.drive.ListFile({"q": query}).GetList())
        except ChannelError:
            raise
        except Exception as error:  # pydrive2's ApiRequestError and friends
            raise _failure(
                f"Google Drive could not list folder {folder_id}", error, self.name
            ) from None

    def _items(
        self,
        folder_id: str,
        *,
        since: datetime | None = None,
        parts: tuple[str, ...] = (),
        depth: int = 0,
        seen: set[str] | None = None,
    ) -> Iterator[tuple[tuple[str, ...], Any]]:
        """``(path parts in the folder, Drive file resource)`` for every file, depth first, each file once."""
        seen = set() if seen is None else seen
        # in a fixed order, shortcuts last: a file reachable by two paths keeps the same one
        for item in sorted(
            self._list(folder_id, since),
            key=lambda i: (
                str(i.get("mimeType", "")).endswith(".shortcut"),
                str(i["id"]),
            ),
        ):
            here = (*parts, str(item.get("title") or item["id"]))
            mime = item.get("mimeType")
            target = item.get("shortcutDetails") or {}
            if mime == SHORTCUT_MIME and target.get("targetMimeType") == FOLDER_MIME:
                mime, folder = FOLDER_MIME, target.get("targetId")
            else:
                folder = item["id"]
            if mime == FOLDER_MIME:
                if depth < self.max_depth and folder and folder not in seen:
                    seen.add(folder)
                    yield from self._items(
                        folder, since=since, parts=here, depth=depth + 1, seen=seen
                    )
                continue
            file_id = target.get("targetId") if mime == SHORTCUT_MIME else item["id"]
            if not file_id or file_id in seen:
                continue
            seen.add(file_id)
            yield here, item

    def _download(self, file_id: str) -> bytes:
        """The file's bytes, through the drive's own download (what pydrivedol's ``get_bytes`` does with a drive)."""
        try:
            buffer = self.drive.CreateFile({"id": file_id}).GetContentIOBuffer()
            return b"".join(chunk for chunk in buffer if chunk)
        except ChannelError:
            raise
        except Exception as error:
            raise _failure(
                f"Google Drive could not download {file_id}", error, self.name
            ) from None

    def _message(
        self, conversation: ConversationRef, parts: tuple[str, ...], item: Any
    ) -> Message:
        path = "/".join(parts)
        shortcut = item.get("mimeType") == SHORTCUT_MIME
        target = item.get("shortcutDetails") or {}
        file_id = str(target.get("targetId") if shortcut else item["id"])
        mime = str(
            (target.get("targetMimeType") if shortcut else item.get("mimeType"))
            or "application/octet-stream"
        )
        native = mime.startswith(NATIVE_MIME_PREFIX)
        size = None if shortcut else item.get("fileSize")

        def load(file_id=file_id, native=native, path=path) -> bytes:
            if native:
                raise ChannelError(
                    f"{path} is a Google {mime.rsplit('.', 1)[-1]} file, which has no bytes of its own; export it from Drive",
                    kind="validation",
                )
            return self._download(file_id)

        user = item.get("lastModifyingUser") or {}
        return Message(
            id=file_id,
            conversation=conversation,
            author=ChannelIdentity(
                channel=self.name,
                native_id=str(user.get("permissionId") or ""),
                handle=user.get("emailAddress") or None,
                display_name=user.get("displayName")
                or item.get("lastModifyingUserName")
                or None,
                is_self=bool(user.get("isAuthenticatedUser")),
            ),
            authenticity=_PLATFORM,
            sent_at=_time(item, "modifiedDate", "createdDate"),
            text=path,
            url=item.get("alternateLink"),
            attachments=(
                Attachment(
                    ref=f"gdrive-file:{file_id}",
                    media_type=mime,
                    name=item.get("title"),
                    size=int(size) if str(size or "").isdigit() else None,
                    loader=load,
                ),
            ),
            native={
                "path": path,
                "path_parts": list(parts),
                "mime_type": mime,
                "file_id": file_id,
                "md5": None if shortcut else item.get("md5Checksum"),
                "google_native": native,
                "shortcut": shortcut,
                # what tells two states of a file apart when its name and size do not
                "version": item.get("modifiedDate"),
            },
        )

    def read(
        self,
        ref: ConversationRef,
        *,
        since: datetime | None = None,
        limit: int | None = None,
    ) -> list[Message]:
        """The folder's files, oldest modification first, one message each; ``since`` is asked of Drive."""
        messages = [
            self._message(ref, parts, item)
            for parts, item in self._items(ref.id, since=since)
        ]
        return window(messages, since=since, limit=limit)

    # ---------------------------------------------------------------- listening

    def _check_folder(self, folder_id: str) -> None:
        """An error unless the folder itself can still be seen and is not in the trash."""
        try:
            folder = self.drive.CreateFile({"id": folder_id})
            folder.FetchMetadata(fields="id,labels")
            trashed = (folder.get("labels") or {}).get("trashed")
        except Exception as error:
            raise _failure(
                f"Google Drive could not show the folder {folder_id}", error, self.name
            ) from None
        if trashed:
            raise ChannelError(
                f"the Google Drive folder {folder_id} is in the trash", kind="not_found"
            )

    def poll(
        self, ref: ConversationRef, *, cursor: str | None = None, limit: int | None = None
    ):
        """What changed in the folder since the listing ``cursor`` holds; a first poll reports the last day's modifications.

        The cursor moves only once every event was handed over, to a listing that leaves
        out what ``limit`` held back, so the next poll reports the rest. Files are reported
        gone only while the folder itself can still be seen; those of a subfolder that is no
        longer shared are.
        """
        known = _snapshot(cursor)
        cutoff = datetime.now(timezone.utc) - LISTEN_LOOKBACK
        after: dict[str, str] = {} if known is None else dict(known)
        found: dict[str, Message] = {}
        for parts, item in self._items(ref.id):
            message = self._message(ref, parts, item)
            found[message.id] = message
        events: list[Event] = []

        def full() -> bool:
            return bool(limit) and len(events) >= limit

        def report(kind: str, file_id: str, mark: str, message: Message | None) -> None:
            events.append(
                Event(
                    kind=kind,
                    channel=self.name,
                    delivery_id=f"{self.name}:{ref.id}:{file_id}:{mark}",
                    message=message,
                    payload={"message_id": file_id, "conversation": ref.encoded},
                )
            )

        for message in sorted(found.values(), key=lambda m: (m.sent_at, m.id)):
            mark = _fingerprint(message)
            earlier = after.get(message.id)
            if earlier == mark:
                continue
            old_news = known is None and message.sent_at < cutoff
            if not old_news:
                if full():
                    # held back: unknown, or known as it was, so the next poll reports it
                    continue
                kind = "message.created" if not earlier else "message.updated"
                report(kind, message.id, mark, message)
            after[message.id] = mark
        gone = [f for f in after if f not in found]
        if gone:  # a folder no longer shared lists as empty: that is no deletion
            self._check_folder(ref.id)
        for file_id in gone:
            if full():
                break
            report("message.deleted", file_id, f"gone-{after.pop(file_id)}", None)
        return with_final_cursor(
            events, json.dumps({"v": 1, "files": after}, separators=(",", ":"))
        )


def _fingerprint(message: Message) -> str:
    """A short mark of a file's state: its modification time and its path in the folder."""
    state = f"{message.native.get('version')}|{message.text}"
    return hashlib.sha256(state.encode("utf-8")).hexdigest()[:12]


def _snapshot(cursor: str | None) -> dict[str, str] | None:
    """The listing a cursor holds (file id to fingerprint), or ``None`` for a first poll.

    >>> _snapshot('{"v":1,"files":{"f1":"abc"}}'), _snapshot(None)
    ({'f1': 'abc'}, None)
    """
    if not cursor:
        return None
    try:
        files = json.loads(cursor)["files"]
        return {str(k): str(v) for k, v in files.items()}
    except (ValueError, KeyError, TypeError, AttributeError):
        raise ChannelError(
            "a gdrive cursor is the listing a listen stored; delete it to start again",
            kind="validation",
        ) from None
