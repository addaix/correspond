# correspond.subscriptions

Subscriptions: the conversations you follow, kept as a local copy that `sync` brings up to date.

A **subscription** names a conversation reference to follow (`github:example/app`,
`slack:dev`, `email:?folder=Lists`), under a short `name` and an optional
`context` (`cosmograph`, `billing`) that groups subscriptions for the processing
rules. [`sync()`](#correspond.subscriptions.sync) brings each one’s **local copy** up to date: one record per message,
keyed by the message, so running it twice stores each message once, and an edited message
replaces its earlier copy. It only reads the channels; what a rule then does is the operator’s choice (below).

How a subscription is brought up to date depends on what its channel can do:

- a channel that **listens** is polled from the subscription’s own cursor, apart from
  `correspond listen`’s; until a first read of the conversation (from the subscription’s
  `since`) has worked, each sync tries it again. A message the channel reports deleted
  keeps its copy, marked `native["deleted"]`. A channel says a message is deleted in
  its `native`: `revoked` (the message with this id was deleted: its copy is marked)
  or `deleted` (the same for a stored copy; otherwise a placeholder of a deletion that
  names no stored message, kept and never queued for the rules).
- a channel that only **reads**, or whose listen hands each message to one consumer only
  ([`CONSUMING_LISTEN`](#correspond.subscriptions.CONSUMING_LISTEN): Signal, Telegram’s `getUpdates`; polling them here would
  take messages from `correspond listen`), is read from the newest time already copied.
  A channel that caps a read (keeping the newest N) can leave a gap when more than N
  messages arrive between two syncs: sync often enough.

**Processing rules** say what should happen to new messages of a context: a rule has
English `instructions` (what to extract, which artifact to update), a `context` glob,
a `match` pattern in the routing grammar (`*?author=github:ada`, see
[`correspond.routing`](correspond.routing.html.md#module-correspond.routing)) and, optionally, a shell `command`. Every new message, and
every message whose content changed, that a rule matches becomes a **work item** (queued
before the copy is written, so a crash between the two loses nothing). With `process`,
a rule’s command is then run on its pending items, as JSON on stdin (the messages are data,
never pasted into the command line); exit status 0 settles exactly the items it was given.
Without a command, an agent takes them with [`pending()`](#correspond.subscriptions.pending) and settles them with
[`done()`](#correspond.subscriptions.done).

**A rule acts in one way**: `command` (above), `notify` (a short notice sent to a
reference such as `ntfy:`, which says how many messages on which channel, never their
text) or `emit` (an event for a scheduler, by default `whenthen emit`); each settles
the items it handed over ([`correspond.reactions`](correspond.reactions.html.md#module-correspond.reactions)). [`watch()`](#correspond.subscriptions.watch) makes a subscription
and such a rule in one call: “listen to this, and when that happens, do this”.

**What a message may set off** is fixed beforehand by the operator, never by the message.
An acting rule takes no message whose sender check failed (`forged`), and one that runs or
emits takes only proven senders, unless its `match` names the `grade` itself; what it did
not take waits in the queue, where you can see it. An item queued while the rule was another one (another `match`, another kind of action) is not
handed to the new one. A [`watch()`](#correspond.subscriptions.watch) takes none of your own messages unless asked to. `at_most` is how often it may act: what comes sooner waits and is
handed over together. Each run is kept in the rule’s [`rule_history()`](#correspond.subscriptions.rule_history), and `tell` names
where a notice of it goes. `sync(due=True)` acts only on rules that have an `at_most`, so
a rule written for a daily sync is not run every minute by a frequent one.

**Pace.** A subscription may say how often it is worth asking (`every`; else the config’s
`sync_every`, else an hour). `sync(due=True)` fetches only those whose time has come, so
one scheduled job that runs often serves them all, each at its own pace.

**No scheduler lives here, and no lock**: the caller that owns the stores serialises runs
([`correspond.tools.sync()`](correspond.tools.html.md#correspond.tools.sync) holds a lock under the data root for the whole run).

The state is a mall of stores (`stores=`): `subscriptions`, `rules`, `copies`,
`state` and `queue`, keyed by logical names (`demo`, `demo/<message>`); by default
JSON records under the data root ([`default_stores()`](#correspond.subscriptions.default_stores)), a `dict` each in tests.

```pycon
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
```

### Module Attributes

| [`STORE_KINDS`](#correspond.subscriptions.STORE_KINDS)      | The stores of the mall, and the data-root folder each lives in by default.   |
|-------------------------------------------------------------------|------------------------------------------------------------------------------|
| [`CONSUMING_LISTEN`](#correspond.subscriptions.CONSUMING_LISTEN) | sync reads them instead.                                                     |

### Functions

| [`default_name`](#correspond.subscriptions.default_name)(ref)                                 | A subscription name made from a reference.                                                                                                                                  |
|----------------------------------------------------------------------------------------------------|-----------------------------------------------------------------------------------------------------------------------------------------------------------------------------|
| [`default_stores`](#correspond.subscriptions.default_stores)(\*[, data_dir])                    | Atomically written JSON records under the data root, one folder per store (see [`STORE_KINDS`](#correspond.subscriptions.STORE_KINDS)).                               |
| [`done`](#correspond.subscriptions.done)(rule[, keys, expected, stores])              | Settle work items (`keys`, or every pending item of `rule`): they leave the queue.                                                                                          |
| [`find`](#correspond.subscriptions.find)(name_or_ref, \*[, stores])                   | The subscription with this name, else the one following this reference.                                                                                                     |
| [`memory_stores`](#correspond.subscriptions.memory_stores)()                                   | Plain dicts: for tests and for a sync that keeps nothing.                                                                                                                   |
| [`message_key`](#correspond.subscriptions.message_key)(conversation, message_id)             | The name of a message within a copy: its conversation and its id.                                                                                                           |
| [`parse_every`](#correspond.subscriptions.parse_every)(text, \*[, what])                     | A pace such as `5m`, `6h`, `1d`: one number and a unit, a minute at least.                                                                                                  |
| [`pending`](#correspond.subscriptions.pending)([rule, limit, stores])                    | The pending work items (of one rule, or all), oldest message first, each with its `key`.                                                                                    |
| [`remove_rule`](#correspond.subscriptions.remove_rule)(name, \*[, stores])                   | Delete a processing rule (its pending work items stay).                                                                                                                     |
| [`rewrite_copies`](#correspond.subscriptions.rewrite_copies)(\*[, write, stores, deidentify])   | De-identify what versions up to 0.0.123 left as it came in the copies and the work items they de-identified: a message's HTML form (`native.html`) and a Drive file's path. |
| [`rule_history`](#correspond.subscriptions.rule_history)(name, \*[, stores])                  | The latest runs of a rule, oldest first: when, how many messages, whether it worked and what it said.                                                                       |
| [`rules`](#correspond.subscriptions.rules)(\*[, stores])                               | Every processing rule that can be read, by name.                                                                                                                            |
| [`search`](#correspond.subscriptions.search)([query, name, since, limit, stores, ...])  | Messages of the local copies whose text, title or author has every word of `query`; newest first.                                                                           |
| [`searchable_text`](#correspond.subscriptions.searchable_text)(record)                           | The text a search looks in: the message, its title or subject, its author's names.                                                                                          |
| [`set_rule`](#correspond.subscriptions.set_rule)(name, instructions, \*[, context, ...])  | Add or replace a processing rule; a `match` that could never match is refused.                                                                                              |
| [`status`](#correspond.subscriptions.status)(\*[, stores])                              | Each subscription with its sync state: messages copied, last sync, newest message, last error, its pace and when it is next due.                                            |
| [`subscribe`](#correspond.subscriptions.subscribe)(ref, \*[, name, context, since, ...])   | Follow `ref` (stored in its canonical form) under `name`, asked `every` so often by `sync(due=True)`.                                                                       |
| [`subscriptions`](#correspond.subscriptions.subscriptions)(\*[, stores])                       | Every subscription that can be read, by name.                                                                                                                               |
| [`sync`](#correspond.subscriptions.sync)([names, due, process, limit, stores, ...])   | Bring the local copy of every subscription (or those named) up to date; idempotent.                                                                                         |
| [`thread`](#correspond.subscriptions.thread)(name, message_id, \*[, conversation, ...]) | A message and the rest of its thread, from the local copy of subscription `name` (nothing is contacted); oldest first.                                                      |
| [`unsubscribe`](#correspond.subscriptions.unsubscribe)(name_or_ref, \*[, keep_copy, stores]) | Stop following a subscription; its local copy stays unless `keep_copy` is false.                                                                                            |
| [`watch`](#correspond.subscriptions.watch)(ref, \*[, name, instructions, match, ...])  | Listen to `ref` and, for each new message that <br/><br/>```<br/>``<br/>```<br/><br/>match\`\`es, run a command, send a notice or emit an event.                            |
| [`window`](#correspond.subscriptions.window)(name, around, \*[, minutes, ...])          | The copied messages of subscription `name` sent within `minutes` either side of `around`; oldest first (nothing is contacted).                                              |

### Classes

| [`CommandResult`](#correspond.subscriptions.CommandResult)(\*, rule, items, ok[, ...])          | What one rule's command did with the items it was given.                          |
|-----------------------------------------------------------------------------------------------------|-----------------------------------------------------------------------------------|
| [`Rule`](#correspond.subscriptions.Rule)(\*, name, instructions[, context, ...])       | What to do with the new messages of a context that match a pattern.               |
| [`Subscription`](#correspond.subscriptions.Subscription)(\*, name, ref[, context, since, ...]) | A conversation followed under a name, in a context, from a time.                  |
| [`SyncReport`](#correspond.subscriptions.SyncReport)(\*[, results, commands, problems, ...]) | Every subscription's result, every rule command's result, and unreadable records. |
| [`SyncResult`](#correspond.subscriptions.SyncResult)(\*, name, ref[, ok, new, changed, ...]) | What one subscription's sync did (or why it failed).                              |

### correspond.subscriptions.CONSUMING_LISTEN *= frozenset({'signal', 'telegram'})*

sync reads them instead.

* **Type:**
  Channels whose listen hands each message to one consumer only

### *class* correspond.subscriptions.CommandResult(`*`, rule, items, ok, retryable=True, note='', kept=None, taken=None)

Bases: [`object`](https://docs.python.org/3/builtins/functions.html#object)

What one rule’s command did with the items it was given.

#### kept *: [str](https://docs.python.org/3/builtins/stdtypes.html#str) | [None](https://docs.python.org/3/builtins/constants.html#None)* *= None*

what the
rule’s history keeps. `None`: all of `note`.

* **Type:**
  `note` without what the program said itself, which may quote a message

#### taken *: [list](https://docs.python.org/3/builtins/stdtypes.html#list)[[str](https://docs.python.org/3/builtins/stdtypes.html#str)] | [None](https://docs.python.org/3/builtins/constants.html#None)* *= None*

all if `ok`, else none.

* **Type:**
  The keys of the items it took, when it took only some; `None`

### *class* correspond.subscriptions.Rule(`*`, name, instructions, context='\*', match='\*', command=None, notify=None, emit=None, subscription='\*', since=None, at_most=None, tell=None, ref=None, own=True, proven=False, priority=None)

Bases: [`object`](https://docs.python.org/3/builtins/functions.html#object)

What to do with the new messages of a context that match a pattern.

#### *property* action *: [str](https://docs.python.org/3/builtins/stdtypes.html#str) | [None](https://docs.python.org/3/builtins/constants.html#None)*

an agent takes its items.

* **Type:**
  Which of [`correspond.reactions.KINDS`](correspond.reactions.html.md#correspond.reactions.KINDS) it does; `None`

#### applies(subscription, message, `*`, caught_up_at=None)

Whether this rule takes `message` of `subscription` (see [`predates()`](#correspond.subscriptions.Rule.predates) for when).

`caught_up_at` is when the source was last read to its end.

* **Return type:**
  [`bool`](https://docs.python.org/3/builtins/functions.html#bool)

#### at_most *: [str](https://docs.python.org/3/builtins/stdtypes.html#str) | [None](https://docs.python.org/3/builtins/constants.html#None)* *= None*

at every sync, but never at a `due` one.

* **Type:**
  How often it may act (`5m`); `None`

#### emit *: [str](https://docs.python.org/3/builtins/stdtypes.html#str) | [None](https://docs.python.org/3/builtins/constants.html#None)* *= None*

The event type handed to the scheduler, instead of a command.

#### follows(subscription)

Whether this rule looks at the messages of `subscription` at all.

* **Return type:**
  [`bool`](https://docs.python.org/3/builtins/functions.html#bool)

#### *property* form *: [str](https://docs.python.org/3/builtins/stdtypes.html#str)*

What tells the items queued for this rule from those of an earlier one of the same name.

#### notify *: [str](https://docs.python.org/3/builtins/stdtypes.html#str) | [None](https://docs.python.org/3/builtins/constants.html#None)* *= None*

Where a notice is sent (a reference), instead of a command.

#### own *: [bool](https://docs.python.org/3/builtins/functions.html#bool)* *= True*

Whether it takes your own messages too (a notice never does).

#### predates(message, `*`, caught_up_at)

Whether `message` may have been there before this rule was set.

By its date, where the platform gives it. Where it does not (`DATED_BY_OTHERS`),
only until the source was once read to its end after that (`caught_up_at`): what
comes later is new whatever date it has.

* **Return type:**
  [`bool`](https://docs.python.org/3/builtins/functions.html#bool)

#### priority *: [str](https://docs.python.org/3/builtins/stdtypes.html#str) | [None](https://docs.python.org/3/builtins/constants.html#None)* *= None*

The priority of its notices, where the channel has one.

#### proven *: [bool](https://docs.python.org/3/builtins/functions.html#bool)* *= False*

Whether its command or event takes proven senders only ([`watch()`](#correspond.subscriptions.watch) and the
`set-rule` command switch it on; a rule stored before it existed has it off).

#### ref *: [str](https://docs.python.org/3/builtins/stdtypes.html#str) | [None](https://docs.python.org/3/builtins/constants.html#None)* *= None*

Only of the subscription that follows this reference, whatever its name.

#### screen(items, past)

The items to act on, and the rule to act with: a last look at the queue before acting.

What it leaves out is settled. `past` is the rule’s own state, kept after the run.

* **Return type:**
  [`tuple`](https://docs.python.org/3/builtins/stdtypes.html#tuple)[[`Rule`](#correspond.subscriptions.Rule), [`list`](https://docs.python.org/3/builtins/stdtypes.html#list)[[`dict`](https://docs.python.org/3/builtins/stdtypes.html#dict)]]

#### since *: [str](https://docs.python.org/3/builtins/stdtypes.html#str) | [None](https://docs.python.org/3/builtins/constants.html#None)* *= None*

it is the backlog, not news
([`predates()`](#correspond.subscriptions.Rule.predates)).

* **Type:**
  What a source held before this time is not taken

#### subscription *: [str](https://docs.python.org/3/builtins/stdtypes.html#str)* *= '\*'*

A glob over subscription names.

#### tell *: [str](https://docs.python.org/3/builtins/stdtypes.html#str) | [None](https://docs.python.org/3/builtins/constants.html#None)* *= None*

Where a notice goes each time its command ran or its event was emitted (a reference).

#### trusts(grade)

Whether a sender of this `grade` is sure enough for this rule to act.

The grade is of the account that posted. On a platform where others may edit a
message (GitHub), the author is still the one who first wrote it.

* **Return type:**
  [`bool`](https://docs.python.org/3/builtins/functions.html#bool)

#### withdrawn(stores)

Whether it was taken back since the sync began (an interrupt rule may be, by voice).

* **Return type:**
  [`bool`](https://docs.python.org/3/builtins/functions.html#bool)

### correspond.subscriptions.STORE_KINDS *= {'copies': 'copies', 'interrupts': 'interrupts', 'old_interrupts': 'old-interrupts', 'queue': 'queue', 'rules': 'rules', 'state': 'sync-state', 'subscriptions': 'subscriptions'}*

The stores of the mall, and the data-root folder each lives in by default.

### *class* correspond.subscriptions.Subscription(`*`, name, ref, context='', since=None, added_at=None, every=None)

Bases: [`object`](https://docs.python.org/3/builtins/functions.html#object)

A conversation followed under a name, in a context, from a time.

#### every *: [str](https://docs.python.org/3/builtins/stdtypes.html#str) | [None](https://docs.python.org/3/builtins/constants.html#None)* *= None*

the config’s `sync_every`.

* **Type:**
  How often it is worth asking (`15m`, `6h`); `None`

### *class* correspond.subscriptions.SyncReport(`*`, results=list(), commands=list(), problems=list(), not_due=list(), waiting=dict(), ended=dict())

Bases: [`object`](https://docs.python.org/3/builtins/functions.html#object)

Every subscription’s result, every rule command’s result, and unreadable records.

#### ended *: [dict](https://docs.python.org/3/builtins/stdtypes.html#dict)[[str](https://docs.python.org/3/builtins/stdtypes.html#str), [str](https://docs.python.org/3/builtins/stdtypes.html#str)]*

The interrupt rules that ended with this sync, each with what it says of it.

#### *property* needs_operator *: [bool](https://docs.python.org/3/builtins/functions.html#bool)*

Whether something failed that retrying will not fix.

#### not_due *: [list](https://docs.python.org/3/builtins/stdtypes.html#list)[[str](https://docs.python.org/3/builtins/stdtypes.html#str)]*

Names of the subscriptions left alone because they were not due.

#### waiting *: [dict](https://docs.python.org/3/builtins/stdtypes.html#dict)[[str](https://docs.python.org/3/builtins/stdtypes.html#str), [str](https://docs.python.org/3/builtins/stdtypes.html#str)]*

the rule’s name, and why it did not act now.

* **Type:**
  Rules with items that wait

### *class* correspond.subscriptions.SyncResult(`*`, name, ref, ok=True, new=0, changed=0, deleted=0, seen=0, total=0, queued=0, method='', error=None, error_kind=None, retryable=False, notes=list())

Bases: [`object`](https://docs.python.org/3/builtins/functions.html#object)

What one subscription’s sync did (or why it failed).

### correspond.subscriptions.default_name(ref)

A subscription name made from a reference.

```pycon
>>> default_name("github:example/App#12")
'github-example-app-12'
```

* **Return type:**
  [`str`](https://docs.python.org/3/builtins/stdtypes.html#str)

### correspond.subscriptions.default_stores(`*`, data_dir=None)

Atomically written JSON records under the data root, one folder per store (see [`STORE_KINDS`](#correspond.subscriptions.STORE_KINDS)).

* **Return type:**
  [`dict`](https://docs.python.org/3/builtins/stdtypes.html#dict)[[`str`](https://docs.python.org/3/builtins/stdtypes.html#str), [`MutableMapping`](https://docs.python.org/3/library/collections.abc.html#collections.abc.MutableMapping)]

### correspond.subscriptions.done(rule, keys=None, `*`, expected=None, stores=None)

Settle work items (`keys`, or every pending item of `rule`): they leave the queue. How many did.

`expected` maps a key to the `queued_at` its handler was given: an item queued
again since (its message changed) stays pending.

* **Return type:**
  [`int`](https://docs.python.org/3/builtins/functions.html#int)

### correspond.subscriptions.find(name_or_ref, `*`, stores=None)

The subscription with this name, else the one following this reference.

* **Return type:**
  [`Subscription`](#correspond.subscriptions.Subscription)

### correspond.subscriptions.memory_stores()

Plain dicts: for tests and for a sync that keeps nothing.

* **Return type:**
  [`dict`](https://docs.python.org/3/builtins/stdtypes.html#dict)[[`str`](https://docs.python.org/3/builtins/stdtypes.html#str), [`MutableMapping`](https://docs.python.org/3/library/collections.abc.html#collections.abc.MutableMapping)]

### correspond.subscriptions.message_key(conversation, message_id)

The name of a message within a copy: its conversation and its id.

* **Return type:**
  [`str`](https://docs.python.org/3/builtins/stdtypes.html#str)

### correspond.subscriptions.parse_every(text, `*`, what='every')

A pace such as `5m`, `6h`, `1d`: one number and a unit, a minute at least.

```pycon
>>> parse_every("15m"), parse_every("2h")
(datetime.timedelta(seconds=900), datetime.timedelta(seconds=7200))
>>> parse_every("10s")
Traceback (most recent call last):
    ...
correspond.errors.CorrespondError: every is a number and a unit (m, min, h, d, w), a minute at least, such as 15m or 6h; not '10s'
```

* **Return type:**
  [`timedelta`](https://docs.python.org/3/library/datetime.html#datetime.timedelta)

### correspond.subscriptions.pending(rule=None, `*`, limit=None, stores=None)

The pending work items (of one rule, or all), oldest message first, each with its `key`.

* **Return type:**
  [`list`](https://docs.python.org/3/builtins/stdtypes.html#list)[[`dict`](https://docs.python.org/3/builtins/stdtypes.html#dict)]

### correspond.subscriptions.remove_rule(name, `*`, stores=None)

Delete a processing rule (its pending work items stay).

* **Return type:**
  [`Rule`](#correspond.subscriptions.Rule)

### correspond.subscriptions.rewrite_copies(`*`, write=False, stores=None, deidentify='configured')

De-identify what versions up to 0.0.123 left as it came in the copies and the work items they de-identified: a message’s HTML form (`native.html`) and a Drive file’s path.

The result is what [`sync()`](#correspond.subscriptions.sync) stores today, without waiting for the message to change:
the HTML form is left out (its words, de-identified, are the text where that is blank),
the path is the text, and its parts are de-identified. A body that is HTML, which versions
up to 0.0.126 de-identified with its markup, stays as it is until its message changes: a
name that a tag cuts cannot be told from the surrogates beside it. `html_bodies` counts
those. Without `write` it only counts, and calls no de-identifier.
`{"written", "copies", "work_items", "fields", "html_bodies", "unreadable"}`: how many
records, how many hold each field, and the keys that could not be read.
Records are written a batch at a time, each whole, so a run cut short is run again. One
that was settled, removed or written again since it was read is left alone. The caller
serialises it with [`sync()`](#correspond.subscriptions.sync).

* **Return type:**
  [`dict`](https://docs.python.org/3/builtins/stdtypes.html#dict)

### correspond.subscriptions.rule_history(name, `*`, stores=None)

The latest runs of a rule, oldest first: when, how many messages, whether it worked and what it said.

* **Return type:**
  [`list`](https://docs.python.org/3/builtins/stdtypes.html#list)[[`dict`](https://docs.python.org/3/builtins/stdtypes.html#dict)]

### correspond.subscriptions.rules(`*`, stores=None)

Every processing rule that can be read, by name.

* **Return type:**
  [`list`](https://docs.python.org/3/builtins/stdtypes.html#list)[[`Rule`](#correspond.subscriptions.Rule)]

### correspond.subscriptions.search(query='', `*`, name=None, since=None, limit=20, stores=None, deidentify='configured')

Messages of the local copies whose text, title or author has every word of `query`; newest first.

An empty query lists the newest messages. `name` keeps one subscription’s copy;
`since` keeps messages sent or edited at or after that time. With a de-identifier
(see [`sync()`](#correspond.subscriptions.sync)) the query is de-identified the same way first, learning nothing,
so a name finds the messages that hold its surrogate. Each result carries its
`subscription` and that subscription’s `context`.

* **Return type:**
  [`list`](https://docs.python.org/3/builtins/stdtypes.html#list)[[`dict`](https://docs.python.org/3/builtins/stdtypes.html#dict)]

### correspond.subscriptions.searchable_text(record)

The text a search looks in: the message, its title or subject, its author’s names.

* **Return type:**
  [`str`](https://docs.python.org/3/builtins/stdtypes.html#str)

### correspond.subscriptions.set_rule(name, instructions, `*`, context='\*', match='\*', command=None, notify=None, emit=None, subscription='\*', since=None, at_most=None, tell=None, ref=None, own=True, proven=False, stores=None, registry=None)

Add or replace a processing rule; a `match` that could never match is refused.

At most one of `command`, `notify` and `emit`: two actions on the same messages
are two rules, so that one failing never repeats the other. `at_most` (`5m`, `1d`)
is how often it may act, and lets `sync(due=True)` run it; `tell` is where a notice of
each run of its command or event goes. `ref` ties it to the subscription following that
reference, `own=False` leaves your own messages out, and `proven=True` holds back from a command or
event the messages whose sender is not proven.

* **Return type:**
  [`Rule`](#correspond.subscriptions.Rule)

### correspond.subscriptions.status(`*`, stores=None)

Each subscription with its sync state: messages copied, last sync, newest message, last error, its pace and when it is next due.

* **Return type:**
  [`list`](https://docs.python.org/3/builtins/stdtypes.html#list)[[`dict`](https://docs.python.org/3/builtins/stdtypes.html#dict)]

### correspond.subscriptions.subscribe(ref, `*`, name=None, context='', since=None, every=None, stores=None, registry=None)

Follow `ref` (stored in its canonical form) under `name`, asked `every` so often by `sync(due=True)`.

Subscribing again under a name changes its context, `since` or `every`; a name already
following another reference is refused (unsubscribe it first), so one copy never
mixes two conversations. An adapter with a `resolve(ref)` method (WhatsApp on a Mac,
where a chat is named by a slug) stores the stable reference it returns, so a renamed
chat is still followed; the name given stays the default subscription name.

* **Return type:**
  [`Subscription`](#correspond.subscriptions.Subscription)

### correspond.subscriptions.subscriptions(`*`, stores=None)

Every subscription that can be read, by name.

* **Return type:**
  [`list`](https://docs.python.org/3/builtins/stdtypes.html#list)[[`Subscription`](#correspond.subscriptions.Subscription)]

### correspond.subscriptions.sync(names=None, \*, due=False, process=True, limit=None, stores=None, registry=None, run=<function run>, deidentify='configured', actions=None, now=None)

Bring the local copy of every subscription (or those named) up to date; idempotent.

A subscription that fails is reported in its result (`ok` false, `error_kind`,
`retryable`) and the others still sync. Every new or changed message a rule matches
is queued; with `process`, each rule that acts is then given its pending items:
`actions` maps `command`, `notify` and `emit` to what carries them out (default
[`correspond.reactions.default_actions()`](correspond.reactions.html.md#correspond.reactions.default_actions), whose processes `run` starts:
`subprocess.run` by default). With `due`, only the subscriptions whose pace says so
are fetched ([`parse_every()`](#correspond.subscriptions.parse_every)), and only rules with an `at_most` act; a failed fetch or action waits for its next time too. `limit` caps the events
one listen takes. The caller serialises runs over the same stores. The fetches share
one run (`ops.one_run()`: one copy of a local store, #159), which ends before any
rule’s command runs, so no command finds that copy.

`deidentify` (default: what the config file names, else nothing) rewrites the text
of each new or changed message before it is stored, so the copies, the queue and
what a rule’s command receives never hold the original; rules match the original.

* **Return type:**
  [`SyncReport`](#correspond.subscriptions.SyncReport)

### correspond.subscriptions.thread(name, message_id, `*`, conversation=None, include_deleted=False, stores=None)

A message and the rest of its thread, from the local copy of subscription `name` (nothing is contacted); oldest first.

On a GitHub issue or pull request every message of the conversation is in the one
thread. Elsewhere the thread is every copied message of the same conversation with the
same root: a message’s root is its `thread_root`, else the top of its `reply_to`
chain (the lowest id of a cycle), else itself. Only what the copy holds is returned, so
a root or reply that was never synced is missing, and a thread that crosses
conversations (an email thread with several correspondents, each its own
conversation) is only the part in this message’s conversation. A message id can repeat
across the conversations one subscription follows (a whole workspace): then give
`conversation` (`slack:C0DEV`). Deleted messages are left out unless
`include_deleted`. Raises [`CorrespondError`](correspond.errors.html.md#correspond.errors.CorrespondError) when the copy
has no such message, or more than one conversation has it.

* **Return type:**
  [`list`](https://docs.python.org/3/builtins/stdtypes.html#list)[[`dict`](https://docs.python.org/3/builtins/stdtypes.html#dict)]

### correspond.subscriptions.unsubscribe(name_or_ref, `*`, keep_copy=True, stores=None)

Stop following a subscription; its local copy stays unless `keep_copy` is false.

* **Return type:**
  [`Subscription`](#correspond.subscriptions.Subscription)

### correspond.subscriptions.watch(ref, `*`, name=None, instructions=None, match='\*', command=None, notify=None, emit=None, every=None, at_most='5m', tell=None, own=False, stores=None, registry=None)

Listen to `ref` and, for each new message that 

```
``
```

match\`\`es, run a command, send a notice or emit an event.

One subscription (the one already following `ref`, else a new one from now on) and one
rule on it, both named `name`. Messages from before the call do not count. Calling it
again with the same `name` replaces the rule; `every` sets the subscription’s pace.
It acts `at_most` so often: a burst is one action, not many. A command or an event needs
`tell`, where a notice of each run goes (default: the config’s `tell`; `"none"`:
nowhere, the runs are only recorded, see [`rule_history()`](#correspond.subscriptions.rule_history)). Your own messages set
nothing off unless `own`: a command that answers in the conversation would start itself.

* **Return type:**
  [`tuple`](https://docs.python.org/3/builtins/stdtypes.html#tuple)[[`Subscription`](#correspond.subscriptions.Subscription), [`Rule`](#correspond.subscriptions.Rule)]

### correspond.subscriptions.window(name, around, `*`, minutes=30, conversation=None, include_deleted=False, stores=None)

The copied messages of subscription `name` sent within `minutes` either side of `around`; oldest first (nothing is contacted).

`around` is an ISO 8601 time (or a datetime; naive means UTC); `conversation`
keeps one of the conversations the subscription follows (`slack:C0DEV`). A message
counts by when it was sent, not edited; one whose time cannot be read is left out,
and so are deleted ones unless `include_deleted`.

* **Return type:**
  [`list`](https://docs.python.org/3/builtins/stdtypes.html#list)[[`dict`](https://docs.python.org/3/builtins/stdtypes.html#dict)]
