"""Subscriptions: the conversations you follow, kept as a local copy that ``sync`` brings up to date.

A **subscription** names a conversation reference to follow (``github:example/app``,
``slack:dev``, ``email:?folder=Lists``), under a short ``name`` and an optional
``context`` (``cosmograph``, ``billing``) that groups subscriptions for the processing
rules. :func:`sync` brings each one's **local copy** up to date: one record per message,
keyed by the message, so running it twice stores each message once, and an edited message
replaces its earlier copy. It only reads the channels; what a rule then does is the operator's choice (below).

How a subscription is brought up to date depends on what its channel can do:

- a channel that **listens** is polled from the subscription's own cursor, apart from
  ``correspond listen``'s; until a first read of the conversation (from the subscription's
  ``since``) has worked, each sync tries it again. A message the channel reports deleted
  keeps its copy, marked ``native["deleted"]``. A channel says a message is deleted in
  its ``native``: ``revoked`` (the message with this id was deleted: its copy is marked)
  or ``deleted`` (the same for a stored copy; otherwise a placeholder of a deletion that
  names no stored message, kept and never queued for the rules).
- a channel that only **reads**, or whose listen hands each message to one consumer only
  (:data:`CONSUMING_LISTEN`: Signal, Telegram's ``getUpdates``; polling them here would
  take messages from ``correspond listen``), is read from the newest time already copied.
  A channel that caps a read (keeping the newest N) can leave a gap when more than N
  messages arrive between two syncs: sync often enough.

**Processing rules** say what should happen to new messages of a context: a rule has
English ``instructions`` (what to extract, which artifact to update), a ``context`` glob,
a ``match`` pattern in the routing grammar (``*?author=github:ada``, see
:mod:`correspond.routing`) and, optionally, a shell ``command``. Every new message, and
every message whose content changed, that a rule matches becomes a **work item** (queued
before the copy is written, so a crash between the two loses nothing). With ``process``,
a rule's command is then run on its pending items, as JSON on stdin (the messages are data,
never pasted into the command line); exit status 0 settles exactly the items it was given.
Without a command, an agent takes them with :func:`pending` and settles them with
:func:`done`.

**A rule acts in one way**: ``command`` (above), ``notify`` (a short notice sent to a
reference such as ``ntfy:``, which says how many messages on which channel, never their
text) or ``emit`` (an event for a scheduler, by default ``whenthen emit``); each settles
the items it handed over (:mod:`correspond.reactions`). :func:`watch` makes a subscription
and such a rule in one call: "listen to this, and when that happens, do this".

**What a message may set off** is fixed beforehand by the operator, never by the message.
An acting rule takes no message whose sender check failed (``forged``), and one that runs or
emits takes only proven senders, unless its ``match`` names the ``grade`` itself; what it did
not take waits in the queue, where you can see it. An item queued while the rule was another one (another ``match``, another kind of action) is not
handed to the new one. A :func:`watch` takes none of your own messages unless asked to. ``at_most`` is how often it may act: what comes sooner waits and is
handed over together. Each run is kept in the rule's :func:`rule_history`, and ``tell`` names
where a notice of it goes. ``sync(due=True)`` acts only on rules that have an ``at_most``, so
a rule written for a daily sync is not run every minute by a frequent one.

**Pace.** A subscription may say how often it is worth asking (``every``; else the config's
``sync_every``, else an hour). ``sync(due=True)`` fetches only those whose time has come, so
one scheduled job that runs often serves them all, each at its own pace.

**No scheduler lives here, and no lock**: the caller that owns the stores serialises runs
(:func:`correspond.tools.sync` holds a lock under the data root for the whole run).

The state is a mall of stores (``stores=``): ``subscriptions``, ``rules``, ``copies``,
``state`` and ``queue``, keyed by logical names (``demo``, ``demo/<message>``); by default
JSON records under the data root (:func:`default_stores`), a ``dict`` each in tests.

>>> from correspond.testing import demo_channel
>>> registry, stores = {"fake": demo_channel()}, memory_stores()
>>> subscribe("fake:example/demo", context="demo", stores=stores, registry=registry).name
'fake-example-demo'
>>> [r.new for r in sync(stores=stores, registry=registry).results]
[2]
>>> [r.new for r in sync(stores=stores, registry=registry).results]  # idempotent
[0]
>>> [m["id"] for m in search("csv", stores=stores)]
['m2']
"""

from __future__ import annotations

import dataclasses
import functools
import hashlib
import json
import re
import shlex
import subprocess
import time
from collections import Counter
from collections.abc import Callable, Iterable, Iterator, Mapping, MutableMapping
from copy import deepcopy
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from fnmatch import fnmatchcase
from hashlib import sha256
from typing import Any
from urllib.parse import quote

from correspond import ops, reactions
from correspond.errors import ChannelError, CorrespondError, InvalidRef, NotSupported
from correspond.model import (
    PROVEN_GRADES,
    Grade,
    Message,
    Support,
    format_time,
    parse_since,
    parse_time,
)
from correspond.routing import binding_matches, check_binding, split_grades

__all__ = [
    "CONSUMING_LISTEN",
    "STORE_KINDS",
    "CommandResult",
    "Rule",
    "Subscription",
    "SyncReport",
    "SyncResult",
    "default_name",
    "default_stores",
    "done",
    "find",
    "memory_stores",
    "message_key",
    "parse_every",
    "pending",
    "remove_rule",
    "rewrite_copies",
    "rule_history",
    "rules",
    "search",
    "searchable_text",
    "set_rule",
    "status",
    "subscribe",
    "subscriptions",
    "sync",
    "thread",
    "unsubscribe",
    "watch",
    "window",
]

#: The stores of the mall, and the data-root folder each lives in by default.
STORE_KINDS = {
    "subscriptions": "subscriptions",
    "rules": "rules",
    "copies": "copies",
    "state": "sync-state",
    "queue": "queue",
    "interrupts": "interrupts",
    "old_interrupts": "old-interrupts",
}
#: Channels whose listen hands each message to one consumer only: sync reads them instead.
CONSUMING_LISTEN = frozenset({"signal", "telegram"})
#: Channels whose messages carry a date the platform does not vouch for: an email's is its
#: sender's to choose or leave out, a Drive file's is that of its last change.
DATED_BY_OTHERS = frozenset({"email", "gdrive", "gmail"})
#: Lower case only: on a case-insensitive disk ``Foo`` and ``foo`` would be one file.
_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
#: Longer message keys are hashed, to keep file names short.
_MAX_KEY = 150
#: The config keys naming the de-identifier (``module:attr``) and the project it works in.
DEIDENTIFY_KEY, DEIDENTIFY_PROJECT_KEY = "deidentify", "deidentify_project"
DEFAULT_DEIDENTIFY_PROJECT = "correspond"
#: The config key of the pace of subscriptions that name none, and its default.
SYNC_EVERY_KEY, DEFAULT_EVERY = "sync_every", "1h"
#: The fastest pace: a scheduler's tick is a minute.
MIN_EVERY = timedelta(minutes=1)
#: A subscription this close to its time is due: a tick is never exactly on time, and
#: waiting for the next one would double a pace of a minute. A longer pace has more, up to
#: ten minutes, so that a daily run that starts a little earlier than yesterday's still counts.
DUE_SLACK, MAX_DUE_SLACK = timedelta(seconds=30), timedelta(minutes=10)
#: How often a rule made by :func:`watch` may act, unless it says otherwise.
DEFAULT_AT_MOST = "5m"
#: The config key naming where the runs a message set off are told, and the value for nowhere.
TELL_KEY, TELL_NOBODY = "tell", "none"
#: What the names of interrupt rules (:mod:`correspond.interrupts`) start with in the queue.
INTERRUPT_PREFIX = "interrupt."
#: How many of its latest runs a rule remembers.
HISTORY_LENGTH = 20
#: How often a notice that could not be sent is tried by itself; then only with the rule's next run.
MAX_TELL_TRIES = 5
_EVERY_UNITS = {"m": 60, "min": 60, "h": 3600, "d": 86400, "w": 604800}
#: Stands for "the de-identifier the config file names, if any".
CONFIGURED = "configured"


# ------------------------------------------------------------------------ records


def _from(cls, data: Mapping[str, Any]):
    """A record from stored data, ignoring fields a newer version may have added."""
    names = {f.name for f in dataclasses.fields(cls)}
    return cls(**{k: v for k, v in data.items() if k in names})


@dataclass(frozen=True, kw_only=True)
class Subscription:
    """A conversation followed under a name, in a context, from a time."""

    name: str
    ref: str
    context: str = ""
    since: str | None = None
    added_at: str | None = None
    #: How often it is worth asking (``15m``, ``6h``); ``None``: the config's ``sync_every``.
    every: str | None = None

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
    #: Where a notice is sent (a reference), instead of a command.
    notify: str | None = None
    #: The event type handed to the scheduler, instead of a command.
    emit: str | None = None
    #: A glob over subscription names.
    subscription: str = "*"
    #: What a source held before this time is not taken: it is the backlog, not news
    #: (:meth:`predates`).
    since: str | None = None
    #: How often it may act (``5m``); ``None``: at every sync, but never at a ``due`` one.
    at_most: str | None = None
    #: Where a notice goes each time its command ran or its event was emitted (a reference).
    tell: str | None = None
    #: Only of the subscription that follows this reference, whatever its name.
    ref: str | None = None
    #: Whether it takes your own messages too (a notice never does).
    own: bool = True
    #: Whether its command or event takes proven senders only (:func:`watch` and the
    #: ``set-rule`` command switch it on; a rule stored before it existed has it off).
    proven: bool = False
    #: The priority of its notices, where the channel has one.
    priority: str | None = None

    def to_dict(self) -> dict:
        return asdict(self)

    @property
    def action(self) -> str | None:
        """Which of :data:`correspond.reactions.KINDS` it does; ``None``: an agent takes its items."""
        return next((k for k in reactions.KINDS if getattr(self, k)), None)

    @property
    def form(self) -> str:
        """What tells the items queued for this rule from those of an earlier one of the same name."""
        match = split_grades(self.match)[0]  # naming a grade releases what waited for it
        parts = [match, self.context, self.subscription, self.ref, self.action]
        return sha256(json.dumps(parts).encode("utf-8")).hexdigest()[:16]

    def trusts(self, grade: str) -> bool:
        """Whether a sender of this ``grade`` is sure enough for this rule to act.

        The grade is of the account that posted. On a platform where others may edit a
        message (GitHub), the author is still the one who first wrote it.
        """
        if self.action is None:  # an agent judges
            return True
        if grade == Grade.FORGED:
            return False
        if named := split_grades(self.match)[1]:
            return all(fnmatchcase(grade, glob) for glob in named)
        if self.action == "notify" or not self.proven:
            return True
        return grade in {g.value for g in PROVEN_GRADES}

    def withdrawn(self, stores: Mapping[str, MutableMapping]) -> bool:
        """Whether it was taken back since the sync began (an interrupt rule may be, by voice)."""
        return False

    def screen(self, items: list[dict], past: dict) -> tuple[Rule, list[dict]]:
        """The items to act on, and the rule to act with: a last look at the queue before acting.

        What it leaves out is settled. ``past`` is the rule's own state, kept after the run.
        """
        return self, items

    def predates(self, message: Message, *, caught_up_at: str | None) -> bool:
        """Whether ``message`` may have been there before this rule was set.

        By its date, where the platform gives it. Where it does not (:data:`DATED_BY_OTHERS`),
        only until the source was once read to its end after that (``caught_up_at``): what
        comes later is new whatever date it has.
        """
        if not self.since:
            return False
        since = parse_time(self.since)
        if _base_channel(message.conversation.channel) in DATED_BY_OTHERS:
            # (times are kept to the second: in the same one, which came first is not known)
            if caught_up_at and parse_time(caught_up_at) > since:
                return False
        return _latest(message) < since

    def applies(
        self,
        subscription: Subscription,
        message: Message,
        *,
        caught_up_at: str | None = None,
    ) -> bool:
        """Whether this rule takes ``message`` of ``subscription`` (see :meth:`predates` for when).

        ``caught_up_at`` is when the source was last read to its end.
        """
        if not self.follows(subscription):
            return False
        # acting on our own message, or on a notice, could go on for ever
        if message.author.is_self and (self.notify or not self.own):
            return False
        told = {_place(r) for r in (self.notify, self.tell) if r}
        place = message.conversation
        while place is not None:
            if _place(place.encoded) in told:
                return False
            place = place.parent
        # extension point: a rule may later name a classifier ("module:attr"), as before_send does
        return binding_matches(self.match, message) is not None

    def follows(self, subscription: Subscription) -> bool:
        """Whether this rule looks at the messages of ``subscription`` at all."""
        return (
            fnmatchcase(subscription.name, self.subscription)
            and fnmatchcase(subscription.context or "", self.context)
            and self.ref in (None, subscription.ref)
        )


@dataclass(kw_only=True)
class SyncResult:
    """What one subscription's sync did (or why it failed)."""

    name: str
    ref: str
    ok: bool = True
    new: int = 0
    changed: int = 0
    deleted: int = 0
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


@dataclass(kw_only=True)
class CommandResult:
    """What one rule's command did with the items it was given."""

    rule: str
    items: int
    ok: bool
    retryable: bool = True
    note: str = ""
    #: ``note`` without what the program said itself, which may quote a message: what the
    #: rule's history keeps. ``None``: all of ``note``.
    kept: str | None = None
    #: The keys of the items it took, when it took only some; ``None``: all if ``ok``, else none.
    taken: list[str] | None = None

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass(kw_only=True)
class SyncReport:
    """Every subscription's result, every rule command's result, and unreadable records."""

    results: list[SyncResult] = field(default_factory=list)
    commands: list[CommandResult] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)
    #: Names of the subscriptions left alone because they were not due.
    not_due: list[str] = field(default_factory=list)
    #: Rules with items that wait: the rule's name, and why it did not act now.
    waiting: dict[str, str] = field(default_factory=dict)
    #: The interrupt rules that ended with this sync, each with what it says of it.
    ended: dict[str, str] = field(default_factory=dict)

    @property
    def failures(self) -> list:
        return [r for r in (*self.results, *self.commands) if not r.ok]

    @property
    def needs_operator(self) -> bool:
        """Whether something failed that retrying will not fix."""
        return bool(self.problems) or any(not f.retryable for f in self.failures)

    @property
    def ok(self) -> bool:
        return not self.failures and not self.problems


# ------------------------------------------------------------------------- stores


def default_stores(*, data_dir=None) -> dict[str, MutableMapping]:
    """Atomically written JSON records under the data root, one folder per store (see :data:`STORE_KINDS`)."""
    from correspond.stores import json_folder

    return {
        name: json_folder(kind, data_dir=data_dir) for name, kind in STORE_KINDS.items()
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


def message_key(conversation: str, message_id: str) -> str:
    """The name of a message within a copy: its conversation and its id."""
    return _quoted(f"{conversation}|{message_id}")


def _key_of(message: Message) -> str:
    return message_key(message.conversation.encoded, message.id)


def _check_name(name: str, what: str) -> str:
    if not isinstance(name, str) or not _NAME_RE.match(name):
        raise CorrespondError(
            f"a {what} name is up to 64 lower-case letters, digits, '.', '_' or '-', starting with a letter or digit; not {name!r}"
        )
    return name


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _prefixed(store: Mapping, prefix: str) -> Iterator[str]:
    for key in store:
        if isinstance(key, str) and key.startswith(prefix):
            yield key


def _get(store: Mapping, key: str, default=None):
    return store[key] if key in store else default


def _records(store: Mapping, cls, what: str) -> tuple[list, list[str]]:
    """Every record of ``store`` as ``cls``, and a problem line for each that could not be read."""
    found, problems = [], []
    for key in store:
        try:
            found.append(_from(cls, store[key]))
        except (ValueError, TypeError, KeyError) as error:
            problems.append(f"the {what} record {key!r} could not be read: {error}")
    return sorted(found, key=lambda r: r.name), problems


# --------------------------------------------------------------------------- pace


def parse_every(text: str, *, what: str = "every") -> timedelta:
    """A pace such as ``5m``, ``6h``, ``1d``: one number and a unit, a minute at least.

    >>> parse_every("15m"), parse_every("2h")
    (datetime.timedelta(seconds=900), datetime.timedelta(seconds=7200))
    >>> parse_every("10s")
    Traceback (most recent call last):
        ...
    correspond.errors.CorrespondError: every is a number and a unit (m, min, h, d, w), a minute at least, such as 15m or 6h; not '10s'
    """
    match = re.fullmatch(r"(\d{1,6})\s*([a-z]+)", str(text).strip().lower())
    pace = (
        timedelta(seconds=int(match[1]) * _EVERY_UNITS[match[2]])
        if match and match[2] in _EVERY_UNITS
        else None
    )
    if pace is None or pace < MIN_EVERY:
        raise CorrespondError(
            f"{what} is a number and a unit ({', '.join(_EVERY_UNITS)}), a minute at least, such as 15m or 6h; not {text!r}"
        )
    return pace


def default_every(*, config: Mapping[str, Any] | None = None) -> str:
    """The pace of a subscription that names none: the config's ``sync_every``, else an hour."""
    from correspond.settings import load_config

    config = load_config() if config is None else config
    text = str(config.get(SYNC_EVERY_KEY) or DEFAULT_EVERY)
    try:
        parse_every(text)
    except CorrespondError as error:
        raise CorrespondError(f"{SYNC_EVERY_KEY} in the config file: {error}") from None
    return text


def due_at(state: Mapping[str, Any], every: str) -> datetime | None:
    """When something last tried as ``state`` says is next due at this pace; ``None``: now, it was never tried."""
    try:
        last = parse_time(state.get("attempted_at") or state.get("synced_at"))
    except CorrespondError:
        last = None
    return None if last is None else last + parse_every(every)


def is_due(state: Mapping[str, Any], every: str, *, now: datetime) -> bool:
    """Whether its time has come, give or take :data:`DUE_SLACK`; a last try in the future (a clock set back) counts as due."""
    at = due_at(state, every)
    pace = parse_every(every)
    slack = min(max(DUE_SLACK, pace / 20), MAX_DUE_SLACK)
    return at is None or now >= at - slack or now < at - pace


# ------------------------------------------------------------------ subscriptions


def default_name(ref: str) -> str:
    """A subscription name made from a reference.

    >>> default_name("github:example/App#12")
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
    every: str | None = None,
    stores: Mapping[str, MutableMapping] | None = None,
    registry: Mapping[str, Any] | None = None,
) -> Subscription:
    """Follow ``ref`` (stored in its canonical form) under ``name``, asked ``every`` so often by ``sync(due=True)``.

    Subscribing again under a name changes its context, ``since`` or ``every``; a name already
    following another reference is refused (unsubscribe it first), so one copy never
    mixes two conversations. An adapter with a ``resolve(ref)`` method (WhatsApp on a Mac,
    where a chat is named by a slug) stores the stable reference it returns, so a renamed
    chat is still followed; the name given stays the default subscription name.
    """
    stores = _stores(stores)
    if every is not None:
        parse_every(every)
    canonical = ops.parse_ref(ref, registry=registry)
    name = _check_name(name or default_name(canonical.encoded), "subscription")
    typed, canonical = canonical, stable_ref(canonical, registry=registry)
    if since is not None:
        try:
            valid = parse_time(since) is not None
        except CorrespondError:
            valid = False
        if not valid:
            raise CorrespondError(
                f"since must be an ISO 8601 time, not {since!r} (a subscription stores it, so an age such as 14d, which would drift, is not taken here)"
            )
    earlier = _get(stores["subscriptions"], name) or {}
    if earlier.get("ref") not in (
        None,
        canonical.encoded,
        typed.encoded,
    ):  # the typed form: stored before the name was pinned, and now migrated
        raise CorrespondError(
            f"{name} already follows {earlier['ref']}: `correspond unsubscribe {name}` first, or choose another name"
        )
    subscription = Subscription(
        name=name,
        ref=canonical.encoded,
        context=context or "",
        since=since,
        added_at=earlier.get("added_at") or format_time(_now()),
        every=every,
    )
    stores["subscriptions"][name] = subscription.to_dict()
    if earlier and earlier["ref"] != subscription.ref and "rules" in stores:
        # pinned now: its rules follow it there
        for rule in rules(stores=stores):
            if rule.ref == earlier["ref"] and rule.subscription == name:
                moved = dataclasses.replace(rule, ref=subscription.ref)
                stores["rules"][rule.name] = moved.to_dict()
    return subscription


def subscriptions(
    *, stores: Mapping[str, MutableMapping] | None = None
) -> list[Subscription]:
    """Every subscription that can be read, by name."""
    return _records(_stores(stores)["subscriptions"], Subscription, "subscription")[0]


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
    if following:
        raise CorrespondError(
            f"{name_or_ref} is followed by several subscriptions ({', '.join(s.name for s in following)}): name one"
        )
    known = ", ".join(s.name for s in found) or "none yet: `correspond subscribe <ref>`"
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
    del stores["subscriptions"][subscription.name]
    if subscription.name in stores["state"]:
        del stores["state"][subscription.name]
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
    notify: str | None = None,
    emit: str | None = None,
    subscription: str = "*",
    since: str | None = None,
    at_most: str | None = None,
    tell: str | None = None,
    ref: str | None = None,
    own: bool = True,
    proven: bool = False,
    stores: Mapping[str, MutableMapping] | None = None,
    registry: Mapping[str, Any] | None = None,
) -> Rule:
    """Add or replace a processing rule; a ``match`` that could never match is refused.

    At most one of ``command``, ``notify`` and ``emit``: two actions on the same messages
    are two rules, so that one failing never repeats the other. ``at_most`` (``5m``, ``1d``)
    is how often it may act, and lets ``sync(due=True)`` run it; ``tell`` is where a notice of
    each run of its command or event goes. ``ref`` ties it to the subscription following that
    reference, ``own=False`` leaves your own messages out, and ``proven=True`` holds back from a command or
    event the messages whose sender is not proven.
    """
    _check_name(name, "rule")
    if not (instructions or "").strip():
        raise CorrespondError(
            "a rule needs instructions: what to extract, what to update"
        )
    if command is not None and not shlex.split(command):
        raise CorrespondError("a rule's command, when given, must not be empty")
    given = [
        k for k, v in (("command", command), ("notify", notify), ("emit", emit)) if v
    ]
    if len(given) > 1:
        raise CorrespondError(
            f"a rule acts in one way, not {' and '.join(given)}: set one rule for each"
        )
    if name.startswith(INTERRUPT_PREFIX):
        raise CorrespondError(
            f"names starting with {INTERRUPT_PREFIX!r} are those of interrupt rules (`correspond interrupt`)"
        )
    if notify:
        notify = _sendable(notify, registry=registry)
    if tell:
        if not (command or emit):
            raise CorrespondError(
                "tell says that a command ran or an event was emitted: this rule does neither"
            )
        tell = _sendable(tell, registry=registry)
    if at_most is not None:
        if not given:
            raise CorrespondError(
                "at_most is how often a rule acts: give it a command, notify or emit"
            )
        parse_every(at_most, what="at_most")
    if emit:
        reactions.check_event_type(emit)
    if since is not None:
        parse_time(since)
    match = match or "*"
    if "?" in match and not match.split("?", 1)[1]:
        raise CorrespondError(f"match {match!r} has a '?' and no condition after it")
    # a pattern naming a channel is checked like a routing binding; `*` and `*?…` match any
    problems = (
        check_binding(match, registry=registry) if ":" in match.split("?")[0] else []
    )
    if problems:
        raise CorrespondError(f"match {match!r}: " + "; ".join(problems))
    rule = Rule(
        name=name,
        instructions=instructions.strip(),
        context=context or "*",
        match=match,
        command=command or None,
        notify=notify or None,
        emit=emit or None,
        subscription=subscription or "*",
        since=since,
        at_most=at_most,
        tell=tell or None,
        ref=ref,
        own=own,
        proven=proven,
    )
    _stores(stores)["rules"][name] = rule.to_dict()
    return rule


def _sendable(ref: str, *, registry: Mapping[str, Any] | None) -> str:
    """The canonical form of a reference a notice can be sent to."""
    target = ops.parse_ref(ref, registry=registry)
    if ops.capabilities(target.channel, registry=registry).send is Support.NONE:
        raise NotSupported("send", target.channel)
    return target.encoded


def _place(encoded: str) -> tuple[str, str]:
    """A conversation whichever account reaches it: its built-in channel and its id."""
    channel, _, native_id = encoded.partition(":")
    return _base_channel(channel), native_id


def stable_ref(ref: Any, *, registry: Mapping[str, Any] | None = None) -> Any:
    """The parsed ``ref`` as a subscription stores it: pinned to a stable id where its adapter can (``resolve``)."""
    adapter = ops.get_channel(ref.channel, registry=registry)
    resolve = getattr(adapter, "resolve", None)
    return resolve(ref) if callable(resolve) else ref


def tell_target(tell: str | None) -> str | None:
    """Where a rule set by the operator tells of its runs: ``tell``, else the config's; ``none`` is an answer, silence is not."""
    if not tell:
        from correspond.settings import load_config

        tell = load_config().get(TELL_KEY)
    if not tell or not isinstance(tell, str):
        raise CorrespondError(
            f'a message will set this off with nobody watching, so say where its runs are told: tell, a reference such as macos: or ntfy: (or `{TELL_KEY} = "macos:"` at the top of the config), or {TELL_NOBODY!r} to only record them'
        )
    return None if tell.strip().lower() == TELL_NOBODY else tell


def watch(
    ref: str,
    *,
    name: str | None = None,
    instructions: str | None = None,
    match: str = "*",
    command: str | None = None,
    notify: str | None = None,
    emit: str | None = None,
    every: str | None = None,
    at_most: str = DEFAULT_AT_MOST,
    tell: str | None = None,
    own: bool = False,
    stores: Mapping[str, MutableMapping] | None = None,
    registry: Mapping[str, Any] | None = None,
) -> tuple[Subscription, Rule]:
    """Listen to ``ref`` and, for each new message that ``match``es, run a command, send a notice or emit an event.

    One subscription (the one already following ``ref``, else a new one from now on) and one
    rule on it, both named ``name``. Messages from before the call do not count. Calling it
    again with the same ``name`` replaces the rule; ``every`` sets the subscription's pace.
    It acts ``at_most`` so often: a burst is one action, not many. A command or an event needs
    ``tell``, where a notice of each run goes (default: the config's ``tell``; ``"none"``:
    nowhere, the runs are only recorded, see :func:`rule_history`). Your own messages set
    nothing off unless ``own``: a command that answers in the conversation would start itself.
    """
    if not (command or notify or emit):
        raise CorrespondError(
            "a watch needs what to do: a command, a reference to notify, or an event to emit (to only collect the messages, use subscribe and set-rule)"
        )
    told = (
        tell_target(tell)
        if command or emit or (tell or "").strip().lower() == TELL_NOBODY
        else tell
    )
    stores = _stores(stores)
    canonical = ops.parse_ref(ref, registry=registry)
    stable = stable_ref(canonical, registry=registry)
    now = format_time(_now())
    following = [
        s
        for s in subscriptions(stores=stores)
        if s.ref in (canonical.encoded, stable.encoded)
    ]
    rule_name = _check_name(name or default_name(canonical.encoded), "rule")
    for target in filter(None, (notify, told)):
        place = ops.parse_ref(target, registry=registry)
        if _place(place.encoded) in (_place(canonical.encoded), _place(stable.encoded)):
            raise CorrespondError(
                f"{place.encoded} is the conversation watched: a notice there would be news of its own"
            )
    if every is not None:
        parse_every(every)

    earlier = next((r for r in rules(stores=stores) if r.name == rule_name), None)

    def rule_on(subscription: Subscription) -> Rule:
        rule = set_rule(
            rule_name,
            instructions or f"New activity on {canonical.channel}",
            match=match,
            command=command,
            notify=notify,
            emit=emit,
            subscription=subscription.name,
            ref=subscription.ref,
            own=own,
            proven=True,
            since=now,
            at_most=at_most,
            tell=told,
            stores=stores,
            registry=registry,
        )
        does = lambda r: (r.form, r.command, r.notify, r.emit)  # noqa: E731
        if following and earlier and earlier.since and does(earlier) == does(rule):
            # the same watch with another pace or wording: what waits for it stays its own
            rule = dataclasses.replace(rule, since=earlier.since)
            stores["rules"][rule_name] = rule.to_dict()
        return rule

    if following:
        chosen = next((s for s in following if s.name == rule_name), following[0])
        rule = rule_on(chosen)
        if every is not None and every != chosen.every:
            chosen = dataclasses.replace(chosen, every=every)
            stores["subscriptions"][chosen.name] = chosen.to_dict()
        return chosen, rule
    # the subscription first: a name that already follows something else is refused there,
    # and is taken back if the rule is refused
    subscription = subscribe(
        ref, name=rule_name, since=now, every=every, stores=stores, registry=registry
    )
    try:
        return subscription, rule_on(subscription)
    except Exception:
        del stores["subscriptions"][subscription.name]
        raise


def rules(*, stores: Mapping[str, MutableMapping] | None = None) -> list[Rule]:
    """Every processing rule that can be read, by name."""
    return _records(_stores(stores)["rules"], Rule, "rule")[0]


def remove_rule(name: str, *, stores: Mapping[str, MutableMapping] | None = None) -> Rule:
    """Delete a processing rule (its pending work items stay)."""
    stores = _stores(stores)
    store = stores["rules"]
    if _check_name(name, "rule") not in store:
        raise CorrespondError(f"no rule {name!r}")
    rule = _from(Rule, store[name])
    del store[name]
    if _rule_key(name) in stores["state"]:
        del stores["state"][_rule_key(name)]
    return rule


# --------------------------------------------------------------------------- sync


def _error_kind(error: Exception) -> tuple[str, bool]:
    """The error kind, and whether a retry may fix it (an unexpected error may: report it as one)."""
    if isinstance(error, ChannelError):
        return error.kind, bool(error.retryable)
    if isinstance(error, NotSupported):
        return "not_supported", False
    if isinstance(error, CorrespondError):
        return "validation", False
    return "unexpected", True


class _OneCursor(MutableMapping):
    """A mapping holding one subscription's cursor, under whatever key ``listen`` gives it."""

    def __init__(self, cursor: str | None):
        self.key: str | None = None
        self.cursor = cursor

    def __getitem__(self, key):
        if self.cursor is None:
            raise KeyError(key)
        return self.cursor

    def __setitem__(self, key, value):
        self.key, self.cursor = key, value

    def __delitem__(self, key):
        self.cursor = None

    def __iter__(self):
        return iter([] if self.cursor is None or self.key is None else [self.key])

    def __len__(self):
        return int(self.cursor is not None and self.key is not None)


@dataclass(kw_only=True)
class _Fetched:
    messages: list[Message] = field(default_factory=list)
    deletions: list[tuple[str, str]] = field(default_factory=list)
    #: Whether a ``limit`` may have left some of it for the next sync.
    partial: bool = False
    method: str = ""
    notes: list[str] = field(default_factory=list)


def _base_channel(channel: str) -> str:
    """The built-in channel an account is of (the channel itself otherwise)."""
    from correspond.registry import info

    try:
        return info(channel).account_of or channel
    except CorrespondError:
        return channel


def _fetch(
    subscription: Subscription,
    state: dict,
    *,
    registry: Mapping[str, Any] | None,
    limit: int | None,
) -> _Fetched:
    """What to copy, and how it was fetched; moves ``state``'s cursor and backfill flag."""
    ref = ops.parse_ref(subscription.ref, registry=registry)
    adapter = ops.get_channel(ref.channel, registry=registry)
    implemented = ops.implemented(adapter)
    fetched = _Fetched()
    if "listen" in implemented and _base_channel(ref.channel) not in CONSUMING_LISTEN:
        fetched.method = "listen"
        # synced by reading so far (its channel has learnt to listen since): one last read
        # from there, or what came before the first poll's look back would be missed
        was_read = (
            state.get("backfilled")
            and not state.get("cursor")
            and state.get("method") != "listen"
            and state.get("listens") is not False
            and state.get("watermark")
        )
        if (was_read or not state.get("backfilled")) and "read" in implemented:
            since = state["watermark"] if was_read else subscription.since
            try:
                fetched.messages.extend(ops.read(ref, since=since, registry=registry))
            except (NotSupported, InvalidRef) as error:
                fetched.notes.append(f"{subscription.name}: no first read ({error})")
            except ChannelError as error:
                if error.retryable or error.kind == "auth":
                    raise  # the backlog is still owed: fail now, retry at the next sync
                fetched.notes.append(f"{subscription.name}: no first read ({error})")
        cursors = _OneCursor(state.get("cursor"))
        try:
            events = list(
                ops.listen(ref, cursors=cursors, limit=limit, registry=registry)
            )
        except NotSupported:
            if "read" not in implemented:
                raise
            # a channel that listens may still only read some of its references (GitHub's
            # notifications inbox): those are synced by read, from the watermark
            state["listens"] = False
            return _fetch_by_read(subscription, state, ref, registry=registry)
        for event in events:
            if event.kind == "message.deleted":
                payload = event.payload or {}
                message_id = (event.message.id if event.message else None) or payload.get(
                    "message_id"
                )
                conversation = (
                    event.message.conversation.encoded if event.message else None
                ) or payload.get("conversation", ref.encoded)
                if message_id:
                    fetched.deletions.append((str(conversation), str(message_id)))
            elif event.message is not None and event.kind.startswith("message."):
                fetched.messages.append(event.message)
        fetched.partial = limit is not None and len(events) >= limit
        state["cursor"] = cursors.cursor
        state["backfilled"], state["method"] = True, "listen"
        return fetched
    if "read" in implemented:
        return _fetch_by_read(subscription, state, ref, registry=registry)
    raise NotSupported(
        "read", adapter.name, alternatives=("a channel that reads or listens",)
    )


def _fetch_by_read(
    subscription: Subscription,
    state: dict,
    ref: Any,
    *,
    registry: Mapping[str, Any] | None,
) -> _Fetched:
    """What to copy, read from the newest time already copied (the watermark)."""
    fetched = _Fetched()
    fetched.method = "read"
    since = state.get("watermark") or subscription.since
    fetched.messages = ops.read(ref, since=since, registry=registry)
    state["backfilled"] = True
    return fetched


def _latest(message: Message) -> datetime:
    return max(t for t in (message.sent_at, message.edited_at) if t is not None)


# ------------------------------------------------------------ de-identification


def configured_deidentify(
    *, config: Mapping[str, Any] | None = None
) -> Callable[..., list[str]] | None:
    """The de-identifier the config file names (``deidentify = "module:attr"``), or ``None``.

    It is called as ``deidentify(texts, project=<deidentify_project>, learn=...)`` on a
    list of texts and returns them de-identified, in order, or raises (then nothing is
    stored). The same text gives the same surrogates every time, so a copy compares equal
    from one sync to the next and a search query can be de-identified to match.
    """
    from correspond.settings import load_config

    config = load_config() if config is None else config
    reference = config.get(DEIDENTIFY_KEY)
    if not reference:
        return None
    project = str(config.get(DEIDENTIFY_PROJECT_KEY) or DEFAULT_DEIDENTIFY_PROJECT)
    try:
        from correspond.registry import load_factory

        function = load_factory(str(reference))
    except (ImportError, AttributeError, ValueError) as error:
        raise CorrespondError(
            f"{DEIDENTIFY_KEY} = {reference!r} in the config file does not load ({error}); nothing is synced until it does"
        ) from None
    return functools.partial(function, project=project)


def _deidentifier(deidentify: Any) -> Callable[..., list[str]] | None:
    return configured_deidentify() if deidentify == CONFIGURED else deidentify


def _text_slots(record: dict) -> list[tuple[Any, Any]]:
    """Where a stored record holds text that may name people, as ``(holder, key)``: what is
    de-identified. A Drive file's path is such a text, whole and part by part."""
    places: list[tuple[Any, Iterable]] = [(record, ("text", "body"))]
    native, author = record.get("native"), record.get("author")
    if isinstance(native, dict):
        places.append((native, ("title", "subject", "chat_name")))
        parts = native.get("path_parts")
        if isinstance(parts, list):
            places += [(native, ("path",)), (parts, range(len(parts)))]
    if isinstance(author, dict):
        places.append((author, ("handle", "display_name", "address")))
    attachments = record.get("attachments") or ()
    places += [(a, ("name",)) for a in attachments if isinstance(a, dict)]
    return [
        (holder, key)
        for holder, keys in places
        for key in keys
        if (isinstance(holder, list) or key in holder)
        and isinstance(holder[key], str)
        and holder[key]
    ]


#: Letters and a symbol that are drawn as nothing: the Hangul fillers and the empty Braille cell.
_DRAWN_EMPTY = frozenset("\u115f\u1160\u3164\uffa0\u2800\ufffc")


def _is_blank(text: str | None) -> bool:
    """Whether a reader sees nothing: white space, invisible characters and combining marks alone."""
    from unicodedata import category

    return all(
        c.isspace()
        or not c.isprintable()
        or c in _DRAWN_EMPTY
        or category(c).startswith("M")
        for c in text or ""
    )


def _words_of(html: str) -> str:
    """The words of an HTML form, ``""`` when it has none. Were its reader ever to raise,
    everything outside the tags counts: no message stops a sync."""
    from html import unescape

    from correspond.markup import LONG_NUMBER_RE, html_words

    try:
        return html_words(html)
    except Exception:
        html = LONG_NUMBER_RE.sub("\ufffd", html)
        return " ".join(unescape(re.sub(r"<[^<>]*>", " ", html)).split())


def _replace_texts(
    slots: list[tuple[Any, Any]], deidentify: Callable[..., list[str]]
) -> None:
    """De-identify the texts at ``slots`` (``(holder, key)``), in one batch and in place."""
    if not slots:
        return
    texts = deidentify([holder[key] for holder, key in slots], learn=True)
    if not isinstance(texts, list) or len(texts) != len(slots):
        raise CorrespondError(
            f"the de-identifier returned {len(texts) if isinstance(texts, list) else type(texts).__name__} texts for {len(slots)}"
        )
    for (holder, key), text in zip(slots, texts):
        holder[key] = text


def _deidentified(records: list[dict], deidentify: Callable[..., list[str]]) -> None:
    """De-identify the text of ``records`` in place, in one batch, and leave out ``native.html``,
    the second form of a message that has its text: where that text is blank, the words of
    the HTML form are the text. A body that is HTML is kept as its words, not its markup."""
    second_forms = [
        (record, record["native"])
        for record in records
        if isinstance(record.get("native"), dict) and "html" in record["native"]
    ]
    for record, native in second_forms:
        if isinstance(native["html"], str) and _is_blank(record.get("text")):
            record["text"] = _words_of(native["html"])
    for record in records:
        if record.get("body_format") == "html" and isinstance(record.get("body"), str):
            record.update(body=_words_of(record["body"]), body_format="plain")
    _replace_texts([slot for r in records for slot in _text_slots(r)], deidentify)
    for _, native in second_forms:
        del native["html"]


#: The field of a stored record that names the de-identifier that wrote it.
DEIDENTIFIED_BY = "deidentified_by"


def _deidentify_tag(deidentify: Callable[..., Any] | None) -> str:
    """Names the de-identifier, so switching it on rewrites the copies kept in the original (:func:`_rewrite_copies`), and a message read again is written by the one in force."""
    if deidentify is None:
        return ""
    function = getattr(deidentify, "func", deidentify)
    keywords = sorted((getattr(deidentify, "keywords", None) or {}).items())
    version = getattr(deidentify, "version", None) or getattr(function, "version", "")
    return f"{getattr(function, '__module__', '')}:{getattr(function, '__qualname__', type(function).__name__)}:{version}:{keywords}"


def _rewrite_copies(
    subscription: Subscription,
    stores: Mapping[str, MutableMapping],
    deidentify: Callable[..., list[str]],
    tag: str,
    state: dict,
) -> None:
    """De-identify what this subscription holds in the original: copies and pending items.

    Each record names the de-identifier that wrote it (``deidentified_by``); a record
    without one holds the original and is rewritten, and a record another de-identifier
    already rewrote is left as it is (its originals are gone, and a second pass over
    surrogates would garble them). The subscription's state remembers the last
    de-identifier that went over everything, so a sync with nothing to do reads no copy.
    """
    if state.get("deidentified_by", "") == tag:
        return
    for store, prefix, inner in (
        (stores["copies"], f"{subscription.name}/", None),
        (stores["queue"], "", "message"),
    ):
        keys = [
            k
            for k in _prefixed(store, prefix)
            if inner is None or k.split("/", 2)[1:2] == [subscription.name]
        ]
        records = []
        for key in keys:
            try:
                record = store[key]
            except ValueError:
                continue
            message = record[inner] if inner else record
            if not message.get(DEIDENTIFIED_BY):
                records.append((key, record, message))
        _deidentified([m for _, _, m in records], deidentify)
        for key, record, message in records:
            message[DEIDENTIFIED_BY] = tag
            store[key] = record  # each record carries its tag: a pass cut short resumes
    state["deidentified_by"] = tag


#: How many records :func:`rewrite_copies` holds and writes at a time: stopped, it goes on from there.
REWRITE_BATCH = 200


def _kept_by_older(message: Any) -> list[str]:
    """The ``native`` fields a de-identified message still has as they came, which an earlier version kept: ``html``, and the ``path`` of a Drive file, whose text is that path de-identified.

    A path that reads as the text holds nothing the text does not, so it is left; and a
    message no de-identifier wrote is :func:`sync`'s to rewrite.
    """
    if not isinstance(message, Mapping) or not message.get(DEIDENTIFIED_BY):
        return []
    native = message.get("native")
    if not isinstance(native, Mapping):
        return []
    path, parts = native.get("path"), native.get("path_parts")
    in_clear = (
        "google_native" in native  # Drive's, by whatever name its account has
        and isinstance(path, str)
        and isinstance(parts, list)
        and path != message.get("text")
        and path == "/".join(map(str, parts))
    )
    return ["html"] * ("html" in native) + ["path"] * in_clear


def _rewrite_older(
    messages: list[tuple[dict, list[str]]], deidentify: Callable[..., list[str]]
) -> None:
    """De-identify in place the fields :func:`_kept_by_older` names, and nothing else: a second pass over surrogates would garble them."""
    slots: list[tuple[Any, Any]] = []
    for message, fields in messages:
        native = message["native"]
        if "html" in fields:
            html = native.pop("html")
            if isinstance(html, str) and _is_blank(message.get("text")):
                message["text"] = _words_of(html)
                slots.append((message, "text"))
        if "path" in fields:
            native["path"] = message["text"]
            parts = native["path_parts"]
            slots += [(parts, n) for n, part in enumerate(parts) if isinstance(part, str)]
    _replace_texts([(holder, key) for holder, key in slots if holder[key]], deidentify)


def rewrite_copies(
    *,
    write: bool = False,
    stores: Mapping[str, MutableMapping] | None = None,
    deidentify: Callable[..., list[str]] | None | str = CONFIGURED,
) -> dict:
    """De-identify what versions up to 0.0.123 left as it came in the copies and the work items they de-identified: a message's HTML form (``native.html``) and a Drive file's path.

    The result is what :func:`sync` stores today, without waiting for the message to change:
    the HTML form is left out (its words, de-identified, are the text where that is blank),
    the path is the text, and its parts are de-identified. A body that is HTML, which versions
    up to 0.0.126 de-identified with its markup, stays as it is until its message changes: a
    name that a tag cuts cannot be told from the surrogates beside it. ``html_bodies`` counts
    those. Without ``write`` it only counts, and calls no de-identifier.
    ``{"written", "copies", "work_items", "fields", "html_bodies", "unreadable"}``: how many
    records, how many hold each field, and the keys that could not be read.
    Records are written a batch at a time, each whole, so a run cut short is run again. One
    that was settled, removed or written again since it was read is left alone. The caller
    serialises it with :func:`sync`.
    """
    stores = _stores(stores)
    deidentify = _deidentifier(deidentify) if write else None
    if write and deidentify is None:
        raise CorrespondError(
            f"no de-identifier is configured ({DEIDENTIFY_KEY} in the config file): nothing was rewritten"
        )
    counts, fields, html_bodies, unreadable = Counter(), Counter(), 0, []
    for name, inner in (("copies", None), ("queue", "message")):
        store, keys = stores[name], list(stores[name])
        for start in range(0, len(keys), REWRITE_BATCH):
            found = []
            for key in keys[start : start + REWRITE_BATCH]:
                try:
                    as_read = store[key]
                    record = deepcopy(as_read)
                    message = record[inner] if inner else record
                except (KeyError, ValueError, TypeError):
                    unreadable.append(f"{name}/{key}")
                    continue
                if isinstance(message, Mapping) and message.get(DEIDENTIFIED_BY):
                    html_bodies += message.get("body_format") == "html"
                if kept := _kept_by_older(message):
                    found.append((key, record, message, kept, as_read))
            if write:
                try:
                    _rewrite_older([(m, kept) for _, _, m, kept, _ in found], deidentify)
                except Exception as error:
                    done = counts["copies"] + counts["queue"]
                    raise CorrespondError(
                        f"the de-identifier failed ({type(error).__name__}: {error}); {done} records are rewritten, and another run does the rest"
                    ) from error
            for key, record, _, kept, as_read in found:
                if write:
                    # ``done`` and ``unsubscribe`` wait for no lock: never bring back what they removed
                    try:
                        if store[key] != as_read:
                            continue
                    except (KeyError, ValueError):
                        continue
                    store[key] = record
                counts[name] += 1
                fields.update(kept)
    return {
        "written": write,
        "copies": counts["copies"],
        "work_items": counts["queue"],
        "fields": dict(sorted(fields.items())),
        "html_bodies": html_bodies,
        "unreadable": unreadable,
    }


def _digest(record: Mapping[str, Any], tag: str = "") -> str:
    """Of the original message and the de-identifier: equal means nothing to redo."""
    return hashlib.sha256(
        (tag + json.dumps(record, sort_keys=True, default=str)).encode("utf-8")
    ).hexdigest()


def _content(record: Mapping[str, Any]) -> tuple:
    """What makes a message worth processing again when it changes (not labels, state,
    signed URLs, or ``edited_at`` alone: an edit changes the words, and a channel that can
    only say when it saw an edit gives another time on every replay, #161)."""
    return (
        record.get("text"),
        record.get("body"),
        tuple(
            (a.get("name"), a.get("size"), a.get("media_type"))
            for a in record.get("attachments") or ()
        ),
    )


def _same_content(one: Mapping[str, Any], other: Mapping[str, Any]) -> bool:
    """Whether two states of a message say the same: :func:`_content`, and the ``native``
    ``version`` where both have one (an edited Google Doc keeps its name and has no size)."""
    versions = [(r.get("native") or {}).get("version") for r in (one, other)]
    return _content(one) == _content(other) and (
        None in versions or versions[0] == versions[1]
    )


def _body_words(record: Mapping[str, Any]) -> str | None:
    """The body, as its words where it is HTML."""
    body = record.get("body")
    is_markup = record.get("body_format") == "html" and isinstance(body, str)
    return _words_of(body) if is_markup else body


def _comparable(
    earlier: Mapping[str, Any] | None, record: Mapping[str, Any], message: Any
) -> Mapping[str, Any] | None:
    """``earlier`` as it would be stored now. A copy of an earlier release can have a blank
    text beside the HTML form that now gives the text: the same HTML is the same message.
    One of the two can have the markup of an HTML body where the other has its words."""
    if earlier and (earlier.get("body_format") == "html") != (
        record.get("body_format") == "html"
    ):
        # an earlier release de-identified the markup, where a tag can split a name
        same_text = (
            earlier.get("body_format") == "html"
            and earlier.get(DEIDENTIFIED_BY)
            and earlier.get("text") == record.get("text")
        )
        if same_text or _body_words(earlier) == _body_words(record):
            earlier = {**earlier, "body": record.get("body")}
    html = ((earlier or {}).get("native") or {}).get("html")
    blank = _is_blank(message.text) and _is_blank((earlier or {}).get("text"))
    if html and blank and message.native.get("html") == html:
        return {**earlier, "text": record.get("text")}
    return earlier


def _is_back(earlier: Mapping[str, Any] | None, record: Mapping[str, Any]) -> bool:
    """Whether what was reported deleted is listed again: a Drive file restored from the bin.

    Only where a read lists what is there now (its messages have a ``version``): elsewhere an
    old message can be read once more after its deletion.
    """
    return bool(((earlier or {}).get("native") or {}).get("deleted")) and "version" in (
        record.get("native") or {}
    )


def sync(
    names: Iterable[str] | None = None,
    *,
    due: bool = False,
    process: bool = True,
    limit: int | None = None,
    stores: Mapping[str, MutableMapping] | None = None,
    registry: Mapping[str, Any] | None = None,
    run: Callable[..., Any] = subprocess.run,
    deidentify: Callable[..., list[str]] | None | str = CONFIGURED,
    actions: Mapping[str, Callable[..., CommandResult]] | None = None,
    now: datetime | None = None,
) -> SyncReport:
    """Bring the local copy of every subscription (or those named) up to date; idempotent.

    A subscription that fails is reported in its result (``ok`` false, ``error_kind``,
    ``retryable``) and the others still sync. Every new or changed message a rule matches
    is queued; with ``process``, each rule that acts is then given its pending items:
    ``actions`` maps ``command``, ``notify`` and ``emit`` to what carries them out (default
    :func:`correspond.reactions.default_actions`, whose processes ``run`` starts:
    ``subprocess.run`` by default). With ``due``, only the subscriptions whose pace says so
    are fetched (:func:`parse_every`), and only rules with an ``at_most`` act; a failed fetch or action waits for its next time too. ``limit`` caps the events
    one listen takes. The caller serialises runs over the same stores. The fetches share
    one run (:func:`ops.one_run`: one copy of a local store, #159), which ends before any
    rule's command runs, so no command finds that copy.

    ``deidentify`` (default: what the config file names, else nothing) rewrites the text
    of each new or changed message before it is stored, so the copies, the queue and
    what a rule's command receives never hold the original; rules match the original.
    """
    stores = _stores(stores)
    deidentify = _deidentifier(deidentify)
    report = SyncReport()
    found, report.problems = _records(
        stores["subscriptions"], Subscription, "subscription"
    )
    chosen = found if not names else [find(n, stores=stores) for n in names]
    now, began = now or _now(), time.monotonic()
    if due:
        chosen, report.not_due = _due(chosen, stores["state"], now, report.problems)
    active_rules, rule_problems = _records(stores["rules"], Rule, "rule")
    from correspond import interrupts  # they are rules: it imports this module

    interrupting, interrupt_problems = interrupts.stored(stores)
    active_rules += interrupting
    report.problems += rule_problems + interrupt_problems
    with (
        ops.one_run()
    ):  # one copy of a local store for every fetch, gone before commands run
        for subscription in chosen:
            result = SyncResult(name=subscription.name, ref=subscription.ref)
            try:
                state = dict(_get(stores["state"], subscription.name) or {})
            except ValueError as error:  # an unreadable state: start it again
                state = {}
                result.notes.append(
                    f"{subscription.name}: its sync state was reset ({error})"
                )
            # written first: a source that hangs until the run is stopped is then not the
            # first one asked again, for ever, before all the others
            stores["state"][subscription.name] = {
                **state,
                "attempted_at": format_time(now),
            }
            try:
                if deidentify is not None:
                    _rewrite_copies(
                        subscription,
                        stores,
                        deidentify,
                        _deidentify_tag(deidentify),
                        state,
                    )
                else:  # what is stored now is original: switching it on again rewrites it
                    state["deidentified_by"] = ""
                if "caught_up_at" not in state:  # of an older version, or none yet
                    state["caught_up_at"] = (
                        state.get("synced_at") if state.get("backfilled") else None
                    )
                caught_up_at, asked_at = state["caught_up_at"], format_time(_now())
                fetched = _fetch(subscription, state, registry=registry, limit=limit)
                result.method = fetched.method
                result.notes += fetched.notes
                _store(
                    subscription,
                    fetched,
                    result,
                    state,
                    stores,
                    active_rules,
                    deidentify,
                    caught_up_at=caught_up_at,
                )
                if not fetched.partial:
                    state["caught_up_at"] = asked_at
            except (
                Exception
            ) as error:  # one subscription's failure never stops the others
                result.ok, result.error = False, str(error) or type(error).__name__
                result.error_kind, result.retryable = _error_kind(error)
                try:
                    failed = dict(_get(stores["state"], subscription.name) or {})
                except ValueError:
                    failed = {}
                stores["state"][subscription.name] = {
                    **failed,
                    "last_error": result.error,
                    "attempted_at": format_time(now),
                }
                report.results.append(result)
                continue
            state.update(
                synced_at=format_time(_now()),
                attempted_at=format_time(now),
                last_error=None,
            )
            stores["state"][subscription.name] = state
            report.results.append(result)
    if process:
        report.commands = _act(
            active_rules,
            stores,
            reactions.default_actions(run=run, registry=registry)
            if actions is None
            else actions,
            due=due,
            clock=lambda: now + timedelta(seconds=time.monotonic() - began),
            report=report,
        )
        report.ended = interrupts.retire(stores, now=now)
    return report


def _due(
    chosen: list[Subscription],
    states: Mapping[str, Any],
    now: datetime,
    problems: list[str],
) -> tuple[list[Subscription], list[str]]:
    """The subscriptions whose time has come, the longest untried first, and the names of the others."""
    fallback, due, waiting = None, [], []
    for subscription in chosen:
        try:
            state = _get(states, subscription.name) or {}
        except ValueError:  # an unreadable state: the sync resets it
            state = {}
        if not subscription.every and fallback is None:
            fallback = default_every()
        try:
            ready = is_due(state, subscription.every or fallback, now=now)
        except CorrespondError as error:  # a stored pace nobody can read
            problems.append(f"subscription {subscription.name}: {error}")
            continue
        if ready:
            due.append(
                (str(state.get("attempted_at") or ""), subscription.name, subscription)
            )
        else:
            waiting.append(subscription.name)
    return [
        subscription for _, _, subscription in sorted(due, key=lambda d: d[:2])
    ], waiting


def _store(
    subscription: Subscription,
    fetched: _Fetched,
    result: SyncResult,
    state: dict,
    stores: Mapping[str, MutableMapping],
    active_rules: list[Rule],
    deidentify: Callable[..., list[str]] | None = None,
    *,
    caught_up_at: str | None = None,
) -> None:
    left_out: Counter[str] = Counter()
    copies, queue = stores["copies"], stores["queue"]
    seen: set[str] = set()
    count = int(state.get("count") or 0)
    changed = []
    restored: dict[
        str, str
    ] = {}  # key -> the digest of the original with its edit time back
    tag = _deidentify_tag(deidentify)
    placeholders: set[str] = set()
    live = {  # this batch's messages not reported deleted: a deletion of one of them is one
        f"{subscription.name}/{_key_of(m)}"
        for m in fetched.messages
        if not ((m.native or {}).get("revoked") or (m.native or {}).get("deleted"))
    }
    for message in fetched.messages:
        key = f"{subscription.name}/{_key_of(message)}"
        native = message.native or {}
        if native.get("revoked") or native.get("deleted"):
            if native.get("revoked") or key in live or _get(copies, key) is not None:
                # a message its channel reports as deleted (a WhatsApp row revoked for
                # everyone, read by a backfill): a deletion, never an empty copy that
                # replaces the kept words or a new item queued for the rules (#161)
                fetched.deletions.append((message.conversation.encoded, message.id))
                continue
            # a deletion that names no stored message (a WhatsApp export's "This
            # message was deleted." row, whose id is its own): kept as a placeholder,
            # shown with include_deleted, never queued for the rules (#167)
            placeholders.add(key)
        if key in seen:
            continue
        seen.add(key)
        result.seen += 1
        # as the store will give it back, so an unchanged message compares equal
        # (half a character, which no file can hold, becomes a "?")
        text = json.dumps(message.to_dict(), default=str, ensure_ascii=False)
        record = json.loads(text.encode("utf-8", "replace"))
        earlier = _get(copies, key)
        # a re-read that no longer says it was edited (a cursor read back a day emits it as
        # created): decided once the words are de-identified, below (#167, #169)
        unedited = (
            earlier is not None
            and not record.get("edited_at")
            and earlier.get("edited_at")
        )
        # the digest of the original with its edit time back, taken before the record
        # carries a digest of its own, so a restored copy matches on the next re-read (#178)
        with_edit = (
            _digest({**record, "edited_at": earlier["edited_at"]}, tag)
            if unedited
            else None
        )
        if unedited and with_edit == earlier.get("digest"):
            record["edited_at"] = earlier[
                "edited_at"
            ]  # nothing else moved: unchanged, no new pass
            unedited = False
        record["digest"] = _digest(record, tag)
        back = _is_back(earlier, record)
        if earlier is not None and earlier.get("digest") == record["digest"] and not back:
            continue
        changed.append((key, message, record, earlier))
        if unedited:
            restored[key] = with_edit
    if deidentify is not None:
        _deidentified([record for _, _, record, _ in changed], deidentify)
        for _, _, record, _ in changed:
            record[DEIDENTIFIED_BY] = tag
    for key, message, record, earlier in changed:
        earlier = _comparable(earlier, record, message)
        # the same words keep the edit time seen, whatever else (labels, native fields, the
        # de-identifier) moved: the content is compared after de-identifying, as stored
        if key in restored and _same_content(earlier, record):
            record["edited_at"] = earlier["edited_at"]
            record["digest"] = restored[key]
    for key, message, record, earlier in changed:
        if earlier == record:
            continue
        fresh = (
            earlier is None
            or not _same_content(_comparable(earlier, record, message), record)
            or _is_back(earlier, record)
        )
        if fresh and key not in placeholders:  # queued before the copy is written
            for rule in active_rules:
                # the original message, before it is de-identified
                if rule.applies(subscription, message, caught_up_at=caught_up_at):
                    if rule.predates(message, caught_up_at=caught_up_at):
                        left_out[rule.name] += 1
                        continue
                    queue[f"{rule.name}/{subscription.name}/{_key_of(message)}"] = {
                        "rule": rule.name,
                        "form": rule.form,
                        "subscription": subscription.name,
                        "context": subscription.context,
                        "queued_at": format_time(_now()),
                        "message": record,
                    }
                    result.queued += 1
        if earlier is None:
            result.new += 1
            count += 1
        elif fresh:
            result.changed += 1
        copies[key] = record
        latest = format_time(_latest(message))
        if not state.get("watermark") or parse_time(latest) > parse_time(
            state["watermark"]
        ):
            state["watermark"] = latest
    for conversation, message_id in fetched.deletions:
        key = f"{subscription.name}/{message_key(conversation, message_id)}"
        record = _get(copies, key)
        if record is not None and not (record.get("native") or {}).get("deleted"):
            native = {**(record.get("native") or {}), "deleted": True}
            copies[key] = {**record, "native": native, "deleted_at": format_time(_now())}
            result.deleted += 1
    result.notes += [
        f"rule {name}: {n} message(s) dated before it was set were left out"
        for name, n in sorted(left_out.items())
    ]
    state["count"] = count
    result.total = count


# extraction candidate: the work queue and its actions (pending/done, JSON on stdin)
# could serve another package (the scheduling package, liaise) once a second consumer asks.
def _act(
    active_rules: list[Rule],
    stores: Mapping[str, MutableMapping],
    actions: Mapping[str, Callable[..., Any]],
    *,
    due: bool,
    clock: Callable[[], datetime],
    report: SyncReport,
) -> list[CommandResult]:
    """Hand each acting rule its pending items, at its own pace; what an action took leaves the queue."""
    outcomes, waiting = [], report.waiting
    for rule in active_rules:
        kind, now = rule.action, clock()
        if kind is None or rule.withdrawn(stores):
            continue
        queued = pending(rule.name, stores=stores)
        items = [i for i in queued if _still_for(rule, i)]
        past = _acted(rule.name, stores)
        if past.get("tell_to") != rule.tell:  # another address: its tries start again
            past = {**past, "tell_to": rule.tell, "tell_tries": 0}
        if len(items) < len(queued):
            waiting[rule.name] = (
                f"{len(queued) - len(items)} item(s) are held: their sender is not proven, they are your own, or they were queued for an earlier rule of this name (`correspond pending {rule.name}` shows them, `correspond done {rule.name} --keys ...` settles them)"
            )
        owes = rule.tell and past.get("untold")
        if owes and past.get("tell_tries", 0) >= MAX_TELL_TRIES:
            owes = None  # it goes with the rule's next run, no longer by itself
            waiting.setdefault(
                rule.name,
                f"a notice of its runs could not be sent to {rule.tell}: `correspond rules` has the runs",
            )
        if not items and not owes:
            continue
        if due and not rule.at_most:
            waiting[rule.name] = (
                f"{len(items)} item(s) wait for a sync without --due (the rule has no at_most)"
            )
            continue
        try:
            ready = not rule.at_most or is_due(past, rule.at_most, now=now)
        except CorrespondError as error:  # a stored pace nobody can read
            report.problems.append(f"rule {rule.name}: {error}")
            continue
        if not ready:
            waiting[rule.name] = (
                f"{len(items)} item(s) wait: it acts at most every {rule.at_most}"
            )
            continue
        # written first, so that a run that dies halfway is not started again at every sync
        past = {**past, "attempted_at": format_time(now)}
        stores["state"][_rule_key(rule.name)] = past
        if not items:  # only a notice that could not be sent
            outcomes += _tell(rule, [], None, past, actions, stores)
            continue
        try:
            acting, chosen = rule.screen(items, past)
            kept = {i["key"] for i in chosen}
            aside = {i["key"]: i.get("queued_at") for i in items if i["key"] not in kept}
            if aside:
                done(rule.name, list(aside), expected=aside, stores=stores)
            items = chosen
            if not items:
                stores["state"][_rule_key(rule.name)] = past
                continue
            outcome = actions[kind](acting, items)
        except Exception as error:  # noqa: BLE001 - one rule's failure never stops the others
            retryable = _error_kind(error)[1]
            outcome = CommandResult(
                rule=rule.name,
                items=len(items),
                ok=False,
                retryable=retryable,
                note=f"its {kind} failed ({type(error).__name__}: {error})",
            )
        given = {i["key"]: i.get("queued_at") for i in items}
        if not outcome.ok:
            given = {k: given[k] for k in outcome.taken or () if k in given}
            outcome.note += f"; {len(items) - len(given)} item(s) stay pending"
        if given:
            done(rule.name, list(given), expected=given, stores=stores)
        history = past.get("history") or []
        # a failure that repeats is told once; every run that worked is told
        news = outcome.ok or not history or bool(history[-1].get("ok"))
        note = outcome.note if outcome.kept is None else outcome.kept
        entry = {"at": format_time(now), "action": kind, "items": len(items),
                 "ok": outcome.ok, "note": note}  # fmt: skip
        past["history"] = [*history, entry][-HISTORY_LENGTH:]
        stores["state"][_rule_key(rule.name)] = past
        outcomes.append(outcome)
        outcomes += _tell(rule, items if news else [], outcome.ok, past, actions, stores)
    return outcomes


def _still_for(rule: Rule, item: Mapping[str, Any]) -> bool:
    """Whether a queued item may be handed to ``rule`` as it is now (an item of an older correspond names no form)."""
    message = item.get("message") or {}
    if rule.since and item.get("queued_at"):
        if parse_time(item["queued_at"]) < parse_time(rule.since):
            return False  # queued before the rule was set
    if not rule.own and (message.get("author") or {}).get("is_self"):
        return False
    grade = (message.get("authenticity") or {}).get("grade")
    return item.get("form") in (None, rule.form) and rule.trusts(str(grade))


def _tell(
    rule: Rule,
    items: list[dict],
    ok: bool | None,
    past: dict,
    actions: Mapping[str, Callable[..., Any]],
    stores: Mapping[str, MutableMapping],
) -> list[CommandResult]:
    """Send the notice that ``rule`` acted on ``items``, with those that could not be sent before.

    A notice that fails never undoes the run: it is a failure of its own, kept in ``untold``
    (the channels only) and sent with the rule's next one, or alone once its pace allows.
    """
    if not rule.tell or "tell" not in actions:
        return []
    owed = [*(past.get("untold") or [])]
    if items:
        channels = Counter(reactions.channel_of(i) for i in items)
        owed.append({"ok": bool(ok), "channels": dict(channels)})
    if not owed:
        return []
    try:
        outcome = actions["tell"](rule, owed)
    except Exception as error:  # noqa: BLE001 - as for the actions
        outcome = CommandResult(
            rule=rule.name,
            items=0,
            ok=False,
            retryable=_error_kind(error)[1],
            note=f"its notice was not sent ({type(error).__name__}: {error})",
        )
    past["untold"] = [] if outcome.ok else owed[-HISTORY_LENGTH:]
    if outcome.ok:
        past["tell_tries"] = 0
    else:
        tried = past.get("tell_tries", 0) + 1
        past["tell_tries"] = tried if outcome.retryable else MAX_TELL_TRIES
    if items and past.get("history"):
        past["history"][-1]["told"] = outcome.ok
    stores["state"][_rule_key(rule.name)] = past
    return [outcome]


def _rule_key(name: str) -> str:
    """Where a rule's runs are kept in ``state``: no subscription can have this name."""
    return f"_rule.{name}"


def _acted(name: str, stores: Mapping[str, MutableMapping]) -> dict:
    try:
        return dict(_get(stores["state"], _rule_key(name)) or {})
    except (ValueError, TypeError):  # unreadable: start again
        return {}


def rule_history(
    name: str, *, stores: Mapping[str, MutableMapping] | None = None
) -> list[dict]:
    """The latest runs of a rule, oldest first: when, how many messages, whether it worked and what it said."""
    return list(_acted(name, _stores(stores)).get("history") or [])


# --------------------------------------------------------------- the local copies


def searchable_text(record: Mapping[str, Any]) -> str:
    """The text a search looks in: the message, its title or subject, its author's names."""
    native = record.get("native") or {}
    author = record.get("author") or {}
    parts = (
        record.get("text"),
        native.get("title"),
        native.get("subject"),
        author.get("handle"),
        author.get("display_name"),
        author.get("address"),
    )
    return " ".join(str(x) for x in parts if x)


def search(
    query: str = "",
    *,
    name: str | None = None,
    since: str | None = None,
    limit: int | None = 20,
    stores: Mapping[str, MutableMapping] | None = None,
    deidentify: Callable[..., list[str]] | None | str = CONFIGURED,
) -> list[dict]:
    """Messages of the local copies whose text, title or author has every word of ``query``; newest first.

    An empty query lists the newest messages. ``name`` keeps one subscription's copy;
    ``since`` keeps messages sent or edited at or after that time. With a de-identifier
    (see :func:`sync`) the query is de-identified the same way first, learning nothing,
    so a name finds the messages that hold its surrogate. Each result carries its
    ``subscription`` and that subscription's ``context``.
    """
    # seam candidate: a semantic index (ir over ef/vd) behind search=, when one is wanted
    stores = _stores(stores)
    copies = stores["copies"]
    prefix = f"{find(name, stores=stores).name}/" if name else ""
    deidentify = _deidentifier(deidentify)
    if deidentify is not None and query.strip():
        query = deidentify([query], learn=False)[0]
    contexts = {
        s.name: s.context
        for s in _records(stores["subscriptions"], Subscription, "subscription")[0]
    }
    words = [w.casefold() for w in query.split()]
    after = parse_since(since)
    found: list[dict] = []
    for key, record in _copy_records(copies, prefix):
        when = parse_time(record.get("edited_at") or record.get("sent_at"))
        if after is not None and when is not None and when < after:
            continue
        haystack = searchable_text(record).casefold()
        if all(w in haystack for w in words):
            owner = key.split("/", 1)[0]
            found.append(
                {**record, "subscription": owner, "context": contexts.get(owner)}
            )
    found.sort(key=lambda r: r.get("sent_at") or "", reverse=True)
    return found[:limit] if limit else found


def _copy_records(copies: Mapping, prefix: str) -> Iterator[tuple[str, dict]]:
    """``(key, record)`` of every readable copy under ``prefix``; one that cannot be read is skipped."""
    for key in _prefixed(copies, prefix):
        try:
            yield key, copies[key]
        except ValueError:
            continue


def _is_deleted(record: Mapping[str, Any]) -> bool:
    return bool((record.get("native") or {}).get("deleted"))


def _subscription_records(
    name: str,
    stores: Mapping[str, MutableMapping],
    *,
    conversation: str | None,
    include_deleted: bool,
) -> list[dict]:
    """The copied records of subscription ``name`` (with ``subscription`` and ``context`` added), one conversation if asked, deleted ones only if asked."""
    subscription = find(name, stores=stores)
    return [
        {**record, "subscription": subscription.name, "context": subscription.context}
        for _, record in _copy_records(stores["copies"], f"{subscription.name}/")
        if (conversation is None or _encoded(record.get("conversation")) == conversation)
        and (include_deleted or not _is_deleted(record))
    ]


def _encoded(conversation: Mapping[str, Any] | None) -> str:
    conversation = conversation or {}
    return f"{conversation.get('channel')}:{conversation.get('id')}"


def _by_time(records: list[dict]) -> list[dict]:
    """Oldest first (``sent_at`` is stored in one form, UTC with a ``Z``, so its text sorts as time)."""
    return sorted(records, key=lambda r: (r.get("sent_at") or "", str(r.get("id"))))


#: Conversations that are one thread in themselves: every message in one belongs to it.
WHOLE_CONVERSATION_KINDS = frozenset({"issue", "pull_request"})
#: The most minutes a ``window`` may reach either side of its time (about two years).
MAX_WINDOW_MINUTES = 1_000_000


def thread(
    name: str,
    message_id: str,
    *,
    conversation: str | None = None,
    include_deleted: bool = False,
    stores: Mapping[str, MutableMapping] | None = None,
) -> list[dict]:
    """A message and the rest of its thread, from the local copy of subscription ``name`` (nothing is contacted); oldest first.

    On a GitHub issue or pull request every message of the conversation is in the one
    thread. Elsewhere the thread is every copied message of the same conversation with the
    same root: a message's root is its ``thread_root``, else the top of its ``reply_to``
    chain (the lowest id of a cycle), else itself. Only what the copy holds is returned, so
    a root or reply that was never synced is missing, and a thread that crosses
    conversations (an email thread with several correspondents, each its own
    conversation) is only the part in this message's conversation. A message id can repeat
    across the conversations one subscription follows (a whole workspace): then give
    ``conversation`` (``slack:C0DEV``). Deleted messages are left out unless
    ``include_deleted``. Raises :class:`~correspond.errors.CorrespondError` when the copy
    has no such message, or more than one conversation has it.
    """
    stores = _stores(stores)
    records = _subscription_records(
        name, stores, conversation=conversation, include_deleted=include_deleted
    )
    wanted = [r for r in records if str(r.get("id")) == str(message_id)]
    places = sorted({_encoded(r.get("conversation")) for r in wanted})
    if not wanted:
        raise CorrespondError(
            f"the copy of {name!r} holds no message {message_id!r}"
            + (f" in {conversation}" if conversation else "")
            + ": sync it first, or check the id"
        )
    if len(places) > 1:
        raise CorrespondError(
            f"message {message_id!r} is in several conversations of {name!r} ({', '.join(places)}): give conversation="
        )
    here = [r for r in records if _encoded(r.get("conversation")) == places[0]]
    if (wanted[0].get("conversation") or {}).get("kind") in WHOLE_CONVERSATION_KINDS:
        return _by_time(here)
    by_id = {str(r["id"]): r for r in here}

    def root(record: dict) -> str:
        path: list[str] = []
        while True:
            top = record.get("thread_root")
            if top:
                return str(top)
            mine = str(record["id"])
            if mine in path:  # a cycle of replies: its lowest id stands for it
                return min(path[path.index(mine) :])
            path.append(mine)
            above = record.get("reply_to")
            if not above:
                return mine
            if (
                str(above) not in by_id
            ):  # a parent that was never copied still names the thread
                return str(above)
            record = by_id[str(above)]

    target = root(by_id[str(message_id)])
    return _by_time([r for r in here if root(r) == target])


def window(
    name: str,
    around: str | datetime,
    *,
    minutes: float = 30,
    conversation: str | None = None,
    include_deleted: bool = False,
    stores: Mapping[str, MutableMapping] | None = None,
) -> list[dict]:
    """The copied messages of subscription ``name`` sent within ``minutes`` either side of ``around``; oldest first (nothing is contacted).

    ``around`` is an ISO 8601 time (or a datetime; naive means UTC); ``conversation``
    keeps one of the conversations the subscription follows (``slack:C0DEV``). A message
    counts by when it was sent, not edited; one whose time cannot be read is left out,
    and so are deleted ones unless ``include_deleted``.
    """
    stores = _stores(stores)
    centre = parse_time(around)
    if centre is None:
        raise CorrespondError(f"around must be an ISO 8601 time, not {around!r}")
    if not 0 <= minutes <= MAX_WINDOW_MINUTES:
        raise CorrespondError(
            f"minutes must be from 0 to {MAX_WINDOW_MINUTES}, not {minutes!r}"
        )
    reach = timedelta(minutes=minutes)
    kept = []
    for record in _subscription_records(
        name, stores, conversation=conversation, include_deleted=include_deleted
    ):
        try:
            sent = parse_time(record.get("sent_at"))
        except CorrespondError:
            continue
        if sent is not None and centre - reach <= sent <= centre + reach:
            kept.append(record)
    return _by_time(kept)


def pending(
    rule: str | None = None,
    *,
    limit: int | None = None,
    stores: Mapping[str, MutableMapping] | None = None,
) -> list[dict]:
    """The pending work items (of one rule, or all), oldest message first, each with its ``key``."""
    queue = _stores(stores)["queue"]
    prefix = f"{_check_name(rule, 'rule')}/" if rule else ""
    items = []
    for key in _prefixed(queue, prefix):
        try:
            items.append({"key": key, **queue[key]})
        except ValueError:
            continue
    items.sort(key=lambda i: ((i.get("message") or {}).get("sent_at") or "", i["key"]))
    return items[:limit] if limit else items


def done(
    rule: str,
    keys: Iterable[str] | None = None,
    *,
    expected: Mapping[str, str | None] | None = None,
    stores: Mapping[str, MutableMapping] | None = None,
) -> int:
    """Settle work items (``keys``, or every pending item of ``rule``): they leave the queue. How many did.

    ``expected`` maps a key to the ``queued_at`` its handler was given: an item queued
    again since (its message changed) stays pending.
    """
    queue = _stores(stores)["queue"]
    prefix = f"{_check_name(rule, 'rule')}/"
    chosen = (
        list(keys)
        if keys is not None
        else [i["key"] for i in pending(rule, stores=stores)]
    )
    settled = 0
    for key in chosen:
        if not key.startswith(prefix):
            raise CorrespondError(f"{key!r} is not a work item of rule {rule!r}")
        if key not in queue:
            continue  # already settled
        if expected is not None and queue[key].get("queued_at") != expected.get(key):
            continue
        del queue[key]
        settled += 1
    return settled


def status(*, stores: Mapping[str, MutableMapping] | None = None) -> list[dict]:
    """Each subscription with its sync state: messages copied, last sync, newest message, last error, its pace and when it is next due."""
    stores = _stores(stores)
    out, fallback = [], default_every()

    def next_due(state: dict, pace: str) -> str | None:
        try:
            return format_time(due_at(state, pace))
        except CorrespondError as error:  # a stored pace nobody can read
            state["last_error"] = str(error)
            return None

    for subscription in subscriptions(stores=stores):
        try:
            state = _get(stores["state"], subscription.name) or {}
        except ValueError as error:
            state = {"last_error": str(error)}
        state = dict(state)
        pace = subscription.every or fallback
        when = next_due(state, pace)
        out.append(
            {
                **subscription.to_dict(),
                "count": state.get("count", 0),
                "synced_at": state.get("synced_at"),
                "newest": state.get("watermark"),
                "last_error": state.get("last_error"),
                "pace": pace,
                "due_at": when,
            }
        )
    return out
