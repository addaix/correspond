"""Save the files that came with a conversation's messages into a folder on this machine.

:func:`save_attachments` reads a conversation (as :func:`correspond.ops.read`), keeps the
messages in a time window, by an author and of a media type, and writes each attachment's
bytes, fetched through the channel that produced it, under a name made from the message's
time and author::

    save_attachments("fake:example/demo", "/tmp/files", since="1d", media_type="video/")

Original bytes are written unchanged. An existing file with other bytes is never
overwritten unless ``overwrite``; the same bytes already there count as saved. An attachment
the channel cannot fetch (a file the app never downloaded, a reference from another
process) is reported as ``missing``, and the rest are still saved.
"""

from __future__ import annotations

import hashlib
import os
import re
import unicodedata
from collections.abc import Mapping
from datetime import datetime, tzinfo
from pathlib import Path
from typing import Any

from correspond import ops
from correspond.errors import ChannelError, CorrespondError
from correspond.model import Message, parse_since, parse_time

#: How a saved file is named: ``time`` (a datetime in ``tz``), ``author`` and ``name`` (both
#: made safe for a file name) and ``index`` (the attachment's place in its message, from 1).
DEFAULT_TEMPLATE = "{time:%Y-%m-%d_%H%M%S}_{author}_{name}"
#: The ``author`` filter that means the account correspond reads as.
SELF = "me"

_UNSAFE = re.compile(r"[^\w.\-]+")


def file_part(text: str | None, *, default: str = "unknown") -> str:
    """``text`` made safe for one part of a file name: accents dropped, runs of anything else as ``-``.

    >>> file_part("~Zoé Martin"), file_part("../x y.mp4"), file_part(None)
    ('Zoe-Martin', 'x-y.mp4', 'unknown')
    """
    folded = unicodedata.normalize("NFKD", text or "")
    plain = "".join(c for c in folded if not unicodedata.combining(c))
    return _UNSAFE.sub("-", plain).strip("-.") or default


def author_label(message: Message) -> str:
    """Who wrote ``message``, as a file name shows it: ``me`` for the account's own messages."""
    author = message.author
    if author is None:
        return "unknown"
    if author.is_self:
        return SELF
    return file_part(author.display_name or author.handle or author.native_id)


def _matches_author(message: Message, wanted: str) -> bool:
    author = message.author
    if author is None:
        return False
    if wanted.casefold() == SELF:
        return author.is_self
    needle = wanted.casefold().lstrip("~")
    return any(
        needle in (value or "").casefold()
        for value in (author.display_name, author.handle, author.native_id)
    )


def save_attachments(
    ref: str,
    out: str | os.PathLike,
    *,
    since: str | datetime | None = None,
    until: str | datetime | None = None,
    author: str | None = None,
    media_type: str | None = None,
    limit: int | None = None,
    template: str = DEFAULT_TEMPLATE,
    tz: tzinfo | None = None,
    overwrite: bool = False,
    dry_run: bool = False,
    registry: Mapping[str, Any] | None = None,
) -> list[dict]:
    """Write the attachments of ``ref``'s messages into the folder ``out``; one record per attachment.

    ``since`` / ``until`` bound the messages' time (an ISO time; ``since`` also takes an age
    such as ``14d``), ``author`` keeps one author's (``me``, or part of a name, handle or id,
    case ignored), ``media_type`` keeps attachments whose type starts with it (``video/``).
    ``limit`` is the number of most recent messages read. Names follow ``template`` with the
    time in ``tz`` (this machine's zone by default). Each record has ``status`` (``saved``,
    ``exists``, ``would-save``, ``conflict`` or ``missing``), ``path``, ``size``, ``sha256``,
    ``message_id``, ``sent_at``, ``author`` and the attachment's ``ref``.
    """
    start, end = parse_since(since), parse_time(until)
    if start and end and end <= start:
        raise CorrespondError(f"until ({until}) is not after since ({since})")
    folder = Path(out).expanduser()
    records: list[dict] = []
    taken: set[str] = set()
    for message in ops.read(ref, since=start, limit=limit, registry=registry):
        if end is not None and message.sent_at >= end:
            continue
        if author and not _matches_author(message, author):
            continue
        for index, attachment in enumerate(message.attachments, start=1):
            if media_type and not attachment.media_type.startswith(media_type):
                continue
            name = _unique(
                file_part(
                    template.format(
                        time=message.sent_at.astimezone(tz),
                        author=author_label(message),
                        name=file_part(attachment.name or attachment.ref),
                        index=index,
                    )
                ),
                taken,
            )
            record = {
                "path": str(folder / name),
                "ref": attachment.ref,
                "media_type": attachment.media_type,
                "message_id": message.id,
                "sent_at": message.sent_at.isoformat(),
                "author": author_label(message),
                "size": attachment.size,
                "sha256": attachment.sha256,
            }
            records.append(record)
            if dry_run:
                record["status"] = "would-save"
                continue
            try:
                data = attachment.content()
            except (ChannelError, CorrespondError, OSError) as error:
                record.update(status="missing", error=str(error))
                continue
            record.update(_write(folder / name, data, overwrite=overwrite))
    return records


def _unique(name: str, taken: set[str]) -> str:
    """``name``, or ``name`` with ``-2``, ``-3``… before its suffix when another file of this run has it."""
    stem, suffix = os.path.splitext(name)
    candidate, n = name, 1
    while candidate in taken:
        n += 1
        candidate = f"{stem}-{n}{suffix}"
    taken.add(candidate)
    return candidate


def _write(path: Path, data: bytes, *, overwrite: bool) -> dict:
    digest = hashlib.sha256(data).hexdigest()
    found = {"size": len(data), "sha256": digest}
    if path.exists():
        if hashlib.sha256(path.read_bytes()).hexdigest() == digest:
            return {**found, "status": "exists"}
        if not overwrite:
            return {
                **found,
                "status": "conflict",
                "error": f"{path} holds other bytes; pass overwrite to replace it",
            }
    path.parent.mkdir(parents=True, exist_ok=True)
    partial = path.with_name(path.name + ".part")
    partial.write_bytes(data)
    os.replace(partial, path)
    return {**found, "status": "saved"}
