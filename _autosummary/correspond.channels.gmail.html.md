# correspond.channels.gmail

Gmail over its own API, read only: a mailbox read with a key that cannot send, delete or mark anything.

The `email` channel reads Gmail too, over IMAP; but Google’s IMAP takes only the full-mail
scope, so whatever holds that login can also send and delete. This channel asks for
`gmail.readonly` and nothing else. It reads and listens; it never writes. Several
mailboxes are several accounts: `[accounts.<name>]` with `channel = "gmail"`.

### References

- `gmail:`: the whole mailbox, whatever its label (archived mail and your own sent mail
  included; spam, trash and drafts are not).
- `gmail:<address>`: every message that address is in, both ways: what it sent, and what was
  sent to it (To or Cc).
- `?q=<search>` after either narrows it with Gmail’s own search syntax, `+` for a space (a
  plus sign is `%2B`): `gmail:?q=category:primary+-from:me`, `gmail:?q=label:clients`,
  `gmail:?q=in:spam`. On a command line, quote a reference with `?`.

A message is parsed as the `email` channel parses it (same ids, threading headers, body and
attachments), so a reader need not care which of the two it came through. `native` adds
Gmail’s own `labels`, `thread_id` and `gmail_id`. The topmost `Authentication-Results`
header of a message Gmail received is Google’s, so a sender whose domain passes DMARC is
graded `domain`. A message put in the mailbox another way (copied in over IMAP, or migrated)
carries whatever header it came with: for a mailbox filled like that, set
`trusted_authserv_ids` to `none`, and no sender is graded `domain`.

`listen` asks for the mail received since the last look, going back
`OVERLAP_S` more seconds and skipping what it already delivered, by the time Google
received each message (never the sender’s date). A search whose answer changes later
(`is:starred`, a label added by hand) misses mail that comes to match after that.

```pycon
>>> Gmail().parse_ref("Ada@Example.org").encoded
'gmail:ada@example.org'
>>> Gmail().parse_ref("?q=label:clients  is:unread").encoded
'gmail:?q=label:clients+is:unread'
```

### Module Attributes

| [`READONLY_SCOPE`](#correspond.channels.gmail.READONLY_SCOPE)   | Reads messages, labels and settings; cannot send, change or delete.   |
|-------------------------------------------------------------------|-----------------------------------------------------------------------|

### Classes

| [`Gmail`](#correspond.channels.gmail.Gmail)(\*[, name, http, run, clock, tokens, ...])   | A Gmail mailbox over the Gmail API, read only.   |
|-----------------------------------------------------------------------------------------------------|--------------------------------------------------|

### *class* correspond.channels.gmail.Gmail(\*, name='gmail', http=<function urllib_http>, run=<function run>, clock=<built-in function time>, tokens=None, sleep=<built-in function sleep>, max_wait_s=180.0)

Bases: [`object`](https://docs.python.org/3/builtins/functions.html#object)

A Gmail mailbox over the Gmail API, read only.

#### audience(ref, `*`, draft=None)

Unknown: nothing is sent from here, so nobody can be named as its reader.

* **Return type:**
  [`Audience`](correspond.model.html.md#correspond.model.Audience)

#### *property* capabilities *: [Capabilities](correspond.model.html.md#correspond.model.Capabilities)*

Read and listen; nothing is ever written.

#### parse_ref(id)

`""` for the mailbox, or an address; either may add `?q=<search>`.

* **Return type:**
  [`ConversationRef`](correspond.model.html.md#correspond.model.ConversationRef)

#### poll(ref, `*`, cursor=None, limit=None)

Mail received since `cursor`; a first poll looks back a day.

* **Return type:**
  [`Iterator`](https://docs.python.org/3/library/collections.abc.html#collections.abc.Iterator)[[`Event`](correspond.model.html.md#correspond.model.Event)]

#### read(ref, `*`, since=None, limit=None)

The reference’s messages, oldest first: the last `limit` (50 unless said).

* **Return type:**
  [`list`](https://docs.python.org/3/builtins/stdtypes.html#list)[[`Message`](correspond.model.html.md#correspond.model.Message)]

### correspond.channels.gmail.READONLY_SCOPE *= 'https://www.googleapis.com/auth/gmail.readonly'*

Reads messages, labels and settings; cannot send, change or delete.
