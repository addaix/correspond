# correspond.subscriptions

Subscriptions: the conversations you follow, kept as a local copy that `sync` brings up to date.

A **subscription** names a conversation reference to follow (`github:example/app`,
`slack:dev`, `email:?folder=Lists`), under a short `name` and an optional
`context` (`cosmograph`, `billing`) that groups subscriptions for the processing
rules. [`sync()`](#correspond.subscriptions.sync) brings each one’s **local copy** up to date: one record per message,
keyed by the message, so running it twice stores each message once, and an edited message
replaces its earlier copy. It reads only: nothing is sent anywhere.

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

| [`default_name`](#correspond.subscriptions.default_name)(ref)                                 | A subscription name made from a reference.                                                                                                    |
|----------------------------------------------------------------------------------------------------|-----------------------------------------------------------------------------------------------------------------------------------------------|
| [`default_stores`](#correspond.subscriptions.default_stores)(\*[, data_dir])                    | Atomically written JSON records under the data root, one folder per store (see [`STORE_KINDS`](#correspond.subscriptions.STORE_KINDS)). |
| [`done`](#correspond.subscriptions.done)(rule[, keys, expected, stores])              | Settle work items (`keys`, or every pending item of `rule`): they leave the queue.                                                            |
| [`find`](#correspond.subscriptions.find)(name_or_ref, \*[, stores])                   | The subscription with this name, else the one following this reference.                                                                       |
| [`memory_stores`](#correspond.subscriptions.memory_stores)()                                   | Plain dicts: for tests and for a sync that keeps nothing.                                                                                     |
| [`message_key`](#correspond.subscriptions.message_key)(conversation, message_id)             | The name of a message within a copy: its conversation and its id.                                                                             |
| [`pending`](#correspond.subscriptions.pending)([rule, limit, stores])                    | The pending work items (of one rule, or all), oldest message first, each with its `key`.                                                      |
| [`remove_rule`](#correspond.subscriptions.remove_rule)(name, \*[, stores])                   | Delete a processing rule (its pending work items stay).                                                                                       |
| [`rules`](#correspond.subscriptions.rules)(\*[, stores])                               | Every processing rule that can be read, by name.                                                                                              |
| [`search`](#correspond.subscriptions.search)([query, name, since, limit, stores, ...])  | Messages of the local copies whose text, title or author has every word of `query`; newest first.                                             |
| [`searchable_text`](#correspond.subscriptions.searchable_text)(record)                           | The text a search looks in: the message, its title or subject, its author's names.                                                            |
| [`set_rule`](#correspond.subscriptions.set_rule)(name, instructions, \*[, context, ...])  | Add or replace a processing rule; a `match` that could never match is refused.                                                                |
| [`status`](#correspond.subscriptions.status)(\*[, stores])                              | Each subscription with its sync state: messages copied, last sync, newest message, last error.                                                |
| [`subscribe`](#correspond.subscriptions.subscribe)(ref, \*[, name, context, since, ...])   | Follow `ref` (stored in its canonical form) under `name`.                                                                                     |
| [`subscriptions`](#correspond.subscriptions.subscriptions)(\*[, stores])                       | Every subscription that can be read, by name.                                                                                                 |
| [`sync`](#correspond.subscriptions.sync)([names, process, limit, stores, ...])        | Bring the local copy of every subscription (or those named) up to date; idempotent.                                                           |
| [`thread`](#correspond.subscriptions.thread)(name, message_id, \*[, conversation, ...]) | A message and the rest of its thread, from the local copy of subscription `name` (nothing is contacted); oldest first.                        |
| [`unsubscribe`](#correspond.subscriptions.unsubscribe)(name_or_ref, \*[, keep_copy, stores]) | Stop following a subscription; its local copy stays unless `keep_copy` is false.                                                              |
| [`window`](#correspond.subscriptions.window)(name, around, \*[, minutes, ...])          | The copied messages of subscription `name` sent within `minutes` either side of `around`; oldest first (nothing is contacted).                |

### Classes

| [`CommandResult`](#correspond.subscriptions.CommandResult)(\*, rule, items, ok[, ...])          | What one rule's command did with the items it was given.                          |
|-----------------------------------------------------------------------------------------------------|-----------------------------------------------------------------------------------|
| [`Rule`](#correspond.subscriptions.Rule)(\*, name, instructions[, context, ...])       | What to do with the new messages of a context that match a pattern.               |
| [`Subscription`](#correspond.subscriptions.Subscription)(\*, name, ref[, context, since, ...]) | A conversation followed under a name, in a context, from a time.                  |
| [`SyncReport`](#correspond.subscriptions.SyncReport)(\*[, results, commands, problems])      | Every subscription's result, every rule command's result, and unreadable records. |
| [`SyncResult`](#correspond.subscriptions.SyncResult)(\*, name, ref[, ok, new, changed, ...]) | What one subscription's sync did (or why it failed).                              |

### correspond.subscriptions.CONSUMING_LISTEN *= frozenset({'signal', 'telegram'})*

sync reads them instead.

* **Type:**
  Channels whose listen hands each message to one consumer only

### *class* correspond.subscriptions.CommandResult(`*`, rule, items, ok, retryable=True, note='')

Bases: [`object`](https://docs.python.org/3/builtins/functions.html#object)

What one rule’s command did with the items it was given.

### *class* correspond.subscriptions.Rule(`*`, name, instructions, context='\*', match='\*', command=None)

Bases: [`object`](https://docs.python.org/3/builtins/functions.html#object)

What to do with the new messages of a context that match a pattern.

#### applies(subscription, message)

Whether this rule takes `message` of `subscription`.

* **Return type:**
  [`bool`](https://docs.python.org/3/builtins/functions.html#bool)

### correspond.subscriptions.STORE_KINDS *= {'copies': 'copies', 'queue': 'queue', 'rules': 'rules', 'state': 'sync-state', 'subscriptions': 'subscriptions'}*

The stores of the mall, and the data-root folder each lives in by default.

### *class* correspond.subscriptions.Subscription(`*`, name, ref, context='', since=None, added_at=None)

Bases: [`object`](https://docs.python.org/3/builtins/functions.html#object)

A conversation followed under a name, in a context, from a time.

### *class* correspond.subscriptions.SyncReport(`*`, results=list(), commands=list(), problems=list())

Bases: [`object`](https://docs.python.org/3/builtins/functions.html#object)

Every subscription’s result, every rule command’s result, and unreadable records.

#### *property* needs_operator *: [bool](https://docs.python.org/3/builtins/functions.html#bool)*

Whether something failed that retrying will not fix.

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

### correspond.subscriptions.pending(rule=None, `*`, limit=None, stores=None)

The pending work items (of one rule, or all), oldest message first, each with its `key`.

* **Return type:**
  [`list`](https://docs.python.org/3/builtins/stdtypes.html#list)[[`dict`](https://docs.python.org/3/builtins/stdtypes.html#dict)]

### correspond.subscriptions.remove_rule(name, `*`, stores=None)

Delete a processing rule (its pending work items stay).

* **Return type:**
  [`Rule`](#correspond.subscriptions.Rule)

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

### correspond.subscriptions.set_rule(name, instructions, `*`, context='\*', match='\*', command=None, stores=None, registry=None)

Add or replace a processing rule; a `match` that could never match is refused.

* **Return type:**
  [`Rule`](#correspond.subscriptions.Rule)

### correspond.subscriptions.status(`*`, stores=None)

Each subscription with its sync state: messages copied, last sync, newest message, last error.

* **Return type:**
  [`list`](https://docs.python.org/3/builtins/stdtypes.html#list)[[`dict`](https://docs.python.org/3/builtins/stdtypes.html#dict)]

### correspond.subscriptions.subscribe(ref, `*`, name=None, context='', since=None, stores=None, registry=None)

Follow `ref` (stored in its canonical form) under `name`.

Subscribing again under a name changes its context or `since`; a name already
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

### correspond.subscriptions.sync(names=None, \*, process=True, limit=None, stores=None, registry=None, run=<function run>, deidentify='configured')

Bring the local copy of every subscription (or those named) up to date; idempotent.

A subscription that fails is reported in its result (`ok` false, `error_kind`,
`retryable`) and the others still sync. Every new or changed message a rule matches
is queued; with `process`, each rule with a command is then run on its pending
items (`run` starts it: `subprocess.run` by default). `limit` caps the events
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

### correspond.subscriptions.window(name, around, `*`, minutes=30, conversation=None, include_deleted=False, stores=None)

The copied messages of subscription `name` sent within `minutes` either side of `around`; oldest first (nothing is contacted).

`around` is an ISO 8601 time (or a datetime; naive means UTC); `conversation`
keeps one of the conversations the subscription follows (`slack:C0DEV`). A message
counts by when it was sent, not edited; one whose time cannot be read is left out,
and so are deleted ones unless `include_deleted`.

* **Return type:**
  [`list`](https://docs.python.org/3/builtins/stdtypes.html#list)[[`dict`](https://docs.python.org/3/builtins/stdtypes.html#dict)]
