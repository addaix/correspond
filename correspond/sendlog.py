"""The record of every real send: what correspond already said, and where.

A send is recorded when it goes out (``state`` ``sent``; a write that failed in a way that may still have posted is recorded ``unconfirmed``), with or without an ``idempotency_key``: the
conversation, the time, the message id and link, the draft's fingerprint
(:func:`correspond.idempotency.fingerprint`) and the ``approval`` and ``rests_on``
references the caller passed, untouched, and the outbound rulebook findings it overrode, with
their reasons. A file sent alone (:func:`correspond.upload`) is recorded the same way, with
``operation`` ``upload`` and without its name. **The text is never kept**: the fingerprint says
whether a draft is one already sent, and the conversation itself holds the words.
:func:`sent` lists the records (``correspond sent <ref> [--since]``). The default store is
files under the data root (:func:`correspond.stores.sent_store`); a ``dict`` replaces it in
tests. A send made with another tool leaves no record: post through :func:`correspond.send`.

>>> log = {}
>>> _ = record_send(log, "fake:a/b", {"message_id": "m1"}, fingerprint="f", at=parse_time("2026-09-22T12:00:00Z"))
>>> [r["message_id"] for r in sent(log, "fake:a/b")], sent(log, "fake:other")
(['m1'], [])
"""

from __future__ import annotations

from collections.abc import Mapping, MutableMapping
from datetime import datetime
from hashlib import sha256
from typing import Any

from correspond.model import parse_time

__all__ = ["record_send", "sent"]


def record_send(
    log: MutableMapping[str, Any],
    conversation: str,
    result: Mapping[str, Any],
    *,
    fingerprint: str,
    at: datetime,
    approval: str | None = None,
    rests_on: str | None = None,
    idempotency_key: str | None = None,
    state: str = "sent",
    overrides: list[Mapping[str, str]] | None = None,
    operation: str = "send",
    content_hash: str | None = None,
) -> dict[str, Any]:
    """Add one record to ``log`` and return it, with its ``key`` in the log; ``result`` is the :class:`~correspond.model.SendResult` as a dict.

    ``overrides`` are the outbound rulebook findings the send lifted, each ``{rule, reason}``
    (:mod:`correspond.rulebook`), kept as ``rulebook_overrides`` when there are any.
    ``operation`` is kept when it is not a plain send (``upload``: a file sent alone).
    ``content_hash`` is the fingerprint of the same draft without a ``Message-ID`` of its own and with
    its files' hashes, kept when it is another one: what a held write of the same text is compared with.
    """
    record = {
        "conversation": conversation,
        "sent_in": result.get(
            "conversation"
        ),  # where the message really is: a new issue is #N of the repository asked
        "at": at.isoformat(),
        "message_id": result.get("message_id"),
        "url": result.get("url"),
        "fingerprint": fingerprint,
        "approval": approval,
        "rests_on": rests_on,
        "idempotency_key": idempotency_key,
        "state": state,
    }
    if operation != "send":
        record["operation"] = operation
    if content_hash not in (None, fingerprint):
        record["content_hash"] = content_hash
    if overrides:
        record["rulebook_overrides"] = [dict(o) for o in overrides]
    name = sha256(f"{conversation}|{fingerprint}|{record['at']}".encode()).hexdigest()[
        :16
    ]
    key = f"{at.strftime('%Y%m%dT%H%M%S%fZ')}-{name}"
    log[key] = record
    return {**record, "key": key}


def sent(
    log: Mapping[str, Any],
    conversation: str | None = None,
    *,
    since: str | datetime | None = None,
) -> list[dict[str, Any]]:
    """The records of ``log``, oldest first, for one ``conversation`` (encoded) and from ``since`` on."""
    floor = parse_time(since)
    found = [log[key] for key in sorted(log)]
    return [
        r
        for r in found
        if (conversation is None or r["conversation"] == conversation)
        and (floor is None or parse_time(r["at"]) >= floor)
    ]
