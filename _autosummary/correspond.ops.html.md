# correspond.ops

The operations: small protocols an adapter implements a subset of, and the verbs that call them.

An adapter is any object with a `name`, `capabilities` and `parse_ref(id)`, plus the
methods of whichever protocols it can honour:

| Reader         | `read(ref, *, since=None, limit=None) -> Iterable[Message]`           |
|----------------|-----------------------------------------------------------------------|
| Listener       | `poll(ref, *, cursor=None, limit=None) -> Iterable[Event]`            |
| Writer         | `send(ref, draft, *, dry_run=False) -> SendResult`                    |
| Editor         | `edit(ref, message_id, draft, *, dry_run=False) -> SendResult`        |
| Reactor        | `react(ref, message_id, reaction, *, dry_run=False) -> SendResult`    |
| Uploader       | `upload(ref, name, data, *, media_type, dry_run=False) -> SendResult` |
| Verifier       | `verify(headers, body) -> Authenticity`                               |
| AudienceReader | `audience(ref, *, draft=None) -> Audience`                            |
| Labeler        | `label(ref, labels, *, dry_run=False) -> SendResult`                  |
| Unlabeler      | `unlabel(ref, labels, *, dry_run=False) -> SendResult`                |
| Closer         | `close(ref, *, reason=None, dry_run=False) -> SendResult`             |
| Reopener       | `reopen(ref, *, dry_run=False) -> SendResult`                         |

The verbs here ([`read()`](#correspond.ops.read), [`listen()`](#correspond.ops.listen), [`send()`](#correspond.ops.send), …) take a reference string,
find the adapter in the registry, and raise [`NotSupported`](correspond.errors.html.md#correspond.errors.NotSupported)
naming the operation when the adapter lacks it; never a silent no-op. Writes check the
draft against the channel’s capabilities first, and turn a
[`ChannelError`](correspond.errors.html.md#correspond.errors.ChannelError) into a `SendResult` with `ok=False`, so a
failed notification never crashes its caller. `dry_run=True` sends nothing and changes
nothing; the only call it makes is the audience lookup.
[`audience()`](#correspond.ops.audience) is the exception to refusing: it never raises, because an audience
nobody can compute is public.

[`send()`](#correspond.ops.send) takes an `idempotency_key`: the same key again posts nothing a second time,
even after a send that went out and then reported a failure ([`correspond.idempotency`](correspond.idempotency.html.md#module-correspond.idempotency)).

Before every write ([`send()`](#correspond.ops.send), [`edit()`](#correspond.ops.edit), [`react()`](#correspond.ops.react), [`upload()`](#correspond.ops.upload)), and in its
dry run, the `before_send` check runs with the conversation’s audience
([`correspond.outbound`](correspond.outbound.html.md#module-correspond.outbound)). Its verdict and the audience in words go into the plan, and a
check that refuses, holds for approval, cannot be loaded or fails stops the write with that
`error_kind`. Calling an adapter’s own methods skips the check: write through these verbs.

### Module Attributes

| [`PROTOCOLS`](#correspond.ops.PROTOCOLS)   | Operation name → the protocol an adapter implements to have it.   |
|--------------------------------------------------------------|-------------------------------------------------------------------|

### Functions

| [`audience`](#correspond.ops.audience)(ref[, draft, registry])                   | Who can read a conversation, asked of its channel now.                                                                                                                                               |
|-----------------------------------------------------------------------------------------------------|------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------|
| [`capabilities`](#correspond.ops.capabilities)(channel, \*[, registry])              | What a channel can do, graded, with its limits.                                                                                                                                                      |
| [`close`](#correspond.ops.close)(ref, \*[, reason, dry_run, registry, ...])   | Close a conversation (an issue or a discussion), with an optional `reason` in the channel's vocabulary; the `before_send` check sees the reason (or `close`) as the draft's text.                    |
| [`conversations`](#correspond.ops.conversations)(channel, \*[, limit, registry])      | A channel's conversations, most recently active first, each with its last message.                                                                                                                   |
| [`edit`](#correspond.ops.edit)(ref, message_id, text, \*[, dry_run, ...])    | Replace the text of a message correspond's account wrote; the outbound rulebook and the `before_send` check run first, as for [`send()`](#correspond.ops.send).               |
| [`get_channel`](#correspond.ops.get_channel)(name, \*[, registry])                  | The adapter registered under `name`; [`UnknownChannel`](correspond.errors.html.md#correspond.errors.UnknownChannel) says what to do if there is none.                              |
| [`implemented`](#correspond.ops.implemented)(adapter)                               | The operations an adapter implements, in [`OPERATIONS`](correspond.model.html.md#correspond.model.OPERATIONS) order.                                                              |
| [`label`](#correspond.ops.label)(ref, labels, \*[, dry_run, registry, ...])   | Add `labels` to a conversation; the `before_send` check sees them, comma-joined, as the draft's text.                                                                                                |
| [`listen`](#correspond.ops.listen)(ref, \*[, cursors, limit, commit, ...])     | Events since the cursor stored for `ref`; each cursor is stored once the consumer moves past its event.                                                                                              |
| [`parse_ref`](#correspond.ops.parse_ref)(ref, \*[, registry])                     | A reference normalised by its channel's adapter (kind and parent filled in, the id validated).                                                                                                       |
| [`react`](#correspond.ops.react)(ref, message_id, reaction, \*[, ...])        | Add a reaction to a message (the channel's capabilities list the reactions it accepts); the `before_send` check sees the reaction as the draft's text.                                               |
| [`read`](#correspond.ops.read)(ref, \*[, since, limit, registry])            | The messages of a conversation, oldest first (`limit` keeps the most recent ones).                                                                                                                   |
| [`reopen`](#correspond.ops.reopen)(ref, \*[, dry_run, registry, ...])          | Reopen a closed conversation; the `before_send` check sees `reopen` as the draft's text.                                                                                                             |
| [`replies`](#correspond.ops.replies)(ref, \*[, to, code, since, sent_log, ...]) | The messages by other people that answer a message correspond sent, each marked how it was found.                                                                                                    |
| [`search`](#correspond.ops.search)(ref, query, \*[, since, limit, registry])   | The channel's own search (not correspond's local copies): messages holding every word of `query`, newest first.                                                                                      |
| [`send`](#correspond.ops.send)(ref, text, \*[, title, reply_to, ...])        | Send `text` (or a [`Draft`](correspond.model.html.md#correspond.model.Draft)) to a conversation; `dry_run` shows the plan and sends nothing.                                      |
| [`unanswered`](#correspond.ops.unanswered)(channel, \*[, since, limit, ...])       | The conversations whose last message a person wrote is not the operator's (`ConversationSummary.awaiting_reply`), most recent first: only those active since `since`, and groups only with `groups`. |
| [`unlabel`](#correspond.ops.unlabel)(ref, labels, \*[, dry_run, registry, ...]) | Remove `labels` from a conversation; the `before_send` check sees them, comma-joined, as the draft's text.                                                                                           |
| [`upload`](#correspond.ops.upload)(ref, name, data, \*[, media_type, ...])     | Send a file to a conversation.                                                                                                                                                                       |
| [`verify`](#correspond.ops.verify)(channel, headers, body, \*[, registry])     | Grade an inbound delivery on `channel` from its headers and raw body.                                                                                                                                |
| [`webhook_info`](#correspond.ops.webhook_info)(channel, \*[, registry])              | Where `channel`'s platform delivers its updates now (an empty `url`: polling).                                                                                                                       |
| [`set_webhook`](#correspond.ops.set_webhook)(channel, url, \*[, dry_run, ...])      | Have `channel`'s platform POST its updates to `url`: listening by polling stops until [`delete_webhook()`](#correspond.ops.delete_webhook).                                             |
| [`delete_webhook`](#correspond.ops.delete_webhook)(channel, \*[, ...])                 | Stop webhook delivery for `channel`, so it can be polled again; the `before_send` check runs (`operation="delete_webhook"`).                                                                         |
| [`window`](#correspond.ops.window)(messages, \*[, since, limit])               | Messages sent or edited at or after `since`, oldest first, keeping the last `limit`.                                                                                                                 |
| [`with_final_cursor`](#correspond.ops.with_final_cursor)(events, final_cursor)            | Yield `events`, then hand `final_cursor` to [`listen()`](#correspond.ops.listen), so a quiet poll still moves the cursor forward.                                               |

### Classes

| [`AudienceReader`](#correspond.ops.AudienceReader)(\*args, \*\*kwargs)     | Who can read a conversation, now and plausibly later, asked of the platform at the time of the call.                               |
|-----------------------------------------------------------------------------------------|------------------------------------------------------------------------------------------------------------------------------------|
| [`Channel`](#correspond.ops.Channel)(\*args, \*\*kwargs)            | What every adapter has: a name, its capabilities, and the grammar of its conversation ids.                                         |
| [`Closer`](#correspond.ops.Closer)(\*args, \*\*kwargs)             | Settle a conversation (close an issue or a discussion), optionally saying why.                                                     |
| [`ConversationLister`](#correspond.ops.ConversationLister)(\*args, \*\*kwargs) | The channel's conversations, most recently active first, each with its last message.                                               |
| [`Searcher`](#correspond.ops.Searcher)(\*args, \*\*kwargs)           | The channel's own search over its messages (`ref`: one conversation, or the channel's every-conversation reference), newest first. |
| [`Editor`](#correspond.ops.Editor)(\*args, \*\*kwargs)             | Replace the text of a message correspond's account wrote.                                                                          |
| [`Labeler`](#correspond.ops.Labeler)(\*args, \*\*kwargs)            | Add labels to a conversation, apart from its opening send.                                                                         |
| [`Listener`](#correspond.ops.Listener)(\*args, \*\*kwargs)           | Events since `cursor`, oldest first, each carrying the cursor to resume after it.                                                  |
| [`Reactor`](#correspond.ops.Reactor)(\*args, \*\*kwargs)            | Add a reaction to a message.                                                                                                       |
| [`Reader`](#correspond.ops.Reader)(\*args, \*\*kwargs)             | Messages of a conversation, oldest first; `limit` keeps the most recent.                                                           |
| [`Reopener`](#correspond.ops.Reopener)(\*args, \*\*kwargs)           | Unsettle a closed conversation.                                                                                                    |
| [`Unlabeler`](#correspond.ops.Unlabeler)(\*args, \*\*kwargs)          | Remove labels from a conversation.                                                                                                 |
| [`Uploader`](#correspond.ops.Uploader)(\*args, \*\*kwargs)           | Send a file to a conversation.                                                                                                     |
| [`Verifier`](#correspond.ops.Verifier)(\*args, \*\*kwargs)           | Grade an inbound delivery (a webhook, a posted report) from its headers and raw body.                                              |
| [`WebhookManager`](#correspond.ops.WebhookManager)(\*args, \*\*kwargs)     | Move where a channel's platform delivers its updates.                                                                              |
| [`WebhookReader`](#correspond.ops.WebhookReader)(\*args, \*\*kwargs)      | Where a channel's platform delivers its updates now: polling, or a webhook it POSTs to.                                            |
| [`Writer`](#correspond.ops.Writer)(\*args, \*\*kwargs)             | Send a draft to a conversation.                                                                                                    |

### *class* correspond.ops.AudienceReader(\*args, \*\*kwargs)

Bases: [`Protocol`](https://docs.python.org/3/library/typing.html#typing.Protocol)

Who can read a conversation, now and plausibly later, asked of the platform at the time of the call.

### *class* correspond.ops.Channel(\*args, \*\*kwargs)

Bases: [`Protocol`](https://docs.python.org/3/library/typing.html#typing.Protocol)

What every adapter has: a name, its capabilities, and the grammar of its conversation ids.

### *class* correspond.ops.Closer(\*args, \*\*kwargs)

Bases: [`Protocol`](https://docs.python.org/3/library/typing.html#typing.Protocol)

Settle a conversation (close an issue or a discussion), optionally saying why.

### *class* correspond.ops.ConversationLister(\*args, \*\*kwargs)

Bases: [`Protocol`](https://docs.python.org/3/library/typing.html#typing.Protocol)

The channel’s conversations, most recently active first, each with its last message.

### *class* correspond.ops.Editor(\*args, \*\*kwargs)

Bases: [`Protocol`](https://docs.python.org/3/library/typing.html#typing.Protocol)

Replace the text of a message correspond’s account wrote.

### *class* correspond.ops.Labeler(\*args, \*\*kwargs)

Bases: [`Protocol`](https://docs.python.org/3/library/typing.html#typing.Protocol)

Add labels to a conversation, apart from its opening send.

### *class* correspond.ops.Listener(\*args, \*\*kwargs)

Bases: [`Protocol`](https://docs.python.org/3/library/typing.html#typing.Protocol)

Events since `cursor`, oldest first, each carrying the cursor to resume after it.

### correspond.ops.PROTOCOLS *: [dict](https://docs.python.org/3/builtins/stdtypes.html#dict)[[str](https://docs.python.org/3/builtins/stdtypes.html#str), [type](https://docs.python.org/3/builtins/functions.html#type)]* *= {'audience': <class 'correspond.ops.AudienceReader'>, 'close': <class 'correspond.ops.Closer'>, 'conversations': <class 'correspond.ops.ConversationLister'>, 'edit': <class 'correspond.ops.Editor'>, 'label': <class 'correspond.ops.Labeler'>, 'listen': <class 'correspond.ops.Listener'>, 'react': <class 'correspond.ops.Reactor'>, 'read': <class 'correspond.ops.Reader'>, 'reopen': <class 'correspond.ops.Reopener'>, 'search': <class 'correspond.ops.Searcher'>, 'send': <class 'correspond.ops.Writer'>, 'unlabel': <class 'correspond.ops.Unlabeler'>, 'upload': <class 'correspond.ops.Uploader'>, 'verify': <class 'correspond.ops.Verifier'>}*

Operation name → the protocol an adapter implements to have it.

### *class* correspond.ops.Reactor(\*args, \*\*kwargs)

Bases: [`Protocol`](https://docs.python.org/3/library/typing.html#typing.Protocol)

Add a reaction to a message.

### *class* correspond.ops.Reader(\*args, \*\*kwargs)

Bases: [`Protocol`](https://docs.python.org/3/library/typing.html#typing.Protocol)

Messages of a conversation, oldest first; `limit` keeps the most recent.

### *class* correspond.ops.Reopener(\*args, \*\*kwargs)

Bases: [`Protocol`](https://docs.python.org/3/library/typing.html#typing.Protocol)

Unsettle a closed conversation.

### *class* correspond.ops.Searcher(\*args, \*\*kwargs)

Bases: [`Protocol`](https://docs.python.org/3/library/typing.html#typing.Protocol)

The channel’s own search over its messages (`ref`: one conversation, or the channel’s every-conversation reference), newest first.

### *class* correspond.ops.Unlabeler(\*args, \*\*kwargs)

Bases: [`Protocol`](https://docs.python.org/3/library/typing.html#typing.Protocol)

Remove labels from a conversation.

### *class* correspond.ops.Uploader(\*args, \*\*kwargs)

Bases: [`Protocol`](https://docs.python.org/3/library/typing.html#typing.Protocol)

Send a file to a conversation.

### *class* correspond.ops.Verifier(\*args, \*\*kwargs)

Bases: [`Protocol`](https://docs.python.org/3/library/typing.html#typing.Protocol)

Grade an inbound delivery (a webhook, a posted report) from its headers and raw body.

### *class* correspond.ops.WebhookManager(\*args, \*\*kwargs)

Bases: [`Protocol`](https://docs.python.org/3/library/typing.html#typing.Protocol)

Move where a channel’s platform delivers its updates.

Not an operation in [`OPERATIONS`](correspond.model.html.md#correspond.model.OPERATIONS), but a write all the same:
whoever the webhook points at reads every update the account receives, so it runs the
`before_send` check (`operation="set_webhook"`, the URL as the draft’s text).

### *class* correspond.ops.WebhookReader(\*args, \*\*kwargs)

Bases: [`Protocol`](https://docs.python.org/3/library/typing.html#typing.Protocol)

Where a channel’s platform delivers its updates now: polling, or a webhook it POSTs to.

### *class* correspond.ops.Writer(\*args, \*\*kwargs)

Bases: [`Protocol`](https://docs.python.org/3/library/typing.html#typing.Protocol)

Send a draft to a conversation.

### correspond.ops.audience(ref, draft=None, `*`, registry=None)

Who can read a conversation, asked of its channel now. Never raises: unknown resolves to public.

A malformed reference, an unknown or planned channel, an adapter without an audience
reader, and any error while computing all give `scope="public"`, `complete=False`,
`defaulted=True`, with the reason in `evidence`. Nothing is cached: call it again
right before sending.

* **Return type:**
  [`Audience`](correspond.model.html.md#correspond.model.Audience)

### correspond.ops.capabilities(channel, `*`, registry=None)

What a channel can do, graded, with its limits.

* **Return type:**
  [`Capabilities`](correspond.model.html.md#correspond.model.Capabilities)

### correspond.ops.close(ref, `*`, reason=None, dry_run=False, registry=None, before_send=None, require_check=False)

Close a conversation (an issue or a discussion), with an optional `reason` in the channel’s vocabulary; the `before_send` check sees the reason (or `close`) as the draft’s text.

* **Return type:**
  [`SendResult`](correspond.model.html.md#correspond.model.SendResult)

### correspond.ops.conversations(channel, `*`, limit=None, registry=None)

A channel’s conversations, most recently active first, each with its last message.

* **Return type:**
  [`list`](https://docs.python.org/3/builtins/stdtypes.html#list)[[`ConversationSummary`](correspond.model.html.md#correspond.model.ConversationSummary)]

### correspond.ops.delete_webhook(channel, `*`, drop_pending_updates=False, dry_run=False, registry=None, before_send=None, require_check=False)

Stop webhook delivery for `channel`, so it can be polled again; the `before_send` check runs (`operation="delete_webhook"`).

* **Return type:**
  [`SendResult`](correspond.model.html.md#correspond.model.SendResult)

### correspond.ops.edit(ref, message_id, text, `*`, dry_run=False, registry=None, before_send=None, require_check=False, rulebook=None, override=None, reason=None)

Replace the text of a message correspond’s account wrote; the outbound rulebook and the `before_send` check run first, as for [`send()`](#correspond.ops.send).

* **Return type:**
  [`SendResult`](correspond.model.html.md#correspond.model.SendResult)

### correspond.ops.get_channel(name, `*`, registry=None)

The adapter registered under `name`; [`UnknownChannel`](correspond.errors.html.md#correspond.errors.UnknownChannel) says what to do if there is none.

* **Return type:**
  [`Any`](https://docs.python.org/3/library/typing.html#typing.Any)

### correspond.ops.implemented(adapter)

The operations an adapter implements, in [`OPERATIONS`](correspond.model.html.md#correspond.model.OPERATIONS) order.

* **Return type:**
  [`tuple`](https://docs.python.org/3/builtins/stdtypes.html#tuple)[[`str`](https://docs.python.org/3/builtins/stdtypes.html#str), [`...`](https://docs.python.org/3/builtins/constants.html#Ellipsis)]

### correspond.ops.label(ref, labels, `*`, dry_run=False, registry=None, before_send=None, require_check=False)

Add `labels` to a conversation; the `before_send` check sees them, comma-joined, as the draft’s text.

* **Return type:**
  [`SendResult`](correspond.model.html.md#correspond.model.SendResult)

### correspond.ops.listen(ref, `*`, cursors=None, limit=None, commit=True, registry=None)

Events since the cursor stored for `ref`; each cursor is stored once the consumer moves past its event.

`cursors` defaults to files under the data root. Events can repeat after a crash or an
early `break`: deduplicate on `delivery_id`.

* **Return type:**
  [`Iterator`](https://docs.python.org/3/library/collections.abc.html#collections.abc.Iterator)[[`Event`](correspond.model.html.md#correspond.model.Event)]

### correspond.ops.parse_ref(ref, `*`, registry=None)

A reference normalised by its channel’s adapter (kind and parent filled in, the id validated).

* **Return type:**
  [`ConversationRef`](correspond.model.html.md#correspond.model.ConversationRef)

### correspond.ops.react(ref, message_id, reaction, `*`, dry_run=False, registry=None, before_send=None, require_check=False)

Add a reaction to a message (the channel’s capabilities list the reactions it accepts); the `before_send` check sees the reaction as the draft’s text.

* **Return type:**
  [`SendResult`](correspond.model.html.md#correspond.model.SendResult)

### correspond.ops.read(ref, `*`, since=None, limit=None, registry=None)

The messages of a conversation, oldest first (`limit` keeps the most recent ones).

* **Return type:**
  [`list`](https://docs.python.org/3/builtins/stdtypes.html#list)[[`Message`](correspond.model.html.md#correspond.model.Message)]

### correspond.ops.reopen(ref, `*`, dry_run=False, registry=None, before_send=None, require_check=False)

Reopen a closed conversation; the `before_send` check sees `reopen` as the draft’s text.

* **Return type:**
  [`SendResult`](correspond.model.html.md#correspond.model.SendResult)

### correspond.ops.replies(ref, `*`, to=None, code=None, since=None, sent_log=None, registry=None)

The messages by other people that answer a message correspond sent, each marked how it was found.

`to` names the sent message: its message id (an email’s with its angle brackets), or
the `rests_on` reference kept with the send (the newest send that matches; with no
`to`, the newest send that went out: one that may not have, and a file sent alone with
[`upload()`](#correspond.ops.upload), are passed over). The
conversation may be the one asked or, for a new GitHub issue, the `#N` it became. A
message is a reply when

1. it is in the sent message’s thread (its `reply_to` or `thread_root` is the sent
   message’s id: `found_by` `"thread"`, which a caller can trust), else
2. it was written in the conversation after the send and holds `code` as a whole
   token (not inside a longer word or hyphenated id; `ADA-12.` and `ADA-12/2` match,
   `ADA-12-b` does not), case-insensitive (`found_by` `"code"`, which a caller
   should show for confirmation: anyone may quote a code).

Messages from this account (`is_self`) are left out; a person writing through the
account’s bot token is not recognised as it. `since` reads from that time instead of
an hour before the send. A conversation with no recorded send, or a `to` the log does not
know, is an error. The result is `{"sent": {message_id, at, conversation}, "replies":
[{"found_by", "message"}...] oldest first, "notes": [...]}`; the notes say what limits it
(a read that may have been cut short, a thread that could not be read). A channel whose
replies do not carry the sent message’s id (GitHub issue comments) finds them by code only.

* **Return type:**
  [`dict`](https://docs.python.org/3/builtins/stdtypes.html#dict)

### correspond.ops.search(ref, query, `*`, since=None, limit=None, registry=None)

The channel’s own search (not correspond’s local copies): messages holding every word of `query`, newest first.

* **Return type:**
  [`list`](https://docs.python.org/3/builtins/stdtypes.html#list)[[`Message`](correspond.model.html.md#correspond.model.Message)]

### correspond.ops.send(ref, text, \*, title=None, reply_to=None, priority=None, cc=(), bcc=(), native=None, notify=(), attachments=(), dry_run=False, registry=None, before_send=None, require_check=False, idempotency_key=None, sends=None, audience=None, seen_through=None, approval=None, rests_on=None, sent_log=None, rulebook=None, override=None, reason=None, record=None, drafts_store=None, held_runner=<function run>, stop_if=None)

Send `text` (or a [`Draft`](correspond.model.html.md#correspond.model.Draft)) to a conversation; `dry_run` shows the plan and sends nothing.

`seen_through` (a time) is the moment the draft’s writer last read the conversation:
when anyone but this account has written since, nothing is sent and the result is
`error_kind="conversation_moved"` with those messages in `plan["newer_messages"]`
(a thread’s parent counts too). The dry run checks it as well. A conversation that
cannot be read cannot be shown unmoved, so that send fails too.

Every real send is recorded ([`correspond.sendlog`](correspond.sendlog.html.md#module-correspond.sendlog), `sent_log` replaces the
default store), without its text; `approval` and `rests_on` are kept untouched.

`audience="owner-only"` ([`correspond.policies`](correspond.policies.html.md#module-correspond.policies)) refuses the send unless the
conversation is a private GitHub repository nobody but its owner can read, looked up now
(cached for seconds) and failing closed.

`attachments` (`Draft.attachments`) are files that go with the text, on channels
that grade `upload`, each within its `max_upload_bytes`.

`cc` and `bcc` copy further recipients, on channels that grade `cc` (email).
`native` carries channel-specific fields (`Draft.native`), checked against the
channel’s `capabilities.draft_fields`: an unknown key is a validation failure, never
silently dropped.
`notify` names who must be notified (`Draft.notify`); the channel’s writer
guarantees it (a mention added, an address copied) or the send fails with
`NotSupported("notify")`.
The outbound rulebook ([`correspond.rulebook`](correspond.rulebook.html.md#module-correspond.rulebook)) runs first, on the dry run too: a
`block` finding (an unfilled `[name]`, “attached” with nothing attached) stops the
send with `error_kind="rulebook"`, and the plan’s `rulebook` line gives the verdict.
`rulebook` replaces the rules (default: the shipped ones plus the operator’s file);
`override` (`{rule id: the rule's override phrase}`, or `"<id>: <phrase>"` strings)
lifts a finding, with a `reason`, which the plan and so the sent log keep. `edit` and
`upload` take the same three. `record` is the draft’s outbound record
([`correspond.drafts.send_draft()`](correspond.drafts.html.md#correspond.drafts.send_draft) passes it), which the record rules read: its pinned
attachments, `send_by`, preconditions and state.
`before_send(ref, draft, audience)` runs next, on the dry run too; when `None`, the
config’s `before_send` reference, else [`correspond.outbound.notice()`](correspond.outbound.html.md#correspond.outbound.notice).
`require_check` (or `$CORRESPOND_REQUIRE_CHECK`) stops the send with
`before_send_unavailable` when that would be [`notice()`](correspond.outbound.html.md#correspond.outbound.notice): for
a caller that promises every write was checked. The other write verbs take it too.

`idempotency_key` makes sending the same message again safe: a key that already sent
answers that send’s result and posts nothing, and one whose earlier attempt may have
gone out is confirmed by reading the conversation back, or refused as `unconfirmed`
([`correspond.idempotency`](correspond.idempotency.html.md#module-correspond.idempotency)). `sends` is where keys are kept: by default files
under the data root ([`correspond.stores.send_store()`](correspond.stores.html.md#correspond.stores.send_store)). A mapping with a
`claim(key, record) -> bool` (as that store has) is exclusive across processes; a
plain one is checked, then set, which covers one process. A send without a key leaves a
mark of its own there while it is under way, which goes once the send is in the log (it stays when the send may have gone and is not logged): so a
held write of the same text is never released without a word of it.

`stop_if` is asked right before the real write, once the key is claimed: what it answers,
when not empty, is why nothing is posted ([`correspond.drafts.release()`](correspond.drafts.html.md#correspond.drafts.release) looks there for
another send of the same text).

A real send the check holds (`needs_approval`) is kept as a `held` record of
[`correspond.drafts`](correspond.drafts.html.md#module-correspond.drafts) (`drafts_store` replaces the default store), with the options
that apply again when the operator releases it (`rulebook=()`, no rules, among them), and the plan names it (`held_draft`).
When the config names a `held_command`, it is run (by `held_runner`, default
[`subprocess.run()`](https://docs.python.org/3/library/subprocess.html#subprocess.run)) to show the write for approval: `approval` or
`approval_error` in the plan. A dry run keeps nothing and runs nothing; a write
refused, stopped by the rulebook, by a policy or because the conversation moved is not
kept. `result.error` stays the check’s reason. Only `send` keeps what is held. A
send that goes out settles any `held` record of the same text to the same conversation
as `sent` (`held_settled` in the plan), so a later release posts nothing.

* **Return type:**
  [`SendResult`](correspond.model.html.md#correspond.model.SendResult)

### correspond.ops.set_webhook(channel, url, `*`, dry_run=False, registry=None, before_send=None, require_check=False)

Have `channel`’s platform POST its updates to `url`: listening by polling stops until [`delete_webhook()`](#correspond.ops.delete_webhook).

Whoever `url` belongs to reads every update the account receives from then on, so the
`before_send` check runs (`operation="set_webhook"`, the URL as the draft’s text),
on the dry run too.

* **Return type:**
  [`SendResult`](correspond.model.html.md#correspond.model.SendResult)

### correspond.ops.unanswered(channel, `*`, since=None, limit=None, groups=False, registry=None)

The conversations whose last message a person wrote is not the operator’s
(`ConversationSummary.awaiting_reply`), most recent first: only those active since
`since`, and groups only with `groups`.

* **Return type:**
  [`list`](https://docs.python.org/3/builtins/stdtypes.html#list)[[`ConversationSummary`](correspond.model.html.md#correspond.model.ConversationSummary)]

### correspond.ops.unlabel(ref, labels, `*`, dry_run=False, registry=None, before_send=None, require_check=False)

Remove `labels` from a conversation; the `before_send` check sees them, comma-joined, as the draft’s text.

* **Return type:**
  [`SendResult`](correspond.model.html.md#correspond.model.SendResult)

### correspond.ops.upload(ref, name, data, `*`, media_type='application/octet-stream', dry_run=False, source=None, native=None, registry=None, before_send=None, require_check=False, idempotency_key=None, sends=None, rulebook=None, override=None, reason=None, sent_log=None)

Send a file to a conversation.

`native` carries the channel’s own options, the keys its `capabilities.draft_fields`
list (Telegram: `{"as_document": true}` sends an image as a file, not a photo).
`idempotency_key` keeps a retry from posting the file twice, as for [`send()`](#correspond.ops.send);
an upload is not read back, so one whose earlier attempt may have gone out is refused
as `unconfirmed`.

The `before_send` check sees the file name as the draft’s text (`operation="upload"`)
and the file’s metadata in `draft.native["upload"]`: `name`, `media_type`,
`bytes`, `sha256` and, when the caller read it from disk, `source` (its path), so a
check can hold a large, unknown or out-of-place file. It never sees the contents: a
check that must vet them should hold or refuse.

The outbound rulebook runs before that check, as for [`send()`](#correspond.ops.send): an upload carries no
text (its name is not prose), so only the rules over attachments and a record apply.

A real upload is recorded in `sent_log` as a send is (`sent()`), with `operation`
`upload`.

* **Return type:**
  [`SendResult`](correspond.model.html.md#correspond.model.SendResult)

### correspond.ops.verify(channel, headers, body, `*`, registry=None)

Grade an inbound delivery on `channel` from its headers and raw body.

* **Return type:**
  [`Authenticity`](correspond.model.html.md#correspond.model.Authenticity)

### correspond.ops.webhook_info(channel, `*`, registry=None)

Where `channel`’s platform delivers its updates now (an empty `url`: polling).

* **Return type:**
  [`dict`](https://docs.python.org/3/builtins/stdtypes.html#dict)

### correspond.ops.window(messages, `*`, since=None, limit=None)

Messages sent or edited at or after `since`, oldest first, keeping the last `limit`.

* **Return type:**
  [`list`](https://docs.python.org/3/builtins/stdtypes.html#list)[[`Message`](correspond.model.html.md#correspond.model.Message)]

### correspond.ops.with_final_cursor(events, final_cursor)

Yield `events`, then hand `final_cursor` to [`listen()`](#correspond.ops.listen), so a quiet poll still moves the cursor forward.

* **Return type:**
  [`Iterator`](https://docs.python.org/3/library/collections.abc.html#collections.abc.Iterator)[[`Event`](correspond.model.html.md#correspond.model.Event)]
