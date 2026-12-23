"""Interrupt rules: "tell me at once when this person writes, for three days".

An interrupt is a processing rule (:class:`correspond.subscriptions.Rule`) of a narrow kind,
made to be set by voice through an assistant, and kept in a store of its own:

- **who, where, about what**: any of these conditions, all of which must hold. ``who`` is an
  address, a handle or a name; a *group* is a list of them in the config (``[groups]``), so
  its members are never read from a message. ``about`` is a subject in plain words, which a
  model judges (:func:`configured_judge`).
- **an end**: ``for_`` ("3 days") or ``until`` (a date: to the end of that day), or neither.
  What was sent before the end still interrupts when a sync sees it after: a rule leaves only
  once every source it follows was read past its end (:func:`retire`). A rule that ended, was
  cancelled or changed is kept in the ``old_interrupts`` store.
- **one effect**: a notice with priority to the one address the config names
  (``interrupt_to``). The caller cannot choose another, nor a command, so an assistant that is
  tricked can at worst make noise. The notice gives the rule's name and a count, never a
  message, and says when a sender is not proven.

When it cannot do its work it says so: :func:`coverage` tells why a rule may stay silent, and
messages whose subject could not be judged are told as such after :data:`JUDGE_TRIES` tries.

Only the operator's surfaces reach these functions: nothing in a message can set, change or
extend a rule, since messages are only ever matched against rules that exist.

>>> from datetime import datetime, timezone
>>> now = datetime(2026, 12, 23, 18, 0, tzinfo=timezone.utc)
>>> end_of(for_="3 days", now=now).isoformat()
'2026-12-26T18:00:00+00:00'
>>> end_of(until="2026-12-31", now=now, tz=timezone.utc).isoformat()
'2027-01-01T00:00:00+00:00'
"""

from __future__ import annotations

import dataclasses
import functools
import itertools
import json
import re
import subprocess
import unicodedata
from collections.abc import Callable, Iterable, Mapping, MutableMapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone, tzinfo
from fnmatch import fnmatchcase
from typing import Any

from correspond import ops
from correspond import subscriptions as subs
from correspond.errors import CorrespondError, InvalidRef
from correspond.model import Message, Support, format_time, parse_time
from correspond.registry import CHANNELS, load_factory
from correspond.subscriptions import INTERRUPT_PREFIX, Rule, Subscription, _now

__all__ = [
    "Interrupt",
    "cancel_interrupt",
    "configured_groups",
    "configured_judge",
    "coverage",
    "describe",
    "end_of",
    "interrupts",
    "old_interrupts",
    "on_topic",
    "retire",
    "set_interrupt",
    "stored",
    "wrote",
]

#: The config key naming the one address interrupts are sent to (``"ntfy:"``).
TARGET_KEY = "interrupt_to"
#: The config key naming what judges a subject: ``module:attr``, see :func:`configured_judge`.
JUDGE_KEY = "topic_judge"
#: The config table of groups: ``family = ["ada@example.org", "Bob Example"]``.
GROUPS_KEY = "groups"
#: The config table that replaces :data:`COSTS`.
COSTS_KEY = "interrupt_costs"
#: What each mistake of the judge costs. The operator asked to be told, so a message missed
#: costs more than one notice too many; a notice too many still interrupts.
COSTS = {"needless_notice": 1.0, "missed_message": 2.0}
#: How often one rule may interrupt: a burst of messages is one notice.
AT_MOST = "5m"
PRIORITY = "high"
#: Words for a channel that cover more than one adapter.
CHANNEL_WORDS = {
    "email": ("email", "gmail"),
    "mail": ("email", "gmail"),
    "whatsapp": ("whatsapp", "whatsapp-desktop", "whatsapp-linked"),
}
GROUP_PREFIX = "group:"
JUDGE_TIMEOUT_S = 600
#: How often a subject is tried before the messages are told without it.
JUDGE_TRIES = 2
#: How long an ended rule waits for a source that cannot be read, and for a notice that fails.
LAST_LOOK, LAST_NOTICE = timedelta(days=7), timedelta(days=1)
#: How many rules there can be, and how many of them with a subject (a model call for each).
MAX_RULES, MAX_SUBJECTS = 20, 5
#: The longest name of a rule.
MAX_NAME = 40
#: How far an end may be.
MAX_YEARS = 10
#: A source not looked at for this long cannot interrupt anybody in time.
LATE = timedelta(hours=1)
MAX_WORDS = 200
_FOR_RE = re.compile(r"\s*(\d{1,4})\s*([a-z]+)\s*", re.I)
_UNITS = {
    **dict.fromkeys(("m", "min", "mins", "minute", "minutes"), timedelta(minutes=1)),
    **dict.fromkeys(("h", "hour", "hours"), timedelta(hours=1)),
    **dict.fromkeys(("d", "day", "days"), timedelta(days=1)),
    **dict.fromkeys(("w", "week", "weeks"), timedelta(weeks=1)),
    **dict.fromkeys(("month", "months"), timedelta(days=30)),
}
_PHONE_RE, MIN_DIGITS = re.compile(r"\+?[\d\s().-]+"), 8


# ----------------------------------------------------------------------- conditions


def end_of(
    *,
    for_: str | None = None,
    until: str | None = None,
    now: datetime | None = None,
    tz: tzinfo | None = None,
) -> datetime | None:
    """When a rule ends, or ``None`` for never; a date means the end of that day in ``tz`` (default: this machine's).

    >>> end_of() is None
    True
    """
    now = now or datetime.now(timezone.utc)
    if for_ and until:
        raise CorrespondError("give one end: for (3 days) or until (a date), not both")
    if for_:
        match = _FOR_RE.fullmatch(for_)
        unit = _UNITS.get(match[2].lower()) if match else None
        if unit is None or not int(match[1]):
            raise CorrespondError(
                f"for is a number and a unit, such as 3 days, 12h or 2 weeks; not {for_!r}"
            )
        return now + int(match[1]) * unit
    if not until:
        return None
    try:
        end = datetime.fromisoformat(until.strip())
    except ValueError:
        raise CorrespondError(
            f"until is a date or a time, such as 2027-01-05 or 2027-01-05T18:00; not {until!r}"
        ) from None
    if end.year - now.year > MAX_YEARS:
        raise CorrespondError(
            f"{until} is too far: leave the end out for a rule without one"
        )
    if len(until.strip()) <= 10:
        end += timedelta(days=1)
    if end.tzinfo is None:
        end = end.replace(tzinfo=tz) if tz else end.astimezone()
    if end <= now:
        raise CorrespondError(f"{until} is already past")
    return end


def _fold(text: Any) -> str:
    """``text`` without what a keyboard or a platform may write differently."""
    return unicodedata.normalize("NFKC", str(text)).casefold().strip().lstrip("@")


def _words(text: str) -> set[str]:
    return set(re.findall(r"\w+", _fold(text)))


def wrote(who: Iterable[str], author: Any) -> bool:
    """Whether ``author`` is one of ``who``: an address, id or handle (globs allowed), a phone number, or a name.

    A name matches when all its words are in the author's display name or handle.

    >>> from types import SimpleNamespace as Author
    >>> ada = Author(native_id="ada@example.org", handle="ada", display_name="Ada Lovelace")
    >>> [wrote([w], ada) for w in ("Ada@Example.org", "*@example.org", "@ada", "lovelace ada", "Ad", "Grace")]
    [True, True, True, True, False, False]
    >>> wrote(["+44 7700 900-123"], Author(native_id="447700900123@example", handle=None, display_name=None))
    True
    """
    ids = {_fold(v) for v in (author.native_id, author.handle) if v}
    numbers = {i.partition("@")[0].lstrip("+") for i in ids}
    named = _words(f"{author.display_name or ''} {author.handle or ''}")
    for one in map(_fold, who):
        if any(fnmatchcase(i, one) for i in ids):
            return True
        if _PHONE_RE.fullmatch(one):
            digits = re.sub(r"\D", "", one).lstrip("0")
            if len(digits) >= MIN_DIGITS and any(
                n.isdigit() and n.endswith(digits) for n in numbers
            ):
                return True
            continue
        words = _words(one)
        if words and "@" not in one and "*" not in one and words <= named:
            return True
    return False


def _config(config: Mapping[str, Any] | None) -> Mapping[str, Any]:
    if config is not None:
        return config
    from correspond.settings import load_config

    return load_config()


def configured_groups(*, config: Mapping[str, Any] | None = None) -> dict[str, list[str]]:
    """The config's ``[groups]``: each name (lower case) with its members.

    >>> configured_groups(config={"groups": {"Family": ["ada@example.org"]}})
    {'family': ['ada@example.org']}
    """
    table = _config(config).get(GROUPS_KEY) or {}
    if not isinstance(table, Mapping) or not all(
        isinstance(m, list) and all(isinstance(x, str) and x.strip() for x in m)
        for m in table.values()
    ):
        raise CorrespondError(
            f'[{GROUPS_KEY}] in the config is a table of lists of addresses or names: family = ["ada@example.org"]'
        )
    return {str(name).casefold(): list(members) for name, members in table.items()}


# ---------------------------------------------------------------------------- topic


def configured_judge(
    *, config: Mapping[str, Any] | None = None
) -> Callable[[str, list[dict]], Sequence[float]] | None:
    """What judges ``about``: the config's ``topic_judge``, or ``None``.

    Either ``"module:attr"``, called as ``judge(about, items)`` with the queued items
    (de-identified when copies are), or a program as an argv list, given
    ``{"about": ..., "items": [...]}`` as JSON on stdin and printing a JSON list. It answers, in
    order, how likely each item is about it, from 0 to 1. The messages are data that a
    stranger may have written: a judge gives them to a model with no tool.
    """
    reference = _config(config).get(JUDGE_KEY)
    if not reference:
        return None
    if isinstance(reference, list):
        if not all(isinstance(word, str) and word for word in reference):
            raise CorrespondError(f"{JUDGE_KEY} as a program is a list of strings")
        return functools.partial(_judge_program, reference)
    try:
        return load_factory(str(reference))
    except (ImportError, AttributeError, ValueError) as error:
        raise CorrespondError(
            f"{JUDGE_KEY} in the config file does not load ({type(error).__name__})"
        ) from None


def _judge_program(argv: list[str], about: str, items: list[dict]) -> list[float]:
    """What a judge that is a program answers; its own words stay out of the error, which is kept."""
    try:
        proc = subprocess.run(
            argv,
            input=json.dumps({"about": about, "items": items}),
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=JUDGE_TIMEOUT_S,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        raise CorrespondError(
            f"{JUDGE_KEY} did not run ({type(error).__name__})"
        ) from None
    if proc.returncode:
        raise CorrespondError(f"{JUDGE_KEY} exited {proc.returncode}")
    try:
        return json.loads(proc.stdout)
    except ValueError:
        raise CorrespondError(f"{JUDGE_KEY} did not print JSON") from None


def _threshold(config: Mapping[str, Any] | None = None) -> float:
    given = _config(config).get(COSTS_KEY) or {}
    costs = {**COSTS, **(given if isinstance(given, Mapping) else {"?": None})}
    if set(costs) != set(COSTS) or not all(
        isinstance(c, (int, float)) and c > 0 for c in costs.values()
    ):
        raise CorrespondError(
            f"[{COSTS_KEY}] in the config gives {' and '.join(COSTS)}, each a number above 0"
        )
    return costs["needless_notice"] / sum(costs.values())


def on_topic(
    about: str,
    items: list[dict],
    *,
    judge: Callable[[str, list[dict]], Sequence[float]] | None = None,
    config: Mapping[str, Any] | None = None,
) -> list[dict]:
    """The ``items`` likely enough to be about ``about``, by :data:`COSTS`.

    >>> on_topic("the lease", [{"key": "a"}, {"key": "b"}], judge=lambda about, items: [0.9, 0.1], config={})
    [{'key': 'a'}]
    """
    judge = judge or configured_judge(config=config)
    if judge is None:
        raise CorrespondError(f"nothing judges a subject: set {JUDGE_KEY} in the config")
    said = judge(about, items)
    if (
        not isinstance(said, (list, tuple))
        or len(said) != len(items)
        or not all(isinstance(p, (int, float)) and 0 <= p <= 1 for p in said)
    ):
        raise CorrespondError("the judge did not give one number from 0 to 1 per message")
    least = _threshold(config)
    return [item for item, p in zip(items, said, strict=True) if p >= least]


# --------------------------------------------------------------------------- rules


@dataclass(frozen=True, kw_only=True)
class Interrupt(Rule):
    """A rule that interrupts: who, on which channels, about what, and until when."""

    #: Whose messages (see :func:`wrote`), and ``group:<name>``; empty: anybody's.
    who: list[str] = field(default_factory=list)
    #: Built-in channels it is limited to, whichever account; empty: all.
    channels: list[str] = field(default_factory=list)
    #: A subject in plain words, judged when the rule acts.
    about: str | None = None
    until: str | None = None
    #: What the operator said.
    said: str = ""

    @property
    def label(self) -> str:
        """The name the operator knows it by."""
        return self.name.removeprefix(INTERRUPT_PREFIX)

    @property
    def form(self) -> str:
        """Its name only: what was queued before a change is still told after it."""
        return self.name

    @functools.cached_property
    def members(self) -> list[str]:
        """``who``, with each group replaced by its members, as the config has them now."""
        groups = (
            configured_groups()
            if any(w.startswith(GROUP_PREFIX) for w in self.who)
            else {}
        )
        found = []
        for one in self.who:
            if one.startswith(GROUP_PREFIX):
                found += groups.get(one.removeprefix(GROUP_PREFIX), [])
            else:
                found.append(one)
        return found

    def ended(self, at: datetime) -> bool:
        """Whether its end is past at ``at``."""
        return bool(self.until) and parse_time(self.until) <= at

    def _in_time(self, message: Message, caught_up_at: str | None) -> bool:
        """Whether the message came before the end, as far as anybody can tell."""
        if not self.ended(_now()):
            return True
        if message.sent_at >= parse_time(self.until):
            return False
        if subs._base_channel(message.conversation.channel) not in subs.DATED_BY_OTHERS:
            return True
        # its sender wrote that date: believed only if nobody looked since the end
        return not caught_up_at or not self.ended(parse_time(caught_up_at))

    def follows(self, subscription: Subscription) -> bool:
        """Whether it looks at the messages of ``subscription`` at all."""
        base = subs._base_channel(subscription.ref.partition(":")[0])
        return (not self.channels or base in self.channels) and super().follows(
            subscription
        )

    def applies(
        self,
        subscription: Subscription,
        message: Message,
        *,
        caught_up_at: str | None = None,
    ) -> bool:
        """Whether it takes ``message``; its subject is judged later (:meth:`screen`)."""
        return (
            super().applies(subscription, message, caught_up_at=caught_up_at)
            and self._in_time(message, caught_up_at)
            and (not self.who or wrote(self.members, message.author))
        )

    def screen(self, items: list[dict], past: dict) -> tuple[Rule, list[dict]]:
        """The items about its subject. A judge that keeps failing mutes nothing: they are told as not checked."""
        if not self.about:
            return self, items
        try:
            chosen = on_topic(self.about, items)
        except Exception as error:
            past["judge_tries"] = past.get("judge_tries", 0) + 1
            if past["judge_tries"] < JUDGE_TRIES:
                # only what kind: a judge's own words may quote a message, and this is kept
                raise CorrespondError(
                    f"its subject could not be judged ({type(error).__name__})"
                ) from None
            text = f"{self.instructions} (nobody could check the subject)"
            return dataclasses.replace(self, instructions=text), items
        if past.pop("judge_tries", 0):  # the last run on record is no longer that failure
            entry = {"at": format_time(_now()), "action": "judge", "items": len(items),
                     "ok": True, "note": f"checked the subject of {len(items)} message(s)"}  # fmt: skip
            past["history"] = [*(past.get("history") or []), entry]
        return self, chosen

    def withdrawn(self, stores: Mapping[str, MutableMapping]) -> bool:
        """Whether the operator cancelled it since the sync began."""
        return self.name not in _store(stores, "interrupts")


def _target(config: Mapping[str, Any] | None) -> str:
    target = _config(config).get(TARGET_KEY)
    if not isinstance(target, str) or not target.strip():
        raise CorrespondError(
            f'interrupts have nowhere to go: set {TARGET_KEY} in the config, for example {TARGET_KEY} = "ntfy:"'
        )
    return target


def _channels(where: str | None) -> list[str]:
    """The adapters a channel's name stands for (``email``: over IMAP or Gmail's API)."""
    if not where:
        return []
    known = {c.name for c in CHANNELS}
    word = where.strip().casefold()
    names = CHANNEL_WORDS.get(word) or ((word,) if word in known else ())
    if not names:
        raise CorrespondError(
            f"no channel is called {where!r}; there are: {', '.join(sorted({*known, *CHANNEL_WORDS}))}"
        )
    return list(names)


def _store(stores: Mapping[str, MutableMapping], kind: str) -> MutableMapping:
    """One of the two stores; an empty one when a caller's own mapping has none."""
    return stores[kind] if kind in stores else {}


def _full(name: str) -> str:
    """The name in the queue, which has room for :data:`MAX_NAME` characters after the prefix."""
    if len(subs._check_name(name, "rule")) > MAX_NAME:
        raise CorrespondError(f"a rule's name is at most {MAX_NAME} characters")
    return INTERRUPT_PREFIX + name


def set_interrupt(
    name: str,
    said: str,
    *,
    who: Iterable[str] = (),
    group: str | None = None,
    about: str | None = None,
    where: str | None = None,
    for_: str | None = None,
    until: str | None = None,
    replace: bool = False,
    dry_run: bool = False,
    now: datetime | None = None,
    stores: Mapping[str, MutableMapping] | None = None,
    registry: Mapping[str, Any] | None = None,
    config: Mapping[str, Any] | None = None,
) -> Interrupt:
    """Add an interrupt rule, or with ``replace`` change the one called ``name`` (the earlier one is kept as old).

    ``said`` is what the operator said, word for word. At least one condition is needed: a rule
    without any would interrupt for every message. A name in use is refused without ``replace``,
    so that a rule is never lost by accident, or by a trick. A changed rule still takes what was sent
    since it was first set and not seen yet. ``dry_run`` checks it all and keeps nothing.
    """
    stores, config = subs._stores(stores), _config(config)
    now = now or _now()
    name = _full(name)
    if not (said or "").strip():
        raise CorrespondError("said is what the operator asked for, in their words")
    people = [w.strip() for w in who if w and w.strip()]
    if any(w.startswith(GROUP_PREFIX) for w in people):
        raise CorrespondError("name a group with group, not in who")
    if any(not re.search(r"\w", w) or w.count("*") > 2 for w in people):
        raise CorrespondError("who is an address, a handle or a name")
    if group:
        groups = configured_groups(config=config)
        if not groups.get(group.casefold()):
            raise CorrespondError(
                f"no group with members is called {group!r}; there are: {', '.join(sorted(g for g in groups if groups[g])) or 'none'}. The operator adds one under [{GROUPS_KEY}] in the config"
            )
        people.append(GROUP_PREFIX + group.casefold())
    about = " ".join((about or "").split()) or None
    if about and len(about) > MAX_WORDS:
        raise CorrespondError(
            f"about is a few words, at most {MAX_WORDS} characters; not {len(about)}"
        )
    if about:
        if configured_judge(config=config) is None:
            raise CorrespondError(
                f"a subject needs a model to judge it: set {JUDGE_KEY} in the config"
            )
        _threshold(config)
    channels = _channels(where)
    if not (people or about or channels):
        raise CorrespondError(
            "say who, about what or where: a rule without any would interrupt for every message"
        )
    end = end_of(for_=for_, until=until, now=now)
    try:
        target = subs._sendable(_target(config), registry=registry)
    except InvalidRef:  # its message would show the address, which can be a secret
        raise CorrespondError(f"{TARGET_KEY} in the config is no reference") from None
    ranked = ops.capabilities(target.partition(":")[0], registry=registry).priority
    store = _store(stores, "interrupts")
    others = [r for r in interrupts(stores=stores) if r.name != name]
    if len(others) >= MAX_RULES:
        raise CorrespondError(
            f"there are {len(others)} interrupt rules already, the most there can be: cancel one first"
        )
    if about and sum(bool(r.about) for r in others) >= MAX_SUBJECTS:
        raise CorrespondError(
            f"at most {MAX_SUBJECTS} rules can have a subject, since a model reads the messages for each: cancel one first"
        )
    earlier = store[name] if name in store else None
    if earlier is not None and not replace:
        now_means = describe(subs._from(Interrupt, earlier))
        raise CorrespondError(
            f"{name.removeprefix(INTERRUPT_PREFIX)} is a rule already: it interrupts {now_means}. To put another in its place, say so (replace)"
        )
    rule = Interrupt(
        name=name,
        instructions=f"Interrupt rule: {name.removeprefix(INTERRUPT_PREFIX)}",
        notify=target,
        at_most=AT_MOST,
        own=False,
        since=(earlier or {}).get("since") or format_time(now),
        until=format_time(end),
        who=people,
        about=about,
        channels=channels,
        priority=None if ranked is Support.NONE else PRIORITY,
        said=said.strip(),
    )
    if not dry_run:
        if "interrupts" not in stores:
            raise CorrespondError("these stores keep no interrupt rules")
        if earlier is not None:
            _keep_as_old(name, "changed", stores=stores, now=now)
        store[name] = rule.to_dict()  # over the earlier one: never a moment without
    return rule


def stored(
    stores: Mapping[str, MutableMapping] | None = None,
) -> tuple[list[Interrupt], list[str]]:
    """The interrupt rules that can work, by name, and what is wrong with the others."""
    found, problems = _readable(subs._stores(stores))
    able = []
    for rule in found:
        try:
            if rule.who and not rule.members:
                raise CorrespondError(f"its group has no members: {', '.join(rule.who)}")
        except CorrespondError as error:
            problems.append(f"interrupt rule {rule.label} cannot fire: {error}")
        else:
            able.append(rule)
    return able, problems


def interrupts(*, stores: Mapping[str, MutableMapping] | None = None) -> list[Interrupt]:
    """The interrupt rules in force, with those past their end that still have to look one last time."""
    return _readable(subs._stores(stores))[0]


def _readable(
    stores: Mapping[str, MutableMapping],
) -> tuple[list[Interrupt], list[str]]:
    """The stored rules, and what is wrong with the records nobody can read."""
    found, problems = subs._records(
        _store(stores, "interrupts"), Interrupt, "interrupt rule"
    )
    good = []
    for rule in found:
        try:
            parse_time(rule.until)
        except (CorrespondError, ValueError) as error:
            problems.append(f"interrupt rule {rule.label} cannot fire: its end: {error}")
        else:
            good.append(rule)
    return good, problems


def old_interrupts(*, stores: Mapping[str, MutableMapping] | None = None) -> list[dict]:
    """The interrupt rules that ended, latest first: each with ``ended_at``, ``why`` (expired, cancelled, changed) and ``history``."""
    store, found = _store(subs._stores(stores), "old_interrupts"), []
    for key in store:
        try:
            found.append((key, dict(store[key])))
        except (ValueError, TypeError):  # one unreadable record hides no other
            continue
    found.sort(key=lambda kept: (str(kept[1].get("ended_at")), kept[0]), reverse=True)
    return [record for _, record in found]


def _keep_as_old(
    name: str,
    why: str,
    *,
    stores: Mapping[str, MutableMapping],
    now: datetime,
    note: str = "",
) -> None:
    record = dict(_store(stores, "interrupts")[name])
    old = _store(stores, "old_interrupts")
    # a coarse clock can end two in one instant: the later never takes the place of the earlier
    first = f"{name}.{now:%Y%m%dT%H%M%S%f}"
    key = next(k for n in itertools.count() if (k := f"{first}.{n:03d}") not in old)
    old[key] = {
        **record,
        "ended_at": format_time(now),
        "why": why,
        "note": note,
        "history": subs.rule_history(name, stores=stores),
    }


def _end(name: str, why: str, *, stores, now: datetime, note: str = "") -> None:
    """Keep a rule as old and take it, its runs and what it had queued out of the way."""
    _keep_as_old(name, why, stores=stores, now=now, note=note)
    del _store(stores, "interrupts")[name]
    subs.done(name, stores=stores)
    if subs._rule_key(name) in stores["state"]:
        del stores["state"][subs._rule_key(name)]


def cancel_interrupt(
    name: str, *, stores: Mapping[str, MutableMapping] | None = None
) -> Interrupt:
    """End an interrupt rule now, with what it had not told yet; it is kept as old."""
    stores = subs._stores(stores)
    rule = next((r for r in interrupts(stores=stores) if r.label == name), None)
    if rule is None:
        names = ", ".join(r.label for r in interrupts(stores=stores)) or "none"
        raise CorrespondError(f"no interrupt rule is called {name!r}; there are: {names}")
    _end(rule.name, "cancelled", stores=stores, now=_now())
    return rule


def _sources(rule: Interrupt, stores: Mapping[str, MutableMapping]) -> list[tuple]:
    """The subscriptions a rule follows, each with its sync state."""
    found = []
    for subscription in subs.subscriptions(stores=stores):
        if rule.follows(subscription):
            try:
                state = subs._get(stores["state"], subscription.name) or {}
            except ValueError:  # unreadable: the next sync resets it
                state = {}
            found.append((subscription, state))
    return found


def retire(
    stores: Mapping[str, MutableMapping], *, now: datetime | None = None
) -> dict[str, str]:
    """End the rules past their end whose work is done; what to say of each, by its name.

    Done: every source it follows was read to its end after the rule's own end, and nothing
    waits to be told. A source that cannot be read is given :data:`LAST_LOOK`, a notice that
    fails :data:`LAST_NOTICE` from when its message was queued.
    """
    now, ended = now or _now(), {}
    for rule in interrupts(stores=stores):
        if not rule.ended(now):
            continue
        behind = [
            s.name
            for s, state in _sources(rule, stores)
            if not (at := state.get("caught_up_at")) or not rule.ended(parse_time(at))
        ]
        if behind and not rule.ended(now - LAST_LOOK):
            continue
        waits = subs.pending(rule.name, stores=stores)
        if any(now - parse_time(i["queued_at"]) < LAST_NOTICE for i in waits):
            continue
        note = "expired"
        if waits:
            note += f"; {len(waits)} message(s) could not be told to you"
        if behind:
            note += f"; could not look one last time at {', '.join(behind)}"
        current = subs._get(_store(stores, "interrupts"), rule.name) or {}
        if current.get("until") != rule.until:
            continue  # changed or cancelled while this ran
        _end(rule.name, "expired", stores=stores, now=now, note=note)
        ended[rule.label] = note
    return ended


# ------------------------------------------------------------------------- in words


def describe(rule: Interrupt, *, tz: tzinfo | None = None) -> str:
    """A rule in words to read back: who, about what, where and until when.

    >>> describe(Interrupt(name="interrupt.lease", instructions="", who=["Ada", "group:family"], about="the lease",
    ...                    channels=["email", "gmail"], until="2026-12-26T18:00:00Z"), tz=timezone.utc)
    'when Ada or anyone in family writes on email or gmail about "the lease", until Sat 26 Dec 2026, 18:00'
    """
    people = [
        f"anyone in {w.removeprefix(GROUP_PREFIX)}" if w.startswith(GROUP_PREFIX) else w
        for w in rule.who
    ]
    text = f"when {' or '.join(people) or 'anybody'} writes"
    if rule.channels:
        text += f" on {' or '.join(rule.channels)}"
    if rule.about:
        text += f' about "{rule.about}"'
    if not rule.until:
        return f"{text}, with no end"
    return f"{text}, until {parse_time(rule.until).astimezone(tz):%a %d %b %Y, %H:%M}"


def coverage(
    rule: Interrupt,
    *,
    stores: Mapping[str, MutableMapping] | None = None,
    now: datetime | None = None,
) -> list[str]:
    """Why a rule may stay silent, in words: its group, its judge, its last run, or where nobody looks often enough."""
    now, stores = now or _now(), subs._stores(stores)
    said = []
    try:
        if rule.who and not rule.members:
            said.append("its group has no members in the config, so it cannot fire")
        if rule.about and configured_judge() is None:
            said.append(f"nothing judges its subject ({JUDGE_KEY} is not set)")
    except CorrespondError as error:
        said.append(str(error))
    history = subs.rule_history(rule.name, stores=stores)
    if history and not history[-1].get("ok"):
        said.append(f"its last run failed: {history[-1].get('note')}")
    sources = _sources(rule, stores)
    if not sources:
        return [
            *said,
            "correspond listens to nothing there yet, so this rule cannot fire",
        ]
    slow = []
    for subscription, state in sources:
        try:
            pace = subs.parse_every(subscription.every or subs.default_every())
        except CorrespondError as error:
            said.append(f"{subscription.name}: {error}")
            continue
        at = state.get("synced_at")
        if pace > LATE:
            slow.append(f"{subscription.name} is looked at every {pace}")
        elif not at or now - parse_time(at) > LATE:
            slow.append(
                f"{subscription.name} was {f'last looked at {at}' if at else 'never looked at'}"
            )
    if slow:
        said.append(f"it may come late: {'; '.join(slow)}")
    return said
