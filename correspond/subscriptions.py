"""Subscriptions: the conversations you follow, kept as a local copy that ``sync`` brings up to date.

A **subscription** names a conversation reference to follow (``github:example/app``,
``slack:dev``, ``email:?folder=Lists``), under a short ``name`` and an optional
``context`` (``cosmograph``, ``billing``) that groups subscriptions for the processing
rules. :func:`sync` brings each one's **local copy** up to date: one record per message,
keyed by the message, so running it twice, or two runs at once, stores each message once,
and an edited message replaces its earlier copy. It reads only: nothing is sent anywhere.

How a subscription is brought up to date depends on what its channel can do:

- a channel that **listens** is polled from the subscription's own cursor (kept apart from
  ``correspond listen``'s, so the two never take each other's events); the first sync also
  reads the conversation once, from the subscription's ``since``, when the channel can;
- a channel that only **reads** is read from the newest time already copied.

A message the channel reports deleted keeps its copy, marked ``native["deleted"]``.

**Processing rules** say what should happen to new messages of a context: a rule has
English ``instructions`` (what to extract, which artifact to update), a ``context`` glob,
a ``match`` pattern in the routing grammar (``*?author=github:ada``, see
:mod:`correspond.routing`) and, optionally, a shell ``command``. Every new or changed
message a rule matches becomes a **work item** in the queue. A rule with a command has its
pending items handed to that command after the sync, as JSON on stdin (the messages are
data, never pasted into the command line); exit status 0 marks them done. A rule without a
command leaves them pending, for an agent to take with :func:`pending` and settle with
:func:`done`.

**No scheduler lives here.** ``correspond sync`` is non-interactive and idempotent, so a
scheduler (cron, launchd, the fleet's scheduling package) runs it as it is.

The state is a mall of stores (``stores=``): ``subscriptions``, ``rules``, ``copies``,
``state`` (each subscription's cursor and counts) and ``queue``; by default JSON files
under the data root (see :func:`default_stores`), a ``dict`` each in tests.

>>> from correspond.testing import demo_channel
>>> registry, stores = {"fake": demo_channel()}, memory_stores()
>>> subscribe("fake:example/demo", context="demo", stores=stores, registry=registry).name
'fake-example-demo'
>>> [r.new for r in sync(stores=stores, registry=registry)]
[2]
>>> [r.new for r in sync(stores=stores, registry=registry)]  # idempotent
[0]
>>> [m["id"] for m in search("csv", stores=stores)]
['m2']
"""

from __future__ import annotations

import json
import re
import shlex
import subprocess
from collections.abc import Callable, Iterable, Iterator, Mapping, MutableMapping
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from fnmatch import fnmatchcase
from hashlib import sha256
from typing import Any
from urllib.parse import quote

from correspond import ops
from correspond.errors import ChannelError, CorrespondError, NotSupported
from correspond.model import Message, format_time, parse_time
from correspond.routing import binding_matches

__all__ = [
    "STORE_KINDS",
    "Rule",
    "Subscription",
    "SyncResult",
    "default_name",
    "default_stores",
    "done",
    "find",
    "memory_stores",
    "message_key",
    "pending",
    "remove_rule",
    "rules",
    "search",
    "set_rule",
    "status",
    "subscribe",
    "subscriptions",
    "sync",
    "unsubscribe",
]

#: The stores of the mall, and the data-root folder each lives in by default.
STORE_KINDS = {
    "subscriptions": "subscriptions",
    "rules": "rules",
    "copies": "copies",
    "state": "sync-state",
    "queue": "queue",
}
_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
#: Longer message keys are hashed, to keep file names short.
_MAX_KEY = 150
#: How long a rule's command may run before it counts as failed.
COMMAND_TIMEOUT_S = 600
#: Work-item states.
PENDING, DONE = "pending", "done"


# ------------------------------------------------------------------------ records


@dataclass(frozen=True, kw_only=True)
class Subscription:
    """A conversation followed under a name, in a context, from a time."""

    name: str
    ref: str
    context: str = ""
    since: str | None = None
    added_at: str | None = None

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass(frozen=True, kw_only=True)
class Rule:
    """What to do with the new messages of a context that match a pattern."""

    name: str
    instructions: str
    context: str = "*"
    match: str = "*"
    command: str | None = None

    def to_dict(self) -> dict:
        return asdict(self)

    def applies(self, subscription: Subscription, message: Message) -> bool:
        """Whether this rule takes ``message`` of ``subscription``."""
        return fnmatchcase(subscription.context or "", self.context) and (
            binding_matches(self.match, message) is not None
        )


@dataclass(kw_only=True)
class SyncResult:
    """What one subscription's sync did."""

    name: str
    ref: str
    ok: bool = True
    new: int = 0
    changed: int = 0
    seen: int = 0
    total: int = 0
    queued: int = 0
    method: str = ""
    error: str | None = None
    error_kind: str | None = None
    retryable: bool = False
    notes: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return asdict(self)


# ------------------------------------------------------------------------- stores


def default_stores(*, data_dir=None) -> dict[str, MutableMapping]:
    """JSON files under the data root, one folder per store (see :data:`STORE_KINDS`)."""
    from correspond.stores import json_store

    return {
        name: json_store(kind, data_dir=data_dir) for name, kind in STORE_KINDS.items()
    }


def memory_stores() -> dict[str, MutableMapping]:
    """Plain dicts: for tests and for a sync that keeps nothing."""
    return {name: {} for name in STORE_KINDS}


def _stores(stores: Mapping[str, MutableMapping] | None) -> Mapping[str, MutableMapping]:
    return default_stores() if stores is None else stores


def _quoted(text: str) -> str:
    """A file-safe name for any text (``~`` too, which ``quote`` keeps)."""
    name = quote(text, safe="").replace("~", "%7E")
    return name if len(name) <= _MAX_KEY else sha256(text.encode("utf-8")).hexdigest()


def message_key(message: Message) -> str:
    """The name of a message within a copy: its conversation and its id."""
    return _quoted(f"{message.conversation.encoded}|{message.id}")


def _check_name(name: str, what: str) -> str:
    if not isinstance(name, str) or not _NAME_RE.match(name):
        raise CorrespondError(
            f"a {what} name is up to 64 letters, digits, '.', '_' or '-', starting with a letter or digit; not {name!r}"
        )
    return name


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _prefixed(store: Mapping, prefix: str) -> Iterator[str]:
    for key in store:
        if isinstance(key, str) and key.startswith(prefix):
            yield key


# ------------------------------------------------------------------ subscriptions


def default_name(ref: str) -> str:
    """A subscription name made from a reference.

    >>> default_name("github:example/app#12")
    'github-example-app-12'
    """
    name = re.sub(r"[^A-Za-z0-9]+", "-", ref).strip("-").lower()
    return name[:64].rstrip("-") or "subscription"


def subscribe(
    ref: str,
    *,
    name: str | None = None,
    context: str = "",
    since: str | None = None,
    stores: Mapping[str, MutableMapping] | None = None,
    registry: Mapping[str, Any] | None = None,
) -> Subscription:
    """Follow ``ref`` (stored in its canonical form); subscribing again under a name updates it."""
    stores = _stores(stores)
    canonical = ops.parse_ref(ref, registry=registry)
    name = _check_name(name or default_name(canonical.encoded), "subscription")
    if since is not None and parse_time(since) is None:
        raise CorrespondError(f"since must be an ISO 8601 time, not {since!r}")
    key = f"{name}.json"
    earlier = stores["subscriptions"].get(key) if key in stores["subscriptions"] else None
    subscription = Subscription(
        name=name,
        ref=canonical.encoded,
        context=context or "",
        since=since,
        added_at=(earlier or {}).get("added_at") or format_time(_now()),
    )
    stores["subscriptions"][key] = subscription.to_dict()
    return subscription


def subscriptions(
    *, stores: Mapping[str, MutableMapping] | None = None
) -> list[Subscription]:
    """Every subscription, by name."""
    store = _stores(stores)["subscriptions"]
    return sorted(
        (Subscription(**store[k]) for k in store if k.endswith(".json")),
        key=lambda s: s.name,
    )


def find(
    name_or_ref: str,
    *,
    stores: Mapping[str, MutableMapping] | None = None,
) -> Subscription:
    """The subscription with this name, else the one following this reference."""
    found = subscriptions(stores=stores)
    for subscription in found:
        if subscription.name == name_or_ref:
            return subscription
    following = [s for s in found if s.ref == name_or_ref]
    if len(following) == 1:
        return following[0]
    known = ", ".join(s.name for s in found) or "none yet: `correspond subscribe <ref>`"
    if following:
        raise CorrespondError(
            f"{name_or_ref} is followed by several subscriptions ({', '.join(s.name for s in following)}): name one"
        )
    raise CorrespondError(f"no subscription {name_or_ref!r} (subscriptions: {known})")


def unsubscribe(
    name_or_ref: str,
    *,
    keep_copy: bool = True,
    stores: Mapping[str, MutableMapping] | None = None,
) -> Subscription:
    """Stop following a subscription; its local copy stays unless ``keep_copy`` is false."""
    stores = _stores(stores)
    subscription = find(name_or_ref, stores=stores)
    del stores["subscriptions"][f"{subscription.name}.json"]
    if f"{subscription.name}.json" in stores["state"]:
        del stores["state"][f"{subscription.name}.json"]
    if not keep_copy:
        for key in list(_prefixed(stores["copies"], f"{subscription.name}/")):
            del stores["copies"][key]
    return subscription


# -------------------------------------------------------------------------- rules


def set_rule(
    name: str,
    instructions: str,
    *,
    context: str = "*",
    match: str = "*",
    command: str | None = None,
    stores: Mapping[str, MutableMapping] | None = None,
) -> Rule:
    """Add or replace a processing rule."""
    _check_name(name, "rule")
    if not (instructions or "").strip():
        raise CorrespondError(
            "a rule needs instructions: what to extract, what to update"
        )
    if command is not None and not shlex.split(command):
        raise CorrespondError("a rule's command, when given, must not be empty")
    rule = Rule(
        name=name,
        instructions=instructions.strip(),
        context=context or "*",
        match=match or "*",
        command=command or None,
    )
    _stores(stores)["rules"][f"{name}.json"] = rule.to_dict()
    return rule


def rules(*, stores: Mapping[str, MutableMapping] | None = None) -> list[Rule]:
    """Every processing rule, by name."""
    store = _stores(stores)["rules"]
    return sorted(
        (Rule(**store[k]) for k in store if k.endswith(".json")), key=lambda r: r.name
    )


def remove_rule(name: str, *, stores: Mapping[str, MutableMapping] | None = None) -> Rule:
    """Delete a processing rule (its work items stay, done or not)."""
    store = _stores(stores)["rules"]
    key = f"{_check_name(name, 'rule')}.json"
    if key not in store:
        raise CorrespondError(f"no rule {name!r}")
    rule = Rule(**store[key])
    del store[key]
    return rule


# --------------------------------------------------------------------------- sync


def _error_kind(error: Exception) -> tuple[str, bool]:
    if isinstance(error, ChannelError):
        return error.kind, bool(error.retryable)
    if isinstance(error, NotSupported):
        return "not_supported", False
    if isinstance(error, CorrespondError):
        return "validation", False
    return "unexpected", False


def _fetch(
    subscription: Subscription,
    state: dict,
    *,
    registry: Mapping[str, Any] | None,
    limit: int | None,
) -> tuple[list[Message], str, list[str]]:
    """The messages to copy, how they were fetched, and notes; moves ``state``'s cursor."""
    adapter = ops.get_channel(
        ops.parse_ref(subscription.ref, registry=registry).channel, registry=registry
    )
    implemented = ops.implemented(adapter)
    notes: list[str] = []
    messages: list[Message] = []
    first = not state.get("synced_at")
    if "listen" in implemented:
        if first and "read" in implemented:
            try:
                messages.extend(
                    ops.read(
                        subscription.ref,
                        since=subscription.since,
                        limit=limit,
                        registry=registry,
                    )
                )
            except (NotSupported, ChannelError) as error:
                notes.append(f"the first read was skipped: {error}")
        cursors = {"c": state["cursor"]} if state.get("cursor") else {}
        for event in ops.listen(
            subscription.ref, cursors=_OneCursor(cursors), limit=limit, registry=registry
        ):
            if event.message is None:
                continue
            if event.kind == "message.deleted":
                deleted = event.message.to_dict()
                native = {**deleted["native"], "deleted": True}
                messages.append(Message.from_dict({**deleted, "native": native}))
            elif event.kind.startswith("message."):
                messages.append(event.message)
        state["cursor"] = cursors.get("c")
        return messages, "listen", notes
    if "read" in implemented:
        since = state.get("watermark") or subscription.since
        return (
            ops.read(subscription.ref, since=since, limit=limit, registry=registry),
            "read",
            notes,
        )
    raise NotSupported(
        "read", adapter.name, alternatives=("a channel that reads or listens",)
    )


class _OneCursor(MutableMapping):
    """The one cursor of a subscription, under whatever key ``listen`` gives it."""

    def __init__(self, box: dict):
        self.box = box

    def __getitem__(self, key):
        return self.box["c"]

    def __setitem__(self, key, value):
        self.box["c"] = value

    def __delitem__(self, key):
        self.box.pop("c", None)

    def __iter__(self):
        return iter(self.box)

    def __len__(self):
        return len(self.box)

    def get(self, key, default=None):
        return self.box.get("c", default)


def _latest(message: Message) -> datetime:
    return max(t for t in (message.sent_at, message.edited_at) if t is not None)


def sync(
    names: Iterable[str] | None = None,
    *,
    process: bool = True,
    limit: int | None = None,
    stores: Mapping[str, MutableMapping] | None = None,
    registry: Mapping[str, Any] | None = None,
    run: Callable[..., Any] = subprocess.run,
) -> list[SyncResult]:
    """Bring the local copy of every subscription (or those named) up to date; idempotent.

    A subscription that fails is reported in its result (``ok`` false, ``error_kind``,
    ``retryable``) and the others still sync. With ``process``, every new or changed
    message a rule matches is queued, and each rule with a command is then run on its
    pending items (``run`` starts it: ``subprocess.run`` by default).
    """
    stores = _stores(stores)
    chosen = (
        subscriptions(stores=stores)
        if not names
        else [find(n, stores=stores) for n in names]
    )
    active_rules = rules(stores=stores) if process else []
    results: list[SyncResult] = []
    for subscription in chosen:
        result = SyncResult(name=subscription.name, ref=subscription.ref)
        state_key = f"{subscription.name}.json"
        state = (
            dict(stores["state"].get(state_key) or {})
            if state_key in stores["state"]
            else {}
        )
        try:
            messages, result.method, result.notes = _fetch(
                subscription, state, registry=registry, limit=limit
            )
        except Exception as error:  # one subscription's failure never stops the others
            result.ok, result.error = False, str(error) or type(error).__name__
            result.error_kind, result.retryable = _error_kind(error)
            state["last_error"] = str(error)
            stores["state"][state_key] = state
            results.append(result)
            continue
        _store_messages(subscription, messages, result, state, stores, active_rules)
        state.update(synced_at=format_time(_now()), last_error=None)
        stores["state"][state_key] = state
        results.append(result)
    if process:
        _run_commands(active_rules, stores, run, results)
    return results


def _store_messages(
    subscription: Subscription,
    messages: list[Message],
    result: SyncResult,
    state: dict,
    stores: Mapping[str, MutableMapping],
    active_rules: list[Rule],
) -> None:
    copies = stores["copies"]
    seen: set[str] = set()
    for message in messages:
        key = f"{subscription.name}/{message_key(message)}.json"
        if key in seen:
            continue
        seen.add(key)
        result.seen += 1
        # as the store will give it back, so an unchanged message compares equal
        record = json.loads(json.dumps(message.to_dict(), default=str))
        if key in copies:
            if copies[key] == record:
                continue
            result.changed += 1
        else:
            result.new += 1
        copies[key] = record
        latest = format_time(_latest(message))
        if not state.get("watermark") or parse_time(latest) > parse_time(
            state["watermark"]
        ):
            state["watermark"] = latest
        for rule in active_rules:
            if rule.applies(subscription, message):
                stores["queue"][
                    f"{rule.name}/{subscription.name}/{message_key(message)}.json"
                ] = {
                    "rule": rule.name,
                    "subscription": subscription.name,
                    "context": subscription.context,
                    "state": PENDING,
                    "queued_at": format_time(_now()),
                    "message": record,
                }
                result.queued += 1
    result.total = sum(1 for _ in _prefixed(copies, f"{subscription.name}/"))
    state["count"] = result.total


def _run_commands(
    active_rules: list[Rule],
    stores: Mapping[str, MutableMapping],
    run: Callable[..., Any],
    results: list[SyncResult],
) -> None:
    for rule in active_rules:
        if not rule.command:
            continue
        items = pending(rule.name, stores=stores)
        if not items:
            continue
        payload = json.dumps({"rule": rule.to_dict(), "items": items}, ensure_ascii=False)
        note = f"rule {rule.name}: "
        try:
            proc = run(
                rule.command,
                shell=True,
                input=payload,
                text=True,
                capture_output=True,
                timeout=COMMAND_TIMEOUT_S,
            )
        except (OSError, subprocess.SubprocessError) as error:
            note += (
                f"its command did not run ({error}); {len(items)} item(s) stay pending"
            )
        else:
            if proc.returncode == 0:
                done(rule.name, [i["key"] for i in items], stores=stores)
                note += f"its command took {len(items)} item(s)"
            else:
                tail = (proc.stderr or "").strip().splitlines()[-1:] or [""]
                note += (
                    f"its command exited {proc.returncode} {tail[0]}".rstrip()
                    + f"; {len(items)} item(s) stay pending"
                )
        for result in results:
            result.notes.append(note)


# --------------------------------------------------------------- the local copies


def search(
    query: str = "",
    *,
    name: str | None = None,
    since: str | None = None,
    limit: int | None = 20,
    stores: Mapping[str, MutableMapping] | None = None,
) -> list[dict]:
    """Messages of the local copies whose text, title or author has every word of ``query``; newest first.

    An empty query lists the newest messages. ``name`` keeps one subscription's copy;
    ``since`` keeps messages sent or edited at or after that time.
    """
    # seam candidate: a semantic index (ir over ef/vd) behind search=, when one is wanted
    stores = _stores(stores)
    copies = stores["copies"]
    prefix = f"{find(name, stores=stores).name}/" if name else ""
    words = [w.casefold() for w in query.split()]
    after = parse_time(since)
    found: list[dict] = []
    for key in _prefixed(copies, prefix):
        record = copies[key]
        when = parse_time(record.get("edited_at") or record.get("sent_at"))
        if after is not None and when is not None and when < after:
            continue
        author = record.get("author") or {}
        haystack = " ".join(
            str(x)
            for x in (
                record.get("text"),
                (record.get("native") or {}).get("title"),
                (record.get("native") or {}).get("subject"),
                author.get("handle"),
                author.get("display_name"),
                author.get("address"),
            )
            if x
        ).casefold()
        if all(w in haystack for w in words):
            found.append({**record, "subscription": key.split("/", 1)[0]})
    found.sort(key=lambda r: r.get("sent_at") or "", reverse=True)
    return found[:limit] if limit else found


def pending(
    rule: str | None = None,
    *,
    limit: int | None = None,
    stores: Mapping[str, MutableMapping] | None = None,
) -> list[dict]:
    """The pending work items (of one rule, or all), oldest message first, each with its ``key``."""
    queue = _stores(stores)["queue"]
    prefix = f"{_check_name(rule, 'rule')}/" if rule else ""
    items = [
        {"key": key, **queue[key]}
        for key in _prefixed(queue, prefix)
        if queue[key].get("state") == PENDING
    ]
    items.sort(key=lambda i: (i["message"].get("sent_at") or "", i["key"]))
    return items[:limit] if limit else items


def done(
    rule: str,
    keys: Iterable[str] | None = None,
    *,
    stores: Mapping[str, MutableMapping] | None = None,
) -> int:
    """Mark work items done (``keys``, or every pending item of ``rule``); how many changed."""
    queue = _stores(stores)["queue"]
    prefix = f"{_check_name(rule, 'rule')}/"
    chosen = (
        list(keys)
        if keys is not None
        else [i["key"] for i in pending(rule, stores=stores)]
    )
    changed = 0
    for key in chosen:
        if not key.startswith(prefix) or key not in queue:
            raise CorrespondError(f"no work item {key!r} of rule {rule!r}")
        item = dict(queue[key])
        if item.get("state") != DONE:
            item.update(state=DONE, done_at=format_time(_now()))
            queue[key] = item
            changed += 1
    return changed


def status(*, stores: Mapping[str, MutableMapping] | None = None) -> list[dict]:
    """Each subscription with its sync state: messages copied, last sync, newest message, last error."""
    stores = _stores(stores)
    out = []
    for subscription in subscriptions(stores=stores):
        key = f"{subscription.name}.json"
        state = stores["state"][key] if key in stores["state"] else {}
        out.append(
            {
                **subscription.to_dict(),
                "count": state.get("count", 0),
                "synced_at": state.get("synced_at"),
                "newest": state.get("watermark"),
                "last_error": state.get("last_error"),
            }
        )
    return out
