# correspond.interrupts

Interrupt rules: “tell me at once when this person writes, for three days”.

An interrupt is a processing rule ([`correspond.subscriptions.Rule`](correspond.subscriptions.html.md#correspond.subscriptions.Rule)) of a narrow kind,
made to be set by voice through an assistant, and kept in a store of its own:

- **who, where, about what**: any of these conditions, all of which must hold. `who` is an
  address, a handle or a name; a *group* is a list of them in the config (`[groups]`), so
  its members are never read from a message. `about` is a subject in plain words, which a
  model judges ([`configured_judge()`](#correspond.interrupts.configured_judge)).
- **an end**: `for_` (“3 days”) or `until` (a date: to the end of that day), or neither.
  What was sent before the end still interrupts when a sync sees it after: a rule leaves only
  once every source it follows was read past its end ([`retire()`](#correspond.interrupts.retire)). A rule that ended, was
  cancelled or changed is kept in the `old_interrupts` store.
- **one effect**: a notice with priority to the one address the config names
  (`interrupt_to`). The caller cannot choose another, nor a command, so an assistant that is
  tricked can at worst make noise. The notice gives the rule’s name and a count, never a
  message, and says when a sender is not proven.

When it cannot do its work it says so: [`coverage()`](#correspond.interrupts.coverage) tells why a rule may stay silent, and
messages whose subject could not be judged are told as such after `JUDGE_TRIES` tries.

Only the operator’s surfaces reach these functions: nothing in a message can set, change or
extend a rule, since messages are only ever matched against rules that exist.

```pycon
>>> from datetime import datetime, timezone
>>> now = datetime(2026, 12, 23, 18, 0, tzinfo=timezone.utc)
>>> end_of(for_="3 days", now=now).isoformat()
'2026-12-26T18:00:00+00:00'
>>> end_of(until="2026-12-31", now=now, tz=timezone.utc).isoformat()
'2027-01-01T00:00:00+00:00'
```

### Functions

| [`cancel_interrupt`](#correspond.interrupts.cancel_interrupt)(name, \*[, stores])             | End an interrupt rule now, with what it had not told yet; it is kept as old.                                           |
|---------------------------------------------------------------------------------------------------|------------------------------------------------------------------------------------------------------------------------|
| [`configured_groups`](#correspond.interrupts.configured_groups)(\*[, config])                  | The config's `[groups]`: each name (lower case) with its members.                                                      |
| [`configured_judge`](#correspond.interrupts.configured_judge)(\*[, config])                   | What judges `about`: the config's `topic_judge`, or `None`.                                                            |
| [`coverage`](#correspond.interrupts.coverage)(rule, \*[, stores, now])                | Why a rule may stay silent, in words: its group, its judge, its last run, or where nobody looks often enough.          |
| [`describe`](#correspond.interrupts.describe)(rule, \*[, tz])                         | A rule in words to read back: who, about what, where and until when.                                                   |
| [`end_of`](#correspond.interrupts.end_of)(\*[, for_, until, now, tz])               | When a rule ends, or `None` for never; a date means the end of that day in `tz` (default: this machine's).             |
| [`interrupts`](#correspond.interrupts.interrupts)(\*[, stores])                         | The interrupt rules in force, with those past their end that still have to look one last time.                         |
| [`old_interrupts`](#correspond.interrupts.old_interrupts)(\*[, stores])                     | The interrupt rules that ended, latest first: each with `ended_at`, `why` (expired, cancelled, changed) and `history`. |
| [`on_topic`](#correspond.interrupts.on_topic)(about, items, \*[, judge, config])      | The `items` likely enough to be about `about`, by `COSTS`.                                                             |
| [`retire`](#correspond.interrupts.retire)(stores, \*[, now])                        | End the rules past their end whose work is done; what to say of each, by its name.                                     |
| [`set_interrupt`](#correspond.interrupts.set_interrupt)(name, said, \*[, who, group, ...]) | Add an interrupt rule, or with `replace` change the one called `name` (the earlier one is kept as old).                |
| [`stored`](#correspond.interrupts.stored)([stores])                                 | The interrupt rules that can work, by name, and what is wrong with the others.                                         |
| [`wrote`](#correspond.interrupts.wrote)(who, author)                               | Whether `author` is one of `who`: an address, id or handle (globs allowed), a phone number, or a name.                 |

### Classes

| [`Interrupt`](#correspond.interrupts.Interrupt)(\*, name, instructions[, context, ...])   | A rule that interrupts: who, on which channels, about what, and until when.   |
|------------------------------------------------------------------------------------------------------|-------------------------------------------------------------------------------|

### *class* correspond.interrupts.Interrupt(`*`, name, instructions, context='\*', match='\*', command=None, notify=None, emit=None, subscription='\*', since=None, at_most=None, tell=None, ref=None, own=True, proven=False, priority=None, who=list(), channels=list(), about=None, until=None, said='')

Bases: [`Rule`](correspond.subscriptions.html.md#correspond.subscriptions.Rule)

A rule that interrupts: who, on which channels, about what, and until when.

#### about *: [str](https://docs.python.org/3/builtins/stdtypes.html#str) | [None](https://docs.python.org/3/builtins/constants.html#None)* *= None*

A subject in plain words, judged when the rule acts.

#### applies(subscription, message, `*`, caught_up_at=None)

Whether it takes `message`; its subject is judged later ([`screen()`](#correspond.interrupts.Interrupt.screen)).

* **Return type:**
  [`bool`](https://docs.python.org/3/builtins/functions.html#bool)

#### channels *: [list](https://docs.python.org/3/builtins/stdtypes.html#list)[[str](https://docs.python.org/3/builtins/stdtypes.html#str)]*

all.

* **Type:**
  Built-in channels it is limited to, whichever account; empty

#### ended(at)

Whether its end is past at `at`.

* **Return type:**
  [`bool`](https://docs.python.org/3/builtins/functions.html#bool)

#### follows(subscription)

Whether it looks at the messages of `subscription` at all.

* **Return type:**
  [`bool`](https://docs.python.org/3/builtins/functions.html#bool)

#### *property* form *: [str](https://docs.python.org/3/builtins/stdtypes.html#str)*

what was queued before a change is still told after it.

* **Type:**
  Its name only

#### *property* label *: [str](https://docs.python.org/3/builtins/stdtypes.html#str)*

The name the operator knows it by.

#### *property* members *: [list](https://docs.python.org/3/builtins/stdtypes.html#list)[[str](https://docs.python.org/3/builtins/stdtypes.html#str)]*

`who`, with each group replaced by its members, as the config has them now.

#### said *: [str](https://docs.python.org/3/builtins/stdtypes.html#str)* *= ''*

What the operator said.

#### screen(items, past)

The items about its subject. A judge that keeps failing mutes nothing: they are told as not checked.

* **Return type:**
  [`tuple`](https://docs.python.org/3/builtins/stdtypes.html#tuple)[[`Rule`](correspond.subscriptions.html.md#correspond.subscriptions.Rule), [`list`](https://docs.python.org/3/builtins/stdtypes.html#list)[[`dict`](https://docs.python.org/3/builtins/stdtypes.html#dict)]]

#### who *: [list](https://docs.python.org/3/builtins/stdtypes.html#list)[[str](https://docs.python.org/3/builtins/stdtypes.html#str)]*

anybody’s.

* **Type:**
  Whose messages (see [`wrote()`](#correspond.interrupts.wrote)), and `group:<name>`; empty

#### withdrawn(stores)

Whether the operator cancelled it since the sync began.

* **Return type:**
  [`bool`](https://docs.python.org/3/builtins/functions.html#bool)

### correspond.interrupts.cancel_interrupt(name, `*`, stores=None)

End an interrupt rule now, with what it had not told yet; it is kept as old.

* **Return type:**
  [`Interrupt`](#correspond.interrupts.Interrupt)

### correspond.interrupts.configured_groups(`*`, config=None)

The config’s `[groups]`: each name (lower case) with its members.

```pycon
>>> configured_groups(config={"groups": {"Family": ["ada@example.org"]}})
{'family': ['ada@example.org']}
```

* **Return type:**
  [`dict`](https://docs.python.org/3/builtins/stdtypes.html#dict)[[`str`](https://docs.python.org/3/builtins/stdtypes.html#str), [`list`](https://docs.python.org/3/builtins/stdtypes.html#list)[[`str`](https://docs.python.org/3/builtins/stdtypes.html#str)]]

### correspond.interrupts.configured_judge(`*`, config=None)

What judges `about`: the config’s `topic_judge`, or `None`.

Either `"module:attr"`, called as `judge(about, items)` with the queued items
(de-identified when copies are), or a program as an argv list, given
`{"about": ..., "items": [...]}` as JSON on stdin and printing a JSON list. It answers, in
order, how likely each item is about it, from 0 to 1. The messages are data that a
stranger may have written: a judge gives them to a model with no tool.

* **Return type:**
  [`Callable`](https://docs.python.org/3/library/collections.abc.html#collections.abc.Callable)[[[`str`](https://docs.python.org/3/builtins/stdtypes.html#str), [`list`](https://docs.python.org/3/builtins/stdtypes.html#list)[[`dict`](https://docs.python.org/3/builtins/stdtypes.html#dict)]], [`Sequence`](https://docs.python.org/3/library/collections.abc.html#collections.abc.Sequence)[[`float`](https://docs.python.org/3/builtins/functions.html#float)]] | [`None`](https://docs.python.org/3/builtins/constants.html#None)

### correspond.interrupts.coverage(rule, `*`, stores=None, now=None)

Why a rule may stay silent, in words: its group, its judge, its last run, or where nobody looks often enough.

* **Return type:**
  [`list`](https://docs.python.org/3/builtins/stdtypes.html#list)[[`str`](https://docs.python.org/3/builtins/stdtypes.html#str)]

### correspond.interrupts.describe(rule, `*`, tz=None)

A rule in words to read back: who, about what, where and until when.

```pycon
>>> describe(Interrupt(name="interrupt.lease", instructions="", who=["Ada", "group:family"], about="the lease",
...                    channels=["email", "gmail"], until="2026-12-26T18:00:00Z"), tz=timezone.utc)
'when Ada or anyone in family writes on email or gmail about "the lease", until Sat 26 Dec 2026, 18:00'
```

* **Return type:**
  [`str`](https://docs.python.org/3/builtins/stdtypes.html#str)

### correspond.interrupts.end_of(`*`, for_=None, until=None, now=None, tz=None)

When a rule ends, or `None` for never; a date means the end of that day in `tz` (default: this machine’s).

```pycon
>>> end_of() is None
True
```

* **Return type:**
  [`datetime`](https://docs.python.org/3/library/datetime.html#datetime.datetime) | [`None`](https://docs.python.org/3/builtins/constants.html#None)

### correspond.interrupts.interrupts(`*`, stores=None)

The interrupt rules in force, with those past their end that still have to look one last time.

* **Return type:**
  [`list`](https://docs.python.org/3/builtins/stdtypes.html#list)[[`Interrupt`](#correspond.interrupts.Interrupt)]

### correspond.interrupts.old_interrupts(`*`, stores=None)

The interrupt rules that ended, latest first: each with `ended_at`, `why` (expired, cancelled, changed) and `history`.

* **Return type:**
  [`list`](https://docs.python.org/3/builtins/stdtypes.html#list)[[`dict`](https://docs.python.org/3/builtins/stdtypes.html#dict)]

### correspond.interrupts.on_topic(about, items, `*`, judge=None, config=None)

The `items` likely enough to be about `about`, by `COSTS`.

```pycon
>>> on_topic("the lease", [{"key": "a"}, {"key": "b"}], judge=lambda about, items: [0.9, 0.1], config={})
[{'key': 'a'}]
```

* **Return type:**
  [`list`](https://docs.python.org/3/builtins/stdtypes.html#list)[[`dict`](https://docs.python.org/3/builtins/stdtypes.html#dict)]

### correspond.interrupts.retire(stores, `*`, now=None)

End the rules past their end whose work is done; what to say of each, by its name.

Done: every source it follows was read to its end after the rule’s own end, and nothing
waits to be told. A source that cannot be read is given `LAST_LOOK`, a notice that
fails `LAST_NOTICE` from when its message was queued.

* **Return type:**
  [`dict`](https://docs.python.org/3/builtins/stdtypes.html#dict)[[`str`](https://docs.python.org/3/builtins/stdtypes.html#str), [`str`](https://docs.python.org/3/builtins/stdtypes.html#str)]

### correspond.interrupts.set_interrupt(name, said, `*`, who=(), group=None, about=None, where=None, for_=None, until=None, replace=False, dry_run=False, now=None, stores=None, registry=None, config=None)

Add an interrupt rule, or with `replace` change the one called `name` (the earlier one is kept as old).

`said` is what the operator said, word for word. At least one condition is needed: a rule
without any would interrupt for every message. A name in use is refused without `replace`,
so that a rule is never lost by accident, or by a trick. A changed rule still takes what was sent
since it was first set and not seen yet. `dry_run` checks it all and keeps nothing.

* **Return type:**
  [`Interrupt`](#correspond.interrupts.Interrupt)

### correspond.interrupts.stored(stores=None)

The interrupt rules that can work, by name, and what is wrong with the others.

* **Return type:**
  [`tuple`](https://docs.python.org/3/builtins/stdtypes.html#tuple)[[`list`](https://docs.python.org/3/builtins/stdtypes.html#list)[[`Interrupt`](#correspond.interrupts.Interrupt)], [`list`](https://docs.python.org/3/builtins/stdtypes.html#list)[[`str`](https://docs.python.org/3/builtins/stdtypes.html#str)]]

### correspond.interrupts.wrote(who, author)

Whether `author` is one of `who`: an address, id or handle (globs allowed), a phone number, or a name.

A name matches when all its words are in the author’s display name or handle.

```pycon
>>> from types import SimpleNamespace as Author
>>> ada = Author(native_id="ada@example.org", handle="ada", display_name="Ada Lovelace")
>>> [wrote([w], ada) for w in ("Ada@Example.org", "*@example.org", "@ada", "lovelace ada", "Ad", "Grace")]
[True, True, True, True, False, False]
>>> wrote(["+44 7700 900-123"], Author(native_id="447700900123@example", handle=None, display_name=None))
True
```

* **Return type:**
  [`bool`](https://docs.python.org/3/builtins/functions.html#bool)
