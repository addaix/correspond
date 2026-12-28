"""The operations: small protocols an adapter implements a subset of, and the verbs that call them.

An adapter is any object with a ``name``, ``capabilities`` and ``parse_ref(id)``, plus the
methods of whichever protocols it can honour:

==============  =====================================================================
Reader          ``read(ref, *, since=None, limit=None) -> Iterable[Message]``
Listener        ``poll(ref, *, cursor=None, limit=None) -> Iterable[Event]``
Writer          ``send(ref, draft, *, dry_run=False) -> SendResult``
Editor          ``edit(ref, message_id, draft, *, dry_run=False) -> SendResult``
Reactor         ``react(ref, message_id, reaction, *, dry_run=False) -> SendResult``
Uploader        ``upload(ref, name, data, *, media_type, dry_run=False) -> SendResult``
Verifier        ``verify(headers, body) -> Authenticity``
AudienceReader  ``audience(ref, *, draft=None) -> Audience``
Labeler         ``label(ref, labels, *, dry_run=False) -> SendResult``
Unlabeler       ``unlabel(ref, labels, *, dry_run=False) -> SendResult``
Closer          ``close(ref, *, reason=None, dry_run=False) -> SendResult``
Reopener        ``reopen(ref, *, dry_run=False) -> SendResult``
==============  =====================================================================

The verbs here (:func:`read`, :func:`listen`, :func:`send`, …) take a reference string,
find the adapter in the registry, and raise :class:`~correspond.errors.NotSupported`
naming the operation when the adapter lacks it; never a silent no-op. Writes check the
draft against the channel's capabilities first, and turn a
:class:`~correspond.errors.ChannelError` into a ``SendResult`` with ``ok=False``, so a
failed notification never crashes its caller. ``dry_run=True`` sends nothing and changes
nothing; the only call it makes is the audience lookup.
:func:`audience` is the exception to refusing: it never raises, because an audience
nobody can compute is public.

:func:`send` takes an ``idempotency_key``: the same key again posts nothing a second time,
even after a send that went out and then reported a failure (:mod:`correspond.idempotency`).

Before every write (:func:`send`, :func:`edit`, :func:`react`, :func:`upload`), and in its
dry run, the ``before_send`` check runs with the conversation's audience
(:mod:`correspond.outbound`). Its verdict and the audience in words go into the plan, and a
check that refuses, holds for approval, cannot be loaded or fails stops the write with that
``error_kind``. Calling an adapter's own methods skips the check: write through these verbs.
"""

from __future__ import annotations

import dataclasses
import functools
import hashlib
import re
import secrets
import subprocess
from contextlib import ExitStack, contextmanager
from contextvars import ContextVar
from collections.abc import Callable, Iterable, Iterator, Mapping, MutableMapping
from datetime import datetime, timedelta
from typing import Any, Protocol, runtime_checkable

from correspond import idempotency
from correspond.errors import (
    ChannelError,
    CorrespondError,
    InvalidRef,
    NotSupported,
    UnknownChannel,
)
from correspond.idempotency import (
    FAILED,
    NOTHING_POSTED_KINDS,
    READ_BACK_SKEW,
    SENT,
    attempted_at,
    check_key,
    claimed,
    fingerprint,
    matching_message,
    settled,
)
from correspond.model import (
    Attachment,
    Audience,
    Authenticity,
    Capabilities,
    ConversationRef,
    ConversationSummary,
    Draft,
    Event,
    Message,
    SendResult,
    Support,
    parse_since,
    parse_time,
)

__all__ = [
    "PROTOCOLS",
    "AudienceReader",
    "Channel",
    "Closer",
    "ConversationLister",
    "Searcher",
    "Editor",
    "Labeler",
    "Listener",
    "Reactor",
    "Reader",
    "Reopener",
    "Unlabeler",
    "Uploader",
    "Verifier",
    "WebhookManager",
    "WebhookReader",
    "Writer",
    "audience",
    "capabilities",
    "close",
    "conversations",
    "edit",
    "get_channel",
    "implemented",
    "label",
    "listen",
    "parse_ref",
    "react",
    "read",
    "reopen",
    "replies",
    "search",
    "send",
    "unanswered",
    "unlabel",
    "upload",
    "verify",
    "webhook_info",
    "set_webhook",
    "delete_webhook",
    "window",
    "with_final_cursor",
]


@runtime_checkable
class Channel(Protocol):
    """What every adapter has: a name, its capabilities, and the grammar of its conversation ids."""

    name: str

    @property
    def capabilities(self) -> Capabilities: ...

    def parse_ref(self, id: str) -> ConversationRef: ...


@runtime_checkable
class Reader(Protocol):
    """Messages of a conversation, oldest first; ``limit`` keeps the most recent."""

    def read(
        self,
        ref: ConversationRef,
        *,
        since: datetime | None = None,
        limit: int | None = None,
    ) -> Iterable[Message]: ...


@runtime_checkable
class Listener(Protocol):
    """Events since ``cursor``, oldest first, each carrying the cursor to resume after it."""

    def poll(
        self, ref: ConversationRef, *, cursor: str | None = None, limit: int | None = None
    ) -> Iterable[Event]: ...


@runtime_checkable
class Writer(Protocol):
    """Send a draft to a conversation."""

    def send(
        self, ref: ConversationRef, draft: Draft, *, dry_run: bool = False
    ) -> SendResult: ...


@runtime_checkable
class Editor(Protocol):
    """Replace the text of a message correspond's account wrote."""

    def edit(
        self,
        ref: ConversationRef,
        message_id: str,
        draft: Draft,
        *,
        dry_run: bool = False,
    ) -> SendResult: ...


@runtime_checkable
class Reactor(Protocol):
    """Add a reaction to a message."""

    def react(
        self,
        ref: ConversationRef,
        message_id: str,
        reaction: str,
        *,
        dry_run: bool = False,
    ) -> SendResult: ...


@runtime_checkable
class Uploader(Protocol):
    """Send a file to a conversation."""

    def upload(
        self,
        ref: ConversationRef,
        name: str,
        data: bytes,
        *,
        media_type: str = "application/octet-stream",
        dry_run: bool = False,
    ) -> SendResult: ...


@runtime_checkable
class Verifier(Protocol):
    """Grade an inbound delivery (a webhook, a posted report) from its headers and raw body."""

    def verify(self, headers: Mapping[str, str], body: bytes) -> Authenticity: ...


@runtime_checkable
class AudienceReader(Protocol):
    """Who can read a conversation, now and plausibly later, asked of the platform at the time of the call."""

    def audience(
        self, ref: ConversationRef, *, draft: Draft | None = None
    ) -> Audience: ...


@runtime_checkable
class Labeler(Protocol):
    """Add labels to a conversation, apart from its opening send."""

    def label(
        self, ref: ConversationRef, labels: Iterable[str], *, dry_run: bool = False
    ) -> SendResult: ...


@runtime_checkable
class Unlabeler(Protocol):
    """Remove labels from a conversation."""

    def unlabel(
        self, ref: ConversationRef, labels: Iterable[str], *, dry_run: bool = False
    ) -> SendResult: ...


@runtime_checkable
class Closer(Protocol):
    """Settle a conversation (close an issue or a discussion), optionally saying why."""

    def close(
        self, ref: ConversationRef, *, reason: str | None = None, dry_run: bool = False
    ) -> SendResult: ...


@runtime_checkable
class Reopener(Protocol):
    """Unsettle a closed conversation."""

    def reopen(self, ref: ConversationRef, *, dry_run: bool = False) -> SendResult: ...


@runtime_checkable
class WebhookReader(Protocol):
    """Where a channel's platform delivers its updates now: polling, or a webhook it POSTs to."""

    def webhook_info(self) -> dict: ...


@runtime_checkable
class WebhookManager(Protocol):
    """Move where a channel's platform delivers its updates.

    Not an operation in :data:`~correspond.model.OPERATIONS`, but a write all the same:
    whoever the webhook points at reads every update the account receives, so it runs the
    ``before_send`` check (``operation="set_webhook"``, the URL as the draft's text).
    """

    def set_webhook(self, url: str, *, dry_run: bool = False) -> SendResult: ...

    def delete_webhook(
        self, *, drop_pending_updates: bool = False, dry_run: bool = False
    ) -> SendResult: ...


@runtime_checkable
class ConversationLister(Protocol):
    """The channel's conversations, most recently active first, each with its last message."""

    def list_conversations(
        self, *, limit: int | None = None
    ) -> Iterable[ConversationSummary]: ...


@runtime_checkable
class Searcher(Protocol):
    """The channel's own search over its messages (``ref``: one conversation, or the channel's every-conversation reference), newest first."""

    def search(
        self,
        ref: ConversationRef,
        query: str,
        *,
        since: datetime | None = None,
        limit: int | None = None,
    ) -> Iterable[Message]: ...


#: Operation name → the protocol an adapter implements to have it.
PROTOCOLS: dict[str, type] = {
    "read": Reader,
    "listen": Listener,
    "send": Writer,
    "edit": Editor,
    "react": Reactor,
    "upload": Uploader,
    "verify": Verifier,
    "audience": AudienceReader,
    "label": Labeler,
    "unlabel": Unlabeler,
    "close": Closer,
    "reopen": Reopener,
    "conversations": ConversationLister,
    "search": Searcher,
}


def implemented(adapter: Any) -> tuple[str, ...]:
    """The operations an adapter implements, in :data:`~correspond.model.OPERATIONS` order."""
    return tuple(
        op for op, protocol in PROTOCOLS.items() if isinstance(adapter, protocol)
    )


# ------------------------------------------------------------------ adapter helpers


@dataclasses.dataclass
class RunScope:
    """What adapters may share within one pass (one :func:`one_run`): ``shared`` holds
    their reusable state by a key each adapter chooses, ``stack`` releases it at the end."""

    shared: dict = dataclasses.field(default_factory=dict)
    stack: ExitStack = dataclasses.field(default_factory=ExitStack)


_RUN: ContextVar[RunScope | None] = ContextVar("correspond_run", default=None)


@contextmanager
def one_run() -> Iterator[RunScope]:
    """A scope in which adapters may reuse what several calls of one pass need (a copied
    store, say), released when it ends. A nested call joins the scope already open. As a
    decorator it suits a plain function only: a generator's scope would close before its
    first item is read.

    >>> with one_run() as scope:
    ...     run_scope() is scope
    True
    >>> run_scope() is None
    True
    """
    if (open_scope := _RUN.get()) is not None:
        yield open_scope
        return
    scope = RunScope()
    token = _RUN.set(scope)
    try:
        with scope.stack:
            yield scope
    finally:
        _RUN.reset(token)


def run_scope() -> RunScope | None:
    """The :func:`one_run` scope open here, if any (adapters call this; outside a run, None)."""
    return _RUN.get()


def window(
    messages: Iterable[Message],
    *,
    since: datetime | None = None,
    limit: int | None = None,
) -> list[Message]:
    """Messages sent or edited at or after ``since``, oldest first, keeping the last ``limit``."""
    kept = [
        m
        for m in messages
        if since is None
        or m.sent_at >= since
        or (m.edited_at is not None and m.edited_at >= since)
    ]
    kept.sort(key=lambda m: m.sent_at)
    return kept[-limit:] if limit and limit > 0 else kept


def with_final_cursor(
    events: Iterable[Event], final_cursor: str | None
) -> Iterator[Event]:
    """Yield ``events``, then hand ``final_cursor`` to :func:`listen`, so a quiet poll still moves the cursor forward."""
    yield from events
    return final_cursor


# -------------------------------------------------------------------------- lookup


def _registry(registry: Mapping[str, Any] | None) -> Mapping[str, Any]:
    if registry is not None:
        return registry
    from correspond.registry import channels

    return channels()


def get_channel(name: str, *, registry: Mapping[str, Any] | None = None) -> Any:
    """The adapter registered under ``name``; :class:`~correspond.errors.UnknownChannel` says what to do if there is none."""
    registry = _registry(registry)
    try:
        return registry[name]
    except KeyError:
        from correspond.registry import CHANNELS

        built_in = {c.name for c in CHANNELS}
        hint = (
            f"run `correspond requirements {name}` to see what it needs"
            if name in built_in
            else ""
        )
        raise UnknownChannel(name, known=list(registry), hint=hint) from None


def parse_ref(
    ref: str | ConversationRef, *, registry: Mapping[str, Any] | None = None
) -> ConversationRef:
    """A reference normalised by its channel's adapter (kind and parent filled in, the id validated)."""
    generic = ConversationRef.parse(ref)
    return get_channel(generic.channel, registry=registry).parse_ref(generic.id)


def capabilities(
    channel: str, *, registry: Mapping[str, Any] | None = None
) -> Capabilities:
    """What a channel can do, graded, with its limits."""
    return get_channel(channel, registry=registry).capabilities


_ALTERNATIVES = {
    "edit": ("send", "send a follow-up message"),
    "react": ("send", "reply with a message"),
    "read": ("listen", "listen, which returns new messages"),
    "send": ("read", "reply on another channel the sender gave"),
}


def _adapter_for(
    ref: str | ConversationRef, operation: str, registry: Mapping[str, Any] | None
) -> tuple[Any, ConversationRef]:
    generic = ConversationRef.parse(ref)
    adapter = get_channel(generic.channel, registry=registry)
    if not isinstance(adapter, PROTOCOLS[operation]):
        needs, hint = _ALTERNATIVES.get(operation, (None, None))
        alternatives = (hint,) if needs and isinstance(adapter, PROTOCOLS[needs]) else ()
        raise NotSupported(operation, adapter.name, alternatives=alternatives)
    return adapter, adapter.parse_ref(generic.id)


# ---------------------------------------------------------------------------- reads


def read(
    ref: str | ConversationRef,
    *,
    since: str | datetime | None = None,
    limit: int | None = None,
    registry: Mapping[str, Any] | None = None,
) -> list[Message]:
    """The messages of a conversation, oldest first (``limit`` keeps the most recent ones)."""
    adapter, ref = _adapter_for(ref, "read", registry)
    return list(adapter.read(ref, since=parse_since(since), limit=limit))


def conversations(
    channel: str,
    *,
    limit: int | None = None,
    registry: Mapping[str, Any] | None = None,
) -> list[ConversationSummary]:
    """A channel's conversations, most recently active first, each with its last message."""
    adapter = get_channel(channel, registry=registry)
    if not isinstance(adapter, ConversationLister):
        raise NotSupported("conversations", adapter.name)
    return list(adapter.list_conversations(limit=limit))


def unanswered(
    channel: str,
    *,
    since: str | datetime | None = None,
    limit: int | None = None,
    groups: bool = False,
    registry: Mapping[str, Any] | None = None,
) -> list[ConversationSummary]:
    """The conversations whose last message a person wrote is not the operator's
    (:attr:`ConversationSummary.awaiting_reply`), most recent first: only those active since
    ``since``, and groups only with ``groups``."""
    since = parse_since(since)
    found = [
        s
        for s in conversations(channel, registry=registry)
        if s.awaiting_reply
        and (groups or s.ref.kind != "group")
        and (since is None or s.last.sent_at >= since)
    ]
    return found[:limit] if limit else found


def search(
    ref: str | ConversationRef,
    query: str,
    *,
    since: str | datetime | None = None,
    limit: int | None = None,
    registry: Mapping[str, Any] | None = None,
) -> list[Message]:
    """The channel's own search (not correspond's local copies): messages holding every word of ``query``, newest first."""
    if not (query or "").strip():
        raise InvalidRef(str(ref), "a search needs at least one word")
    adapter, ref = _adapter_for(ref, "search", registry)
    return list(adapter.search(ref, query, since=parse_since(since), limit=limit))


def _committing(
    events: Iterable[Event], cursors: MutableMapping[str, str], key: str, commit: bool
) -> Iterator[Event]:
    iterator = iter(events)
    while True:
        try:
            event = next(iterator)
        except StopIteration as done:
            # A poll may end by returning where to resume (see `with_final_cursor`).
            if commit and done.value is not None:
                cursors[key] = done.value
            return
        yield event
        # Reached only when the consumer asks for the next event: delivery is at-least-once.
        if commit and event.cursor is not None:
            cursors[key] = event.cursor


def listen(
    ref: str | ConversationRef,
    *,
    cursors: MutableMapping[str, str] | None = None,
    limit: int | None = None,
    commit: bool = True,
    registry: Mapping[str, Any] | None = None,
) -> Iterator[Event]:
    """Events since the cursor stored for ``ref``; each cursor is stored once the consumer moves past its event.

    ``cursors`` defaults to files under the data root. Events can repeat after a crash or an
    early ``break``: deduplicate on ``delivery_id``.
    """
    adapter, ref = _adapter_for(ref, "listen", registry)
    if cursors is None:
        from correspond.stores import cursor_store

        cursors = cursor_store()
    key = ref.encoded
    return _committing(
        adapter.poll(ref, cursor=cursors.get(key), limit=limit), cursors, key, commit
    )


def verify(
    channel: str,
    headers: Mapping[str, str],
    body: bytes,
    *,
    registry: Mapping[str, Any] | None = None,
) -> Authenticity:
    """Grade an inbound delivery on ``channel`` from its headers and raw body."""
    adapter = get_channel(channel, registry=registry)
    if not isinstance(adapter, Verifier):
        raise NotSupported("verify", adapter.name)
    return adapter.verify(headers, body)


def _webhook_adapter(
    channel: str, registry: Mapping[str, Any] | None, protocol: type, what: str
) -> Any:
    adapter = get_channel(channel, registry=registry)
    if not isinstance(adapter, protocol):
        raise NotSupported(
            what,
            adapter.name,
            alternatives=(
                f"{adapter.name} has no webhook correspond can {what.split()[0]}",
            ),
        )
    return adapter


def webhook_info(channel: str, *, registry: Mapping[str, Any] | None = None) -> dict:
    """Where ``channel``'s platform delivers its updates now (an empty ``url``: polling)."""
    adapter = _webhook_adapter(channel, registry, WebhookReader, "read the webhook")
    return dict(adapter.webhook_info())


def _webhook_write(
    channel: str,
    operation: str,
    text: str,
    call: Callable[[Any, bool], SendResult],
    *,
    dry_run: bool,
    before_send: Callable[..., None] | None,
    require_check: bool,
    registry: Mapping[str, Any] | None,
) -> SendResult:
    adapter = _webhook_adapter(channel, registry, WebhookManager, "set the webhook")
    return _checked_write(
        adapter,
        ConversationRef(channel=adapter.name, id=""),
        operation,
        Draft(text=text),
        dry_run=dry_run,
        before_send=before_send,
        require_check=require_check,
        registry=registry,
        write=lambda rehearse: call(adapter, rehearse),
    )


def set_webhook(
    channel: str,
    url: str,
    *,
    dry_run: bool = False,
    registry: Mapping[str, Any] | None = None,
    before_send: Callable[..., None] | None = None,
    require_check: bool = False,
) -> SendResult:
    """Have ``channel``'s platform POST its updates to ``url``: listening by polling stops until :func:`delete_webhook`.

    Whoever ``url`` belongs to reads every update the account receives from then on, so the
    ``before_send`` check runs (``operation="set_webhook"``, the URL as the draft's text),
    on the dry run too.
    """
    return _webhook_write(
        channel,
        "set_webhook",
        url,
        lambda adapter, rehearse: adapter.set_webhook(url, dry_run=rehearse),
        dry_run=dry_run,
        before_send=before_send,
        require_check=require_check,
        registry=registry,
    )


def delete_webhook(
    channel: str,
    *,
    drop_pending_updates: bool = False,
    dry_run: bool = False,
    registry: Mapping[str, Any] | None = None,
    before_send: Callable[..., None] | None = None,
    require_check: bool = False,
) -> SendResult:
    """Stop webhook delivery for ``channel``, so it can be polled again; the ``before_send`` check runs (``operation="delete_webhook"``)."""
    return _webhook_write(
        channel,
        "delete_webhook",
        "delete the webhook"
        + (" and drop pending updates" if drop_pending_updates else ""),
        lambda adapter, rehearse: adapter.delete_webhook(
            drop_pending_updates=drop_pending_updates, dry_run=rehearse
        ),
        dry_run=dry_run,
        before_send=before_send,
        require_check=require_check,
        registry=registry,
    )


def audience(
    ref: str | ConversationRef,
    draft: Draft | None = None,
    *,
    registry: Mapping[str, Any] | None = None,
) -> Audience:
    """Who can read a conversation, asked of its channel now. Never raises: unknown resolves to public.

    A malformed reference, an unknown or planned channel, an adapter without an audience
    reader, and any error while computing all give ``scope="public"``, ``complete=False``,
    ``defaulted=True``, with the reason in ``evidence``. Nothing is cached: call it again
    right before sending.
    """
    return audience_or_error(ref, draft, registry=registry)[0]


def audience_or_error(
    ref: str | ConversationRef,
    draft: Draft | None = None,
    *,
    registry: Mapping[str, Any] | None = None,
) -> tuple[Audience, Exception | None]:
    """:func:`audience`, with the error that kept it from being computed. Never raises.

    The error is ``None`` when the audience was computed, and when it is unknown for a
    reason that is not a failed call (an unknown channel, an adapter without a reader, a
    repository the account cannot see). A caller that may try again reads the error's
    ``retryable`` and ``retry_after`` (see :class:`~correspond.errors.ChannelError`).
    """
    label = ref.encoded if isinstance(ref, ConversationRef) else str(ref).strip()

    def unknown(*reasons: str) -> tuple[Audience, None]:
        return Audience.unknown(label, *reasons), None

    try:
        generic = ConversationRef.parse(ref)
        try:
            adapter = get_channel(generic.channel, registry=registry)
        except UnknownChannel as error:
            from correspond.registry import CHANNELS

            planned = {c.name: c.planned for c in CHANNELS if c.planned}
            if generic.channel in planned:
                return unknown(
                    f"{generic.channel} is planned, not built ({planned[generic.channel]}): a channel not built cannot tell who reads it",
                )
            return unknown(str(error))
        label = adapter.parse_ref(generic.id).encoded
        if not isinstance(adapter, AudienceReader):
            return unknown(f"{adapter.name} has no audience reader")
        found = adapter.audience(adapter.parse_ref(generic.id), draft=draft)
        if not isinstance(found, Audience):
            return unknown(
                f"{adapter.name}'s audience reader returned {type(found).__name__}, not an Audience",
            )
        if found.ref != label:
            return unknown(
                f"{adapter.name}'s audience reader answered for {found.ref}, not {label}",
            )
        return found, None
    except (
        Exception
    ) as error:  # an audience nobody could compute is public, whatever failed
        return (
            Audience.unknown(
                label, f"computing the audience failed ({type(error).__name__}): {error}"
            ),
            error,
        )


# --------------------------------------------------------------------------- writes


def _feature_check(adapter: Any, draft: Draft) -> str | None:
    """Raise for a feature the channel lacks; return a validation problem, or ``None``."""
    caps: Capabilities = adapter.capabilities
    if draft.priority not in (None, "normal") and caps.priority is Support.NONE:
        raise NotSupported(
            "priority", adapter.name, alternatives=("send without a priority",)
        )
    if draft.reply_to and caps.reply is Support.NONE:
        raise NotSupported("reply", adapter.name, alternatives=("send without reply_to",))
    if (draft.cc or draft.bcc) and caps.cc is Support.NONE:
        raise NotSupported(
            "cc", adapter.name, alternatives=("send to each recipient separately",)
        )
    if draft.notify and caps.notify is Support.NONE:
        raise NotSupported(
            "notify",
            adapter.name,
            alternatives=("notify them on a channel that can, or send without notify",),
        )
    if draft.attachments:
        if not caps.max_attachments:
            raise NotSupported(
                "attachments",
                adapter.name,
                alternatives=(
                    "send the text, and upload the files"
                    if caps.upload is not Support.NONE
                    else "send the text, and the files on a channel that takes them",
                ),
            )
        if len(draft.attachments) > caps.max_attachments:
            return f"{adapter.name} takes {caps.max_attachments} file(s) with a message; this draft has {len(draft.attachments)}"
        limit = caps.max_upload_bytes
        for (
            attachment
        ) in draft.attachments:  # sized from metadata: nothing is fetched here
            if limit and attachment.size is not None and attachment.size > limit:
                return f"{attachment.name or attachment.ref} is {attachment.size} bytes; {adapter.name} accepts at most {limit}"
    unknown = sorted(set(draft.native) - set(caps.draft_fields))
    if unknown:
        accepted = ", ".join(caps.draft_fields) or "none"
        return f"{adapter.name} does not take native draft field(s) {unknown}; it takes: {accepted}"
    if not draft.text.strip():
        return "nothing to send: the text is empty"
    if caps.max_text_length and len(draft.text) > caps.max_text_length:
        return f"the text is {len(draft.text)} characters; {adapter.name} accepts at most {caps.max_text_length}"
    if draft.title and caps.max_title_length and len(draft.title) > caps.max_title_length:
        return f"the title is {len(draft.title)} characters; {adapter.name} accepts at most {caps.max_title_length}"
    return None


def _write(
    adapter: Any, ref: ConversationRef, operation: str, dry_run: bool, call
) -> SendResult:
    try:
        return call()
    except ChannelError as error:
        return SendResult.failure(
            error,
            channel=adapter.name,
            conversation=ref.encoded,
            operation=operation,
            dry_run=dry_run,
        )


def _invalid(
    adapter: Any, ref: ConversationRef, operation: str, dry_run: bool, problem: str
):
    return SendResult(
        ok=False,
        channel=adapter.name,
        conversation=ref.encoded,
        operation=operation,
        dry_run=dry_run,
        error=problem,
        error_kind="validation",
    )


#: ``_checked_write(ruled=...)`` for a write the outbound rulebook does not cover (a reaction, a label, closing).
_NOT_RULED = object()


def _rulebook(
    ruled: Any,
    ref: ConversationRef,
    *,
    rulebook: Any,
    override: Any,
    reason: str | None,
    record: Mapping[str, Any] | None = None,
) -> tuple[dict, str | None]:
    """``(plan lines, (error_kind, why the write stops) or None)``: the outbound rulebook's verdict at send time.

    ``record`` is the draft's outbound record (:mod:`correspond.drafts`), when the write
    sends one. A rulebook that does not load stops the write as ``rulebook_unavailable``; a
    caller's mistake (an override without a reason) as ``validation``.
    """
    from correspond import rulebook as rules

    try:
        verdict = rules.check(
            ruled,
            when="send",
            record=record,
            channel=_channel_names(ref),
            rulebook=rulebook,
            override=override,
            reason=reason,
        )
    except rules.RulebookUnavailable as error:
        lines = {"rulebook": f"unavailable: {error}"}
        return lines, ("rulebook_unavailable", f"{error}; nothing is sent")
    except rules.RulebookError as error:
        return {"rulebook": f"not run: {error}"}, ("validation", str(error))
    lines: dict[str, Any] = {
        "rulebook": verdict.line(),
        "rulebook_outcome": verdict.outcome,
        "rulebook_rules": dict(verdict.rules),
    }
    if verdict.findings:
        lines["rulebook_findings"] = [f.to_dict() for f in verdict.findings]
    if verdict.overrides:
        lines["rulebook_overrides"] = [dict(o) for o in verdict.overrides]
    return lines, ((verdict.error_kind, verdict.reason()) if verdict.blocked else None)


def _channel_names(ref: ConversationRef) -> tuple[str, ...]:
    """The names a rule's ``scope`` may use for ``ref``'s channel: its own, and for an account the built-in channel it is an account of."""
    names = [ref.channel]
    try:
        from correspond.registry import accounts

        base = accounts(strict=False).get(ref.channel)
    except Exception:  # noqa: BLE001 -- an unreadable config stops the write elsewhere; the scope then has one name
        base = None
    if base and base not in names:
        names.append(base)
    return tuple(names)


def _checked_write(
    adapter: Any,
    ref: ConversationRef,
    operation: str,
    draft: Draft,
    *,
    dry_run: bool,
    before_send: Callable[..., None] | None,
    require_check: bool,
    registry: Mapping[str, Any] | None,
    write: Callable[[bool], SendResult],
    message_id: str | None = None,
    audience: str | None = None,
    ruled: Any = _NOT_RULED,
    rulebook: Any = None,
    override: Any = None,
    reason: str | None = None,
    record: Mapping[str, Any] | None = None,
    caught: list | None = None,
) -> SendResult:
    """Rehearse the write, run the outbound rulebook and the ``before_send`` check, then write for real unless ``dry_run``.

    The adapter's own dry run goes first (it contacts nothing), so a draft the channel
    rejects is reported before any audience lookup, and a stopped write still shows the plan
    it would have run. The rulebook (:mod:`correspond.rulebook`) reads ``ruled`` (the draft
    unless given; ``_NOT_RULED`` for a write it does not cover) and runs before the
    ``before_send`` check, whatever check is configured. Nothing is sent unless both let it go.
    ``caught``, when given, receives what stopped the write at the check (the exception).
    """
    from correspond.outbound import check

    rehearsal = _write(adapter, ref, operation, True, lambda: write(True))
    if rehearsal.error_kind == "validation":
        return dataclasses.replace(rehearsal, dry_run=dry_run)
    rule_lines: dict[str, Any] = {}
    if ruled is not _NOT_RULED:
        rule_lines, blocked = _rulebook(
            draft if ruled is None else ruled,
            ref,
            rulebook=rulebook,
            override=override,
            reason=reason,
            record=record,
        )
        if blocked is not None:
            kind, why = blocked
            return SendResult(
                ok=False,
                channel=adapter.name,
                conversation=ref.encoded,
                operation=operation,
                dry_run=dry_run,
                account=rehearsal.account,
                plan={**rehearsal.plan, **rule_lines},
                error=why,
                error_kind=kind,
            )
    lines, stopped = check(
        ref,
        draft,
        operation=operation,
        dry_run=dry_run,
        message_id=message_id,
        before_send=before_send,
        require_check=require_check,
        audience=audience,
        registry=registry,
    )
    if stopped is None:
        result = (
            rehearsal
            if dry_run
            else _write(adapter, ref, operation, False, lambda: write(False))
        )
        return dataclasses.replace(result, plan={**result.plan, **rule_lines, **lines})
    if caught is not None:
        caught.append(stopped)
    return SendResult(
        ok=False,
        channel=adapter.name,
        conversation=ref.encoded,
        operation=operation,
        dry_run=dry_run,
        account=rehearsal.account,
        plan={**rehearsal.plan, **rule_lines, **lines},
        error=stopped.reason,
        error_kind=stopped.error_kind,
        # an audience policy whose lookup failed for a temporary reason: the same draft may pass later
        retryable=_refused_for_now(stopped),
    )


def _refused_for_now(stopped: Any) -> bool:
    """Whether ``stopped`` is an audience policy's refusal for a temporary lookup failure (nothing a check raises is)."""
    from correspond import policies

    return isinstance(stopped, policies.RefusedForNow)


#: How many messages after ``seen_through`` the precondition reads. A busy conversation can hold
#: more; a read that fills it is a list that was cut, and an unmoved conversation is not claimed.
SEEN_THROUGH_READ_LIMIT = 500


def _newer_from_others(
    adapter: Any, ref: ConversationRef, since: datetime, own_ids: frozenset[str]
) -> tuple[list, bool]:
    """``(messages after since that this account did not write, whether the read was cut)``.

    A message is this account's when it is ``is_self`` (channels that cannot tell leave it
    false) or one the sent log recorded. The read asks for :data:`SEEN_THROUGH_READ_LIMIT`
    messages, not the adapter's default page, and says it was cut when that many came back.
    """
    found = adapter.read(ref, since=since, limit=SEEN_THROUGH_READ_LIMIT)
    newer = [
        m
        for m in found
        if m.sent_at > since and not m.author.is_self and m.id not in own_ids
    ]
    return newer, len(found) >= SEEN_THROUGH_READ_LIMIT


#: What may be kept with a send's record: a reference, not text.
MAX_REFERENCE_CHARS = 200
#: A failed write whose post may nevertheless have landed; its record says ``unconfirmed``.
MAY_HAVE_GONE_OUT = frozenset({"network", "unavailable", "unconfirmed"})


def _own_message_ids(
    sent_log: Mapping[str, Any] | None, *places: ConversationRef
) -> frozenset[str]:
    """The ids of what correspond recorded sending to these conversations (every channel marks its own messages by ``is_self``, and some cannot)."""
    from correspond import sendlog

    try:
        if sent_log is None:
            from correspond.stores import sent_store

            sent_log = sent_store()
        found = (sendlog.sent(sent_log, p.encoded) for p in places)
        return frozenset(
            r["message_id"] for rows in found for r in rows if r.get("message_id")
        )
    except Exception:  # noqa: BLE001 -- an unreadable log only means fewer own messages are known
        return frozenset()


def _moved_result(
    adapter: Any,
    ref: ConversationRef,
    since: datetime,
    *,
    dry_run: bool,
    registry: Mapping[str, Any] | None,
    sent_log: Mapping[str, Any] | None = None,
) -> SendResult | None:
    """A failed result when the conversation (or, for a thread, its parent channel) has messages from others after ``since``; ``None`` when it has not moved.

    Only a thread also counts its parent: an issue's repository or an address's mail
    folder is always busy, and its news does not change what a reply answers.
    """
    where = [ref, *([ref.parent] if ref.parent and ref.kind == "thread" else [])]
    own_ids = _own_message_ids(sent_log, *where)
    try:
        newer, cut = [], []
        for place in where:
            reader = adapter if place is ref else _adapter_for(place, "read", registry)[0]
            found, was_cut = _newer_from_others(reader, place, since, own_ids)
            newer += found
            if was_cut:
                cut.append(place)
    except ChannelError as error:
        return SendResult.failure(
            error, channel=adapter.name, conversation=ref.encoded, dry_run=dry_run
        )
    except (AttributeError, NotImplementedError, NotSupported) as error:
        return SendResult(
            ok=False,
            channel=adapter.name,
            conversation=ref.encoded,
            dry_run=dry_run,
            error=f"seen_through needs a conversation that can be read, so an unmoved one can be shown: {error}",
            error_kind="validation",
        )
    if not newer and cut:
        return SendResult(
            ok=False,
            channel=adapter.name,
            conversation=ref.encoded,
            dry_run=dry_run,
            plan={
                "seen_through": since.isoformat(),
                "newer_messages": [],
                "read_cut_at": SEEN_THROUGH_READ_LIMIT,
            },
            error=(
                f"{cut[0].encoded} has at least {SEEN_THROUGH_READ_LIMIT} messages after {since.isoformat()}, "
                "so the list was cut and it cannot be said that none came from others: read it, then send with a later seen_through"
            ),
            error_kind="conversation_moved",
        )
    if not newer:
        return None
    shown = [
        {
            "id": m.id,
            "conversation": m.conversation.encoded,
            "author": m.author.handle or m.author.native_id,
            "sent_at": m.sent_at.isoformat(),
            "text": m.text,
        }
        for m in sorted(newer, key=lambda m: m.sent_at)
    ]
    return SendResult(
        ok=False,
        channel=adapter.name,
        conversation=ref.encoded,
        dry_run=dry_run,
        plan={"seen_through": since.isoformat(), "newer_messages": shown},
        error=f"{len(shown)} message(s) arrived after {since.isoformat()}: read them before sending",
        error_kind="conversation_moved",
    )


def _went_out(result: SendResult) -> bool:
    """Whether a real write was posted, or failed in a way that may have posted it."""
    return result.ok or (
        result.error_kind in MAY_HAVE_GONE_OUT and not result.plan.get("nothing_posted")
    )


def _record_send(
    result: SendResult,
    ref: ConversationRef,
    draft: Draft,
    sent_log: MutableMapping[str, Any] | None,
    approval: str | None,
    rests_on: str | None,
    key: str | None,
    *,
    operation: str = "send",
    content_hash: str | None = None,
) -> SendResult:
    """Record a real send in the sent log; a log that cannot be written never undoes the send, it is said in the plan."""
    from correspond import sendlog

    if "idempotency" in result.plan:  # a replay: its first send was recorded
        return result
    try:
        if sent_log is None:
            from correspond.stores import sent_store

            sent_log = sent_store()
        recorded = sendlog.record_send(
            sent_log,
            ref.encoded,
            result.to_dict(),
            fingerprint=idempotency.fingerprint(ref.encoded, draft),
            at=idempotency.now(),
            approval=approval,
            rests_on=rests_on,
            idempotency_key=key,
            state="sent" if result.ok else "unconfirmed",
            overrides=result.plan.get("rulebook_overrides"),
            operation=operation,
            content_hash=content_hash,
        )
    except Exception as error:  # noqa: BLE001 -- the message is out: say so, do not raise
        return dataclasses.replace(
            result,
            plan={
                **result.plan,
                "sent_log": f"not recorded: {type(error).__name__}: {error}",
            },
        )
    return dataclasses.replace(
        result, plan={**result.plan, "sent_record": recorded.get("key")}
    )


def sent(
    ref: str | ConversationRef | None = None,
    *,
    since: str | datetime | None = None,
    sent_log: Mapping[str, Any] | None = None,
) -> list[dict]:
    """What correspond sent, oldest first: the records of :mod:`correspond.sendlog`, for one conversation and from ``since`` on."""
    from correspond import sendlog

    if sent_log is None:
        from correspond.stores import sent_store

        sent_log = sent_store()
    if ref is not None:
        ref = ConversationRef.parse(ref).encoded
    return sendlog.sent(sent_log, ref, since=since)


#: How far before a send's local time a read starts: the platform's clock and this one may differ.
_CLOCK_SKEW = timedelta(hours=1)
#: A read this long may have been cut short by the channel's own default (Slack and Discord keep 50, email its own).
_READ_MAY_BE_CUT = 50


def replies(
    ref: str | ConversationRef,
    *,
    to: str | None = None,
    code: str | None = None,
    since: str | datetime | None = None,
    sent_log: Mapping[str, Any] | None = None,
    registry: Mapping[str, Any] | None = None,
) -> dict:
    """The messages by other people that answer a message correspond sent, each marked how it was found.

    ``to`` names the sent message: its message id (an email's with its angle brackets), or
    the ``rests_on`` reference kept with the send (the newest send that matches; with no
    ``to``, the newest send that went out: one that may not have, and a file sent alone with
    :func:`upload`, are passed over). The
    conversation may be the one asked or, for a new GitHub issue, the ``#N`` it became. A
    message is a reply when

    1. it is in the sent message's thread (its ``reply_to`` or ``thread_root`` is the sent
       message's id: ``found_by`` ``"thread"``, which a caller can trust), else
    2. it was written in the conversation after the send and holds ``code`` as a whole
       token (not inside a longer word or hyphenated id; ``ADA-12.`` and ``ADA-12/2`` match,
       ``ADA-12-b`` does not), case-insensitive (``found_by`` ``"code"``, which a caller
       should show for confirmation: anyone may quote a code).

    Messages from this account (``is_self``) are left out; a person writing through the
    account's bot token is not recognised as it. ``since`` reads from that time instead of
    an hour before the send. A conversation with no recorded send, or a ``to`` the log does not
    know, is an error. The result is ``{"sent": {message_id, at, conversation}, "replies":
    [{"found_by", "message"}...] oldest first, "notes": [...]}``; the notes say what limits it
    (a read that may have been cut short, a thread that could not be read). A channel whose
    replies do not carry the sent message's id (GitHub issue comments) finds them by code only.
    """
    canonical = parse_ref(ref, registry=registry)
    asked = canonical.encoded
    records = [
        r
        for r in sent(None, sent_log=sent_log)
        if asked in (r.get("conversation"), r.get("sent_in"))
    ]
    if to:
        records = [r for r in records if to in (r.get("message_id"), r.get("rests_on"))]
    else:
        records = [
            r
            for r in records
            if r.get("state", "sent") == "sent"
            and r.get("message_id")
            and "operation" not in r  # a file sent alone is answered only when named
        ]
    if not records:
        raise CorrespondError(
            f"no recorded send in {asked}"
            + (f" matches {to!r}" if to else " that went out")
            + " (only what was posted through correspond is in the log)"
        )
    record = records[-1]
    message_id = record.get("message_id")
    sent_at = parse_time(record["at"])
    floor = parse_since(since) or sent_at - _CLOCK_SKEW
    token = (
        re.compile(rf"(?<![\w-]){re.escape(code)}(?![\w-])", re.IGNORECASE)
        if code
        else None
    )
    notes: list[str] = []
    messages = read(canonical, since=floor, registry=registry)
    if len(messages) >= _READ_MAY_BE_CUT:
        notes.append(
            f"the read returned {len(messages)} messages, which may be where the channel cuts a read: older replies may be missing (pass --since closer to the send)"
        )
    own = next((m for m in messages if m.id == message_id), None)
    if own is not None and (own.native or {}).get("reply_count"):
        thread = f"{canonical.channel}:{canonical.id.split('/')[0]}/{message_id}"
        try:  # a channel read lists top-level messages; the replies are in the thread
            messages += read(thread, since=floor, registry=registry)
        except (ChannelError, InvalidRef) as error:
            notes.append(f"the thread {thread} could not be read: {error}")
    # After the send, by the platform's own clock when the sent message can be found in it.
    after = own.sent_at if own is not None else sent_at
    found, seen = [], set()
    for message in messages:
        if (
            message.id == message_id
            or message.id in seen
            or getattr(message.author, "is_self", False)
        ):
            continue
        seen.add(message.id)
        if message_id and message_id in (message.reply_to, message.thread_root):
            found.append({"found_by": "thread", "message": message})
        elif token and message.sent_at >= after and token.search(message.text or ""):
            found.append({"found_by": "code", "message": message})
    found.sort(key=lambda f: f["message"].sent_at)
    return {
        "sent": {
            "message_id": message_id,
            "at": record["at"],
            "conversation": record.get("sent_in") or record["conversation"],
        },
        "replies": [
            {"found_by": f["found_by"], "message": f["message"].to_dict()} for f in found
        ],
        "notes": notes,
    }


def send(
    ref: str | ConversationRef,
    text: str | Draft,
    *,
    title: str | None = None,
    reply_to: str | None = None,
    priority: str | None = None,
    cc: Iterable[str] = (),
    bcc: Iterable[str] = (),
    native: Mapping[str, Any] | None = None,
    notify: Iterable[str] = (),
    attachments: Iterable[Attachment] = (),
    dry_run: bool = False,
    registry: Mapping[str, Any] | None = None,
    before_send: Callable[..., None] | None = None,
    require_check: bool = False,
    idempotency_key: str | None = None,
    sends: MutableMapping[str, Any] | None = None,
    audience: str | None = None,
    seen_through: str | datetime | None = None,
    approval: str | None = None,
    rests_on: str | None = None,
    sent_log: MutableMapping[str, Any] | None = None,
    rulebook: Any = None,
    override: Mapping[str, str] | Iterable[str] | str | None = None,
    reason: str | None = None,
    record: Mapping[str, Any] | None = None,
    drafts_store: MutableMapping[str, Any] | None = None,
    held_runner: Callable[..., Any] = subprocess.run,
    stop_if: Callable[[], str] | None = None,
) -> SendResult:
    """Send ``text`` (or a :class:`~correspond.model.Draft`) to a conversation; ``dry_run`` shows the plan and sends nothing.

    ``seen_through`` (a time) is the moment the draft's writer last read the conversation:
    when anyone but this account has written since, nothing is sent and the result is
    ``error_kind="conversation_moved"`` with those messages in ``plan["newer_messages"]``
    (a thread's parent counts too). The dry run checks it as well. A conversation that
    cannot be read cannot be shown unmoved, so that send fails too.

    Every real send is recorded (:mod:`correspond.sendlog`, ``sent_log`` replaces the
    default store), without its text; ``approval`` and ``rests_on`` are kept untouched.

    ``audience="owner-only"`` (:mod:`correspond.policies`) refuses the send unless the
    conversation is a private GitHub repository nobody but its owner can read, looked up now
    (cached for seconds) and failing closed.

    ``attachments`` (``Draft.attachments``) are files that go with the text, on channels
    that grade ``upload``, each within its ``max_upload_bytes``.

    ``cc`` and ``bcc`` copy further recipients, on channels that grade ``cc`` (email).
    ``native`` carries channel-specific fields (``Draft.native``), checked against the
    channel's ``capabilities.draft_fields``: an unknown key is a validation failure, never
    silently dropped.
    ``notify`` names who must be notified (``Draft.notify``); the channel's writer
    guarantees it (a mention added, an address copied) or the send fails with
    ``NotSupported("notify")``.
    The outbound rulebook (:mod:`correspond.rulebook`) runs first, on the dry run too: a
    ``block`` finding (an unfilled ``[name]``, "attached" with nothing attached) stops the
    send with ``error_kind="rulebook"``, and the plan's ``rulebook`` line gives the verdict.
    ``rulebook`` replaces the rules (default: the shipped ones plus the operator's file);
    ``override`` (``{rule id: the rule's override phrase}``, or ``"<id>: <phrase>"`` strings)
    lifts a finding, with a ``reason``, which the plan and so the sent log keep. ``edit`` and
    ``upload`` take the same three. ``record`` is the draft's outbound record
    (:func:`correspond.drafts.send_draft` passes it), which the record rules read: its pinned
    attachments, ``send_by``, preconditions and state.
    ``before_send(ref, draft, audience)`` runs next, on the dry run too; when ``None``, the
    config's ``before_send`` reference, else :func:`correspond.outbound.notice`.
    ``require_check`` (or ``$CORRESPOND_REQUIRE_CHECK``) stops the send with
    ``before_send_unavailable`` when that would be :func:`~correspond.outbound.notice`: for
    a caller that promises every write was checked. The other write verbs take it too.

    ``idempotency_key`` makes sending the same message again safe: a key that already sent
    answers that send's result and posts nothing, and one whose earlier attempt may have
    gone out is confirmed by reading the conversation back, or refused as ``unconfirmed``
    (:mod:`correspond.idempotency`). ``sends`` is where keys are kept: by default files
    under the data root (:func:`correspond.stores.send_store`). A mapping with a
    ``claim(key, record) -> bool`` (as that store has) is exclusive across processes; a
    plain one is checked, then set, which covers one process. A send without a key leaves a
    mark of its own there while it is under way, which goes once the send is in the log (it stays when the send may have gone and is not logged): so a
    held write of the same text is never released without a word of it.

    ``stop_if`` is asked right before the real write, once the key is claimed: what it answers,
    when not empty, is why nothing is posted (:func:`correspond.drafts.release` looks there for
    another send of the same text).

    A real send the check holds (``needs_approval``) is kept as a ``held`` record of
    :mod:`correspond.drafts` (``drafts_store`` replaces the default store), with the options
    that apply again when the operator releases it (``rulebook=()``, no rules, among them), and the plan names it (``held_draft``).
    When the config names a ``held_command``, it is run (by ``held_runner``, default
    :func:`subprocess.run`) to show the write for approval: ``approval`` or
    ``approval_error`` in the plan. A dry run keeps nothing and runs nothing; a write
    refused, stopped by the rulebook, by a policy or because the conversation moved is not
    kept. ``result.error`` stays the check's reason. Only ``send`` keeps what is held. A
    send that goes out settles any ``held`` record of the same text to the same conversation
    as ``sent`` (``held_settled`` in the plan), so a later release posts nothing.
    """
    cc, bcc, notify, attachments = (
        tuple(cc),
        tuple(bcc),
        tuple(notify),
        tuple(attachments),
    )
    if isinstance(text, Draft) and (
        title or reply_to or priority or cc or bcc or native or notify or attachments
    ):
        raise ValueError(
            "pass a Draft or title/reply_to/priority/cc/bcc/native/notify/attachments, not both: the Draft already carries them"
        )
    since = None if seen_through is None else parse_time(seen_through)
    for name, value in (("approval", approval), ("rests_on", rests_on)):
        if value is not None and len(value) > MAX_REFERENCE_CHARS:
            raise ValueError(
                f"{name} is a reference kept with the record (at most {MAX_REFERENCE_CHARS} characters), not text"
            )
    adapter, ref = _adapter_for(ref, "send", registry)
    draft = (
        text
        if isinstance(text, Draft)
        else Draft(
            text=text,
            title=title,
            reply_to=reply_to,
            priority=priority,
            cc=tuple(cc),
            bcc=tuple(bcc),
            native=native or {},
            notify=notify,
            attachments=attachments,
        )
    )
    key = None if idempotency_key is None else check_key(idempotency_key)
    if key is not None and any(a.sha256 is None for a in draft.attachments):
        # A key is bound to what is sent: an attachment's bytes count, not only its name.
        draft = dataclasses.replace(
            draft,
            attachments=tuple(
                a
                if a.sha256 is not None
                else dataclasses.replace(
                    a,
                    sha256=hashlib.sha256(a.content()).hexdigest(),
                    size=a.size if a.size is not None else len(a.content()),
                )
                for a in draft.attachments
            ),
        )
    # The draft as the channel will send it (``notify`` materialised: a mention added,
    # an address copied): what the length checks and the before_send check must see.
    # The adapter is still handed ``draft`` and materialises it the same way.
    prepare = getattr(adapter, "prepare", None)
    effective = draft
    if draft.notify and callable(prepare):
        try:
            effective = prepare(ref, draft)
        except ChannelError as error:
            return SendResult.failure(
                error, channel=adapter.name, conversation=ref.encoded, dry_run=dry_run
            )
    problem = _feature_check(adapter, effective)
    if problem:
        return _invalid(adapter, ref, "send", dry_run, problem)

    def write(rehearse: bool) -> SendResult:
        why = "" if rehearse or stop_if is None else stop_if()
        if why:
            return SendResult(
                ok=False,
                channel=adapter.name,
                conversation=ref.encoded,
                operation="send",
                plan={"nothing_posted": True},
                error=why,
                error_kind="validation",
            )
        return adapter.send(ref, draft if rehearse else posted, dry_run=rehearse)

    posted = _fetched_once(draft)

    @functools.cache
    def content() -> str | None:
        return _content_of(ref, posted)

    mark = None
    if key is None and not dry_run:
        marks = sends
        if marks is None:
            from correspond.stores import send_store

            try:
                marks = send_store()
            except Exception:  # noqa: BLE001 -- the log cannot be written there either, and says so
                pass
        if marks is not None:
            mark = f"{UNKEYED}{secrets.token_hex(8)}"
            write = _marking(write, mark, ref, marks, content=content)

    if key is not None and audience:  # a replay answers ok, so the policy comes first
        from correspond import policies

        stopped = policies.refusal(audience, ref, draft, registry=registry)
        if stopped is not None:
            return SendResult(
                ok=False,
                channel=adapter.name,
                conversation=ref.encoded,
                operation="send",
                dry_run=dry_run,
                plan={"audience_policy": f"{audience}: refused"},
                error=stopped.reason,
                error_kind=stopped.error_kind,
                retryable=isinstance(stopped, policies.RefusedForNow),
            )
    overtaken: list[bool] = []  # another call took the key first
    if key is not None:
        if sends is None:
            from correspond.stores import send_store

            sends = send_store()
        earlier = _earlier_send(adapter, ref, draft, key, sends, dry_run=dry_run)
        if earlier is not None:
            return earlier
        write = _claiming(
            write,
            key,
            ref,
            sends,
            bound_to=fingerprint(ref.encoded, draft),
            taken=lambda: _earlier_send(adapter, ref, draft, key, sends, dry_run=False),
            content=content,
            overtaken=overtaken,
        )
    not_attempted: list[
        bool
    ] = []  # set when the re-check stopped the send before the write
    if since is not None:
        moved = _moved_result(
            adapter, ref, since, dry_run=dry_run, registry=registry, sent_log=sent_log
        )
        if moved is not None:
            return moved
        inner = write

        def write(rehearse: bool) -> SendResult:  # noqa: F811 -- the check runs again right before the real write
            if not rehearse:
                again = _moved_result(
                    adapter,
                    ref,
                    since,
                    dry_run=False,
                    registry=registry,
                    sent_log=sent_log,
                )
                if again is not None:
                    not_attempted.append(True)
                    return again
            return inner(rehearse)

    caught: list = []
    result = _checked_write(
        adapter,
        ref,
        "send",
        effective,
        dry_run=dry_run,
        before_send=before_send,
        require_check=require_check,
        registry=registry,
        write=write,
        audience=audience,
        ruled=None,
        rulebook=rulebook,
        override=override,
        reason=reason,
        record=record,
        caught=caught,
    )
    if not dry_run and result.error_kind == "needs_approval" and caught:
        from correspond import drafts

        kept = drafts._keep_held(
            adapter,
            ref,
            draft,
            shown_text=effective.text,
            stopped=caught[-1],
            plan=result.plan,
            options={
                "audience": audience,
                "require_check": require_check,
                "seen_through": since,
                "rests_on": rests_on,
                "idempotency_key": key,
                "override": override,
                "reason": reason,
                "rulebook": rulebook,
            },
            record=record,
            store=drafts_store,
            sends=sends,
            sent_log=sent_log,
            run=held_runner,
        )
        result = dataclasses.replace(result, plan={**result.plan, **kept})
    if draft.attachments:  # what is really sent: each file's own ref (a real path, say)
        files = [a.to_dict() for a in draft.attachments]
        result = dataclasses.replace(result, plan={**result.plan, "files": files})
    if not dry_run and _went_out(result) and not (not_attempted or overtaken):
        result = _record_send(
            result,
            ref,
            draft,
            sent_log,
            approval,
            rests_on,
            key,
            content_hash=content(),
        )
    if mark is not None:
        _unmark(marks, mark, result)
    if key is not None and not dry_run and result.ok:
        claim = sends.get(key)
        if claim and claim.get("state") == SENT and "idempotency" not in result.plan:
            sends[key] = settled(claim, SENT, result.to_dict())  # with the check's lines
    if (
        not dry_run and result.ok
    ):  # a held record of this very write is settled: never posted twice
        from correspond import drafts

        try:
            gone, bad = drafts._settle_held(
                ref,
                posted,
                result,
                exclude=(record or {}).get("id"),
                store=drafts_store,
            )
        except Exception:  # noqa: BLE001 -- the message is out: say so, do not raise
            gone, bad = [], ["(the held records could not be listed)"]
        lines = {
            **({"held_settled": gone} if gone else {}),
            **(
                {"held_settle_error": f"held record(s) not settled: {', '.join(bad)}"}
                if bad
                else {}
            ),
        }
        if lines:
            result = dataclasses.replace(result, plan={**result.plan, **lines})
    return result


#: How the mark of a send without an idempotency key begins, in the store of the keys.
UNKEYED = "unkeyed-"


def _fetched_once(draft: Draft) -> Draft:
    """``draft``, each of its files fetched at most once however often it is read."""

    def once(a: Attachment) -> Attachment:
        if a.loader is None:
            return a
        return dataclasses.replace(a, loader=functools.cache(a.loader))

    return dataclasses.replace(draft, attachments=tuple(map(once, draft.attachments)))


def _content_of(ref: ConversationRef, draft: Draft) -> str | None:
    """What a held write of the same text has as its ``content_hash``; ``None`` when a file cannot be read."""
    from correspond import drafts

    try:
        return drafts._sent_hash(ref, drafts._unnamed(draft))
    except Exception:  # noqa: BLE001 -- the send itself says what is wrong with the file
        return None


def _marking(
    write: Callable[[bool], SendResult],
    mark: str,
    ref: ConversationRef,
    sends: MutableMapping[str, Any],
    *,
    content: Callable[[], str | None],
) -> Callable[[bool], SendResult]:
    """``write``, of a send without a key, with its attempt in ``sends`` under ``mark`` right before the real write.

    It stays there when the process dies before the send is in the log. A mark that cannot be
    written stops nothing.
    """

    def marking_write(rehearse: bool) -> SendResult:
        if rehearse:
            return write(True)
        record = claimed(mark, ref.encoded, fingerprint=content(), at=idempotency.now())
        try:
            sends[mark] = record
        except Exception:  # noqa: BLE001 -- as a log that cannot be written: the send goes on
            return write(False)
        try:
            result = write(False)
        except ChannelError as error:
            if error.nothing_posted or error.kind in NOTHING_POSTED_KINDS:
                _drop(sends, record, FAILED)
            raise
        except (NotSupported, InvalidRef):  # raised before the platform is contacted
            _drop(sends, record, FAILED)
            raise
        if not result.ok:
            _drop(sends, record, FAILED)
        return result

    return marking_write


def _unmark(sends: MutableMapping[str, Any], mark: str, result: SendResult) -> None:
    """Drop ``mark`` once the send is in the log; one that went and could not be logged keeps it, with where it is."""
    try:
        record = sends.get(mark)
    except Exception:  # noqa: BLE001 -- it stays: it says that the send was tried
        return
    if not record or record.get("state") == FAILED:
        return
    where = {"message_id": result.message_id, "url": result.url}
    if result.plan.get("sent_record"):
        _drop(sends, record, SENT, where)
    elif result.ok:
        _settle_mark(sends, settled(record, SENT, where))


def _drop(
    sends: MutableMapping[str, Any],
    record: Mapping[str, Any],
    state: str,
    result: Mapping[str, Any] | None = None,
) -> None:
    """Delete a mark, or settle it as ``state`` where it cannot be deleted."""
    try:
        del sends[record["key"]]
    except Exception:  # noqa: BLE001 -- the message is out, or refused: this changes neither
        _settle_mark(sends, settled(record, state, result))


def _settle_mark(sends: MutableMapping[str, Any], record: Mapping[str, Any]) -> None:
    try:
        sends[record["key"]] = record
    except Exception:  # noqa: BLE001 -- it stays as it was: tried, its outcome unknown
        pass


def _claim(sends: MutableMapping[str, Any], key: str, record: Mapping[str, Any]) -> bool:
    """Store ``record`` for ``key`` unless someone holds it; the store's own exclusive ``claim`` when it has one."""
    claim = getattr(sends, "claim", None)
    if callable(claim):
        return bool(claim(key, record))
    current = sends.get(key)
    if current is not None and current.get("state") != FAILED:
        return False
    sends[key] = record
    return True


def _release(
    sends: MutableMapping[str, Any], key: str, record: Mapping[str, Any]
) -> None:
    """Settle ``key`` as :data:`~correspond.idempotency.FAILED`, which lets it be claimed again."""
    sends[key] = record


def _claiming(
    write: Callable[[bool], SendResult],
    key: str,
    ref: ConversationRef,
    sends: MutableMapping[str, Any],
    *,
    bound_to: str,
    taken: Callable[[], SendResult | None],
    overtaken: list[bool],
    content: Callable[[], str | None] = lambda: None,
) -> Callable[[bool], SendResult]:
    """``write`` with ``key`` claimed in ``sends`` right before the real write, and settled after it.

    The rehearsal claims nothing. When someone claimed the key since it was first read (a
    retry that overlapped this call), nothing is written, ``taken()`` answers instead, and
    ``overtaken`` gets a True: that outcome is the other call's, and its record too.
    A failure the platform reported before accepting anything
    (:data:`~correspond.idempotency.NOTHING_POSTED_KINDS`), one the adapter marked
    ``nothing_posted`` (a read before the write failed), and a mistake correspond raises
    before contacting it (``NotSupported``, ``InvalidRef``, ``MissingRequirement``), settle the key
    :data:`~correspond.idempotency.FAILED`; any other failure, and anything else raised,
    leaves it claimed, its outcome unknown.
    """

    def claiming_write(rehearse: bool) -> SendResult:
        if rehearse:
            return write(True)
        record = claimed(
            key,
            ref.encoded,
            fingerprint=bound_to,
            at=idempotency.now(),
            content_hash=content(),
        )
        if not _claim(sends, key, record):
            overtaken.append(True)
            return taken() or SendResult(
                ok=False,
                channel=ref.channel,
                conversation=ref.encoded,
                plan={"idempotency_key": key},
                error=f"another send with the idempotency key {key!r} is under way",
                error_kind="unconfirmed",
            )
        try:
            result = write(False)
        except ChannelError as error:
            if error.nothing_posted or error.kind in NOTHING_POSTED_KINDS:
                _release(sends, key, settled(record, FAILED, {"error_kind": error.kind}))
            raise
        except (NotSupported, InvalidRef) as error:
            _release(sends, key, settled(record, FAILED, {"error": str(error)}))
            raise
        if result.ok:
            sends[key] = settled(record, SENT, result.to_dict())
        else:
            _release(sends, key, settled(record, FAILED, result.to_dict()))
        return result

    return claiming_write


def _earlier_send(
    adapter: Any,
    ref: ConversationRef,
    draft: Draft,
    key: str,
    sends: MutableMapping[str, Any],
    *,
    dry_run: bool,
    read_back: bool = True,
) -> SendResult | None:
    """What an earlier send with ``key`` settles for this one, or None when this one goes ahead.

    None for a new key and one whose earlier try the platform refused. Otherwise the earlier
    result, replayed; the message read back, for an attempt whose outcome was unknown; or a
    refusal: a key bound to another conversation or draft (``validation``), or an attempt
    that may have gone out and that reading back does not confirm (``unconfirmed``). A dry
    run reads nothing back and writes nothing.
    """
    record = sends.get(key)
    if record is None:
        return None
    base = {"channel": adapter.name, "conversation": ref.encoded, "dry_run": dry_run}
    bound_to = record.get("fingerprint")
    if bound_to is not None and bound_to != fingerprint(ref.encoded, draft):
        return SendResult(
            ok=False,
            **base,
            plan={"idempotency_key": key},
            error=(
                f"the idempotency key {key!r} was used for another message (to "
                f"{record.get('conversation')}): use a new key for a new message"
            ),
            error_kind="validation",
        )
    if record.get("state") == FAILED:
        return None
    if record.get("state") == SENT:
        earlier = SendResult.from_dict(record.get("result") or {**base, "ok": True})
        plan = {
            # a replay is a plain replay: the read-back that settled the first one is not this one's
            **{k: v for k, v in earlier.plan.items() if k != "idempotency_outcome"},
            "idempotency_key": key,
            "idempotency": (
                f"already sent (attempted at {record.get('attempted_at')}): not sent again"
            ),
        }
        return dataclasses.replace(earlier, dry_run=dry_run, plan=plan)
    check_it = (
        f"an earlier send with the idempotency key {key!r} (attempted at "
        f"{record.get('attempted_at')}) failed or has not finished, and may have gone out"
    )
    if dry_run:
        return SendResult(
            ok=False,
            **base,
            plan={
                "idempotency_key": key,
                "idempotency": f"{check_it}: a real send reads {ref.encoded} back first",
            },
            error=f"{check_it}; a real send reads the conversation back before deciding",
            error_kind="unconfirmed",
        )
    if read_back:
        found, why = _read_back(adapter, ref, draft, since=attempted_at(record))
    else:
        found, why = None, "an upload is not read back to confirm it"
    if found is None:
        return SendResult(
            ok=False,
            **base,
            plan={"idempotency_key": key, "unconfirmed": f"{check_it}, and {why}"},
            error=(
                f"{check_it}, and {why}: check {ref.encoded}, then send with a new key "
                f"if it is not there"
            ),
            error_kind="unconfirmed",
        )
    result = SendResult(
        ok=True,
        **{**base, "conversation": found.conversation.encoded},
        message_id=found.id,
        url=found.url,
        plan={
            "idempotency_key": key,
            "idempotency": f"{check_it}; it did, as {found.id}: not sent again",
            "idempotency_outcome": "read_back",
        },
    )
    sends[key] = settled(record, SENT, result.to_dict())
    return result


def _read_back(
    adapter: Any, ref: ConversationRef, draft: Draft, *, since: datetime
) -> tuple[Message | None, str]:
    """``(message, "")``: correspond's own message with ``draft``'s text since ``since``; else ``(None, why not)``."""
    if not isinstance(adapter, Reader):
        return None, f"{adapter.name} cannot be read back to confirm it"
    try:
        messages = adapter.read(ref, since=since - READ_BACK_SKEW)
    except Exception as error:  # an unreadable conversation confirms nothing
        return None, f"reading it back failed ({type(error).__name__}: {error})"
    found = matching_message(messages, draft, since=since)
    if found is None:
        return None, (
            "reading it back did not find it (which does not prove it did not go out)"
        )
    return found, ""


def edit(
    ref: str | ConversationRef,
    message_id: str,
    text: str,
    *,
    dry_run: bool = False,
    registry: Mapping[str, Any] | None = None,
    before_send: Callable[..., None] | None = None,
    require_check: bool = False,
    rulebook: Any = None,
    override: Mapping[str, str] | Iterable[str] | str | None = None,
    reason: str | None = None,
) -> SendResult:
    """Replace the text of a message correspond's account wrote; the outbound rulebook and the ``before_send`` check run first, as for :func:`send`."""
    adapter, ref = _adapter_for(ref, "edit", registry)
    draft = Draft(text=text)
    problem = _feature_check(adapter, draft) or (
        None if str(message_id).strip() else "which message? the message id is empty"
    )
    if problem:
        return _invalid(adapter, ref, "edit", dry_run, problem)
    return _checked_write(
        adapter,
        ref,
        "edit",
        draft,
        dry_run=dry_run,
        before_send=before_send,
        require_check=require_check,
        registry=registry,
        message_id=str(message_id),
        write=lambda rehearse: adapter.edit(
            ref, str(message_id), draft, dry_run=rehearse
        ),
        # the message was posted earlier, maybe with files: an edit cannot tell
        ruled={"text": text, "attachments": None},
        rulebook=rulebook,
        override=override,
        reason=reason,
    )


def react(
    ref: str | ConversationRef,
    message_id: str,
    reaction: str,
    *,
    dry_run: bool = False,
    registry: Mapping[str, Any] | None = None,
    before_send: Callable[..., None] | None = None,
    require_check: bool = False,
) -> SendResult:
    """Add a reaction to a message (the channel's capabilities list the reactions it accepts); the ``before_send`` check sees the reaction as the draft's text."""
    adapter, ref = _adapter_for(ref, "react", registry)
    allowed = adapter.capabilities.reactions
    problem = None
    if not str(message_id).strip():
        problem = "which message? the message id is empty"
    elif not reaction or (allowed and reaction not in allowed):
        problem = f"{adapter.name} accepts the reactions {', '.join(allowed) or '(any single emoji)'}, not {reaction!r}"
    if problem:
        return _invalid(adapter, ref, "react", dry_run, problem)
    return _checked_write(
        adapter,
        ref,
        "react",
        Draft(text=reaction),
        dry_run=dry_run,
        before_send=before_send,
        require_check=require_check,
        registry=registry,
        message_id=str(message_id),
        write=lambda rehearse: adapter.react(
            ref, str(message_id), reaction, dry_run=rehearse
        ),
    )


def _labels_check(labels: Iterable[str]) -> tuple[str, ...]:
    return tuple(str(label).strip() for label in labels if str(label).strip())


def label(
    ref: str | ConversationRef,
    labels: Iterable[str],
    *,
    dry_run: bool = False,
    registry: Mapping[str, Any] | None = None,
    before_send: Callable[..., None] | None = None,
    require_check: bool = False,
) -> SendResult:
    """Add ``labels`` to a conversation; the ``before_send`` check sees them, comma-joined, as the draft's text."""
    adapter, ref = _adapter_for(ref, "label", registry)
    labels = _labels_check(labels)
    if not labels:
        return _invalid(adapter, ref, "label", dry_run, "no labels given")
    return _checked_write(
        adapter,
        ref,
        "label",
        Draft(text=", ".join(labels)),
        dry_run=dry_run,
        before_send=before_send,
        require_check=require_check,
        registry=registry,
        write=lambda rehearse: adapter.label(ref, labels, dry_run=rehearse),
    )


def unlabel(
    ref: str | ConversationRef,
    labels: Iterable[str],
    *,
    dry_run: bool = False,
    registry: Mapping[str, Any] | None = None,
    before_send: Callable[..., None] | None = None,
    require_check: bool = False,
) -> SendResult:
    """Remove ``labels`` from a conversation; the ``before_send`` check sees them, comma-joined, as the draft's text."""
    adapter, ref = _adapter_for(ref, "unlabel", registry)
    labels = _labels_check(labels)
    if not labels:
        return _invalid(adapter, ref, "unlabel", dry_run, "no labels given")
    return _checked_write(
        adapter,
        ref,
        "unlabel",
        Draft(text=", ".join(labels)),
        dry_run=dry_run,
        before_send=before_send,
        require_check=require_check,
        registry=registry,
        write=lambda rehearse: adapter.unlabel(ref, labels, dry_run=rehearse),
    )


def upload(
    ref: str | ConversationRef,
    name: str,
    data: bytes,
    *,
    media_type: str = "application/octet-stream",
    dry_run: bool = False,
    source: str | None = None,
    native: Mapping[str, Any] | None = None,
    registry: Mapping[str, Any] | None = None,
    before_send: Callable[..., None] | None = None,
    require_check: bool = False,
    idempotency_key: str | None = None,
    sends: MutableMapping[str, Any] | None = None,
    rulebook: Any = None,
    override: Mapping[str, str] | Iterable[str] | str | None = None,
    reason: str | None = None,
    sent_log: MutableMapping[str, Any] | None = None,
) -> SendResult:
    """Send a file to a conversation.

    ``native`` carries the channel's own options, the keys its ``capabilities.draft_fields``
    list (Telegram: ``{"as_document": true}`` sends an image as a file, not a photo).
    ``idempotency_key`` keeps a retry from posting the file twice, as for :func:`send`;
    an upload is not read back, so one whose earlier attempt may have gone out is refused
    as ``unconfirmed``.

    The ``before_send`` check sees the file name as the draft's text (``operation="upload"``)
    and the file's metadata in ``draft.native["upload"]``: ``name``, ``media_type``,
    ``bytes``, ``sha256`` and, when the caller read it from disk, ``source`` (its path), so a
    check can hold a large, unknown or out-of-place file. It never sees the contents: a
    check that must vet them should hold or refuse.

    The outbound rulebook runs before that check, as for :func:`send`: an upload carries no
    text (its name is not prose), so only the rules over attachments and a record apply.

    A real upload is recorded in ``sent_log`` as a send is (:func:`sent`), with ``operation``
    ``upload``.
    """
    adapter, ref = _adapter_for(ref, "upload", registry)
    native = dict(native or {})
    caps = adapter.capabilities
    unknown = sorted(set(native) - set(caps.upload_fields))
    if unknown:
        accepted = ", ".join(caps.upload_fields) or "none"
        return _invalid(
            adapter,
            ref,
            "upload",
            dry_run,
            f"{adapter.name} does not take native field(s) {unknown}; it takes: {accepted}",
        )
    limit = caps.max_upload_bytes
    if limit and len(data) > limit:
        return _invalid(
            adapter,
            ref,
            "upload",
            dry_run,
            f"{len(data)} bytes; {adapter.name} accepts at most {limit}",
        )
    upload = {
        "name": name,
        "media_type": media_type,
        "bytes": len(data),
        "sha256": hashlib.sha256(data).hexdigest(),
        **({"source": source} if source else {}),
        **({"native": native} if native else {}),
    }
    draft = Draft(text=name, native={"upload": upload})
    overtaken: list[bool] = []  # another call took the key first
    key = None if idempotency_key is None else check_key(idempotency_key)

    def write(rehearse: bool) -> SendResult:
        # ``native`` only when given, so an adapter written before it keeps working.
        options = {"native": native} if native else {}
        return adapter.upload(
            ref, name, data, media_type=media_type, dry_run=rehearse, **options
        )

    if key is not None:
        if sends is None:
            from correspond.stores import send_store

            sends = send_store()
        earlier = _earlier_send(
            adapter, ref, draft, key, sends, dry_run=dry_run, read_back=False
        )
        if earlier is not None:
            return earlier
        write = _claiming(
            write,
            key,
            ref,
            sends,
            bound_to=fingerprint(ref.encoded, draft),
            taken=lambda: _earlier_send(
                adapter, ref, draft, key, sends, dry_run=False, read_back=False
            ),
            overtaken=overtaken,
        )
    result = _checked_write(
        adapter,
        ref,
        "upload",
        draft,
        dry_run=dry_run,
        before_send=before_send,
        require_check=require_check,
        registry=registry,
        write=write,
        ruled=Draft(
            text="",
            attachments=(
                Attachment(
                    ref=source or name,
                    media_type=media_type,
                    name=name,
                    size=len(data),
                    sha256=upload["sha256"],
                ),
            ),
        ),
        rulebook=rulebook,
        override=override,
        reason=reason,
    )
    if source:  # what is really sent, whatever the name says
        result = dataclasses.replace(result, plan={"source": source, **result.plan})
    if not dry_run and _went_out(result) and not overtaken:
        result = _record_send(
            result, ref, draft, sent_log, None, None, key, operation="upload"
        )
    if key is not None and not dry_run and result.ok:
        record = sends.get(key)
        if record and record.get("state") == SENT and "idempotency" not in result.plan:
            sends[key] = settled(record, SENT, result.to_dict())  # with its source
    return result


def close(
    ref: str | ConversationRef,
    *,
    reason: str | None = None,
    dry_run: bool = False,
    registry: Mapping[str, Any] | None = None,
    before_send: Callable[..., None] | None = None,
    require_check: bool = False,
) -> SendResult:
    """Close a conversation (an issue or a discussion), with an optional ``reason`` in the channel's vocabulary; the ``before_send`` check sees the reason (or ``close``) as the draft's text."""
    adapter, ref = _adapter_for(ref, "close", registry)
    reason = (reason or "").strip() or None
    return _checked_write(
        adapter,
        ref,
        "close",
        Draft(text=reason or "close"),
        dry_run=dry_run,
        before_send=before_send,
        require_check=require_check,
        registry=registry,
        write=lambda rehearse: adapter.close(ref, reason=reason, dry_run=rehearse),
    )


def reopen(
    ref: str | ConversationRef,
    *,
    dry_run: bool = False,
    registry: Mapping[str, Any] | None = None,
    before_send: Callable[..., None] | None = None,
    require_check: bool = False,
) -> SendResult:
    """Reopen a closed conversation; the ``before_send`` check sees ``reopen`` as the draft's text."""
    adapter, ref = _adapter_for(ref, "reopen", registry)
    return _checked_write(
        adapter,
        ref,
        "reopen",
        Draft(text="reopen"),
        dry_run=dry_run,
        before_send=before_send,
        require_check=require_check,
        registry=registry,
        write=lambda rehearse: adapter.reopen(ref, dry_run=rehearse),
    )
