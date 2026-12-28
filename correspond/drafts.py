"""Outbound drafts: one record per message, from the draft to the send.

A record answers three questions about a message that is not out yet: is it still unsent,
is it still valid, and what does it carry. :func:`draft` runs the outbound rulebook at draft
time (:mod:`correspond.rulebook`, ``when="draft"``); on a pass it creates the platform draft
where the channel has one (email: an IMAP ``APPEND`` to the Drafts folder with the ``\\Draft``
flag and a ``Message-ID`` correspond chose, so the sent copy can be found again) and stores
the record. :func:`send_draft` re-runs every send-time check against the record and sends it
through :func:`correspond.ops.send`; :func:`drafts` lists the records. :func:`reconcile`
reads the records back from the mailbox (a draft sent or deleted in a mail client), and
adopts drafts other tools saved where the config allows it.

**States:** ``drafted`` → ``ready`` → ``sent``, plus ``stale``, ``abandoned``, ``failed`` and
``held``. ``ready`` means the send-time rules pass, every pinned attachment is attached, and every
tailored attachment (one with a ``source``, the command that rendered it) has been shown
(``shown`` is a link to where the operator saw it). ``sent`` names the send's record in
:mod:`correspond.sendlog` (``sent``), so the send is never stored twice. ``stale`` comes from
``stale_when``: a date, or ``conversation_moved`` (others wrote after the draft was made).
``held`` is a write the operator's ``before_send`` check held for approval
(:class:`~correspond.errors.NeedsApproval`): an open state, sent by :func:`release` or once the
check lets it go, ended by ``draft-mark --abandon`` or by expiring.

**Held writes.** A real :func:`correspond.ops.send` that the check holds is kept here as a
record (:func:`_keep_held`), so it can go later exactly as it was: its text, title, reply,
priority, copies, native fields, ``notify``, pinned files, and the send options that apply
again (``audience``, ``require_check``, ``seen_through``, ``rests_on``, the caller's
``idempotency_key``, the rulebook overrides its verdict used). No platform draft is made for
it. A draft whose own ``send_draft`` is held becomes ``held`` in place. The same write held
again with the same options reuses the open record (other options: a record of its own);
one whose text already went to the conversation within :data:`HELD_RESEND_DAYS` is kept and
shown like any other, its card saying so. When the config names a ``held_command`` (an argv
list), it runs with a fresh key
``<id>:<nonce>`` as its last argument and :func:`card_text` on stdin, to show the write on
the operator's approval surface (its exit status is read: 0 shown, with an optional link on its first
line of output; :data:`EXIT_SETTLED` the action is already settled, so nothing waits; :data:`EXIT_OTHER_TEXT` a
card for it already waits with other text; any other status is a failure, ``approval_error``); the key is a secret between correspond and that surface
(the record keeps only its hash), and :func:`release` (``correspond release KEY``, the
operator's command, never an agent tool) sends the write with it. An approval given
through the check itself also works: ``send_draft`` asks the check again, and any send of
the same text to the same conversation that goes out settles the held record ``sent``. A
held write nobody released expires after :data:`HELD_DAYS`, when a write is next kept or a
release is asked (never by a listing, which only shows it ``held (expired)``): one kept from
a plain send is ``abandoned``, its text dropped, so declining needs no call; a draft the
operator made, held in place, goes back to ``drafted`` with its text, its key cleared.
``draft-mark --abandon`` ends one at once. A held write whose send was cut short (its
idempotency key is taken, its outcome unknown) stays ``held``, and a release only reads back:
the operator settles it, ``draft-mark --sent`` when it went, ``--retry`` when it did not (the
card's key is withdrawn, and only the next send that is held shows a new one). A card for a
text that such a send may already have posted says so, and one shown before any other send of its
text posts nothing (:func:`_other_sends` finds the plain ones). Only ``send`` is kept: an edit, a reaction, an
upload or a close the check holds is not.

**Fields:** ``id``, ``ref``, ``account``, ``platform_draft_id``, ``message_id``, ``thread``,
``recipients`` (``<channel>:<handle>``), ``subject``, ``body_hash`` (the payload hash of
:func:`correspond.idempotency.fingerprint`, which approvals bind to), ``content_hash`` (the
same without the ``Message-ID``, only on a draft that has one: what says that two messages
have the same text), ``attachments``
(``{name, path, sha256, source, shown}``), ``intent``, ``send_by``, ``origin``
(``correspond``, ``held`` for a send kept when the check held it, or ``adopted`` for a draft
made elsewhere), ``preconditions``
(``{text, met}``), ``stale_when``, ``seen_through``, ``expects_reply`` (a flag only: the
follow-up clock belongs to whoever runs it), ``check`` (the last verdict, with the rule
versions), ``state``, ``state_at``, ``sent`` and ``history`` (append-only). A held write
adds ``priority``, ``native``, ``notify``, ``audience``, ``idempotency_key``, ``rests_on``,
``override`` and ``override_reason`` (the overrides the hold's verdict used, and only those),
``rulebook`` (only on a send kept when the check held it, and only when that send named one:
:data:`RULEBOOK_NONE` or :data:`RULEBOOK_GIVEN`; :func:`release` applies it) and
``held`` (``{reason, details, by, at}``, the check's answer; ``already_sent`` when its text
went to the conversation lately; ``may_have_gone``, when a send of its text was tried that was
never confirmed; ``unconfirmed``, when its own was, as its last send found; ``unreadable`` and ``unreadable_sends``, the records, and the keys and entries of the send log, it could not be compared with; ``key_hash`` and ``binding`` when it was shown; ``revoked`` and ``withdrawn``, the keys that no longer work, and why; ``approval``
or ``approval_error`` from the ``held_command``; ``settled_by`` once it went); a released one
adds ``released``.

The text of a draft is kept under the data root until it is sent, then only its hash: a
draft is words no conversation holds yet. The store is a ``dol`` mapping under the data root
(:func:`correspond.stores.draft_store`); a ``dict`` replaces it in tests.

>>> from correspond.testing import demo_channel
>>> store, registry = {}, {"fake": demo_channel()}
>>> made = draft("fake:example/demo", "Hello Ada", expects_reply=True, store=store, registry=registry)
>>> made["ok"], made["draft"]["state"], "text" in made["draft"]
(True, 'ready', False)
>>> send_draft(made["draft"]["id"], store=store, registry=registry, sent_log={}, sends={}).ok
True
>>> [d["state"] for d in drafts(store=store, expects_reply=True)], "text" in store[made["draft"]["id"]]
(['sent'], False)
"""

from __future__ import annotations

import dataclasses
import hashlib
import hmac
import json
import os
import re
import secrets
import stat
import subprocess
import sys
import time
from collections.abc import Callable, Iterable, Iterator, Mapping, MutableMapping
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import urlsplit

from correspond import promises
from correspond.errors import ChannelError, CorrespondError
from correspond.model import Attachment, ConversationRef, Draft, SendResult, parse_time

__all__ = [
    "ABANDONED",
    "ADOPTED",
    "CARD_TEXT_MAX",
    "CONVERSATION_MOVED",
    "DRAFT_STATES",
    "HELD",
    "HELD_COMMAND_KEY",
    "HELD_COMMAND_TIMEOUT_S",
    "HELD_DAYS",
    "HELD_RESEND_DAYS",
    "OPEN_STATES",
    "SENT",
    "card_text",
    "draft",
    "held_expired",
    "drafts",
    "get",
    "mark",
    "hash_key",
    "held_command",
    "key_id",
    "reconcile",
    "release",
    "send_draft",
]

DRAFT_STATES = ("drafted", "ready", "sent", "stale", "abandoned", "failed", "held")
#: The states a record may still be sent from (``held`` only by :func:`release`).
OPEN_STATES = ("drafted", "ready", "stale", "failed", "held")
SENT, ABANDONED, HELD = "sent", "abandoned", "held"
#: The top-level config key naming the command that shows a held write for approval (an argv list).
HELD_COMMAND_KEY = "held_command"
#: What a held record keeps of the ``rulebook=`` its send was given (nothing for the default rules):
#: no rules at all (``rulebook=()``), which the release applies again, or rules given as code,
#: which cannot be kept: the release runs the default ones and says so.
RULEBOOK_NONE, RULEBOOK_GIVEN = "none", "given"
#: How long the ``held_command`` may take, in seconds, before it counts as failed.
HELD_COMMAND_TIMEOUT_S = 20
#: The longest text a card shows: a longer held write is kept but never put up for approval.
CARD_TEXT_MAX = 40000
#: How long a line of the ``held_command``'s answer is kept.
MAX_APPROVAL_CHARS = 300
#: How many random bytes a release key's nonce has (it is written as twice as many hex characters).
NONCE_BYTES = 16
#: What a release key looks like: ``<draft id>:<nonce, 32 hex>`` (ids hold no ``:``).
RELEASE_KEY = re.compile(
    r"^([A-Za-z0-9][A-Za-z0-9_.-]{0,100}):([0-9a-f]{%d})$" % (2 * NONCE_BYTES)
)
#: The ``approval`` a released write's send-log entry carries (with the record's id, never its key):
#: what is proven is that the key was given, not who gave it (see :func:`release`).
RELEASED_BY = "released with its key"
#: How long a held write waits for the operator before it expires.
HELD_DAYS = 7
#: How far back a held write's card says its text already went to the conversation.
HELD_RESEND_DAYS = 7
#: How the send log names its entries (:func:`correspond.sendlog.record_send`): the time first.
LOG_KEY = re.compile(r"^\d{8}T\d{12}Z-")
#: The longest run of a nonce's characters the ``held_command``'s answer may hold and still be kept.
NONCE_FRAGMENT = 8
#: The ``approval`` of a write shown when the command printed no clean link.
QUEUED = "queued for the operator's approval"
#: The ``held_command`` exit status for "this write's action is already settled": nothing waits.
EXIT_SETTLED = 3
#: The ``held_command`` exit status for "a card for this key already waits, with other text".
EXIT_OTHER_TEXT = 4
#: The ``approval`` of a write whose action the approval surface says is already settled.
SETTLED = "already settled on the approval surface; not shown again"
#: The ``approval`` of a write whose card already waits on the approval surface with an earlier text.
WAITS_OTHER_TEXT = (
    "a card for it already waits on the approval surface, but it shows an earlier text"
)
#: The longest fragment (after ``#``) of a link that is kept, and the characters it may hold.
MAX_FRAGMENT_CHARS = 128
_SAFE_FRAGMENT = re.compile(r"[A-Za-z0-9._~/-]+")
#: The most attempts a record can count: more is a damaged count.
MAX_ATTEMPTS = 1000
#: How many withdrawn keys a held record remembers, to answer a release with one truthfully.
REVOKED_MAX = 5
#: What a masked card shows in place of a header value.
MASKED_HEADER = "[not shown: the check masked this write]"
#: The history note of a held write whose text the operator found sent, by another record.
SAME_MARKED_SENT = "the operator marked the same text sent"
#: The history note a held write gets when it expires.
EXPIRED_NOTE = f"expired: held for more than {HELD_DAYS} days"
#: The line of a card between its header and the text.
CARD_TEXT_MARKER = "--- text (as it will be sent) ---"
#: ``stale_when`` naming a conversation that others wrote in after the draft was made.
CONVERSATION_MOVED = "conversation_moved"
#: How the replies to a sent draft are found: ``replies --to draft:<id>``.
REPLY_REFERENCE = "draft:{id}"
#: A precondition is a line of text, not a document.
MAX_PRECONDITION_CHARS = 300
#: What a record keeps of the operator's words besides the text: references, not prose.
MAX_INTENT_CHARS = 300
#: The ``origin`` of a record :func:`reconcile` made for a draft another tool saved.
ADOPTED = "adopted"
#: The channel setting that lets :func:`reconcile` adopt drafts made elsewhere.
ADOPT_SETTING = "adopt_drafts"


def _now(now: datetime | None) -> datetime:
    from correspond.idempotency import now as utc_now

    return now or utc_now()


def _store(store: MutableMapping[str, Any] | None) -> MutableMapping[str, Any]:
    if store is not None:
        return store
    from correspond.stores import draft_store

    return draft_store()


def _shown(record: Mapping[str, Any]) -> dict:
    """The record as listed: everything but the held text."""
    return {k: v for k, v in record.items() if k != "text"}


def _pinned(attachments: Iterable[Attachment], sources: Mapping[str, str]) -> list[dict]:
    pinned = []
    for a in attachments:
        path = a.ref[len("file:") :] if a.ref.startswith("file:") else None
        pinned.append(
            {
                "name": a.name,
                "path": path,
                "sha256": a.sha256,
                "size": a.size,
                "media_type": a.media_type,
                "source": sources.get(a.name or "") or None,
                "shown": None,
            }
        )
    return pinned


def _reread(pinned: Mapping[str, Any]) -> Attachment | None:
    """The pinned file as it is now (``None`` when it is gone): what ``send_draft`` attaches."""
    path = pinned.get("path")
    if not path:
        return None
    try:
        if not stat.S_ISREG(os.stat(path).st_mode):
            return None
        with open(path, "rb") as handle:
            data = handle.read()
    except OSError:
        return None
    return Attachment(
        ref=f"file:{path}",
        media_type=pinned.get("media_type") or "application/octet-stream",
        name=pinned.get("name") or os.path.basename(path),
        size=len(data),
        sha256=hashlib.sha256(data).hexdigest(),
        loader=lambda data=data: data,
    )


def _as_sent(record: Mapping[str, Any], adapter: Any) -> Draft:
    """The draft :func:`send_draft` sends for ``record``: what ``body_hash`` is the fingerprint of.

    A held write's record also carries its ``priority``, ``native`` fields and ``notify``.
    """
    native = dict(record.get("native") or {})
    if record.get("message_id") and "message_id" in adapter.capabilities.draft_fields:
        native["message_id"] = record["message_id"]
    return Draft(
        text=record.get("text") or "",
        title=record.get("subject"),
        reply_to=record.get("thread"),
        priority=record.get("priority"),
        cc=tuple(record.get("cc") or ()),
        bcc=tuple(record.get("bcc") or ()),
        native=native,
        notify=tuple(record.get("notify") or ()),
        attachments=tuple(a for a in map(_reread, record.get("attachments") or ()) if a),
    )


def _set_hashes(record: dict, ref: ConversationRef, adapter: Any) -> None:
    """``body_hash``, and ``content_hash`` where a ``Message-ID`` makes it another one."""
    from correspond.idempotency import fingerprint

    to_send = _as_sent(record, adapter)
    record["body_hash"] = fingerprint(ref.encoded, to_send)
    content = fingerprint(ref.encoded, _unnamed(to_send))
    if content != record["body_hash"]:
        record["content_hash"] = content


def _unnamed(the_draft: Draft) -> Draft:
    """``the_draft`` without a ``Message-ID`` of its own."""
    native = {k: v for k, v in the_draft.native.items() if k != "message_id"}
    return dataclasses.replace(the_draft, native=native)


def _content_hash(record: Mapping[str, Any]) -> str | None:
    """What two records of the same words, to the same conversation, share: ``body_hash`` without the ``Message-ID``, which is each draft's own."""
    return record.get("content_hash") or record.get("body_hash")


def _promises_of(
    record: dict, *, sent_at: datetime, deidentify: Any = "configured", local: bool
) -> None:
    """Set ``record["promises"]`` from the text it still holds (before the text is dropped), dated from the send.

    A gist is a clipped part of the text, so it goes through the configured de-identifier
    (seam 6) like the rest a record keeps about people; the message is already out, so a
    de-identifier that fails leaves ``promises`` empty and says why in ``promises_error``,
    never a gist in clear. ``local`` reads "Friday" in this machine's own zone (the real
    clock is UTC; an injected ``now`` is read as given).
    """
    found = promises.find(
        record.get("text") or "",
        now=sent_at,
        tz=sent_at.astimezone().tzinfo if local else None,
    )
    if found and deidentify == "configured":
        try:
            from correspond.subscriptions import configured_deidentify

            deidentify = configured_deidentify()
        except CorrespondError as error:
            record["promises"], record["promises_error"] = [], str(error)
            return
    if found and deidentify is not None:
        try:
            cleaned = deidentify([p["gist"] for p in found], learn=True)
            if not isinstance(cleaned, list) or len(cleaned) != len(found):
                raise CorrespondError(
                    "the de-identifier did not return one text per gist"
                )
        except Exception as error:  # noqa: BLE001 - the message is out; a gist in clear is not kept
            record["promises"] = []
            record["promises_error"] = f"{type(error).__name__}: {error}"
            return
        found = [{**p, "gist": g} for p, g in zip(found, cleaned)]
    record["promises"] = found
    record.pop("promises_error", None)


def _attempt_key(record: Mapping[str, Any]) -> str:
    """The idempotency key of the record's send: a retry the operator asked for gets a new one.

    A held write keeps the key its caller gave (so the caller's own retry with it never posts
    it a second time); a retry the operator asked for gets the record's own.
    """
    attempt = int(record.get("attempt") or 0)
    if not attempt and record.get("idempotency_key"):
        return str(record["idempotency_key"])
    return f"draft-{record['id']}" + (f"-{attempt}" if attempt else "")


def _attempt_keys(record: Mapping[str, Any]) -> list[str] | None:
    """The idempotency key of each attempt to send ``record``, the first one first; ``None`` when their count is damaged."""
    try:
        latest = int(record.get("attempt") or 0)
    except (TypeError, ValueError, OverflowError):
        return None
    if not 0 <= latest <= MAX_ATTEMPTS:
        return None
    return [_attempt_key({**record, "attempt": n}) for n in range(latest + 1)]


def _attempts(
    record: Mapping[str, Any], sends: Mapping[str, Any] | None
) -> Iterator[tuple[int, dict]]:
    """``(attempt, what its idempotency key did)`` for each attempt to send ``record`` that went out or may have, the latest first.

    An attempt never made, and one the platform refused, are left out. What cannot be read (the
    key's entry, the count of the record's attempts) counts as one that may have gone.
    """
    from correspond.idempotency import FAILED

    if sends is None:
        from correspond.stores import send_store

        sends = send_store()
    keys = _attempt_keys(record)
    if keys is None:
        yield 0, {}
        return
    for attempt, key in reversed(list(enumerate(keys))):
        try:
            entry = sends.get(key)
            entry = None if entry is None else dict(entry)
        except Exception:  # noqa: BLE001 - unreadable: it cannot be said that nothing went
            entry = {}
        if entry is None or entry.get("state") == FAILED:
            continue
        its_own = key != record.get("idempotency_key")
        if its_own or entry.get("fingerprint") in (None, record.get("body_hash")):
            yield attempt, entry  # else the caller's key, used for another message


def _attempted_at(entry: Mapping[str, Any]) -> str:
    return str(entry.get("attempted_at") or "at an unknown time")


def _recipients(ref: ConversationRef, draft: Draft) -> list[str]:
    """Who the message goes to, as ``<channel>:<handle>``: an email's addresses; elsewhere none (a conversation's readers are its audience, not named recipients)."""
    from correspond.ops import _channel_names

    if "email" not in _channel_names(ref):
        return []
    to = ref.id.split("?", 1)[0]
    return [f"email:{a}" for a in (to, *draft.cc, *draft.bcc) if a]


def _verdict(
    subject: Any,
    record: Mapping,
    *,
    when: str,
    ref: ConversationRef,
    rulebook: Any,
    now: datetime,
):
    from correspond import rulebook as rules
    from correspond.ops import _channel_names

    return rules.check(
        subject,
        when=when,
        record=record,
        channel=_channel_names(ref),
        rulebook=rulebook,
        now=now,
    )


def _check_line(verdict: Any, when: str) -> dict:
    return {
        "when": when,
        "outcome": verdict.outcome,
        "line": verdict.line(),
        "rules": dict(verdict.rules),
    }


def _state_of(record: Mapping[str, Any], verdict: Any) -> str:
    """``ready`` when the send-time rules pass and every tailored attachment was shown, else ``drafted``."""
    unshown = [
        a
        for a in record.get("attachments") or ()
        if a.get("source") and not a.get("shown")
    ]
    return "drafted" if verdict.blocked or unshown else "ready"


def _moved(record: Mapping[str, Any], now: datetime) -> str | None:
    """Why the record is stale by its ``stale_when`` date, or ``None``."""
    when = record.get("stale_when")
    if not when or when == CONVERSATION_MOVED:
        return None
    from correspond.rulebook import _as_time

    moment = _as_time(when)
    return (
        f"stale_when {when} has passed" if moment is not None and moment < now else None
    )


def _set_state(record: dict, state: str, now: datetime, note: str | None = None) -> None:
    if record.get("state") == state and not note:
        return
    record["state"], record["state_at"] = state, now.isoformat()
    entry = {"state": state, "at": now.isoformat()}
    if note:
        entry["note"] = note
    record.setdefault("history", []).append(entry)


def _failure(error: str, kind: str, **extra: Any) -> dict:
    return {"ok": False, "error": error, "error_kind": kind, **extra}


def _new_record(
    parsed: ConversationRef,
    the_draft: Draft,
    *,
    now: datetime,
    sources: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """A new record for ``the_draft``, every field at its default: what :func:`draft` and a held write fill in."""
    return {
        "id": "d" + secrets.token_hex(6),
        "ref": parsed.encoded,
        "account": None,
        "platform_draft_id": None,
        "message_id": None,
        "thread": the_draft.reply_to,
        "recipients": _recipients(parsed, the_draft),
        "subject": the_draft.title,
        "body_hash": None,  # set by the caller, from the draft as it will be sent
        "attachments": _pinned(the_draft.attachments, sources or {}),
        "intent": None,
        "send_by": None,
        "origin": "correspond",
        "preconditions": [],
        "stale_when": None,
        "seen_through": None,
        "expects_reply": False,
        "require_check": False,
        "check": None,
        "state": None,
        "state_at": None,
        "sent": None,
        "attempt": 0,
        "created_at": now.isoformat(),
        "history": [],
        # draft-only fields the send needs; ``text`` is dropped once sent
        "text": the_draft.text,
        "cc": list(the_draft.cc),
        "bcc": list(the_draft.bcc),
    }


def draft(
    ref: str | ConversationRef,
    text: str,
    *,
    title: str | None = None,
    reply_to: str | None = None,
    cc: Iterable[str] = (),
    bcc: Iterable[str] = (),
    attachments: Iterable[Attachment] = (),
    sources: Mapping[str, str] | None = None,
    send_by: str | None = None,
    expects_reply: bool = False,
    preconditions: Iterable[str] = (),
    intent: str | None = None,
    stale_when: str | None = None,
    seen_through: str | datetime | None = None,
    dry_run: bool = False,
    require_check: bool = False,
    store: MutableMapping[str, Any] | None = None,
    registry: Mapping[str, Any] | None = None,
    rulebook: Any = None,
    now: datetime | None = None,
) -> dict:
    """Make the outbound record for a message, and its platform draft where the channel has one.

    The rulebook runs first with ``when="draft"``: a ``block`` finding creates nothing, on
    any channel (``error_kind`` ``rulebook``). ``attachments`` are pinned by hash;
    ``sources`` names, per attachment name, the command that rendered a tailored one (it
    must be shown before the record is ``ready``: :func:`mark`). ``send_by`` is a date or
    time the send-time rules hold it to; ``stale_when`` a date after which it is stale, or
    ``conversation_moved`` (then ``seen_through`` defaults to now, and others writing in
    the conversation after it make the send stop). ``dry_run`` checks and shows the record
    without storing it or touching the platform. ``require_check`` is kept with the
    record, and its send then requires a real ``before_send`` check.
    """
    from correspond import ops

    current = _now(now)
    adapter, parsed = ops._adapter_for(ref, "send", registry)
    attachments = tuple(attachments)
    the_draft = Draft(
        text=text,
        title=title,
        reply_to=reply_to,
        cc=tuple(cc),
        bcc=tuple(bcc),
        attachments=attachments,
    )
    if intent and len(intent) > MAX_INTENT_CHARS:
        return _failure(
            f"intent is a line (at most {MAX_INTENT_CHARS} characters), not text",
            "validation",
        )
    unpinned = [a.name or a.ref for a in attachments if not a.ref.startswith("file:")]
    if unpinned:  # the send re-reads each file by its path: anything else could never go
        return _failure(
            f"a draft attaches local files only (it pins them by path and hash): {', '.join(unpinned)}",
            "validation",
        )
    # what the channel cannot carry is refused now, as send would refuse it
    problem = ops._feature_check(adapter, the_draft)
    if problem:
        return _failure(problem, "validation")
    conditions = [str(p).strip() for p in preconditions if str(p).strip()]
    if any(len(c) > MAX_PRECONDITION_CHARS for c in conditions):
        return _failure(
            f"a precondition is a line of at most {MAX_PRECONDITION_CHARS} characters",
            "validation",
        )
    if stale_when and stale_when != CONVERSATION_MOVED:
        from correspond.rulebook import _as_time

        if _as_time(stale_when) is None:
            return _failure(
                f"stale_when is a date, a time or {CONVERSATION_MOVED!r}, not {stale_when!r}",
                "validation",
            )
    if send_by:
        from correspond.rulebook import _as_time

        if _as_time(send_by) is None:
            return _failure(f"send_by is a date or a time, not {send_by!r}", "validation")
    if seen_through is None and stale_when == CONVERSATION_MOVED:
        seen_through = current
    seen = parse_time(seen_through) if seen_through is not None else None
    from correspond.idempotency import fingerprint

    record = _new_record(parsed, the_draft, now=current, sources=sources)
    record.update(
        intent=intent,
        send_by=send_by,
        preconditions=[{"text": c, "met": None} for c in conditions],
        stale_when=stale_when,
        seen_through=seen.isoformat() if seen else None,
        expects_reply=bool(expects_reply),
        require_check=bool(require_check),
    )
    from correspond import rulebook as rules

    try:
        at_draft = _verdict(
            the_draft, record, when="draft", ref=parsed, rulebook=rulebook, now=current
        )
        at_send = _verdict(
            the_draft, record, when="send", ref=parsed, rulebook=rulebook, now=current
        )
    except rules.RulebookUnavailable as error:
        return _failure(
            f"{error}; no draft is made", "rulebook_unavailable", needs_operator=True
        )
    except rules.RulebookError as error:
        return _failure(str(error), "validation")
    if at_draft.blocked:
        return _failure(
            at_draft.reason(),
            at_draft.error_kind or "rulebook",
            check=_check_line(at_draft, "draft"),
            findings=[f.to_dict() for f in at_draft.findings],
            dry_run=dry_run,
        )
    record["check"] = _check_line(at_send, "send")
    _set_state(record, _state_of(record, at_send), current, note="drafted")
    plan: dict[str, Any] = {}
    save = getattr(adapter, "save_draft", None)
    if callable(save) and not dry_run:
        try:
            saved: SendResult = save(parsed, the_draft)
        except ChannelError as error:
            return _failure(f"the platform draft could not be made: {error}", error.kind)
        if not saved.ok:
            return _failure(
                saved.error or "the platform draft could not be made",
                saved.error_kind or "unavailable",
            )
        record["platform_draft_id"] = (saved.plan or {}).get("platform_draft_id")
        record["message_id"] = saved.message_id
        record["account"] = saved.account.id if saved.account else None
        plan = {k: v for k, v in (saved.plan or {}).items() if k != "text"}
    elif callable(save):
        plan = {"platform_draft": f"would be saved by {adapter.name}"}
    else:
        plan = {
            "platform_draft": f"{adapter.name} has no drafts: correspond holds the text until the send"
        }
    # a dry run of a channel that picks the Message-ID when saving cannot know the hash yet
    if not (dry_run and callable(save)):
        _set_hashes(record, parsed, adapter)
    if not dry_run:
        records = _store(store)
        while record["id"] in records:  # never overwrite another record
            record["id"] = "d" + secrets.token_hex(6)
        records[record["id"]] = record
    return {
        "ok": True,
        "dry_run": dry_run,
        "draft": _shown(record),
        "plan": plan,
        "findings": [f.to_dict() for f in at_draft.findings],
    }


def get(draft_id: str, *, store: Mapping[str, Any] | None = None) -> dict:
    """The record ``draft_id`` as listed (without its text); :class:`CorrespondError` when there is none."""
    records = _store(store)  # type: ignore[arg-type]
    if draft_id not in records:
        raise CorrespondError(f"no draft {draft_id!r} (`correspond drafts` lists them)")
    return _shown(records[draft_id])


def _listable(record: Any, key: str) -> str | None:
    """Why the ``record`` kept under ``key`` cannot be listed (not a record, a copy of another, or a field the listing needs is damaged), else None."""
    if not isinstance(record, Mapping):
        return "not a record"
    if missing := [k for k in ("id", "ref") if not isinstance(record.get(k), str)]:
        return f"no {' and no '.join(missing)}"
    if record["id"] != key:
        return f"it says it is {record['id']!r}"
    if not isinstance(record.get("state") or "", str):
        return f"its state is {record['state']!r}"
    if not isinstance(record.get("message_id") or "", str):
        return f"its message_id is {record['message_id']!r}"
    if not isinstance(record.get("history") or [], list):
        return "its history is not a list"
    held = record.get("held") or {}
    if not isinstance(held, Mapping):
        return "its held part is not a record"
    times = {k: record.get(k) for k in ("created_at", "state_at")}
    for name, value in {**times, "held at": held.get("at")}.items():
        try:
            parse_time(value)
        except CorrespondError as error:
            return f"{name}: {error}"
        if value and not isinstance(value, str):
            return f"{name}: {value!r} is not a time"
    return None


def _records_read(
    records: Mapping[str, Any],
) -> Iterator[tuple[str, dict | None, str | None]]:
    """``(key, record, None)`` for each record that can be read, by key, and ``(key, what there is of it, why)`` for a damaged one (``None`` when it is no record at all)."""
    for key in sorted(records):
        record = None
        try:
            record = records[key]
            problem = _listable(record, key)
        except KeyError:
            if key not in list(records):  # deleted since the folder was listed
                continue
            problem = "its name is no record's, or it is a link to nothing"
        except Exception as error:  # noqa: BLE001 - one bad record never hides the others
            problem = f"{type(error).__name__}: {error}"
        yield key, record if isinstance(record, Mapping) else None, problem


def _file_name(key: Any) -> str:
    """A record's name as text that can be stored and shown, whatever bytes its file's name has."""
    return str(key).encode("utf-8", "backslashreplace").decode("utf-8")


def drafts(
    *,
    state: str | None = None,
    expects_reply: bool | None = None,
    since: str | datetime | None = None,
    unreadable: list[str] | None = None,
    store: Mapping[str, Any] | None = None,
    now: datetime | None = None,
) -> list[dict]:
    """The records, oldest first, without their text: in one ``state``, only those that do (or do not) ``expects_reply``, changed since a time.

    Reads only. A ``held`` record past :data:`HELD_DAYS` is listed with ``held_expired``
    true (:func:`held_expired`); it is ended when a write is next kept or a release asked.

    A record that cannot be read (its file is cut off, or holds something else) raises
    :class:`CorrespondError` naming it. Pass a list as ``unreadable`` to have the others
    listed instead: the names of the damaged ones are added to it, whatever the filters.
    """
    if state is not None and state not in DRAFT_STATES:
        raise ValueError(f"state is one of {', '.join(DRAFT_STATES)}, not {state!r}")
    floor = parse_time(since) if since else None
    records = _store(store)  # type: ignore[arg-type]
    current = _now(now)
    found = []
    for key, record, problem in _records_read(records):
        if problem:
            if unreadable is None:
                raise CorrespondError(f"draft record {key!r} cannot be read: {problem}")
            unreadable.append(_file_name(key))
            continue
        if state is not None and record.get("state") != state:
            continue
        if (
            expects_reply is not None
            and bool(record.get("expects_reply")) != expects_reply
        ):
            continue
        changed = parse_time(record.get("state_at") or record.get("created_at"))
        if floor is not None and (changed is None or changed < floor):
            continue
        shown = _shown(record)
        if held_expired(record, now=current):
            shown["held_expired"] = True
        found.append(shown)
    return sorted(found, key=lambda r: r.get("created_at") or "")


def mark(
    draft_id: str,
    *,
    shown: Mapping[str, str] | None = None,
    met: Mapping[str, bool] | None = None,
    abandon: bool = False,
    retry: bool = False,
    sent: bool | str = False,
    store: MutableMapping[str, Any] | None = None,
    registry: Mapping[str, Any] | None = None,
    rulebook: Any = None,
    sent_log: MutableMapping[str, Any] | None = None,
    sends: Mapping[str, Any] | None = None,
    deidentify: Any = "configured",
    now: datetime | None = None,
) -> dict:
    """Record what an agent or the operator established about a draft, and recompute its state.

    ``shown`` maps an attachment's name to a link to where the operator saw it; ``met`` maps a
    precondition (its text, or its 1-based number) to whether it is met; ``abandon`` ends
    the record. ``retry`` reopens a ``failed`` record whose send may have gone out, once
    the operator has checked it did not: its next send gets a new idempotency key (the old
    one stays bound to the attempt that may have gone out). On any open record it also
    dismisses the messages in Sent that stopped its send because they have its text: the
    operator looked, and none is its copy (one found later stops it again). Copies that no
    refusal has named yet are named first, and nothing changes until it is asked again. A
    ``held`` write is retried only when a send of it was tried and never confirmed (its key in
    ``sends``): the first call says when, and changes nothing (as for copies); the same call again withdraws
    its card's key and leaves it ``held``, so that its next send asks the check, which shows a
    new card if it holds it. ``sent`` is the way out of a
    record the mailbox could not settle ("CHECK BY HAND") when the operator found that it
    went: the sent copy's ``Message-ID`` (``True`` keeps the draft's own, which a copy the
    mailbox could not match does not carry: give the copy's), or, on a channel without
    Message-IDs, the platform's own id for it (``True`` when it is not known). The record becomes ``sent``
    (no text kept, its promises read first) and its send-log entry is settled, dated from
    when the draft last sat in Drafts so ``replies --to draft:<id>`` finds the answers;
    ``abandon`` would have recorded the wrong state. A record found discarded can be marked
    sent (it was wrong), and so can an abandoned or expired one whose send may have gone out; a sent or otherwise abandoned one changes no more. ``sent`` looks for
    another record with that ``Message-ID``: the damaged ones, which it cannot look in, are
    named under ``unreadable`` in the answer (a damaged one whose ``Message-ID`` can be
    read is compared all the same). The other ``held`` records of the same text to the same
    conversation are settled with it, as by any send that goes out (``held_settled``): no card
    of theirs posts it again (``held_not_settled``: those whose record could not be written).
    One with a copy of its own in Drafts stays held. Off email, what is no ``Message-ID`` settles only a record whose
    send was tried.
    """
    records = _store(store)
    unreadable: list[str] = []
    others_settled: list[str] = []
    not_settled: list[str] = []
    if draft_id not in records:
        return _failure(
            f"no draft {draft_id!r} (`correspond drafts` lists them)", "not_found"
        )
    record = dict(records[draft_id])
    if record.get("state") in (SENT, ABANDONED) and not (
        sent
        and record.get("state") == ABANDONED
        and (record.get("discarded") or any(_attempts(record, sends)))
    ):
        return _failure(
            f"{draft_id} is {record['state']}: it changes no more", "validation"
        )
    if sent and retry:
        return _failure("a draft is either sent or retried, not both", "validation")
    current = _now(now)
    record["attachments"] = [dict(a) for a in record.get("attachments") or ()]
    for name, link in (shown or {}).items():
        matching = [a for a in record["attachments"] if a.get("name") == name]
        if not matching:
            return _failure(f"{draft_id} pins no attachment {name!r}", "validation")
        for a in matching:
            a["shown"] = str(link)
    record["preconditions"] = [dict(p) for p in record.get("preconditions") or ()]
    for which, value in (met or {}).items():
        by_text = [p for p in record["preconditions"] if p.get("text") == which]
        index = int(which) - 1 if str(which).isdigit() and not by_text else None
        matching = (
            [record["preconditions"][index]]
            if index is not None and 0 <= index < len(record["preconditions"])
            else [p for p in record["preconditions"] if p.get("text") == which]
        )
        if not matching:
            return _failure(f"{draft_id} has no precondition {which!r}", "validation")
        for p in matching:
            p["met"] = bool(value)
    if retry:
        copies = _copies_waiting(record) if record.get("origin") != ADOPTED else []
        tried = _held_attempt(record, sends)
        if tried is not None and tried.get("state") == "sent":
            return _failure(
                f"{draft_id} went out ({_attempted_at(tried)}): `send-draft {draft_id}` settles it, and posts nothing",
                "validation",
            )
        if record.get("state") != "failed" and not copies and tried is None:
            return _failure(
                f"{draft_id} is {record.get('state')}: only a failed send is retried, or a draft stopped by a copy in Sent",
                "validation",
            )
        shown_to_them = (record.get("mailbox") or {}).get("shown") or ()
        if set(copies) - set(shown_to_them):  # not named to anyone yet: say them first
            records[draft_id] = _with_copies_shown(records[draft_id])
            return _failure(
                f"{_copies_said(record)} (nothing changed yet: once they have looked at each, the same command again)",
                "unconfirmed",
            )
        held = dict(record.get("held") or {})
        if tried is not None and not copies:
            tried_at = _attempted_at(tried)
            if held.get("retry_asked") != tried_at:  # not named to anyone yet, either
                asked = {**held, "retry_asked": tried_at}
                records[draft_id] = {**records[draft_id], "held": asked}
                return _failure(
                    f"a send of {draft_id} was tried ({tried_at}) and may have gone out, or may still be under way: "
                    f"{_held_ways_out(record)} (nothing changed yet: once they have looked, the same command again, "
                    f"then `send-draft {draft_id}`)",
                    "unconfirmed",
                )
        note = "retry: the operator checked it did not go out"
        box = dict(record.get("mailbox") or {})
        if copies:
            box["dismissed"] = sorted({*(box.get("dismissed") or ()), *copies})
            box.pop("shown", None)
        box["retried_at"] = current.isoformat()  # it is still to go: never discarded
        record["mailbox"] = box
        if record.get("state") == "failed":
            record["attempt"] = int(record.get("attempt") or 0) + 1
            _set_state(record, "drafted", current, note=note)
        elif tried is not None:  # still held, with no key: only a new hold shows a card
            record["attempt"] = int(record.get("attempt") or 0) + 1
            for name in ("approval", "approval_error", "retry_asked", "unconfirmed"):
                held.pop(name, None)
            held = _withdrawn(held, "the write was retried since")
            record["held"] = {**held, "at": current.isoformat()}  # waits anew
            _set_state(record, HELD, current, note=note)
        else:  # nothing was tried yet: the same draft, with its key and what it waits for
            _set_state(record, record["state"], current, note=note)
    if sent and abandon:
        return _failure("a draft is either sent or abandoned, not both", "validation")
    if sent:
        from correspond.ops import MAX_REFERENCE_CHARS, _channel_names

        message_id = sent if isinstance(sent, str) else record.get("message_id")
        by_message_id = "email" in _channel_names(ConversationRef.parse(record["ref"]))
        if by_message_id and not message_id:
            return _failure(
                f"{draft_id} has no Message-ID: give the sent copy's", "validation"
            )
        if by_message_id and isinstance(sent, str) and not MESSAGE_ID_LIKE.match(sent):
            return _failure(
                f"{sent!r} is not a Message-ID (<id@host>): give the sent copy's, or none to keep the draft's own",
                "validation",
            )
        one_word = isinstance(sent, str) and sent.isprintable() and sent.split() == [sent]
        if isinstance(sent, str) and not by_message_id:
            if not one_word or len(sent) > MAX_REFERENCE_CHARS:
                return _failure(
                    "that is not a message's id (one word): give the one the platform shows, or `true` when it is not known",
                    "validation",
                )
        named = by_message_id or MESSAGE_ID_LIKE.match(message_id or "")
        if not named and not any(_attempts(record, sends)):
            return _failure(
                f"no send of {draft_id} was tried, so there is none to settle (`draft-mark {draft_id} --abandon` ends it)",
                "validation",
            )
        log = sent_log
        if log is None:
            from correspond.stores import sent_store

            log = sent_store()
        # a copy is one draft's: a slipped paste must not make two claim it (its own log entries, retries included, do not count)
        own_entries = REPLY_REFERENCE.format(id=draft_id)
        own_keys = _attempt_keys(record) or ()

        def is_own(entry: Mapping[str, Any]) -> bool:
            """Whether a log entry is a send of this very record, whatever that send rests on."""
            return entry.get("rests_on") == own_entries or (
                entry.get("idempotency_key") in own_keys
                and entry.get("fingerprint") == record.get("body_hash")
            )

        others = [
            (key, other, problem)
            for key, other, problem in _records_read(records)
            if draft_id not in (key, (other or {}).get("id"))
        ]
        unreadable = [
            _file_name(key)
            for key, other, problem in others
            if problem and not isinstance((other or {}).get("message_id"), str)
        ]

        def could_be_it(where: Any) -> bool:
            """A Message-ID is one message's anywhere; a platform may number each conversation's."""
            return by_message_id or where in (None, record["ref"])

        ids = (
            (r or {}).get("message_id")
            for _, r, _ in others
            if could_be_it((r or {}).get("ref"))
        )
        claimed = {i for i in ids if isinstance(i, str)} | {
            e.get("message_id")
            for k, e in log.items()
            if k != record.get("sent")
            and isinstance(e, Mapping)
            and not is_own(e)
            and could_be_it(e.get("conversation"))
        }
        if message_id and message_id in claimed:
            return _failure(
                f"{message_id} is already another draft's or log entry's sent copy",
                "validation",
            )
        # the earliest it could have gone: replies are read from there (the operator may mark it days later)
        went = (
            (record.get("mailbox") or {}).get("last_in_drafts")
            or record.get("created_at")
            or current.isoformat()
        )
        _promises_of(
            record,
            sent_at=parse_time(went) or current,
            deidentify=deidentify,
            local=False,
        )
        record.pop("text", None)
        record["message_id"] = message_id
        record["sent_via"] = "operator"
        if record.get("held"):
            record["held"] = {**record["held"], "settled_by": "operator"}
        record.pop("discarded", None)
        record["sent"] = record.get("sent") or next(
            (k for k, e in log.items() if isinstance(e, Mapping) and is_own(e)), None
        )
        _settle_sent_log(
            record,
            {"message_id": message_id, "sent_at": went},
            log,
            current,
            by="operator",
        )
        _set_state(record, SENT, current, note="marked sent by the operator")
        records[draft_id] = record
        others_settled, not_settled = _settle_same(
            records, record, by="operator", note=SAME_MARKED_SENT, now=current
        )
    elif abandon:
        _set_state(record, ABANDONED, current, note="abandoned")
    else:
        recomputed = _recheck(record, registry=registry, rulebook=rulebook, now=current)
        if isinstance(recomputed, dict):
            return recomputed
    records[draft_id] = record
    beside = {
        "unreadable": unreadable,
        "held_settled": others_settled,
        "held_not_settled": not_settled,
    }
    return {
        "ok": True,
        "draft": _shown(record),
        **{k: v for k, v in beside.items() if v},
    }


def _held_attempt(
    record: Mapping[str, Any], sends: Mapping[str, Any] | None
) -> dict | None:
    """What the idempotency key of a held write did, when its send was tried and went or may have; ``None`` for one never tried, and for any other record."""
    return _open_attempt(record, sends) if record.get("state") == HELD else None


def _open_attempt(
    record: Mapping[str, Any], sends: Mapping[str, Any] | None
) -> dict | None:
    """What the idempotency key ``record`` is to be sent with did already, when that send went or may have."""
    attempt, entry = next(_attempts(record, sends), (None, None))
    return entry if attempt == (record.get("attempt") or 0) else None


def _mark_it_sent(record: Mapping[str, Any]) -> str:
    """What the operator does to find a send that was never confirmed, and to say that it went."""
    from correspond.ops import _channel_names

    where, its_id = record["ref"], "its id, or true"
    if "email" in _channel_names(ConversationRef.parse(record["ref"])):
        where, its_id = "Sent", "the Message-ID of the sent copy"
    return f"the operator looks in {where}, then `draft-mark {record['id']} --sent <{its_id}>` if it is there"


def _held_ways_out(record: Mapping[str, Any]) -> str:
    """How the operator settles a held write whose send was never confirmed."""
    return f"{_mark_it_sent(record)}, or `draft-mark {record['id']} --retry` if it is not"


def _nothing_sent(record: Mapping[str, Any], sends: Mapping[str, Any] | None) -> str:
    """ "Nothing was sent", or what can be said of a record whose send was tried."""
    tried = next((_attempted_at(e) for _, e in _attempts(record, sends)), None)
    if tried is None:
        return "nothing was sent"
    return (
        f"a send of it was tried ({tried}) and may have gone out; nothing was posted by this call; "
        f"{_mark_it_sent(record)}"
    )


def _recheck(record: dict, *, registry: Any, rulebook: Any, now: datetime) -> dict | None:
    """Re-run the send-time rules on a record and set its state (a failure dict when the rules cannot run)."""
    from correspond import rulebook as rules

    if (
        record.get("origin") == ADOPTED
    ):  # its text is in the mailbox: drafts-sync checks it
        return None
    ref = ConversationRef.parse(record["ref"])
    if record.get("state") not in ("stale", "failed", HELD) and (
        why := _moved(record, now)
    ):
        record["stale_reason"] = why
        _set_state(record, "stale", now, note=why)
    subject = Draft(
        text=record.get("text") or "",
        title=record.get("subject"),
        attachments=tuple(a for a in map(_reread, record.get("attachments") or ()) if a),
    )
    try:
        verdict = _verdict(
            subject, record, when="send", ref=ref, rulebook=rulebook, now=now
        )
    except rules.RulebookUnavailable as error:
        return _failure(str(error), "rulebook_unavailable", needs_operator=True)
    except rules.RulebookError as error:
        return _failure(str(error), "validation")
    record["check"] = _check_line(verdict, "send")
    if record.get("state") in ("drafted", "ready"):
        _set_state(record, _state_of(record, verdict), now)
    return None


def _not_sent(
    record: Mapping[str, Any],
    error: str,
    *,
    kind: str = "validation",
    dry_run: bool = False,
    plan: Mapping[str, Any] | None = None,
) -> SendResult:
    """A send of ``record`` that was not attempted: nothing was posted."""
    return SendResult(
        ok=False,
        channel=ConversationRef.parse(record["ref"]).channel,
        conversation=record["ref"],
        operation="send",
        dry_run=dry_run,
        plan={"draft": record["id"], **(plan or {})},
        error=error,
        error_kind=kind,
    )


def _held_plan(record: Mapping[str, Any]) -> dict:
    """What a result says of a held record: its id, and what its approval surface answered."""
    held = record.get("held") or {}
    went = held.get("already_sent") or {}
    return {
        "held_draft": record["id"],
        **{k: held[k] for k in ("approval", "approval_error") if held.get(k)},
        **(
            {"already_sent": went.get("where"), "already_sent_at": went.get("at")}
            if went
            else {}
        ),
        **{
            k: held[k]
            for k in ("may_have_gone", "unreadable", "unreadable_sends")
            if held.get(k)
        },
    }


def send_draft(
    draft_id: str,
    *,
    dry_run: bool = False,
    store: MutableMapping[str, Any] | None = None,
    registry: Mapping[str, Any] | None = None,
    before_send: Any = None,
    require_check: bool = False,
    rulebook: Any = None,
    override: Any = None,
    reason: str | None = None,
    sent_log: MutableMapping[str, Any] | None = None,
    sends: MutableMapping[str, Any] | None = None,
    deidentify: Any = "configured",
    held_runner: Callable[..., Any] = subprocess.run,
    now: datetime | None = None,
) -> SendResult:
    """Send the record ``draft_id``: every send-time check runs again, against the record.

    The pinned files are read again (a changed hash, or a file gone, stops it), a
    ``stale`` record, a passed ``send_by`` and a precondition not marked met stop it (each
    rule overridable as on ``send``), ``seen_through`` stops it when others wrote since (and
    marks the record stale), then the ``before_send`` check. The send carries the record's
    ``Message-ID`` where the channel takes one, an idempotency key bound to the record (a
    retry never posts twice; a draft whose key another call took and never settled becomes
    ``failed``, for the operator to look and ``--retry``), and ``rests_on="draft:<id>"``, so ``replies --to draft:<id>``
    finds the answers. Once sent, the record names the send's log entry and keeps no text.

    A ``held`` record asks the check again: an approval given through the check itself
    (it now lets the write go) sends it and the record becomes ``sent``; a check that holds
    it again leaves it ``held``, shown no second time. A draft whose check holds it becomes
    ``held`` (and is shown for approval where a ``held_command`` is configured;
    ``held_runner`` runs it).

    A draft whose text :func:`reconcile` last found in Sent, to its people, without being
    able to say it is its copy, is not sent (``unconfirmed``): the operator may have sent it
    from the mail client.
    """
    records = _store(store)
    if draft_id not in records:
        raise CorrespondError(f"no draft {draft_id!r} (`correspond drafts` lists them)")
    record = dict(records[draft_id])
    if record.get("origin") == ADOPTED:  # its text is in the mailbox, never held here
        return _not_sent(
            record,
            f"{draft_id} was adopted from the mailbox's Drafts: correspond does not hold its text, so send it from the mail client (`drafts-sync` then marks it sent)",
            dry_run=dry_run,
        )
    if record.get("state") not in OPEN_STATES:
        return _not_sent(
            record,
            f"{draft_id} is {record.get('state')}: only a draft not yet sent or abandoned can be sent",
            dry_run=dry_run,
        )
    return _send(
        records,
        record,
        dry_run=dry_run,
        registry=registry,
        before_send=before_send,
        require_check=require_check,
        rulebook=rulebook,
        override=override,
        reason=reason,
        sent_log=sent_log,
        sends=sends,
        deidentify=deidentify,
        held_runner=held_runner,
        now=now,
    )


def _copies_waiting(record: Mapping[str, Any]) -> list[str]:
    """The messages in Sent that have ``record``'s text and went to its people, as :func:`reconcile` found them, without those the operator dismissed (``draft-mark --retry``)."""
    box = record.get("mailbox") or {}
    dismissed = set(box.get("dismissed") or ())
    return [c for c in box.get("copies") or () if c not in dismissed]


def _copies_said(record: Mapping[str, Any]) -> str | None:
    """The copies in Sent that wait for the operator, and the way out of each case; ``None`` when none waits."""
    copies = _copies_waiting(record)
    if not copies:
        return None
    draft_id = record["id"]
    named = ", ".join(copies)  # each one: the operator's word is on what they were shown
    plain = all(MESSAGE_ID_LIKE.match(c) for c in copies)
    if record.get("origin") == ADOPTED:  # correspond never sends it: nothing to retry
        otherwise = f"`draft-mark {draft_id} --abandon` to stop following it"
    else:
        otherwise = f"`draft-mark {draft_id} --retry` if none is"
    return (
        f"{len(copies)} message(s) in Sent with its text, to its recipients ({named}): look there, then "
        f"`draft-mark {draft_id} --sent <Message-ID>` if one is its copy{'' if plain else ' (`--sent true` for one without an <id@host>)'}, or {otherwise}"
    )


def _with_copies_shown(record: Mapping[str, Any]) -> dict:
    """``record``, noting that the copies that wait were named to whoever asked: ``--retry`` dismisses only those."""
    box = dict(record.get("mailbox") or {})
    return {**record, "mailbox": {**box, "shown": _copies_waiting(record)}}


def _copy_waits(record: Mapping[str, Any]) -> str | None:
    """Why ``record`` may be out already: the mailbox showed its text in Sent, to its people, and could not say it is its copy. ``None`` when nothing says so, or once the operator looked at those copies."""
    said = _copies_said(record)
    return said and f"it may have been sent already, so nothing was sent: {said}"


def _send(
    records: MutableMapping[str, Any],
    record: dict,
    *,
    dry_run: bool,
    registry: Mapping[str, Any] | None,
    before_send: Any,
    require_check: bool,
    rulebook: Any,
    override: Any,
    reason: str | None,
    sent_log: MutableMapping[str, Any] | None,
    sends: MutableMapping[str, Any] | None,
    deidentify: Any,
    held_runner: Callable[..., Any],
    now: datetime | None,
    approval: str | None = None,
    sent_note: str = "sent",
    stop_if: Callable[[], str] | None = None,
) -> SendResult:
    """Send ``record`` through :func:`correspond.ops.send` and record what became of it: the path :func:`send_draft` and :func:`release` share."""
    from correspond import ops

    draft_id = record["id"]
    current = _now(now)
    if (why := _copy_waits(record)) is not None:
        if not dry_run:
            latest = records.get(draft_id)
            if latest == record:  # else settled or marked meanwhile: left as it is now
                records[draft_id] = _with_copies_shown(record)
        return _not_sent(record, why, kind="unconfirmed", dry_run=dry_run)
    if record.get("state") not in ("stale", "failed", HELD) and (
        why := _moved(record, current)
    ):
        record["stale_reason"] = why
        _set_state(record, "stale", current, note=why)
        if not dry_run:
            records[draft_id] = record
    # a failed record goes through with the key of the attempt that may have gone out: the
    # send posts nothing new, it reads back, and finds it (sent) or says it cannot tell
    adapter, ref = ops._adapter_for(record["ref"], "send", registry)
    to_send = _as_sent(record, adapter)
    result = ops.send(
        ref,
        to_send,
        dry_run=dry_run,
        registry=registry,
        before_send=before_send,
        require_check=require_check or bool(record.get("require_check")),
        idempotency_key=_send_key(record, sends),
        sends=sends,
        audience=record.get("audience"),
        seen_through=record.get("seen_through"),
        approval=approval,
        rests_on=record.get("rests_on") or REPLY_REFERENCE.format(id=draft_id),
        sent_log=sent_log,
        rulebook=rulebook,
        override=override,
        reason=reason,
        record={k: v for k, v in record.items() if k != "text"},
        drafts_store=records,
        held_runner=held_runner,
        stop_if=stop_if,
    )
    if dry_run:
        return result
    if (
        result.plan.get("held_draft") == draft_id
    ):  # the check held it: the record is held now
        record = dict(records[draft_id])
    may_have_gone = result.error_kind in ops.MAY_HAVE_GONE_OUT and bool(
        result.plan.get("sent_record")
        or "sent_log" in result.plan  # its send record could not be written
    )
    overtaken = (  # another call has the key: a draft's own way out is --retry
        result.error_kind == "unconfirmed"
        and not may_have_gone
        and record.get("state") != HELD  # its key is the operator's: it waits
    )
    if not result.ok:
        try:
            latest = records.get(draft_id)
            is_sent = isinstance(latest, Mapping) and latest.get("state") == SENT
            settled = isinstance(latest, Mapping) and (  # by hand, or by another send
                latest.get("state") == ABANDONED
                or _attempt_key(latest) != _attempt_key(record)
            )
        except Exception:  # noqa: BLE001 - what came of this call is written all the same
            latest, is_sent, settled = record, False, False
        # a call that may have posted says so on any record that is not sent
        if is_sent or (
            not may_have_gone and (settled or (overtaken and latest != record))
        ):
            # the record as it is now stands: what this call has would undo it
            use_sent = is_sent and not may_have_gone
            answer = _already_sent(latest, sent_log) if use_sent else result
            return dataclasses.replace(answer, plan={**answer.plan, "draft": draft_id})
    if result.ok:
        # what the message promised, as gists with dates: read before the text is dropped
        _promises_of(record, sent_at=current, deidentify=deidentify, local=now is None)
        record.pop("text", None)
        record["sent"] = result.plan.get("sent_record") or record.get("sent")
        record["message_id"] = result.message_id or record.get("message_id")
        if record.get("held"):  # a held write that went: a retry of it is not shown again
            record["url"] = result.url
            record["held"] = {
                **record["held"],
                "settled_by": "release" if approval else "send",
            }
        _set_state(record, SENT, current, note=sent_note)
        if (
            result.plan.get("idempotency_outcome") == "read_back"
        ):  # an earlier attempt, confirmed by reading back
            try:
                log = sent_log
                if log is None:
                    from correspond.stores import sent_store

                    log = sent_store()
                _settle_sent_log(
                    record,
                    {"message_id": result.message_id},
                    log,
                    current,
                    by="read_back",
                )
            except Exception as error:  # noqa: BLE001 - the message went out: the record must say so
                result = dataclasses.replace(
                    result,
                    plan={
                        **result.plan,
                        "sent_log": f"not settled: {type(error).__name__}: {error}",
                    },
                )
        discard = getattr(adapter, "discard_draft", None)
        if callable(discard) and record.get("origin") != HELD:  # a held send saved none
            # the saved copy could be sent a second time from a mail client; with no place known
            # (no APPENDUID) the adapter says so, and that note reaches the plan
            record["platform_draft"] = discard(record.get("platform_draft_id"))
            result = dataclasses.replace(
                result, plan={**result.plan, "platform_draft": record["platform_draft"]}
            )
    elif result.error_kind == "conversation_moved" and record.get("state") == HELD:
        _set_state(record, HELD, current, note=f"not released: {result.error}")
    elif result.error_kind == "conversation_moved" and record.get("state") != "stale":
        record["stale_reason"] = (
            "others wrote in the conversation after the draft was made"
        )
        _set_state(record, "stale", current, note=record["stale_reason"])
    elif (
        may_have_gone
        or overtaken
        or (
            result.error_kind in ops.MAY_HAVE_GONE_OUT and record.get("state") == "failed"
        )
    ):  # the write was attempted: it may have gone out
        record["sent"] = result.plan.get("sent_record") or record.get("sent")
        _set_state(record, "failed", current, note=f"{result.error_kind}: {result.error}")
        result = dataclasses.replace(
            result,
            error=f"{result.error}; once you have checked it did not go out, `draft-mark {draft_id} --retry` sends it again",
        )
    elif not result.ok and record.get("state") == HELD:
        if _open_attempt(record, sends) is None:  # no send of it may have gone after all
            held = record.get("held") or {}
            record["held"] = {k: v for k, v in held.items() if k != "unconfirmed"}
        if approval:
            _set_state(record, HELD, current, note=f"not released: {result.error_kind}")
        if result.error_kind == "unconfirmed":
            record["held"]["unconfirmed"] = current.isoformat()
            why = result.plan.get("unconfirmed") or result.error
            result = dataclasses.replace(
                result,
                error=f"{why}: nothing was posted by this call; {_held_ways_out(record)}",
            )
    if "rulebook" in result.plan:  # the send's own verdict (an override changes it)
        record["check"] = {
            "when": "send",
            "outcome": result.plan.get("rulebook_outcome"),
            "line": result.plan["rulebook"],
            "rules": result.plan.get("rulebook_rules")
            or (record.get("check") or {}).get("rules"),
            "overridden": override or None,
        }
    records[draft_id] = record
    return dataclasses.replace(result, plan={**result.plan, "draft": draft_id})


# ------------------------------------------------------------ held writes: kept, shown, released


def _send_key(record: Mapping[str, Any], sends: Mapping[str, Any] | None) -> str:
    """The key ``record`` is sent with: its attempt's own (:func:`_attempt_key`), or an earlier attempt's that went out after all, so that send is answered and nothing is posted."""
    from correspond.idempotency import SENT as WENT

    if record.get("attempt"):
        for attempt, entry in _attempts(record, sends):
            if entry.get("state") == WENT:
                return _attempt_key({**record, "attempt": attempt})
    return _attempt_key(record)


def _one_line(text: Any, limit: int = MAX_APPROVAL_CHARS) -> str:
    """``text`` as one printable line, clipped: what is kept of a reason or a command's answer, and every value on a card's header.

    >>> _one_line("  held:\\n  a public\\x07 channel ")
    'held: a public channel'
    """
    words = "".join(c if c.isprintable() else " " for c in str(text or ""))
    line = " ".join(words.split())
    return line if len(line) <= limit else line[: limit - 1] + "…"


def _value(value: Any) -> str:
    """A value on a card's header, on one line: a string as :func:`_one_line`, anything else as compact JSON.

    >>> _value("a\\n\\nb"), _value({"x": ["a\\nb"]})
    ('a b', '{"x":["a\\\\nb"]}')
    """
    if isinstance(value, str):
        return _one_line(value, CARD_TEXT_MAX)
    return json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)


def card_text(record: Mapping[str, Any], text: str, *, masked: bool = False) -> str:
    """What the operator's approval surface shows of a held write: where it goes, why it waits, what is checked again, and its text.

    Deterministic. Every header value is on one line (strings collapsed, structures as
    compact JSON), so no value can add a line; the text follows the line
    :data:`CARD_TEXT_MARKER`, whole. ``text`` is the text as it will be sent or, with
    ``masked``, the version the check asked to show instead (secrets masked): then the
    ``Title``, ``Reply to`` and ``With`` values are not shown either (:data:`MASKED_HEADER`).
    The check's reason (``Held:``) is shown as the check gave it, so a check must not quote
    what it masks. A write
    whose text already went to the conversation lately, or may have (a send of it was tried and
    never confirmed), says so before the marker, and one kept beside records that cannot be
    read names them there.

    >>> print(card_text({"ref": "fake:example/demo", "subject": "Export", "held": {"reason": "public\\naudience"},
    ...                  "notify": ["ada"], "attachments": [{"name": "a.csv"}], "audience": "not-public"}, "Hello."))
    Post to fake:example/demo
    Held: public audience
    Title: Export
    With: notify: ada; attachments: a.csv
    Checks at release: audience not-public
    --- text (as it will be sent) ---
    Hello.
    """
    held = record.get("held") or {}
    lines = [
        f"Post to {_value(record['ref'])}",
        f"Held: {_value(held.get('reason') or '')}",
    ]
    for label, name in (
        ("Title", "subject"),
        ("Reply to", "thread"),
        ("Priority", "priority"),
    ):
        if record.get(name):
            hide = masked and name in ("subject", "thread")
            shown = MASKED_HEADER if hide else _value(record[name])
            lines.append(f"{label}: {shown}")
    with_ = [
        f"{_value(k)}: {_value(v)}"
        for k, v in sorted((record.get("native") or {}).items())
    ]
    for name in ("notify", "cc", "bcc"):
        if record.get(name):
            with_.append(f"{name}: {', '.join(_value(v) for v in record[name])}")
    names = [
        _value(a.get("name") or a.get("path") or "?")
        for a in record.get("attachments") or ()
    ]
    if names:
        with_.append(f"attachments: {', '.join(names)}")
    if with_:
        lines.append(f"With: {MASKED_HEADER if masked else '; '.join(with_)}")
    checks = []
    if record.get("audience"):
        checks.append(f"audience {_value(record['audience'])}")
    if record.get("seen_through"):
        checks.append(f"nothing newer than {_value(record['seen_through'])}")
    if record.get("override"):
        checks.append(
            f"overrides {', '.join(_value(k) for k in sorted(record['override']))}"
        )
    if record.get("rulebook") == RULEBOOK_NONE:
        checks.append("no outbound rules (its send turned them off)")
    elif record.get("rulebook") or held.get("default_rules"):
        checks.append("the default outbound rules (not those its send was given)")
    if checks:
        lines.append(f"Checks at release: {'; '.join(checks)}")
    if masked:
        lines.append(
            "Shown with parts masked by the check; the original is what will be sent."
        )
    went = held.get("already_sent") or {}
    if went:
        lines.append(
            f"Same text already sent here: {_value(went.get('at') or '?')} "
            f"({_value(went.get('where') or '?')})"
        )
    if held.get("may_have_gone"):
        lines.append(
            "The same text may already have been sent here: a send of it was tried "
            f"({_value(held['may_have_gone'])}) and never confirmed"
        )
    unread = [*(held.get("unreadable") or ()), *(held.get("unreadable_sends") or ())]
    if unread:
        lines.append(
            "The same text may have been sent or shown already: these records cannot be "
            f"read: {_value(', '.join(map(str, unread)))}"
        )
    return "\n".join([*lines, CARD_TEXT_MARKER, text])


def held_command(*, config: Mapping[str, Any] | None = None) -> list[str] | None:
    """The ``held_command`` of the config (an argv list of strings), or ``None`` when there is none.

    A value that is not a non-empty list of non-empty strings, and a ``held_command`` inside a
    table (where TOML puts a line written after one), raise :class:`CorrespondError`.

    >>> held_command(config={}), held_command(config={"held_command": ["approve", "--card"]})
    (None, ['approve', '--card'])
    >>> held_command(config={"held_command": "approve --card"})
    Traceback (most recent call last):
        ...
    correspond.errors.CorrespondError: held_command in the config is an argv list of strings (e.g. ["/path/to/command", "--flag"]), not a str
    """
    if config is None:
        from correspond.settings import load_config

        config = load_config()
    if HELD_COMMAND_KEY not in config:
        misplaced = sorted(
            name
            for name, table in config.items()
            if isinstance(table, Mapping) and HELD_COMMAND_KEY in table
        )
        if misplaced:
            raise CorrespondError(
                f"held_command is under [{misplaced[0]}] in the config, where it counts for nothing: "
                "move it to the top of the file, before any table"
            )
        return None
    value = config[HELD_COMMAND_KEY]
    if (
        not isinstance(value, list)
        or not value
        or not all(isinstance(v, str) and v for v in value)
    ):
        raise CorrespondError(
            f'held_command in the config is an argv list of strings (e.g. ["/path/to/command", "--flag"]), not {_described(value)}'
        )
    return list(value)


def _described(value: Any) -> str:
    """A setting's wrong value by its kind, never its content."""
    if isinstance(value, list):
        return (
            "an empty list"
            if not value
            else "a list holding something other than non-empty strings"
        )
    return f"a {type(value).__name__}"


def _show_for_approval(
    command: list[str], key: str, card: str, *, run: Callable[..., Any]
) -> dict:
    """Run ``command + [key]`` with ``card`` on stdin (no shell): ``{"approval": ...}`` or ``{"approval_error": line}``; never raises, and never keeps what could carry the key.

    Exit 0: ``approval`` is the first line the command printed only when it is a clean link
    (:func:`_clean_link`), else :data:`QUEUED`. Exit :data:`EXIT_SETTLED`: ``approval`` says the
    action is already settled (:data:`SETTLED`; nothing waits). Exit :data:`EXIT_OTHER_TEXT`:
    ``approval`` says a card for it waits with an earlier text (:data:`WAITS_OTHER_TEXT`). Any
    other exit is a failure: ``approval_error`` keeps one line of what it
    said, unless that line holds a run of :data:`NONCE_FRAGMENT` characters of the nonce.
    """
    nonce = key.split(":", 1)[1]
    try:
        done = run(
            [*command, key],
            input=card,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=HELD_COMMAND_TIMEOUT_S,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return {
            "approval_error": f"held_command did not finish within {HELD_COMMAND_TIMEOUT_S} s"
        }
    except Exception as error:  # noqa: BLE001 - not found, not executable, or anything: the write stays kept
        return {"approval_error": f"held_command could not run: {type(error).__name__}"}

    def first(stream: Any) -> str | None:
        return next((ln for ln in str(stream or "").splitlines() if ln.strip()), None)

    said = first(done.stdout)
    if done.returncode == EXIT_SETTLED:
        return {"approval": SETTLED}
    if done.returncode == EXIT_OTHER_TEXT:
        return {"approval": WAITS_OTHER_TEXT}
    if done.returncode != 0:
        line = first(done.stderr) or said
        failed = f"the approval command failed (exit {done.returncode})"
        if line is None or _holds_fragment(line, nonce):
            return {"approval_error": failed}
        return {"approval_error": _one_line(f"{failed}: {line}")}
    return {"approval": _clean_link(said, nonce) or QUEUED}


def _holds_fragment(text: str, nonce: str) -> bool:
    """Whether ``text`` holds a run of :data:`NONCE_FRAGMENT` characters of ``nonce``, case ignored.

    >>> _holds_fragment("see https://a/?k=0123ABCDEF", "0123abcdef" + "0" * 22)
    True
    >>> _holds_fragment("https://a/1", "0123abcdef" + "0" * 22)
    False
    """
    low = text.lower()
    return any(
        nonce[i : i + NONCE_FRAGMENT] in low
        for i in range(len(nonce) - NONCE_FRAGMENT + 1)
    )


def _clean_link(line: str | None, nonce: str) -> str | None:
    """What of a line the ``held_command`` printed may be kept as its ``approval``: of one ``http``/``https`` link (at most :data:`MAX_APPROVAL_CHARS` characters, no space or control character), its scheme, host and path, and its fragment when that is plainly safe (:data:`MAX_FRAGMENT_CHARS` characters at most, of ``A-Za-z0-9._~/-`` only; any other is dropped, and so is the query); ``None`` when that holds a run of the nonce (its letters and digits read together).

    >>> _clean_link("https://example.org/approvals/7?k=ffffffff#x", "f" * 32)
    'https://example.org/approvals/7#x'
    >>> _clean_link("https://example.org/approvals/#approvals/action-01", "f" * 32)
    'https://example.org/approvals/#approvals/action-01'
    >>> _clean_link("https://example.org/a/#x%20y", "f" * 32)
    'https://example.org/a/'
    >>> [_clean_link(x, "f" * 32) for x in ("ticket 12 opened", "https://a/ b", "ftp://a/1", "https://a/FFFF/FFFF")]
    [None, None, None, None]
    """
    link = (line or "").strip()
    if len(link) > MAX_APPROVAL_CHARS or any(
        ch.isspace() or not ch.isprintable() for ch in link
    ):
        return None
    parts = urlsplit(link)
    if parts.scheme not in ("http", "https") or not parts.netloc:
        return None
    kept = f"{parts.scheme}://{parts.netloc}{parts.path}"
    if len(parts.fragment) <= MAX_FRAGMENT_CHARS and _SAFE_FRAGMENT.fullmatch(
        parts.fragment
    ):
        kept += f"#{parts.fragment}"
    return None if _holds_fragment(re.sub(r"[^0-9A-Za-z]", "", kept), nonce) else kept


def _pin_held(record: dict, the_draft: Draft) -> None:
    """Complete the pins of a held write's files (a send without a key leaves a file's hash unset); a file that is not local cannot be kept."""
    for pin, attachment in zip(record["attachments"], the_draft.attachments):
        if not pin.get("path"):
            raise CorrespondError(
                f"the attachment {attachment.name or attachment.ref!r} is not a local file, so the write cannot be kept"
            )
        if not pin.get("sha256"):
            data = attachment.content()
            pin["sha256"], pin["size"] = hashlib.sha256(data).hexdigest(), len(data)


def _used_overrides(override: Any, plan: Mapping[str, Any]) -> dict[str, str]:
    """The overrides the rulebook's verdict applied (``{rule id: phrase}``): only those go with a held write."""
    from correspond.rulebook import parse_overrides

    applied = {o.get("rule") for o in plan.get("rulebook_overrides") or ()}
    if not applied or override is None:
        return {}
    return {k: v for k, v in parse_overrides(override).items() if k in applied}


def _rulebook_choice(rulebook: Any) -> str | None:
    """What a held record keeps of ``rulebook=``: ``None`` for the default rules, :data:`RULEBOOK_NONE` for no rules, :data:`RULEBOOK_GIVEN` for any other.

    >>> _rulebook_choice(None), _rulebook_choice(()), _rulebook_choice(["a rule"])
    (None, 'none', 'given')
    """
    if rulebook is None:
        return None
    try:
        return RULEBOOK_NONE if len(rulebook) == 0 else RULEBOOK_GIVEN
    except TypeError:
        return RULEBOOK_GIVEN


def _held_record(
    adapter: Any,
    ref: ConversationRef,
    the_draft: Draft,
    *,
    options: Mapping[str, Any],
    held: dict,
    plan: Mapping[str, Any],
    now: datetime,
) -> dict:
    """A new ``held`` record for a write the check held: the draft and the send options that apply again."""
    from correspond.idempotency import fingerprint

    unpinned = [
        a.name or a.ref for a in the_draft.attachments if not a.ref.startswith("file:")
    ]
    if unpinned:
        raise CorrespondError(
            f"an attachment that is not a local file cannot be kept: {', '.join(unpinned)}"
        )
    record = _new_record(ref, the_draft, now=now)
    _pin_held(record, the_draft)
    seen = options.get("seen_through")
    used = _used_overrides(options.get("override"), plan)
    record.update(
        seen_through=parse_time(seen).isoformat() if seen is not None else None,
        require_check=bool(options.get("require_check")),
        priority=the_draft.priority,
        native=dict(the_draft.native),
        notify=list(the_draft.notify),
        origin=HELD,
        audience=options.get("audience"),
        idempotency_key=options.get("idempotency_key"),
        rests_on=options.get("rests_on"),
        override=used,
        override_reason=options.get("reason") if used else None,
        held=held,
    )
    if (choice := _rulebook_choice(options.get("rulebook"))) is not None:
        record["rulebook"] = choice
    if "rulebook" in plan:
        record["check"] = {
            "when": "send",
            "outcome": plan.get("rulebook_outcome"),
            "line": plan["rulebook"],
            "rules": plan.get("rulebook_rules"),
        }
    _set_hashes(record, ref, adapter)
    _set_state(record, HELD, now, note=f"held: {held['reason']}")
    return record


def _bound(record: Mapping[str, Any], body_hash: str | None) -> dict:
    """Everything that decides what a held write sends and how it is checked again: what its key binds, and what two holds must share to be one record."""
    return {
        "body_hash": body_hash,
        "ref": record.get("ref"),
        "audience": record.get("audience"),
        "seen_through": record.get("seen_through"),
        "override": record.get("override") or {},
        "override_reason": record.get("override_reason"),
        "rests_on": record.get("rests_on"),
        "require_check": bool(record.get("require_check")),
        "idempotency_key": record.get("idempotency_key"),
        "attempt": record.get("attempt") or 0,
        "id": record.get("id"),
        "origin": record.get("origin"),
        "send_by": record.get("send_by"),
        "stale_when": record.get("stale_when"),
        "preconditions": record.get("preconditions") or [],
        # only when there is one, so a key shown before this was kept still matches
        **({"rulebook": record["rulebook"]} if record.get("rulebook") else {}),
    }


def _binding(nonce: str, bound: Mapping[str, Any]) -> str:
    """HMAC-SHA-256 of :func:`_bound`, keyed with the release key's nonce: a record changed since it was shown no longer matches."""
    canonical = json.dumps(bound, sort_keys=True, separators=(",", ":"), default=str)
    return hmac.new(
        nonce.encode("ascii"), canonical.encode("utf-8"), "sha256"
    ).hexdigest()


def _key_hash(nonce: str) -> str:
    return hashlib.sha256(nonce.encode("ascii")).hexdigest()


def _held_age(record: Mapping[str, Any], now: datetime) -> timedelta | None:
    since = parse_time((record.get("held") or {}).get("at") or record.get("created_at"))
    return now - since if since else None


def held_expired(record: Mapping[str, Any], *, now: datetime | None = None) -> bool:
    """Whether ``record`` is ``held`` past :data:`HELD_DAYS`: computed, never written (a listing shows it ``held (expired)``).

    >>> from datetime import timezone
    >>> at = datetime(2026, 1, 1, tzinfo=timezone.utc)
    >>> rec = {"state": "held", "held": {"at": at.isoformat()}}
    >>> held_expired(rec, now=at + timedelta(days=1)), held_expired(rec, now=at + timedelta(days=8))
    (False, True)
    """
    if not isinstance(record, Mapping) or record.get("state") != HELD:
        return False
    age = _held_age(record, _now(now))
    return age is not None and age > timedelta(days=HELD_DAYS)


def _expire_held(records: MutableMapping[str, Any], now: datetime) -> list[str]:
    """End every ``held`` record past :data:`HELD_DAYS`: the ids expired.

    One kept from a plain send (``origin`` ``held``) is ``abandoned``, its text dropped: an
    unanswered or declined approval ends here. Any other (a draft the operator made, held in
    place) goes back to ``drafted`` with its text, its key and binding cleared, so its next
    send asks the check again. Run only where a write is kept or released, never by a listing.
    """
    expired = []
    for key in list(records):
        try:
            record = records[key]
            if not held_expired(record, now=now):
                continue
            record = dict(record)
            if record.get("origin") == HELD:
                record.pop("text", None)
                _set_state(record, ABANDONED, now, note=f"{EXPIRED_NOTE}: abandoned")
            else:
                record["held"] = {
                    k: v
                    for k, v in (record.get("held") or {}).items()
                    if k not in ("key_hash", "binding", "approval", "approval_error")
                }
                _set_state(
                    record, "drafted", now, note=f"{EXPIRED_NOTE}: back to drafted"
                )
        except Exception:  # noqa: BLE001 - one unreadable record never stops the others
            continue
        records[key] = record
        expired.append(key)
    return expired


def _withdrawn(held: Mapping[str, Any], why: str = "") -> dict:
    """``held`` with its key withdrawn (the command that was given it failed, or ``why``): its hash moves to ``revoked`` (the last :data:`REVOKED_MAX`) and why to ``withdrawn``, by hash, so a release with it says why it cannot work."""
    dropped = ("key_hash", "binding", "withdrawn", "approval")
    kept = {k: v for k, v in held.items() if k not in dropped}
    if held.get("key_hash"):
        kept["revoked"] = [*held.get("revoked", ()), held["key_hash"]][-REVOKED_MAX:]
    reasons = {h: _why_withdrawn(held, h) for h in kept.get("revoked", ())}
    if held.get("key_hash"):
        reasons[held["key_hash"]] = why
    if reasons := {h: w for h, w in reasons.items() if w}:
        kept["withdrawn"] = reasons
    return kept


def _why_withdrawn(held: Mapping[str, Any], key_hash: str) -> str | None:
    """Why the key with this hash was withdrawn; ``None`` when its command failed. (A record of 0.0.129 has one reason for all its keys.)"""
    why = held.get("withdrawn")
    return why.get(key_hash) if isinstance(why, Mapping) else why


def _expired(record: Mapping[str, Any]) -> bool:
    """Whether the record's last change was its hold expiring."""
    last = (record.get("history") or [{}])[-1]
    return str(last.get("note") or "").startswith(EXPIRED_NOTE)


def _same_write(
    records: Mapping[str, Any], conversation: str, content: str, states: Iterable[str]
) -> Iterable[dict]:
    """The records of the same words (:func:`_content_hash`) to the same conversation, in one of ``states``."""
    for _, found, problem in _records_read(records):
        if (
            found
            and not problem  # a damaged one is never reused
            and found.get("state") in states
            and found.get("ref") == conversation
            and _content_hash(found) == content
        ):
            yield dict(found)


def _other_sends(
    conversation: str,
    content: str,
    known: Iterable[Mapping[str, Any]],
    sends: Mapping[str, Any] | None,
    sent_log: Mapping[str, Any] | None,
    now: datetime,
) -> Iterator[tuple[str, str, str]]:
    """``(state, when, where)`` of each send of this text to this conversation, within :data:`HELD_RESEND_DAYS`, that none of the ``known`` records made: a plain send, with an idempotency key or without.

    ``state`` is ``sent``, or ``unconfirmed`` for one that may have gone (its outcome was never
    known, it is still under way, or its process died), or ``unreadable`` for a key or an entry of the
    log that cannot be read (``where`` names it). The keys (``sends``) are read before the log: a
    send leaves its mark there until it is in the log, so it is in one or the other.
    """
    from correspond.idempotency import FAILED

    known = list(known)
    keys = {k: r for r in known for k in _attempt_keys(r) or ()}
    entries = {r.get("sent") for r in known if r.get("state") == SENT}

    def by_known(key: Any, entry: Mapping[str, Any]) -> bool:
        """Whether a record made that send: :func:`_attempts` tells of it."""
        its = keys.get(key)
        return its is not None and (
            key != its.get("idempotency_key")
            or entry.get("fingerprint") in (None, its.get("body_hash"))
        )

    if sends is None:
        from correspond.stores import send_store

        sends = send_store()
    try:
        listed = list(sends)
    except Exception:  # noqa: BLE001 - then it cannot be said that nothing went
        listed = []
        yield "unreadable", "", "the store of the idempotency keys"
    for key in listed:
        try:
            entry = sends.get(key)
            if (
                entry is None
            ):  # gone since: that send is in the log now, or posted nothing
                continue
            at, where = _attempted_at(entry), entry.get("conversation")
        except Exception:  # noqa: BLE001 - named, never passed over
            yield "unreadable", "", _file_name(key)
            continue
        if entry.get("state") == FAILED or _long_ago(at, now) or by_known(key, entry):
            continue
        if where is None:  # damaged: it may be any send
            yield "unreadable", "", _file_name(key)
            continue
        # one without a hash is of a text whose file could not be read: it may be this one
        its = entry.get("content_hash") or entry.get("fingerprint")
        if where == conversation and its in (None, content):
            result = entry.get("result")
            result = result if isinstance(result, Mapping) else {}
            state = SENT if entry.get("state") == SENT else "unconfirmed"
            yield state, at, str(result.get("url") or result.get("message_id") or "?")
    if sent_log is None:
        from correspond.stores import kind_dir, sent_store

        if not kind_dir("sent").is_dir():
            return
        sent_log = sent_store()
    floor = (now - timedelta(days=HELD_RESEND_DAYS + 1)).strftime("%Y%m%dT")
    try:
        names = list(sent_log)
    except Exception:  # noqa: BLE001 - then it cannot be said that nothing went
        yield "unreadable", "", "the send log"
        return
    for name in names:
        if LOG_KEY.match(name) and name < floor:  # its name dates it: not even read
            continue
        try:
            entry = sent_log[name]
            at = str(entry["at"])
            told = (
                entry["conversation"],
                entry.get("content_hash") or entry["fingerprint"],
            )
        except KeyError:
            if name not in list(sent_log):
                continue
            entry = None
        except Exception:  # noqa: BLE001 - named, never passed over
            entry = None
        if entry is None:
            yield "unreadable", "", _file_name(name)
        elif (
            told == (conversation, content)
            and "operation" not in entry
            and name not in entries
            and not by_known(entry.get("idempotency_key"), entry)
            and not _long_ago(at, now)
        ):
            where = entry.get("url") or entry.get("message_id") or name
            state = SENT if entry.get("state") == SENT else "unconfirmed"
            yield state, at, str(where)


def _sent_before(
    records: Mapping[str, Any],
    record: Mapping[str, Any],
    sends: Mapping[str, Any] | None,
    now: datetime,
    *,
    sent_log: Mapping[str, Any] | None = None,
    by_others: bool = False,
) -> dict:
    """What a card says of the earlier sends of ``record``'s text, by ``record``, by any other or by a plain send (without the attempt it is to be released with, ``by_others``): ``already_sent`` for the latest that went, ``may_have_gone`` (when) for one that was tried and never confirmed, ``unreadable_sends`` for the keys and the entries of the send log that cannot be read.

    An unconfirmed one that was abandoned since counts for :data:`HELD_RESEND_DAYS` after it was tried, any
    other until the operator settles it.
    """
    from correspond.idempotency import SENT as WENT

    said: dict[str, Any] = {}
    went: list[tuple[str, str]] = []
    content = _content_hash(record)
    same = _same_write(records, record["ref"], content, DRAFT_STATES)
    others = [found for found in same if found["id"] != record["id"]]
    this_attempt = _attempt_key(record) if by_others else None
    for found in (record, *others):
        if found.get("state") == SENT:
            at = str(found.get("state_at") or "")
            if at and not _long_ago(at, now):
                went.append((at, _where(found)))
            continue
        for attempt, entry in _attempts(found, sends):
            if _attempt_key({**found, "attempt": attempt}) == this_attempt:
                continue  # also where another record has the same key, a caller's
            at = _attempted_at(entry)
            if found.get("state") == ABANDONED and _long_ago(at, now):
                continue
            if entry.get("state") == WENT:
                result = entry.get("result")
                result = result if isinstance(result, Mapping) else {}
                where = result.get("url") or result.get("message_id") or found["id"]
                went.append((at, str(where)))
            else:
                said["may_have_gone"] = max(at, said.get("may_have_gone", ""))
    known = (record, *others)
    for state, at, where in _other_sends(
        record["ref"], content, known, sends, sent_log, now
    ):
        if state == SENT:
            went.append((at, where))
        elif state == "unreadable":
            said.setdefault("unreadable_sends", []).append(where)
        else:
            said["may_have_gone"] = max(at, said.get("may_have_gone", ""))
    if went:
        at, where = max(went, key=lambda w: _moment(w[0]))
        said["already_sent"] = {"at": at[:10], "where": where, "time": at}
    return said


def _moment(at: str) -> datetime:
    """``at`` as a time that can be compared; an unknown one is the earliest."""
    try:
        return parse_time(at) or datetime.min.replace(tzinfo=timezone.utc)
    except (CorrespondError, TypeError, ValueError):
        return datetime.min.replace(tzinfo=timezone.utc)


def _not_on_card(
    records: Mapping[str, Any],
    record: Mapping[str, Any],
    sends: Mapping[str, Any] | None,
    now: datetime,
    *,
    sent_log: Mapping[str, Any] | None = None,
) -> str:
    """Why the card that was shown for ``record`` no longer says enough: another send of the same text went, or may have, that it does not name. ``""`` when it does."""
    shown = record.get("held") or {}
    said = _sent_before(records, record, sends, now, sent_log=sent_log, by_others=True)
    named, latest = shown.get("already_sent") or {}, said.get("already_sent") or {}
    if any(named.get(k) != latest[k] for k in latest if k != "time" or "time" in named):
        return "the same text was sent since it was shown"
    if said.get("may_have_gone", "") > (shown.get("may_have_gone") or ""):
        return (
            "a send of the same text was tried since it was shown, and may have gone out"
        )
    if set(said.get("unreadable_sends", ())) - set(shown.get("unreadable_sends") or ()):
        return "some of what was sent cannot be read, and it does not say so"
    return ""


def _long_ago(at: str, now: datetime) -> bool:
    try:
        return now - parse_time(at) > timedelta(days=HELD_RESEND_DAYS)
    except (CorrespondError, TypeError):  # at an unknown time
        return False


def _where(record: Mapping[str, Any]) -> str:
    return str(
        record.get("url")
        or record.get("message_id")
        or record.get("sent")
        or record["id"]
    )


def _keep_held(
    adapter: Any,
    ref: ConversationRef,
    the_draft: Draft,
    *,
    shown_text: str,
    stopped: Any,
    plan: Mapping[str, Any],
    options: Mapping[str, Any],
    record: Mapping[str, Any] | None = None,
    store: MutableMapping[str, Any] | None = None,
    sends: Mapping[str, Any] | None = None,
    sent_log: Mapping[str, Any] | None = None,
    run: Callable[..., Any] = subprocess.run,
    config: Mapping[str, Any] | None = None,
    now: datetime | None = None,
) -> dict:
    """Keep a send the ``before_send`` check held, and show it for approval: the plan lines to add to its result.

    Called by :func:`correspond.ops.send` on a real send stopped with ``needs_approval``.
    ``record`` is the draft's own record when the send is a :func:`send_draft`: it becomes
    ``held`` in place, and meets the default rules when it is released (its deadline and its
    preconditions are among them), whatever ``rulebook`` this send had. Otherwise the open ``held`` record of the same write, with the same
    options (:func:`_bound`), is reused (a hold with other options is a record of its own),
    else a new record is made. A text that went to this conversation within
    :data:`HELD_RESEND_DAYS` is kept and shown like any other, its card saying so; so does the
    card of a text that a send never confirmed may have posted (``sends`` and ``sent_log``, :func:`_sent_before`).

    A record is shown when it has no key yet (new, or its earlier showing failed or had no
    command), the config names a ``held_command``, and its text is at most
    :data:`CARD_TEXT_MAX` characters: a fresh key (``<id>:<nonce>``) is the command's last
    argument and nowhere else; the record keeps only the nonce's hash and the binding
    (:func:`_binding`). When the command fails or times out, the key is withdrawn
    (:func:`_withdrawn`: its hash kept in ``revoked``, so a release with it says so) and
    the next hold shows the record anew. A record that has a key is never given a second
    one. Across processes, showing a record again is read-then-write: two simultaneous
    sends of one write can each show a card, and the earlier card's key is then dead (it
    answers as withdrawn once revoked, or ``not the key`` otherwise). ``run``
    replaces :func:`subprocess.run`. Held records past :data:`HELD_DAYS` expire first.
    Never raises: a record that cannot be kept answers ``held_draft_error``, a command that
    fails ``approval_error``.
    """
    try:
        current = _now(now)
        records = _store(store)
        _expire_held(records, current)
        held = {
            "reason": _one_line(stopped.reason),
            "details": dict(plan.get("before_send_details") or {}),
            "by": plan.get("before_send_check"),
            "at": current.isoformat(),
        }
        if record is not None:  # a draft's own send: the record itself is held
            kept = dict(records[record["id"]])
            if kept.get("state") == SENT:  # by another send, while the check ran
                return {}
            if _expired(kept) and "text" not in kept:  # never a card for no text
                raise CorrespondError(
                    f"{kept['id']} expired after {HELD_DAYS} days unreleased and its text is gone: write it again"
                )
            others = options.get("rulebook") is not None  # this send had rules of its own
            if others:
                held["default_rules"] = True  # for its card
            if kept.get("state") == HELD:
                before = kept["held"]
                if not before.get(
                    "key_hash"
                ):  # its card is still to be shown: this hold's
                    since = {"at": before.get("at") or held["at"]}
                    old = {k: v for k, v in before.items() if k != "default_rules"}
                    kept["held"] = {**old, **held, **since}
                _set_state(kept, HELD, current, note=f"held again: {held['reason']}")
            else:  # the keys of an earlier hold still say why they do not work
                was = _withdrawn(kept.get("held") or {}, "the write was retried since")
                keys = {k: was[k] for k in ("revoked", "withdrawn") if k in was}
                kept["held"] = {**held, **keys}
                _set_state(kept, HELD, current, note=f"held: {held['reason']}")
        else:
            kept = _held_record(
                adapter,
                ref,
                the_draft,
                options=options,
                held=held,
                plan=plan,
                now=current,
            )
            damaged = [_file_name(k) for k, _, why in _records_read(records) if why]
            # one of them may be this very write
            beside = {"unreadable": damaged} if damaged else {}
            kept["held"].update(beside)

            def options(found: Mapping[str, Any]) -> dict:
                return {
                    k: v
                    for k, v in _bound(found, found["body_hash"]).items()
                    if k != "id"
                }

            mine = options(kept)
            for again in _same_write(records, kept["ref"], _content_hash(kept), (HELD,)):
                if options(again) == mine:  # the same write, the same options
                    _set_state(again, HELD, current, note=f"held again: {held['reason']}")
                    kept = again
                    was = {k: v for k, v in kept["held"].items() if k != "unreadable"}
                    kept["held"] = {**was, **beside}
                    break
            else:
                while kept["id"] in records:  # never overwrite another record
                    kept["id"] = "d" + secrets.token_hex(6)
        if kept["held"].get("key_hash") and (
            why := _not_on_card(records, kept, sends, current, sent_log=sent_log)
        ):
            kept["held"] = _withdrawn(kept["held"], why)
        if not kept["held"].get("key_hash"):  # what its card is to say; else as it said
            stale = (
                "already_sent",
                "may_have_gone",
                "unreadable_sends",
                "unconfirmed",
            )
            kept["held"] = {
                **{k: v for k, v in kept["held"].items() if k not in stale},
                **_sent_before(records, kept, sends, current, sent_log=sent_log),
            }
        records[kept["id"]] = kept
    except Exception as error:  # noqa: BLE001 - the write is held either way; keeping it is extra
        return {"held_draft_error": _one_line(f"{type(error).__name__}: {error}")}
    if kept["held"].get(
        "key_hash"
    ):  # its card says enough: no second key, no second card
        return _held_plan(kept)
    try:
        command = held_command(config=config)
    except Exception as error:  # noqa: BLE001 - a bad setting is reported, never raised
        shown = {"approval_error": _one_line(str(error))}
    else:
        if command is None:
            return _held_plan(kept)
        masked = getattr(stopped, "card_text", None)
        masked = masked if isinstance(masked, str) else None
        longest = max(len(kept.get("text") or ""), len(masked or shown_text))
        if longest > CARD_TEXT_MAX:
            shown = {
                "approval_error": f"too long to show for approval ({longest} characters)"
            }
        else:
            nonce = secrets.token_hex(NONCE_BYTES)
            kept["held"] = {
                **{
                    k: v
                    for k, v in kept["held"].items()
                    if k not in ("approval", "approval_error")
                },
                "key_hash": _key_hash(nonce),
                "binding": _binding(nonce, _bound(kept, kept["body_hash"])),
            }
            records[kept["id"]] = kept  # the key works only once its hash is stored
            card = card_text(kept, masked or shown_text, masked=masked is not None)
            shown = _show_for_approval(command, f"{kept['id']}:{nonce}", card, run=run)
            del nonce
            if "approval_error" in shown:  # withdrawn: the next hold shows it anew
                kept["held"] = _withdrawn(kept["held"])
    kept["held"] = {
        **{
            k: v
            for k, v in kept["held"].items()
            if k not in ("approval", "approval_error")
        },
        **shown,
    }
    try:
        records[kept["id"]] = kept
    except Exception as error:  # noqa: BLE001 - what the surface answered is still reported
        return {
            **_held_plan(kept),
            "held_draft_error": _one_line(f"{type(error).__name__}: {error}"),
        }
    return _held_plan(kept)


def _settle_held(
    ref: ConversationRef,
    the_draft: Draft,
    result: SendResult,
    *,
    exclude: str | None = None,
    store: MutableMapping[str, Any] | None = None,
    now: datetime | None = None,
) -> tuple[list[str], list[str]]:
    """Settle as ``sent`` every open ``held`` record of a write that just went out by another send (the check let it through, or a caller sent it again): its text dropped, pointing at that send.

    ``(ids settled, ids that could not be read or written)``: a record that fails is
    named by its id only, never by where it is kept.
    """
    if store is None:
        from correspond.stores import kind_dir

        if not kind_dir("drafts").is_dir():  # no record was ever kept: nothing to settle
            return [], []
    records = _store(store)
    current = _now(now)
    waiting, unreadable = [], []
    for key in list(records):
        if key == exclude:
            continue
        try:
            found = records[key]
        except Exception:  # noqa: BLE001 - one bad record never hides the others
            unreadable.append(str(key))
            continue
        if (
            isinstance(found, Mapping)
            and found.get("state") == HELD
            and found.get("ref") == ref.encoded
        ):
            waiting.append(dict(found))
    if not waiting:  # the common case: nothing held here, and no file read again
        return [], unreadable
    text_hash = _sent_hash(ref, _unnamed(the_draft))
    went = {
        "sent": result.plan.get("sent_record"),
        "message_id": result.message_id,
        "url": result.url,
    }
    note = "sent by a send the check let through"
    settled, failed = _settle_each(
        records, waiting, text_hash, went, by="send", note=note, now=current
    )
    return settled, unreadable + failed


def _settle_same(
    records: MutableMapping[str, Any],
    record: Mapping[str, Any],
    *,
    by: str,
    note: str,
    now: datetime,
) -> tuple[list[str], list[str]]:
    """Settle as ``sent``, like ``record``, the other ``held`` records of its text to its conversation, as :func:`_settle_held` does for a send."""
    text_hash = _content_hash(record)
    others = _same_write(records, record["ref"], text_hash, (HELD,)) if text_hash else ()
    waiting = [r for r in others if r["id"] != record["id"]]
    return _settle_each(records, waiting, text_hash, record, by=by, note=note, now=now)


def _settle_each(
    records: MutableMapping[str, Any],
    waiting: Iterable[dict],
    text_hash: str | None,
    went: Mapping[str, Any],
    *,
    by: str,
    note: str,
    now: datetime,
) -> tuple[list[str], list[str]]:
    """``(ids settled, ids not written)`` of the ``waiting`` records whose ``body_hash`` is ``text_hash``: their text dropped, pointing at the send that ``went``.

    One with a ``Message-ID`` of its own has another ``body_hash``, and stays held: its copy
    is still in Drafts, where it can be sent by hand, and its card says what went
    (:func:`_not_on_card`).
    """
    settled, unreadable = [], []
    for found in waiting:
        if found.get("body_hash") != text_hash:
            continue
        found.pop("text", None)
        found.update({k: went.get(k) for k in ("sent", "message_id", "url")})
        found["held"] = {**(found.get("held") or {}), "settled_by": by}
        _set_state(found, SENT, now, note=note)
        try:
            records[found["id"]] = found
        except Exception:  # noqa: BLE001 - named by id, never by path
            unreadable.append(found["id"])
            continue
        settled.append(found["id"])
    return settled, unreadable


def _sent_hash(ref: ConversationRef, the_draft: Draft) -> str:
    """The ``body_hash`` a held record of ``the_draft`` would have: what its files leave out filled in as a record pins them."""
    from correspond.idempotency import fingerprint

    def pinned(a: Attachment) -> Attachment:
        said = {
            "name": a.name or os.path.basename(a.ref.removeprefix("file:")),
            "media_type": a.media_type or "application/octet-stream",
        }
        if a.sha256 is None or a.size is None:
            data = a.content()
            said.update(sha256=hashlib.sha256(data).hexdigest(), size=len(data))
        return dataclasses.replace(a, **said)

    if the_draft.attachments:
        the_draft = dataclasses.replace(
            the_draft, attachments=tuple(map(pinned, the_draft.attachments))
        )
    return fingerprint(ref.encoded, the_draft)


def _released_with_its_key(
    ref: ConversationRef, draft: Draft, audience: Any, **context: Any
) -> None:
    """The ``before_send`` check of :func:`release`: the configured check answered this write already (it held it), and the release with its key is the reply to that answer."""
    return None


def _parse_release_key(key: str) -> tuple[str, str]:
    """``(draft id, nonce)``; an error that never repeats what it was given (it may be a key)."""
    match = RELEASE_KEY.match(str(key or "").strip())
    if not match:
        raise CorrespondError(
            f"that is not a release key (<draft id>:<{2 * NONCE_BYTES} hex characters>): nothing was sent"
        )
    return match.group(1), match.group(2)


def _already_sent(
    record: Mapping[str, Any], sent_log: Mapping[str, Any] | None
) -> SendResult:
    """The answer to releasing a record that went out already: its message, never a second post."""
    url = record.get("url")
    if not url:
        try:
            log = sent_log
            if log is None:
                from correspond.stores import sent_store

                log = sent_store()
            entry = log.get(record.get("sent")) if record.get("sent") else None
            url = entry.get("url") if isinstance(entry, Mapping) else None
        except Exception:  # noqa: BLE001 - the id is enough to say what went
            url = None
    return SendResult(
        ok=True,
        channel=ConversationRef.parse(record["ref"]).channel,
        conversation=record["ref"],
        message_id=record.get("message_id"),
        url=url,
        plan={"draft": record["id"], "release": "already sent: nothing was sent again"},
    )


def _withdrawn_card(
    record: Mapping[str, Any], why: str | None, sends: Mapping[str, Any] | None
) -> str:
    """What a release with a withdrawn key answers: why, and what the operator can do now."""
    draft_id, state = record["id"], record.get("state")
    if state == ABANDONED:
        now_what = f"{draft_id} was abandoned since"
    elif _open_attempt(record, sends) is not None:
        now_what = _held_ways_out(record)
    elif (record.get("held") or {}).get("key_hash"):
        now_what = f"approve the newer card for {draft_id}"
    else:
        now_what = f"`send-draft {draft_id}` asks the check again, which shows a new card if it holds the write"
    why = why or "the approval command failed after showing it"
    return f"this card was withdrawn: {why}; nothing was posted by this call; {now_what}"


def release(
    key: str,
    *,
    store: MutableMapping[str, Any] | None = None,
    registry: Mapping[str, Any] | None = None,
    rulebook: Any = None,
    sent_log: MutableMapping[str, Any] | None = None,
    sends: MutableMapping[str, Any] | None = None,
    deidentify: Any = "configured",
    now: datetime | None = None,
) -> SendResult:
    """Send the held write ``key`` names (``<id>:<nonce>``), which the operator approved.

    The operator's act, never an agent's: the command line has it (``correspond release
    KEY``, run by the approval surface the operator configured), no MCP tool does. The key
    is a secret between correspond and the approval surface: whoever holds it can send the
    write. It was the last argument of the ``held_command`` and is nowhere else: the record
    keeps the SHA-256 of its nonce (``held.key_hash``) and an HMAC, keyed with the nonce,
    of everything that decides what is sent and how it is checked again (``held.binding``,
    :func:`_bound`). So a listing, a plan or a log line never gives it, and a record
    without a ``held_command`` cannot be released here (it still goes out when the check
    lets it, :func:`send_draft`).

    What the key proves, and its limit: it keeps a held write from being released by
    anything that only sees listings or goes through a confined tool surface (the MCP
    tools, a session allowed only some commands). A process running as the operator that
    wraps the send or replaces the config (and so the ``held_command``) can obtain it, as
    it could already send without the check. So the send log says what is proven,
    ``released with its key (<id>)``, not who released it.

    Refused, nothing sent: a key that does not parse or names no record (raise
    :class:`CorrespondError`); a nonce whose hash is not the record's; a record not ``held``
    (``failed`` only after a release of its own, its send possibly out); one past
    :data:`HELD_DAYS` (expired first, here); one whose text another record sent, or may have,
    since its card was shown (the key is withdrawn: the next card says so); a record changed since it was shown (its binding, computed
    again from its text and files as they are now, differs).

    The send is :func:`send_draft`'s, with one difference: the ``before_send`` check is not
    asked again, since its answer was the hold and the release is the reply. The bypass is
    internal: this function passes a check of its own (:func:`_released_with_its_key`,
    which the plan names) to :func:`correspond.ops.send`; no option of ``send``,
    ``send-draft`` or any tool lets a caller skip the check. Everything else runs again:
    the outbound rulebook (against the record: pinned files re-read, dates, preconditions;
    the overrides the held send's verdict used, and only those; no rules for a send that was
    given ``rulebook=()``, the default ones for any other and for a draft; ``rulebook`` here
    replaces both), the record's ``audience``
    policy, ``seen_through``. The send-log entry's ``approval`` is ``released with its key
    (<id>)``.

    Idempotent: the send carries the record's idempotency key (the caller's, else
    ``draft-<id>``). A record already ``sent`` (by a release, or by a send the check let
    through) answers its message and posts nothing; a release that posted and then
    crashed before the record changed is answered, the second time, from the key's settled
    send (or by reading the conversation back), never posted again. When neither says whether
    it went, the answer is ``unconfirmed`` and the record stays ``held`` until the operator
    settles it (:func:`mark`, ``sent`` or ``retry``). A stop by another
    check leaves the record ``held``.
    """
    from correspond import ops
    from correspond.idempotency import fingerprint

    draft_id, nonce = _parse_release_key(key)
    records = _store(store)
    current = _now(now)
    _expire_held(records, current)
    if draft_id not in records:
        raise CorrespondError(f"no held write {draft_id!r}: nothing was sent")
    record = dict(records[draft_id])
    if _expired(record):
        return _not_sent(
            record,
            f"{draft_id} expired after {HELD_DAYS} days unreleased: {_nothing_sent(record, sends)}",
        )

    def withdraw(record: dict, why: str) -> SendResult:
        record["held"] = _withdrawn(record["held"], why)
        records[draft_id] = record
        return _not_sent(record, _withdrawn_card(record, why, sends))

    key_hash = (record.get("held") or {}).get("key_hash")
    if not key_hash or not hmac.compare_digest(_key_hash(nonce), str(key_hash)):
        given = _key_hash(nonce)
        if any(
            hmac.compare_digest(given, str(old))
            for old in (record.get("held") or {}).get("revoked") or ()
        ):
            if record.get("state") == SENT:
                return _already_sent(record, sent_log)
            why = _why_withdrawn(record["held"], given)
            if why or record.get("state") != HELD:
                return _not_sent(record, _withdrawn_card(record, why, sends))
            return _not_sent(
                record,
                "this card was withdrawn because the approval command failed after showing it: "
                f"{_nothing_sent(record, sends)}; approve the newer card for {draft_id}, or send it again",
            )
        return _not_sent(record, "not the key of a held write: nothing was sent")
    state = record.get("state")
    if state == SENT:
        return _already_sent(record, sent_log)
    if not (state == HELD or (state == "failed" and record.get("released"))):
        return _not_sent(
            record, f"{draft_id} is {state}, not held: {_nothing_sent(record, sends)}"
        )
    adapter, parsed = ops._adapter_for(record["ref"], "send", registry)
    now_hash = fingerprint(parsed.encoded, _as_sent(record, adapter))
    expected = str((record.get("held") or {}).get("binding") or "")
    if not hmac.compare_digest(_binding(nonce, _bound(record, now_hash)), expected):
        return _not_sent(
            record, "the held write changed since it was shown: nothing was sent"
        )
    if _open_attempt(record, sends) is None and (
        why := _not_on_card(records, record, sends, current, sent_log=sent_log)
    ):  # what was approved is not what the operator would now be shown
        return withdraw(record, why)
    sent_since: list[str] = []

    def look_again() -> str:
        """Once this write's key is claimed: of two releases of one text at the same moment, one at least sees the other's claim."""
        try:
            why = _not_on_card(records, record, sends, current, sent_log=sent_log)
        except Exception as error:  # noqa: BLE001 - in doubt, nothing is posted
            why = f"what was sent since could not be read ({type(error).__name__})"
        sent_since[:] = [why] if why else []
        return why

    record["released"] = {"at": current.isoformat()}
    records[draft_id] = record  # the release is on the record before anything is posted
    choice = record.get("rulebook") if rulebook is None else None
    if choice == RULEBOOK_NONE:
        rulebook = ()
    result = _send(
        records,
        record,
        dry_run=False,
        registry=registry,
        before_send=_released_with_its_key,
        require_check=False,
        rulebook=rulebook,
        override=record.get("override") or None,
        reason=record.get("override_reason"),
        sent_log=sent_log,
        sends=sends,
        deidentify=deidentify,
        held_runner=subprocess.run,
        now=now,
        approval=f"{RELEASED_BY} ({draft_id})",
        sent_note=RELEASED_BY,
        stop_if=look_again,
    )
    if sent_since and not result.ok:
        return withdraw(dict(records[draft_id]), sent_since[0])
    if choice in (None, RULEBOOK_NONE) or "rulebook_outcome" not in result.plan:
        return result
    note = (
        "its send was given rules of its own, which are not kept: the default rules ran"
    )
    return dataclasses.replace(
        result,
        plan={**result.plan, "rulebook_note": note},
        error=f"{result.error} ({note})"
        if result.error_kind == "rulebook"
        else result.error,
    )


# ------------------------------------------------------------ reconcile against the mailbox (#177)

#: How far a sent copy's Date may be before its draft was made and still be its copy (clocks differ).
CLOCK_SKEW = timedelta(minutes=5)
#: How far before a record was made a message in Sent may be dated and still be looked at as
#: possibly its copy (never taken as it: that needs :data:`CLOCK_SKEW`): a sender's clock far behind.
NEAR_SLACK = timedelta(days=1)
#: How long a record found discarded is still looked for in Sent, by its Message-ID only.
DISCARDED_FOLLOWED = timedelta(days=30)
#: How long a draft must stay gone from Drafts, with nothing in Sent, before it counts as discarded
#: (a mail client's outbox may hold a sent message a while before its copy reaches Sent).
DISCARD_AFTER = timedelta(hours=1)
#: A Message-ID as a header writes it: ``<local@host>``, no spaces or brackets inside.
MESSAGE_ID_LIKE = re.compile(r"^<[^\s<>@]+@[^\s<>@]+>$")
#: The data-root file holding the key of the record's keyed hashes (who, what thread, what text).
HASH_KEY_FILE = ("keys", "drafts-hmac")
#: How long the key is, in bytes.
HASH_KEY_BYTES = 32
#: How long an empty key file is waited for (another run writing it in place) before it is made again.
_EMPTY_KEY_TRIES, _EMPTY_KEY_WAIT = 20, 0.05
_GONE = "not in Drafts, and nothing in Sent matches"


def hash_key(*, data_dir: str | os.PathLike | None = None) -> bytes:
    """The key of the keyed hashes the records keep, made once under the data root (mode 600).

    A plain hash of an address or a short text is reversed by trying likely ones; a hash
    keyed with a secret that never leaves the machine is not. The file appears whole or not
    at all (written aside, then linked into place), and one that is not exactly a key stops
    the run: a record hashed under one key matches nothing under another.
    """
    from correspond.settings import data_dir as root
    from correspond.stores import private_dir

    path = root(data_dir).joinpath(*HASH_KEY_FILE)
    private_dir(HASH_KEY_FILE[0], data_dir=data_dir)

    def read() -> bytes | None:
        """The key; ``None`` when the file stays empty (a first run that died while writing it)."""
        for _ in range(
            _EMPTY_KEY_TRIES
        ):  # another run may be writing it in place, or have it aside
            try:
                text = path.read_bytes()
            except FileNotFoundError:
                text = b""
            if text.strip():
                break
            time.sleep(_EMPTY_KEY_WAIT)
        else:
            return None  # never held a key, so nothing was hashed with it: made again
        try:
            key = bytes.fromhex(text.decode("ascii").strip())
        except (UnicodeDecodeError, ValueError):
            key = b""
        if len(key) != HASH_KEY_BYTES:
            raise CorrespondError(
                f"{path} is not a {HASH_KEY_BYTES}-byte key: restore it from a backup (a new one "
                "would make every record kept with the old one unrecognisable)"
            )
        try:
            if os.name == "posix" and path.stat().st_mode & 0o077:
                path.chmod(0o600)  # readable by others: made private again
        except (
            FileNotFoundError
        ):  # taken aside by another run meanwhile: the key read is still the key
            pass
        return key

    empty = False
    if path.exists():
        key = read()
        if key is not None:
            return key
        empty = True
    aside = path.with_name(f".{path.name}.{secrets.token_hex(4)}")
    fd = os.open(aside, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="ascii") as handle:
        handle.write(secrets.token_hex(HASH_KEY_BYTES))
    theirs = False  # ``aside`` holds a key another run made: it is that key's only name until it is in place
    if empty:  # one run only takes the empty file aside; the others then find a key or link theirs
        taken = path.with_name(f".{path.name}.empty.{secrets.token_hex(4)}")
        try:
            os.rename(path, taken)
        except FileNotFoundError:
            taken = None
        if taken is not None:
            try:
                if taken.stat().st_size:  # another run's key, made since: put it back (if a third was quicker, it won)
                    aside.write_text(
                        taken.read_text(encoding="ascii"), encoding="ascii"
                    )  # theirs, not a new one
                    theirs = True
                taken.unlink(
                    missing_ok=True
                )  # an empty leftover, or a key now held by ``aside``
            except OSError as error:  # never routed to the no-hard-links fallback below: that would drop it
                aside.unlink(missing_ok=True)
                raise CorrespondError(
                    f"another run's key could not be copied ({error}): it is kept at {taken}; "
                    f"move it to {path} by hand"
                ) from error
    try:
        os.link(aside, path)  # fails if another run linked its key first: that one wins
    except FileExistsError:
        pass
    except (
        OSError
    ):  # no hard links here (exFAT, some network mounts): made in place instead
        try:
            made = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            pass
        else:
            with os.fdopen(made, "w", encoding="ascii") as handle:
                handle.write(aside.read_text(encoding="ascii"))
    finally:
        if aside.exists():
            try:
                placed = path.read_bytes() == aside.read_bytes()
            except OSError:
                placed = False
            if placed or not theirs:
                os.unlink(aside)  # the key's own name stays
            elif (
                sys.exc_info()[0] is None
            ):  # (an exception already on its way out is not masked)
                raise CorrespondError(
                    f"another run's key could not be put back at {path}: it is kept at {aside}; "
                    "move it to that name by hand"
                )
    key = read()
    if not key:  # never hash with no key: those hashes could be reversed
        raise ChannelError(
            f"{path} could not be made (an empty or missing key file after writing it): run again",
            kind="unavailable",
            retryable=True,
        )
    return key


def key_id(key: bytes) -> str:
    """A short name for a key, kept in each record it hashed: a record kept under another key is never compared (it would match nothing)."""
    return _keyed(key, "correspond drafts key")[:16]


def _keyed(key: bytes, *parts: str) -> str:
    """HMAC-SHA-256 of ``parts`` (an address set is given sorted and lower-cased)."""
    import hmac

    return hmac.new(key, "\x1f".join(parts).encode("utf-8"), "sha256").hexdigest()


def _who(key: bytes, addresses: Iterable[str]) -> str:
    """Whom a message is to (To and Cc), case and order ignored, as a keyed hash."""
    return _keyed(key, *sorted({a.strip().lower() for a in addresses if a and a.strip()}))


def _each(key: bytes, addresses: Iterable[str]) -> list[str]:
    """Each address (case ignored) as a keyed hash, sorted: what two messages' recipients share."""
    return sorted({_keyed(key, a.strip().lower()) for a in addresses if a and a.strip()})


def _adopting(channel: str) -> bool:
    """Whether the config lets :func:`reconcile` adopt drafts made elsewhere in ``channel``'s mailbox (``adopt_drafts``)."""
    from correspond.registry import value

    try:
        setting = value(channel, ADOPT_SETTING)
    except (KeyError, CorrespondError):
        return False
    return str(setting or "").strip().lower() in ("true", "yes", "1", "on")


def _discarded_at(record: Mapping[str, Any]) -> datetime | None:
    for entry in reversed(record.get("history") or ()):
        if entry.get("state") == ABANDONED:
            return parse_time(entry.get("at"))
    return None


def _followed(record: Mapping[str, Any], now: datetime) -> bool:
    """Whether :func:`reconcile` reads ``record`` back: an open one with a ``Message-ID``, or one it found discarded, for :data:`DISCARDED_FOLLOWED`."""
    if not record.get("message_id"):
        return False
    if record.get("state") in OPEN_STATES:
        return True
    if record.get("state") == ABANDONED and record.get("discarded"):
        since = _discarded_at(record)
        return since is not None and now - since <= DISCARDED_FOLLOWED
    return False


def _to_and_cc(record: Mapping[str, Any]) -> list[str]:
    from urllib.parse import unquote

    to = unquote(
        ConversationRef.parse(record["ref"]).id.split("?", 1)[0]
    )  # o%27brien: o'brien
    return [a for a in (to, *(record.get("cc") or ())) if a]  # cc is kept as written


def _fingerprint(record: Mapping[str, Any], key: bytes) -> dict:
    """What the fallback match compares of a record: keyed hashes of whom, which thread and what text, and its files' SHA-256s."""
    from correspond.idempotency import text_hash

    files = sorted(a.get("sha256") or "" for a in record.get("attachments") or ())
    if record.get("origin") == ADOPTED:
        return {
            "who": record.get("who"),
            "each": set(record.get("to_keys") or ()),
            "thread": record.get("thread_key"),
            "text": record.get("text_key"),
            "files": files,
        }
    held = record.get("text")
    return {
        "who": _who(key, _to_and_cc(record)),
        "each": set(_each(key, _to_and_cc(record))),
        "thread": _keyed(key, record["thread"]) if record.get("thread") else None,
        "text": _keyed(key, text_hash(held)) if held is not None else None,
        "files": files,
    }


def _floor(
    record: Mapping[str, Any], last_read: datetime | None = None, *, low: bool = False
) -> datetime | None:
    """How a sent copy of ``record`` is dated (:data:`CLOCK_SKEW` allowed). ``low``: not before a
    day before it was made (:data:`NEAR_SLACK`: where Sent is searched, and what may be it). Otherwise not before it was last found
    in Drafts either: ``last_read`` (the last run that read Drafts) while its observation is
    ``draft``, else the time frozen when it left Drafts (what is taken as its copy). A copy dated
    between the two is the sender's clock or a phone that synced late, or another message:
    told apart by hand, never decided."""
    mailbox = record.get("mailbox") or {}
    made = parse_time(record.get("created_at"))
    if (
        low
    ):  # what may be it: a sender's clock may be far behind (IMAP SINCE is by day anyway)
        return made - NEAR_SLACK if made else None
    times = [made]
    if not low:
        times.append(parse_time(mailbox.get("last_in_drafts")))
    if not low and (mailbox.get("observed") or {}).get("state") == "draft":
        times.append(last_read)
    times = [t for t in times if t is not None]
    return max(times) - CLOCK_SKEW if times else None


def _candidate(copy: Mapping[str, Any], key: bytes) -> dict:
    return {
        "message_id": copy.get("message_id"),
        "id": str(
            copy.get("message_id") or copy.get("stand_in") or "a copy without an id"
        ),
        "sent_at": copy.get("sent_at"),
        "stored_at": copy.get("stored_at"),
        "who": _who(key, [*copy.get("to", ()), *copy.get("cc", ())]),
        "each": set(_each(key, [*copy.get("to", ()), *copy.get("cc", ())])),
        "threads": {
            _keyed(key, t)
            for t in (copy.get("in_reply_to"), *copy.get("references", ()))
            if t
        },
        "text": _keyed(key, copy["text_hash"]),
        "files": sorted(copy.get("attachments") or ()),
    }


def _observe(
    records: list[dict],
    seen: Mapping[str, Any],
    *,
    key: bytes,
    known: Iterable[str] = (),
    last_read: datetime | None = None,
) -> dict[str, dict]:
    """What the mailbox shows of each record (``sent``, ``draft``, ``gone`` or ``unknown``), from the adapter's observations. Pure: the safety rules of the read-back live here.

    1. ``sent`` by ``message_id``: its ``Message-ID`` is in Sent (a copy left in Drafts
       does not change that).
    2. ``draft``: its ``Message-ID`` is in Drafts.
    3. ``sent`` by ``fallback`` (open records only, never one found discarded): exactly one
       message in Sent, matched by no other record and by no ``Message-ID`` correspond knows
       (``known``), dated after the draft was made and last seen in Drafts
       (:data:`CLOCK_SKEW` allowed), to the same To and Cc, on its thread when it has one,
       with the same text and the same files.
    4. ``gone``: not in Drafts, and no message in Sent to any of its recipients has its text
       (from a day before it was made) or other text dated, by its Date or by the server's
       storage time (INTERNALDATE), from when it was made on (except one
       plainly on another thread). A message to none of its recipients is never
       fetched, so it is never taken for it.

    ``unknown`` whenever that cannot be said for sure: a folder not read, several messages
    matching, a message that could be it (its text to only some of its recipients, or
    other text to them since it was made), one message matching several records, more messages
    in Sent than were compared, or a record the fallback cannot compare (kept under another
    key, or with no recipients to compare). Only a candidate a person can look at (a
    message that could be it, several matching, one matching several) is ``by_hand``, and so
    is a ``failed`` record gone from both folders: its send may have gone out with no copy in
    Sent (not every server keeps one). ``copies`` (when Sent was compared) names every
    message there with its text that went to one of its recipients at least, whatever else
    differs (files, a thread, a date, a Cc), and those an earlier run saw that no record claims; a message the operator dismissed (``draft-mark --retry``) counts for nothing here; ``partial``, that Sent held more than was compared.
    """
    drafts_folder, sent_folder = seen.get("drafts_folder"), seen.get("sent_folder")
    # a copy whose Message-ID correspond knows (a record's, the send log's) is not another's
    claimed = set(known) | {r["message_id"] for r in records if r.get("message_id")}
    every = seen.get("candidates") or ()
    candidates = [_candidate(c, key) for c in every if c.get("message_id") not in claimed]
    # a record's own copy in the scan, when the server's Message-ID search missed it
    scanned = {c["message_id"]: c for c in every if c.get("message_id")}
    ours = key_id(key)
    found: dict[str, dict] = {}
    pending: list[tuple[dict, list[dict], list[dict]]] = []
    copies: dict[str, list[str]] = {}
    asked: dict[str, set[str]] = {}
    # every full match counts, an early one too: a copy is one draft's at most
    taken: dict[str, int] = {}
    for record in records:
        rid, mid = record["id"], record.get("message_id")

        def unknown(reason: str, rid: str = rid) -> None:
            found[rid] = {"state": "unknown", "reason": reason}

        if mid in (seen.get("in_sent") or {}) or mid in scanned:
            hit = (seen.get("in_sent") or {}).get(mid) or {
                "sent_at": (
                    scanned[mid]["sent_at"] or scanned[mid].get("stored_at")
                ).isoformat()
                if scanned[mid].get("sent_at") or scanned[mid].get("stored_at")
                else None
            }
            found[rid] = {
                "state": "sent",
                "by": "message_id",
                "message_id": mid,
                "sent_at": hit.get("sent_at"),
                "reason": f"its Message-ID is in {sent_folder!r}"
                + (
                    "; a copy is still in Drafts"
                    if mid in seen.get("in_drafts", {})
                    else ""
                ),
            }
        elif seen.get("drafts_error"):
            unknown(seen["drafts_error"])
        elif mid in (seen.get("in_drafts") or {}):
            found[rid] = {"state": "draft", "reason": "in Drafts"}
        elif seen.get("sent_error"):
            unknown(seen["sent_error"])
        elif record.get("state") == ABANDONED:  # found discarded: its Message-ID only
            found[rid] = {"state": "gone", "reason": _GONE}
        elif record.get("origin") == ADOPTED and record.get("key_id") != ours:
            unknown(
                "kept under another hashing key: it can be found in Sent by its Message-ID only"
            )
        else:
            mine = _fingerprint(record, key)
            if not mine["each"]:
                unknown(
                    "no recipients to compare: it can be found in Sent by its Message-ID only"
                )
                continue
            floor, high = _floor(record, low=True), _floor(record, last_read)

            def dates(c: Mapping[str, Any]) -> list[datetime]:
                """The two times a copy carries: the sender's Date header and the server's INTERNALDATE. Neither is trusted alone (a clock, a client's APPEND, a migration move them)."""
                return [d for d in (c["sent_at"], c.get("stored_at")) if d is not None]

            def after(c: Mapping[str, Any], then: datetime | None) -> bool:
                """Whether the copy may be dated at or after ``then``: either date is, or it has none (it may be it, so it goes to a person; never to ``full``, which needs a date). A second date only widens what a person looks at."""
                return then is None or not dates(c) or any(d >= then for d in dates(c))

            dated = [c for c in candidates if after(c, floor)]
            made = parse_time(record.get("created_at"))
            made = made - CLOCK_SKEW if made else None

            def reached(c: Mapping[str, Any]) -> bool:
                """Whether other text to its people counts as maybe-this-draft: either date (the sender's, or the server's INTERNALDATE) is from when the draft was made on, or there is none. INTERNALDATE only widens what a person looks at: a client may set it (APPEND, a migration), so it never narrows what the Date header says."""
                return after(c, made)

            # the same text from the day of slack; other text to its people from when it was made: a copy's
            # Date is the sender's (an offline phone dates it when tapped), so one dated before the draft was
            # last seen in Drafts may still be it. By hand, never decided.
            near = [
                c
                for c in dated
                if (mine["text"] and c["text"] == mine["text"])
                or (
                    c["each"] & mine["each"]
                    and reached(c)
                    and not (
                        mine["thread"]
                        and c["threads"]
                        and mine["thread"] not in c["threads"]
                    )
                )
            ]
            copies[rid] = [
                c["id"]
                for c in near
                if mine["text"] and c["text"] == mine["text"] and c["each"] & mine["each"]
            ]
            full = [
                c
                for c in near
                if c["who"] == mine["who"]
                and (not mine["thread"] or mine["thread"] in c["threads"])
                and mine["text"]
                and c["text"] == mine["text"]
                and c["files"] == mine["files"]
                and c["sent_at"]
                is not None  # the Date header has to agree: INTERNALDATE alone never decides "sent"
            ]
            # counted before the operator's word on this draft: it says nothing of another draft
            for c in full:
                taken[c["id"]] = taken.get(c["id"], 0) + 1
            dismissed = set((record.get("mailbox") or {}).get("dismissed") or ())
            # copies an earlier run could not settle: one not seen now (moved, deleted, not
            # compared) may still have gone out, and what a person was asked, only a person
            # answers, or another record that claims it
            seen_before = (record.get("mailbox") or {}).get("copies") or ()
            asked[rid] = {c for c in seen_before if c not in claimed | dismissed}
            near = [c for c in near if c["id"] not in dismissed]
            full = [c for c in full if c["id"] not in dismissed]
            # dated before it was last seen in Drafts by either clock: by hand, however the other says
            early = [
                c for c in full if any(d < high for d in dates(c)) if high is not None
            ]
            pending.append((record, near, full, early, floor))
    truncated_for = seen.get("truncated_for") or {}
    for record, near, full, early, floor in pending:
        rid = record["id"]
        # whether Sent holds a message since this record's own floor that was not compared
        truncated = bool(truncated_for.get(record["message_id"], seen.get("truncated")))
        # the only match so far, held back by nothing but a read that was cut short: no question yet
        lone = (record.get("mailbox") or {}).get("lone")
        open_questions = asked[rid] - {lone}
        if early:  # a copy from before it was last seen in Drafts: by hand
            found[rid] = {
                "state": "unknown",
                "by_hand": True,
                "reason": f"a message in {sent_folder!r} has its text and recipients but is dated before "
                "the draft was last seen in Drafts (a late phone, a clock, or another message): check by hand",
            }
        elif len(full) == 1 and taken[full[0]["id"]] > 1:
            found[rid] = {
                "state": "unknown",
                "by_hand": True,
                "reason": f"one message in {sent_folder!r} matches {taken[full[0]['id']]} drafts: check by hand which one went",
            }
        elif len(full) == 1 and truncated:
            only = full[0]["id"]
            found[rid] = {
                "state": "unknown",
                "lone": only if only not in open_questions else None,
                "reason": f"one message in {sent_folder!r} matches, but more messages were there since than were compared: the mailbox cannot settle it",
            }
        elif len(full) == 1 and full[0]["id"] in open_questions:
            found[rid] = {
                "state": "unknown",
                "by_hand": True,
                "reason": f"one message in {sent_folder!r} matches, but it was one of several, or of several drafts, when it was seen first: check by hand",
            }
        elif len(full) == 1:
            copy = full[0]
            found[rid] = {
                "state": "sent",
                "by": "fallback",
                "message_id": copy["message_id"],
                "sent_at": (copy["sent_at"] or copy.get("stored_at")).isoformat()
                if copy["sent_at"] or copy.get("stored_at")
                else None,
                "reason": f"one message in {sent_folder!r} on its thread, to its recipients, after it was drafted, has its text and files (its Message-ID was rewritten)",
            }
        elif full:
            found[rid] = {
                "state": "unknown",
                "by_hand": True,
                "reason": f"{len(full)} messages in {sent_folder!r} match it: check by hand which one it is",
            }
        elif near:
            found[rid] = {
                "state": "unknown",
                "by_hand": True,
                "reason": f"a message in {sent_folder!r} since it was made could be it (its text to some of its recipients, or other text to them): check by hand",
            }
        elif truncated:
            found[rid] = {
                "state": "unknown",
                **({"by_hand": True} if record.get("state") == "failed" else {}),
                "reason": f"more messages in {sent_folder!r} since it was drafted than were compared: the mailbox cannot settle it",
            }
        elif record.get("state") == "failed":
            found[rid] = {
                "state": "unknown",
                "by_hand": True,
                "reason": f"{_GONE}; a failed send may have gone out without a copy in Sent: check by hand",
            }
        else:
            found[rid] = {"state": "gone", "reason": _GONE}
        found[rid].update(copies=sorted({*copies[rid], *asked[rid]}), partial=truncated)
    return found


def _settle_sent_log(
    record: dict,
    seen: Mapping[str, Any],
    sent_log: MutableMapping[str, Any],
    now: datetime,
    *,
    by: str = "mailbox",
) -> None:
    """The send log says what was found (``by``: the ``mailbox`` read back by ``drafts-sync``, or the conversation read back by a retried send): the record's own entry settled, or a new one, so ``replies --to draft:<id>`` finds the answers."""
    from correspond.sendlog import record_send

    key = record.get("sent")
    entry = sent_log.get(key) if key else None
    if isinstance(entry, Mapping):
        sent_log[key] = {
            **entry,
            "state": "sent",
            "message_id": seen.get("message_id") or entry.get("message_id"),
            "settled_by": by,
        }
        return
    made = record_send(
        sent_log,
        record["ref"],
        {"message_id": seen.get("message_id"), "conversation": record["ref"]},
        fingerprint=record.get("body_hash") or record.get("text_key") or "",
        at=parse_time(seen.get("sent_at")) or now,
        rests_on=REPLY_REFERENCE.format(id=record["id"]),
        idempotency_key=_attempt_key(record),
    )
    record["sent"] = made[
        "key"
    ]  # before the relabel: a failure there still leaves the record pointing at its entry
    sent_log[made["key"]] = {**sent_log[made["key"]], "settled_by": by}


def _apply(
    record: dict,
    seen: Mapping[str, Any],
    *,
    refreshed: Any,
    sent_log: MutableMapping[str, Any],
    registry: Any,
    rulebook: Any,
    key: bytes,
    now: datetime,
    last_read: datetime | None = None,
    deidentify: Any = "configured",
) -> str:
    """Move ``record`` to what the mailbox shows; returns what happened (``sent``, ``discarded``, ``gone``, ``reopened``, ``rechecked``, ``unknown`` or ``unchanged``). When it leaves Drafts, ``last_read`` (the last run that found it there) is frozen into its ``mailbox`` field as ``last_in_drafts``: a sent copy is never dated before it."""
    state = seen.get("state")
    observed = {k: seen[k] for k in ("state", "by", "reason") if seen.get(k)}
    box = dict(record.get("mailbox") or {})
    if box.get("observed") != observed:
        was_draft = (box.get("observed") or {}).get("state") == "draft"
        if was_draft and state != "draft" and last_read is not None:
            box["last_in_drafts"] = last_read.isoformat()
        box.update(observed=observed, since=now.isoformat())
    if (
        state == "unknown"
    ):  # since when nothing settled it, whatever the reason of the day
        box.setdefault("unsettled_since", now.isoformat())
    else:
        box.pop("unsettled_since", None)
    if "copies" in seen:  # Sent was compared; otherwise what an earlier run saw stays
        box["copies"] = list(seen["copies"])
        if not box["copies"]:
            del box["copies"]
        box.pop("lone", None)
        if seen.get("lone"):
            box["lone"] = seen["lone"]
    if state in ("draft", "sent"):  # back in Drafts: a later removal is a new one
        box.pop("retried_at", None)
    if box != (record.get("mailbox") or {}):
        record["mailbox"] = box
    if state == "gone" and record.get("state") == ABANDONED:
        return "unchanged"  # still discarded
    if (
        state == "gone"
    ):  # discarded once it stays gone a while (an outbox may still hold it)
        since = parse_time(record["mailbox"].get("since")) or now
        keeps = record["mailbox"].get("retried_at") or _copies_waiting(record)
        if now - since < DISCARD_AFTER or keeps:
            return "gone"
    if state == "sent":
        # dated from the copy's own Date: a sync may run days after the send
        _promises_of(
            record,
            sent_at=parse_time(seen.get("sent_at")) or now,
            deidentify=deidentify,
            local=False,
        )
        record.pop("text", None)
        record["message_id"] = seen.get("message_id") or record.get("message_id")
        record["sent_via"] = "mailbox"
        record.pop("discarded", None)
        _settle_sent_log(record, seen, sent_log, now)
        _set_state(record, SENT, now, note=f"found in Sent by {seen.get('by')}")
        return "sent"
    if state == "gone":
        record["discarded"] = True
        _set_state(record, ABANDONED, now, note=f"discarded: {seen.get('reason')}")
        return "discarded"
    if state != "draft":
        return "unknown"
    what = "unchanged"
    if record.get("state") == ABANDONED and record.get("discarded"):
        record.pop("discarded", None)
        _set_state(record, "drafted", now, note="found in Drafts again")
        what = "reopened"
    if record.get("origin") == ADOPTED:
        if refreshed is not None:
            failed = _assess(record, refreshed, rulebook=rulebook, key=key, now=now)
            return failed or ("reopened" if what == "reopened" else "rechecked")
        return what
    if what == "reopened" and _recheck(
        record, registry=registry, rulebook=rulebook, now=now
    ):
        return "unknown"
    return what


def _assess(
    record: dict, message: Any, *, rulebook: Any, key: bytes, now: datetime
) -> str | None:
    """Run the send-time rulebook on an adopted draft as the mailbox holds it and set the record's state; ``None``, or ``unknown`` when the rules cannot run. Only the rules' ids are kept, never the words they matched."""
    from correspond import rulebook as rules
    from correspond.idempotency import text_hash

    native = message.native or {}
    record["text_key"] = _keyed(key, text_hash(message.text))
    record["key_id"] = key_id(key)
    record["platform_draft_id"] = {
        **(record.get("platform_draft_id") or {}),
        "uid": str(native.get("uid")),
    }
    html = message.body if message.body_format == "html" else native.get("html")
    subject = {
        # the reader sees the HTML when there is one: the text made from it keeps its quotes (#179)
        "text": "" if html else (message.text or ""),
        "title": native.get("subject") or None,
        "attachments": list(message.attachments),
        "html": html,
    }
    try:
        verdict = _verdict(
            subject,
            record,
            when="send",
            ref=ConversationRef.parse(record["ref"]),
            rulebook=rulebook,
            now=now,
        )
    except rules.RulebookError as error:  # RulebookUnavailable included
        record["check"] = {
            "when": "send",
            "outcome": "unknown",
            "line": f"not run: {type(error).__name__}",
        }
        return "unknown"
    fired = [f.rule for f in verdict.findings if not f.overridden]
    record["check"] = {
        "when": "send",
        "outcome": verdict.outcome,
        "line": f"{verdict.outcome}: {', '.join(fired)}" if fired else verdict.outcome,
        "rules": dict(verdict.rules),
        "blocking": [f.rule for f in verdict.blocking],
    }
    if record.get("state") in ("drafted", "ready", None):
        _set_state(record, "drafted" if verdict.blocked else "ready", now)
    return None


def _adopt(
    found: Mapping[str, Any],
    *,
    channel: str,
    folder: str,
    deidentify: Any,
    rulebook: Any,
    key: bytes,
    now: datetime,
) -> dict:
    """A record for a draft made by another tool: keyed hashes, the files' SHA-256s and the rulebook's verdict; the subject, recipients and file names through ``deidentify``; the text stays in the mailbox."""
    message = found["message"]
    native = message.native or {}
    to, cc = list(native.get("to") or ()), list(native.get("cc") or ())
    recipients = [f"{channel}:{a}" for a in (*to, *cc, *(found.get("bcc") or ()))]
    names = [a.name or "" for a in message.attachments]
    subject = native.get("subject") or None
    if deidentify is not None:
        texts = [subject or "", *recipients, *names]
        cleaned = deidentify(texts, learn=True)
        if not isinstance(cleaned, list) or len(cleaned) != len(texts):
            raise CorrespondError(
                "the de-identifier did not return one text per text given"
            )
        subject = cleaned[0] or None
        recipients = cleaned[1 : 1 + len(recipients)]
        names = cleaned[1 + len(recipients) :]
    clear = deidentify is None  # with a de-identifier, nothing names a person in clear
    record: dict[str, Any] = {
        "id": "d" + secrets.token_hex(6),
        "ref": f"{channel}:{to[0]}" if to and clear else f"{channel}:",
        "account": None,
        "platform_draft_id": {
            "folder": folder,
            "uidvalidity": found.get("uidvalidity"),
            "uid": None,
        },
        "message_id": message.id,
        "thread": message.reply_to if clear else None,
        "thread_key": _keyed(key, message.reply_to) if message.reply_to else None,
        "recipients": recipients,
        "who": _who(key, [*to, *cc]),
        "to_keys": _each(key, [*to, *cc]),
        "key_id": key_id(key),
        "subject": subject,
        "body_hash": None,
        "text_key": None,
        "attachments": [
            {
                "name": name or None,
                "path": None,
                "sha256": a.sha256,
                "size": a.size,
                "media_type": a.media_type,
                "source": None,
                "shown": None,
            }  # fmt: skip
            for name, a in zip(names, message.attachments)
        ],
        "intent": None,
        "send_by": None,
        "origin": ADOPTED,
        "preconditions": [],
        "stale_when": None,
        "seen_through": None,
        "expects_reply": False,
        "require_check": False,
        "check": None,
        "state": None,
        "state_at": None,
        "sent": None,
        "attempt": 0,
        # the draft's Date (a missing one reads as 1970): what a sent copy must come after
        "created_at": (
            message.sent_at if message.sent_at and message.sent_at.year > 1970 else now
        ).isoformat(),
        "history": [],
    }
    _set_state(record, "drafted", now, note=f"adopted from {folder!r}")
    record["mailbox"] = {  # what the next read-back sees: a second run changes nothing
        "observed": {"state": "draft", "reason": "in Drafts"},
        "since": now.isoformat(),
    }
    _assess(record, message, rulebook=rulebook, key=key, now=now)
    return record


def _unsettled_for(record: Mapping[str, Any], now: datetime) -> bool:
    """Whether no run has settled ``record`` for :data:`DISCARDED_FOLLOWED`: it will not settle on its own."""
    since = parse_time((record.get("mailbox") or {}).get("unsettled_since"))
    return since is not None and now - since > DISCARDED_FOLLOWED


def _blocked_adopted(record: Mapping[str, Any]) -> bool:
    return (
        record.get("origin") == ADOPTED
        and record.get("state") == "drafted"
        and bool((record.get("check") or {}).get("blocking"))
    )


def reconcile(
    account: str | None = None,
    *,
    store: MutableMapping[str, Any] | None = None,
    sent_log: MutableMapping[str, Any] | None = None,
    registry: Mapping[str, Any] | None = None,
    rulebook: Any = None,
    deidentify: Any = "configured",
    key: bytes | None = None,
    data_dir: str | os.PathLike | None = None,
    cursors: MutableMapping[str, Any] | None = None,
    now: datetime | None = None,
) -> dict:
    """Bring the records up to date with what the mailbox shows: ``correspond drafts-sync``.

    For each channel with a ``read_drafts`` adapter (``account``, or every channel a record
    to follow is on, plus every one whose ``adopt_drafts`` setting is true), the adapter
    reports what Drafts and Sent hold and :func:`_observe` decides, record by record:

    - found in Sent (by its ``Message-ID``, or by the fallback match): ``sent``, its text
      dropped, its send-log entry settled (or one made, ``rests_on`` ``draft:<id>``), so
      ``replies --to draft:<id>`` finds the answers;
    - still in Drafts: unchanged (an adopted one whose UID changed is read and checked again);
    - gone from Drafts with nothing in Sent that could be it: ``abandoned`` with
      ``discarded`` once it has stayed so for :data:`DISCARD_AFTER` (listed ``gone`` until
      then), never ``sent`` (one marked ``--retry`` is still to go, and one with a possible
      copy waits for the operator: neither is discarded); it is looked for in Sent by its ``Message-ID`` alone for
      :data:`DISCARDED_FOLLOWED`, and reopened if it turns up in Drafts again. A ``failed``
      record stays failed: its send may have gone out with no copy in Sent;
    - ``unknown`` (a folder not read, an ambiguous match): said in the record's ``mailbox``
      field and the report, and nothing else changes. One that only a person can settle is
      also listed ``by_hand``, on every run: a message in Sent that could be it, a failed send
      gone from both folders, and one that stayed unknown for :data:`DISCARDED_FOLLOWED`
      because Sent held more messages than are compared;
    - changed by something else (a send, ``draft-mark``, another run) while the mailbox was
      read: left as it is now, for the next run.

    With ``adopt_drafts``, a draft in Drafts whose ``Message-ID`` no record knows becomes a
    record with ``origin`` ``adopted``: keyed hashes (:func:`hash_key`) of whom, which
    thread and what text, its files' SHA-256s and the ids of the rules that fire (never
    the words they matched); its subject, recipients and file names through
    ``deidentify`` (seam 6: the config's, loaded only when there is a draft to adopt;
    ``None`` keeps them as they are). Its text stays in the mailbox; correspond never edits,
    deletes or sends it. Every blocked adopted draft still in Drafts is listed under
    ``reported`` on every run. An adopted draft under a de-identifier names no conversation
    (its ``ref`` is the bare channel), so ``replies --to draft:<id>`` has no thread to read.

    Running it again with nothing changed in the mailbox changes nothing in the records or
    the send log. ``key`` is the hashing key (default :func:`hash_key` under ``data_dir``: pass
    the data root of ``store`` with it). ``cursors`` keeps, per account, when Drafts was last
    read (default ``drafts-sync/`` under ``data_dir``): a draft found there then was not sent
    before then, so no earlier message in Sent is taken as its copy. A discarded record is
    followed by its Message-ID only (a damaged record stops the run with an error that names
    it: its Message-ID is not known, so its copy could be taken for another draft's): on a server whose search cannot find a Message-ID, a copy
    that reaches Sent more than :data:`DISCARD_AFTER` after the draft left Drafts is not found.
    """
    from correspond import ops

    current = _now(now)
    records = _store(store)
    if sent_log is None:
        from correspond.stores import sent_store

        sent_log = sent_store()
    reg = ops._registry(registry)
    followed: dict[str, list[dict]] = {}
    known: set[str] = {  # what correspond itself sent is no other draft's copy
        str(e["message_id"])
        for e in list(sent_log.values())
        if isinstance(e, Mapping) and e.get("message_id")
    }
    damaged = []
    for record_id in list(records):
        try:
            record = records[record_id]
            if not isinstance(record, Mapping):
                raise ValueError("not a record")
            channel = None
            if _followed(record, current):  # with all that is compared of it below
                channel = ConversationRef.parse(record["ref"]).channel
                if why := _listable(record, record.get("id") or record_id):
                    raise ValueError(why)
                _fingerprint(record, b""), _floor(record, low=True), _floor(record)
        except OSError:  # it may pass: the caller says whether to try again
            raise
        except Exception as error:  # noqa: BLE001 - named with the others
            if isinstance(error, KeyError) and record_id not in list(records):
                continue  # deleted since the folder was listed
            damaged.append(f"{record_id!r} ({type(error).__name__}: {error})")
            continue
        if record.get("message_id"):
            known.add(str(record["message_id"]))
        if channel is not None:
            followed.setdefault(channel, []).append(record)
    if damaged:  # whose copy a message is cannot be told without them
        raise CorrespondError(
            f"these draft records cannot be read, so nothing was compared: {', '.join(damaged)}"
        )
    names = (
        [account]
        if account
        else sorted(set(followed) | {n for n in list(reg) if _adopting(n)})
    )
    key = (key or hash_key(data_dir=data_dir)) if names else b""  # beside the records
    report: dict[str, Any] = {"ok": True, "accounts": []}
    for name in names:
        entry: dict[str, Any] = {
            "account": name, "ok": True, "sent": [], "discarded": [], "gone": [], "reopened": [],
            "rechecked": [], "unknown": [], "adopted": [], "reported": [], "by_hand": [], "problems": [],
            "unchanged": 0,
        }  # fmt: skip
        report["accounts"].append(entry)

        def failed(error: str, kind: str, retryable: bool = False, entry=entry) -> None:
            entry.update(ok=False, error=error, error_kind=kind, retryable=retryable)
            report["ok"] = False

        try:
            adapter = ops.get_channel(name, registry=reg)
        except CorrespondError as error:
            failed(str(error), "validation")
            continue
        read_drafts = getattr(adapter, "read_drafts", None)
        if not callable(read_drafts):
            failed(f"{name} has no mailbox to read drafts back from", "not_supported")
            continue
        mine = followed.get(name, [])
        adopted_uid = {
            r["message_id"]: str((r.get("platform_draft_id") or {}).get("uid"))
            for r in mine
            if r.get("origin") == ADOPTED
        }
        # the fallback looks only for open records: one found discarded goes by its Message-ID
        open_ones = [r for r in mine if r.get("state") in OPEN_STATES]
        if cursors is None:
            from correspond.stores import json_folder

            cursors = json_folder("drafts-sync", data_dir=data_dir)
        cursor_problems: list[str] = []
        try:
            last_read = parse_time((cursors.get(name) or {}).get("drafts_read_at"))
        except (
            OSError,
            ValueError,
            TypeError,
            AttributeError,
        ) as error:  # the floor stays lower: safe
            cursor_problems.append(f"could not read when Drafts was last read: {error}")
            last_read = None
        wanted = set().union(*(_fingerprint(r, key)["each"] for r in open_ones))
        try:
            seen = read_drafts(
                sent_ids=[r["message_id"] for r in mine],
                refresh=adopted_uid,
                known=known,
                adopt=_adopting(name),
                fallback={
                    r["message_id"]: _floor(r, low=True) or current for r in open_ones
                },
                fallback_match=lambda addresses: bool(
                    wanted & set(_each(key, addresses))
                ),
            )
        except ChannelError as error:
            failed(str(error), error.kind, bool(getattr(error, "retryable", False)))
            entry["unknown"] = [r["id"] for r in mine]
            continue
        entry["problems"] = [*cursor_problems, *(seen.get("problems") or ())]
        entry["folders"] = {
            "drafts": seen.get("drafts_folder"),
            "sent": seen.get("sent_folder"),
        }
        observed = _observe(mine, seen, key=key, known=known, last_read=last_read)
        for old in mine:
            record = dict(old)
            mid = record["message_id"]
            if records.get(record["id"]) != old:  # sent, marked or synced meanwhile
                entry["problems"].append(
                    f"{record['id']} changed while the mailbox was read: left as it is now, for the next run"
                )
                continue
            what = _apply(
                record,
                observed.get(record["id"])
                or {"state": "unknown", "reason": "the mailbox did not say"},
                refreshed=(seen.get("drafts") or {}).get(mid),
                sent_log=sent_log,
                registry=reg,
                rulebook=rulebook,
                key=key,
                now=current,
                last_read=last_read,
                deidentify=deidentify,
            )
            if what != "unchanged":
                entry[what].append(record["id"])
            seen_now = observed.get(record["id"]) or {}
            waits = seen_now.get("by_hand") or (
                seen_now.get("partial") and _unsettled_for(record, current)
            )
            retried = parse_time((record.get("mailbox") or {}).get("retried_at"))
            waiting = _copies_waiting(record) and record.get("state") in OPEN_STATES
            month_old = retried and current - retried > DISCARDED_FOLLOWED
            if month_old and what == "gone" and not waiting:
                entry["by_hand"].append(
                    {
                        "id": record["id"],
                        "reason": f"still to be sent since it was retried on {retried.date()}: "
                        f"`send-draft {record['id']}`, or `draft-mark {record['id']} --abandon`",
                    }
                )
            if waiting or (seen_now.get("state") == "unknown" and waits):
                # every run until someone looks: an open record nothing will settle on its own
                entry["by_hand"].append(
                    {
                        "id": record["id"],
                        "reason": (_copies_said(record) if waiting else None)
                        or seen_now["reason"],
                    }
                )
            if (
                _blocked_adopted(record)
                and (observed.get(record["id"]) or {}).get("state") == "draft"
            ):
                entry["reported"].append(
                    {"id": record["id"], "line": record["check"]["line"]}
                )
            if record != old:
                records[record["id"]] = record
            elif what == "unchanged":
                entry["unchanged"] += 1
        if not seen.get("drafts_error"):  # every draft found now was unsent until now
            try:
                cursors[name] = {"drafts_read_at": current.isoformat()}
            except OSError as error:  # the floor stays lower: the safe side
                entry["problems"].append(f"could not note when Drafts was read: {error}")
        found = seen.get("unknown_drafts") or ()
        if found:  # another run may have adopted one while this one read the mailbox
            now_known = {r.get("message_id") for r in list(records.values())}
            found = [f for f in found if f["message"].id not in now_known]
        if found and deidentify == "configured":
            try:
                from correspond.subscriptions import configured_deidentify

                deidentify = configured_deidentify()
            except CorrespondError as error:
                entry["problems"].append(f"no draft adopted: {error}")
                failed(str(error), "validation")
                continue
        for draft_found in found:
            try:
                record = _adopt(
                    draft_found,
                    channel=name,
                    folder=seen.get("drafts_folder") or "",
                    deidentify=deidentify,
                    rulebook=rulebook,
                    key=key,
                    now=current,
                )
            except Exception as error:  # noqa: BLE001 - a de-identifier may raise anything: store nothing
                entry["problems"].append(
                    f"a draft was not adopted: {type(error).__name__}: {error}"
                )
                failed(entry["problems"][-1], "validation")
                break
            if any(
                r.get("message_id") == record["message_id"]
                for r in list(records.values())
            ):
                continue  # another run adopted it while its text was de-identified
            while record["id"] in records:
                record["id"] = "d" + secrets.token_hex(6)
            records[record["id"]] = record
            entry["adopted"].append(record["id"])
            if _blocked_adopted(record):
                entry["reported"].append(
                    {"id": record["id"], "line": record["check"]["line"]}
                )
    return report
