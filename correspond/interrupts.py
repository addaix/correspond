"""Interrupt rules: "tell me at once when this person writes, for three days".

An interrupt is a processing rule (:class:`correspond.subscriptions.Rule`) of a narrow kind,
made to be set by voice through an assistant:

- **who, where, about what**: any of these conditions, all of which must hold. ``who`` is an
  address, a handle or a name; a *group* is a list of them in the config (``[groups]``), so
  its members are never read from a message. ``about`` is a subject in plain words, which a
  model judges (:func:`configured_judge`).
- **an end**: ``for_`` ("3 days") or ``until`` (a date: to the end of that day), or neither. A
  rule past its end, cancelled or changed is kept in the ``old_rules`` store, never deleted.
- **one effect**: a notice with priority to the one address the config names
  (``interrupt_to``). The caller cannot choose another, nor a command, so an assistant that is
  tricked can at worst make noise. The notice gives the rule's name and a count, never a
  message, and says when a sender is not proven.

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

import re
from collections.abc import Callable, Iterable, Mapping, MutableMapping, Sequence
from datetime import datetime, timedelta, timezone, tzinfo
from fnmatch import fnmatchcase
from typing import Any

from correspond.errors import CorrespondError

__all__ = [
    "cancel_interrupt",
    "configured_groups",
    "configured_judge",
    "coverage",
    "describe",
    "end_of",
    "interrupts",
    "on_topic",
    "old_interrupts",
    "set_interrupt",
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
    if len(until.strip()) <= 10:
        end += timedelta(days=1)
    if end.tzinfo is None:
        end = end.replace(tzinfo=tz) if tz else end.astimezone()
    if end <= now:
        raise CorrespondError(f"{until} is already past")
    return end


def _words(text: str) -> set[str]:
    return set(re.findall(r"\w+", text.casefold()))


def wrote(
    who: Iterable[str], author: Any, *, groups: Mapping[str, Sequence[str]] | None = None
) -> bool:
    """Whether ``author`` is one of ``who``: an address, id or handle (globs allowed), a name, or ``group:<name>``.

    A name matches when all its words are in the author's display name or handle.

    >>> from types import SimpleNamespace as Author
    >>> ada = Author(native_id="ada@example.org", handle="ada@example.org", display_name="Ada Lovelace")
    >>> wrote(["Ada@Example.org"], ada), wrote(["*@example.org"], ada), wrote(["ada"], ada), wrote(["Ad"], ada)
    (True, True, True, False)
    >>> wrote(["group:family"], ada, groups={"family": ["Lovelace"]}), wrote(["group:family"], ada)
    (True, False)
    """
    ids = {str(v).casefold() for v in (author.native_id, author.handle) if v}
    named = _words(f"{author.display_name or ''} {author.handle or ''}")
    for one in who:
        if one.startswith(GROUP_PREFIX):
            members = (groups or {}).get(one.removeprefix(GROUP_PREFIX)) or ()
            plain = [m for m in members if not m.startswith(GROUP_PREFIX)]
            if wrote(plain, author):
                return True
            continue
        one = one.casefold().strip()
        if any(fnmatchcase(i, one) for i in ids):
            return True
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
    """What judges ``about``: the config's ``topic_judge = "module:attr"``, or ``None``.

    Called as ``judge(about, items)`` with the queued items (de-identified when copies are);
    returns, in order, how likely each is about it, from 0 to 1. The messages are data that a
    stranger may have written: a judge gives them to a model with no tool.
    """
    reference = _config(config).get(JUDGE_KEY)
    if not reference:
        return None
    from correspond.registry import load_factory

    try:
        return load_factory(str(reference))
    except (ImportError, AttributeError, ValueError) as error:
        raise CorrespondError(
            f"{JUDGE_KEY} = {reference!r} in the config file does not load ({error})"
        ) from None


def _threshold(config: Mapping[str, Any] | None = None) -> float:
    costs = {**COSTS, **(_config(config).get(COSTS_KEY) or {})}
    needless, missed = costs["needless_notice"], costs["missed_message"]
    return needless / (needless + missed)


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
    said = list(judge(about, items))
    if len(said) != len(items) or not all(
        isinstance(p, (int, float)) and 0 <= p <= 1 for p in said
    ):
        raise CorrespondError("the judge did not give one number from 0 to 1 per message")
    least = _threshold(config)
    return [item for item, p in zip(items, said, strict=True) if p >= least]


# --------------------------------------------------------------------------- rules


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
    from correspond.registry import CHANNELS

    known = {c.name for c in CHANNELS}
    word = where.strip().casefold()
    names = CHANNEL_WORDS.get(word) or ((word,) if word in known else ())
    if not names:
        raise CorrespondError(
            f"no channel is called {where!r}; there are: {', '.join(sorted({*known, *CHANNEL_WORDS}))}"
        )
    return list(names)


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
    dry_run: bool = False,
    now: datetime | None = None,
    stores: Mapping[str, MutableMapping] | None = None,
    registry: Mapping[str, Any] | None = None,
    config: Mapping[str, Any] | None = None,
) -> Any:
    """Add an interrupt rule, or change the one called ``name`` (the earlier one is kept as old).

    ``said`` is what the operator said, word for word. At least one condition is needed: a rule
    without any would interrupt for every message. ``dry_run`` checks it all and keeps nothing.
    """
    from correspond import ops, subscriptions as subs
    from correspond.model import Support, format_time

    stores, config = subs._stores(stores), _config(config)
    now = now or datetime.now(timezone.utc)
    if not (said or "").strip():
        raise CorrespondError("said is what the operator asked for, in their words")
    people = [w.strip() for w in who if w and w.strip()]
    if any(w.startswith(GROUP_PREFIX) for w in people):
        raise CorrespondError("name a group with group, not in who")
    if any(not re.search(r"\w", w) or w.count("*") > 2 for w in people):
        raise CorrespondError("who is an address, a handle or a name")
    if group:
        groups = configured_groups(config=config)
        if group.casefold() not in groups:
            raise CorrespondError(
                f"no group is called {group!r}; there are: {', '.join(sorted(groups)) or 'none'}. The operator adds one under [{GROUPS_KEY}] in the config"
            )
        people.append(GROUP_PREFIX + group.casefold())
    about = " ".join((about or "").split()) or None
    if about and len(about) > MAX_WORDS:
        raise CorrespondError(
            f"about is a few words, at most {MAX_WORDS} characters; not {len(about)}"
        )
    if about and configured_judge(config=config) is None:
        raise CorrespondError(
            f"a subject needs a model to judge it: set {JUDGE_KEY} in the config"
        )
    channels = _channels(where)
    if not (people or about or channels):
        raise CorrespondError(
            "say who, about what or where: a rule without any would interrupt for every message"
        )
    end = end_of(for_=for_, until=until, now=now)
    earlier = subs._get(stores["rules"], subs._check_name(name, "rule"))
    if earlier is not None and not earlier.get("said"):
        raise CorrespondError(f"{name!r} is a rule of another kind: choose another name")
    target = ops.parse_ref(_target(config), registry=registry)
    ranked = ops.capabilities(target.channel, registry=registry).priority
    kept = subs.memory_stores() if dry_run else stores
    if earlier is not None and not dry_run:
        subs.archive_rule(name, "changed", stores=stores, now=now)
    return subs.set_rule(
        name,
        f"Interrupt rule: {name}",
        notify=target.encoded,
        at_most=AT_MOST,
        own=False,
        since=format_time(now),
        until=format_time(end) if end else None,
        who=people,
        about=about,
        channels=channels,
        priority=None if ranked is Support.NONE else PRIORITY,
        said=said.strip(),
        stores=kept,
        registry=registry,
    )


def interrupts(*, stores: Mapping[str, MutableMapping] | None = None) -> list[Any]:
    """The interrupt rules in force (not the operator's other processing rules)."""
    from correspond import subscriptions as subs

    now = datetime.now(timezone.utc)
    return [r for r in subs.rules(stores=stores) if r.said and not r.ended(now)]


def old_interrupts(*, stores: Mapping[str, MutableMapping] | None = None) -> list[dict]:
    """The interrupt rules that ended, latest first: each with ``ended_at`` and ``why`` (expired, cancelled, changed)."""
    from correspond import subscriptions as subs

    return [r for r in subs.old_rules(stores=stores) if r.get("said")]


def describe(rule: Any, *, tz: tzinfo | None = None) -> str:
    """A rule in words to read back: who, about what, where and until when.

    >>> from correspond.subscriptions import Rule
    >>> describe(Rule(name="lease", instructions="", who=["Ada", "group:family"], about="the lease",
    ...               channels=["email", "gmail"], until="2026-12-26T18:00:00Z"), tz=timezone.utc)
    'when Ada or anyone in family writes on email or gmail about "the lease", until Sat 26 Dec 2026, 18:00'
    """
    from correspond.model import parse_time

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
    rule: Any,
    *,
    stores: Mapping[str, MutableMapping] | None = None,
    now: datetime | None = None,
) -> list[str]:
    """Why a rule may stay silent: nothing listens where it looks, or nothing has looked lately."""
    from correspond import subscriptions as subs
    from correspond.model import parse_time

    now, stores = now or datetime.now(timezone.utc), subs._stores(stores)
    looked, slow = [], []
    for s in subs.subscriptions(stores=stores):
        base = subs._base_channel(s.ref.partition(":")[0])
        if not rule.follows(s) or (rule.channels and base not in rule.channels):
            continue
        looked.append(s)
        synced = (subs._get(stores["state"], s.name) or {}).get("synced_at")
        if not synced or now - parse_time(synced) > LATE:
            slow.append(
                f"{s.name} ({f'last looked at {synced}' if synced else 'never looked at'})"
            )
    if not looked:
        return ["correspond listens to nothing there yet, so this rule cannot fire"]
    if slow:
        return [f"not looked at often enough to interrupt in time: {', '.join(slow)}"]
    return []


def cancel_interrupt(
    name: str, *, stores: Mapping[str, MutableMapping] | None = None
) -> Any:
    """End an interrupt rule now; it is kept as old. Any other kind of rule is refused."""
    from correspond import subscriptions as subs

    if name not in {r.name for r in subs.rules(stores=stores) if r.said}:
        names = ", ".join(r.name for r in interrupts(stores=stores)) or "none"
        raise CorrespondError(f"no interrupt rule is called {name!r}; there are: {names}")
    return subs.remove_rule(name, stores=stores)
