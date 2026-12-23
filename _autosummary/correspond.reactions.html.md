# correspond.reactions

What a processing rule does with new messages: run a command, send a notice, or emit an event.

[`correspond.subscriptions.sync()`](correspond.subscriptions.html.md#correspond.subscriptions.sync) gives an acting rule its pending items and settles
them when the action says `ok`; otherwise they stay pending for the next sync. So a
message is handed over at least once, and a notice can repeat after a failure nobody can
be sure of.

- `command`: a shell command, with `{"rule": ..., "items": [...]}` as JSON on stdin; exit 0
  takes them. The messages are never on the command line.
- `notify`: one short notice per sync, sent with [`correspond.ops.send()`](correspond.ops.html.md#correspond.ops.send) to the
  rule’s reference, so the outbound rulebook and the operator’s `before_send` check run on
  it. It says the rule’s `instructions` (the operator’s words) and how many messages came
  on which channel (and how many of them have a sender nobody has proven). It never quotes a
  message, an author or a reference: a notification topic is often readable by others. A notice the check holds for approval is kept as a
  held write, so its items are settled.
- `emit`: one event per subscription, for a scheduler to start a job from: by default
  `whenthen emit <type> --source correspond/<rule> --subject <subscription> --id <digest>
  --from -`, with the count and, on stdin, when each message was sent; its id and link too where
  the platform makes them (`PLATFORM_IDS`), since elsewhere the sender does, or they name
  a person. Never the text (read it with `correspond search "" --name <subscription> --since
  <time>`, where it is de-identified if you asked for that). The `id`
  is made from the items, so sending the same event again starts nothing twice. The top-level
  config key `emit_command` (an argv list) names another program taking the same arguments.

What a message sets off is told to the operator: a rule with `tell` sends a notice each
time its command ran or its event was emitted ([`tell()`](#correspond.reactions.tell)), in the same terms as `notify`.
What a program printed when it failed is in the sync’s own output only: it may quote a message.

The seam is `actions=` on `sync`: a mapping from these three names to
`(rule, items) -> CommandResult`, and from `tell` to `(rule, runs) -> CommandResult`, each
run `{"ok": bool, "channels": {channel: how many messages}}`.

### Module Attributes

| [`KINDS`](#correspond.reactions.KINDS)   | The rule fields that act, each also the key of its action in `actions=`.   |
|----------------------------------------------------------|----------------------------------------------------------------------------|

### Functions

| [`channel_of`](#correspond.reactions.channel_of)(item)                           | The channel a work item's message came on.                                                                                                                                        |
|---------------------------------------------------------------------------------------------|-----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------|
| [`check_event_type`](#correspond.reactions.check_event_type)(name)                     | `name` when it can be an event's type (`partner.wrote`); an error otherwise.                                                                                                      |
| [`default_actions`](#correspond.reactions.default_actions)(\*[, run, registry, send]) | The three actions and `tell`, as `(rule, items) -> CommandResult`; `send` defaults to [`correspond.ops.send()`](correspond.ops.html.md#correspond.ops.send). |
| [`emit`](#correspond.reactions.emit)(rule, items, \*, run[, config])       | One event per subscription; taken when a job of the scheduler has each of them.                                                                                                   |
| [`emit_command`](#correspond.reactions.emit_command)(\*[, config])                 | The program an event is handed to: the config's `emit_command`, else `whenthen emit`.                                                                                             |
| [`notice_text`](#correspond.reactions.notice_text)(rule, items)                   | What a notice says: the operator's words, and how many messages on which channel.                                                                                                 |
| [`notify`](#correspond.reactions.notify)(rule, items, \*, send)              | One notice about the items, sent to the rule's reference.                                                                                                                         |
| [`run_command`](#correspond.reactions.run_command)(rule, items, \*, run)          | The rule's shell command, given the items as JSON on stdin; exit 0 takes them all.                                                                                                |
| [`tell`](#correspond.reactions.tell)(rule, runs, \*, send)                 | A notice to the rule's `tell` that messages made it act: which rule, how often, for how many messages, on which channels, whether it worked.                                      |

### correspond.reactions.KINDS *= ('command', 'notify', 'emit')*

The rule fields that act, each also the key of its action in `actions=`.

### correspond.reactions.channel_of(item)

The channel a work item’s message came on.

* **Return type:**
  [`str`](https://docs.python.org/3/builtins/stdtypes.html#str)

### correspond.reactions.check_event_type(name)

`name` when it can be an event’s type (`partner.wrote`); an error otherwise.

A type starting with `place.` is refused: whenthen lets such an event carry no data.

* **Return type:**
  [`str`](https://docs.python.org/3/builtins/stdtypes.html#str)

### correspond.reactions.default_actions(\*, run=<function run>, registry=None, send=None)

The three actions and `tell`, as `(rule, items) -> CommandResult`; `send` defaults to [`correspond.ops.send()`](correspond.ops.html.md#correspond.ops.send).

* **Return type:**
  [`dict`](https://docs.python.org/3/builtins/stdtypes.html#dict)[[`str`](https://docs.python.org/3/builtins/stdtypes.html#str), [`Callable`](https://docs.python.org/3/library/collections.abc.html#collections.abc.Callable)[[`...`](https://docs.python.org/3/builtins/constants.html#Ellipsis), [`Any`](https://docs.python.org/3/library/typing.html#typing.Any)]]

### correspond.reactions.emit(rule, items, `*`, run, config=None)

One event per subscription; taken when a job of the scheduler has each of them.

### correspond.reactions.emit_command(`*`, config=None)

The program an event is handed to: the config’s `emit_command`, else `whenthen emit`.

whenthen in correspond’s own environment is run with that interpreter, since a
scheduled run’s PATH is short; otherwise the one on PATH.

```pycon
>>> emit_command(config={"emit_command": ["my-bus", "publish"]})
['my-bus', 'publish']
```

* **Return type:**
  [`list`](https://docs.python.org/3/builtins/stdtypes.html#list)[[`str`](https://docs.python.org/3/builtins/stdtypes.html#str)]

### correspond.reactions.notice_text(rule, items)

What a notice says: the operator’s words, and how many messages on which channel.

```pycon
>>> from types import SimpleNamespace
>>> print(notice_text(SimpleNamespace(instructions="A partner wrote."),
...     [{"message": {"conversation": {"channel": "email"}}}] * 2))
A partner wrote.
2 new: 2 on email
```

* **Return type:**
  [`str`](https://docs.python.org/3/builtins/stdtypes.html#str)

### correspond.reactions.notify(rule, items, `*`, send)

One notice about the items, sent to the rule’s reference.

### correspond.reactions.run_command(rule, items, `*`, run)

The rule’s shell command, given the items as JSON on stdin; exit 0 takes them all.

### correspond.reactions.tell(rule, runs, `*`, send)

A notice to the rule’s `tell` that messages made it act: which rule, how often, for how many messages, on which channels, whether it worked.

Not what the command said: its last words may quote a message.
