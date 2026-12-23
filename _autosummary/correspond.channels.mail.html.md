# correspond.channels.mail

Email: IMAP to read and listen, SMTP to send, with the standard library.

### References

- `email:`: the whole folder (`INBOX` unless configured), which is what `listen` watches.
- `email:<address>`: the correspondence with one address: its messages in the folder,
  and sends to it.
- `?folder=<name>` after either picks the folder for this reference alone, so one process
  reads several (Gmail serves labels as folders: `email:?folder=Newsletters/AI`).
  `?from=<sender>,<sender>` on `email:` keeps the messages from any of several senders,
  each an address or a whole domain (`@example.org`). Both together:
  `email:?folder=News&from=ada@example.org,@example.net`. A value is percent-encoded
  where it has a space, `&`, `?` or `%` (`email:?folder=%5BGmail%5D/All%20Mail`), and
  so is an address with one of those. A folder may be named as written (`Énergie`) or as
  the server lists it in modified UTF-7 (`&AMk-nergie`); both are one reference. On a
  command line, quote a reference with `?` or `&`: `correspond read 'email:?folder=News'`.
- A folder may also be named by its role (RFC 6154 special use), which the server says
  whatever the account’s language: `?folder=\Junk` is the spam folder (Gmail’s
  `[Gmail]/Spam`, `[Gmail]/Pourriel`…), and `\Sent`, `\Drafts`, `\Trash`,
  `\Archive`, `\All` and `\Flagged` the others. A server that marks no folder with
  the role answers `not_found`; `native["folder"]` names the folder that was read.
- `?gmail=<search>` adds Gmail’s own search syntax (`X-GM-RAW`) on a server that
  advertises `X-GM-EXT-1`, and is refused elsewhere:
  `email:?gmail=category:promotions+newer_than:7d`. As in Gmail’s own addresses, `+`
  is a space (a plus sign is `%2B`). It narrows the other keys; it replaces none of them,
  so `?from=` still checks each From exactly. Listening delivers a message only if it
  matches when the listen first passes it: a search whose answer changes later
  (`is:starred`, a label added afterwards, `is:unread`) misses the mail that comes to
  match after newer mail has moved the cursor on.

A message’s conversation is the correspondence with its sender (`email:<address>`), in
whichever folder it was read; `native["folder"]` says which.

Message ids are `Message-ID` headers, angle brackets included. A draft’s `reply_to` is
one, and the send carries `In-Reply-To` and `References`. Reading never marks a message
seen.

Authenticity is `claimed` unless the **topmost** `Authentication-Results` header was
added by a server you trust (`trusted_authserv_ids`) and records `dmarc=pass` for the
From domain: then it is `domain`. Only the topmost header counts, even when the trusted
server added several: a lower one carrying the same authserv-id may have been written by the
sender (not every server strips those), so a result recorded lower down fails safe as
`claimed`.

```pycon
>>> Email().parse_ref("Ada@Example.org").encoded
'email:ada@example.org'
>>> Email().parse_ref("?from=@Example.NET,ada@example.org&folder=News/AI").encoded
'email:?folder=News/AI&from=@example.net,ada@example.org'
```

### Module Attributes

| [`LIST_LOCAL_PARTS`](#correspond.channels.mail.LIST_LOCAL_PARTS)   | Words that, as a part of an address's local part (`dev-team@`), mark it as a possible mailing list.   |
|---------------------------------------------------------------------|-------------------------------------------------------------------------------------------------------|

### Functions

| [`authenticity`](#correspond.channels.mail.authenticity)(message, trusted_authserv_ids)   | `domain` only when the topmost Authentication-Results comes from a trusted server and DMARC passed for the From domain.                                                  |
|------------------------------------------------------------------------------------------------|--------------------------------------------------------------------------------------------------------------------------------------------------------------------------|
| [`parse_message`](#correspond.channels.mail.parse_message)(raw, \*\*options)               | `_parse_message()`, for any bytes a stranger may send: what cannot be parsed is a message that says so (its `fallback_id`, no sender), never an error that stops a read. |

### Classes

| [`Email`](#correspond.channels.mail.Email)(\*[, imap, smtp, run, http, clock, ...])   | A mailbox over IMAP and SMTP.   |
|---------------------------------------------------------------------------------------------------|---------------------------------|

### *class* correspond.channels.mail.Email(\*, imap=None, smtp=None, run=<function run>, http=<function urllib_http>, clock=<built-in function time>, monotonic=<built-in function monotonic>)

Bases: [`object`](https://docs.python.org/3/builtins/functions.html#object)

A mailbox over IMAP and SMTP.

#### audience(ref, `*`, draft=None)

Who reads an email: its address plus the draft’s `cc` and `bcc`, asked of nothing but the config.

Scope `named`, never `complete`: any address may be an alias, a shared mailbox or
an auto-forward, which nothing here can see. A recipient whose domain is not in
`own_domains` makes it `external`; a list-shaped address (under `lists` in the
config, or a local part naming a group, see [`LIST_LOCAL_PARTS`](#correspond.channels.mail.LIST_LOCAL_PARTS)) adds a class
and `list_expansion`, and, when every address is in an own domain, leaves
`external` unknown, since a list can have outside members. A Bcc address is a
class of its own, so moving it to Cc changes the hash. Every email is pushed to its
recipients, can be forwarded, and cannot be recalled.

* **Return type:**
  [`Audience`](correspond.model.html.md#correspond.model.Audience)

#### *property* capabilities *: [Capabilities](correspond.model.html.md#correspond.model.Capabilities)*

Read and listen to a folder per reference; send with threading headers.

#### discard_draft(platform_draft_id)

Remove a saved draft once it was sent, so it cannot be sent a second time from a mail client.

It is flagged `\Deleted` and expunged by its UID alone (`UID EXPUNGE`: a
`platform_draft_id` exists only when the server answered `APPENDUID`, so it has
UIDPLUS). Returns `{"outcome", "reason"}`: `removed`, `not_found` (no message
has that UID any more: edited or deleted in a mail client), or `left` (still
there, or unknown). Never raises: the message already went out.

* **Return type:**
  [`dict`](https://docs.python.org/3/builtins/stdtypes.html#dict)

#### parse_ref(id)

`""` for the folder, or an address; either may add `?folder=` (and the folder `?from=`).

* **Return type:**
  [`ConversationRef`](correspond.model.html.md#correspond.model.ConversationRef)

#### poll(ref, `*`, cursor=None, limit=None)

New messages since `cursor` (`<uidvalidity>:<uid>`); a first poll, or a changed UIDVALIDITY, looks back a day.

With `delivery = idle`, a resumed poll that finds nothing waits on IMAP IDLE for
the server to announce mail, then looks once more. A sync (`ops.one_run()`)
does not wait: it holds the lock every other subscription’s sync needs.

#### prepare(ref, draft)

The draft as it will go out: `notify` addresses checked and put in Cc (out of Bcc). Pure.

* **Return type:**
  [`Draft`](correspond.model.html.md#correspond.model.Draft)

#### read(ref, `*`, since=None, limit=None)

Messages in the reference’s folder (from its address or senders, if it names any), oldest first; never marked seen.

* **Return type:**
  [`list`](https://docs.python.org/3/builtins/stdtypes.html#list)[[`Message`](correspond.model.html.md#correspond.model.Message)]

#### read_drafts(`*`, sent_ids=(), refresh=None, known=(), adopt=False, fallback=None, fallback_match=None)

What the Drafts and Sent folders hold, as observations: which state each draft is in is decided by [`correspond.drafts.reconcile()`](correspond.drafts.html.md#correspond.drafts.reconcile). Reads only: nothing is flagged, moved or deleted. Drafts is read first, then Sent.

- Each `candidates` entry also carries `stand_in`, a name for a copy that has no `Message-ID`, and `stored_at`: when the server stored the copy (INTERNALDATE, which the sender’s clock cannot move), `None` when it says nothing.
- `in_drafts`: every `Message-ID` in Drafts, with its UIDs, and the folder’s
  `drafts_uidvalidity`. A FETCH that returns fewer drafts than the SEARCH listed
  makes Drafts unreadable rather than some drafts gone.
- `drafts`: each draft of `refresh` (`{Message-ID: the UID last read}`) whose
  UID changed, parsed (`Message`): an unchanged one is not downloaded again.
- `unknown_drafts` (with `adopt`): each draft whose `Message-ID` is not in
  `known`, parsed (`{"message", "bcc", "uidvalidity"}`); a draft without a
  `Message-ID` is only counted in `problems`.
- `in_sent`: each of `sent_ids` whose `Message-ID` is in Sent (Gmail: `X-GM-RAW
  rfc822msgid:`; elsewhere `SEARCH HEADER Message-ID`, then an exact check of the
  header), with its `Date`.
- `candidates`: for the fallback match of the drafts of `fallback` (`{Message-ID:
  the earliest a copy of it may be dated}`) that are not in Drafts, the messages in
  Sent since the earliest of those (by the server’s SINCE), the newest `FALLBACK_SCAN`
  by UID, read by their headers first, kept when `fallback_match(their To and Cc)` says so, each as
  `{message_id, sent_at, to, cc, in_reply_to, references, text_hash,
  attachments}` (`attachments`: their SHA-256s); `truncated` when Sent held
  more since then, or left out some it listed, and `truncated_for` (`{Message-ID: bool}`): whether a message
  Sent holds since that draft’s own floor was left out of the comparison (asked of
  the server, by UID: a message’s Date says nothing of when it arrived). Nothing is scanned when Drafts could not be read.

`drafts_error` and `sent_error` say a folder could not be read. Raises
`ChannelError` only when the mailbox cannot be reached at all.

* **Return type:**
  [`dict`](https://docs.python.org/3/builtins/stdtypes.html#dict)

#### save_draft(ref, draft, `*`, dry_run=False)

Save `draft` in the Drafts folder (IMAP `APPEND`, flagged `\Draft`), as it would be sent.

The folder is the `drafts_folder` setting, else the one the server marks
`\Drafts` (Gmail’s `[Gmail]/Drafts`), else `Drafts`. The message carries its
own `Message-ID` (`native["message_id"]` when given): the send of this draft
uses the same one, so the sent copy can be found. Nothing is sent.

* **Return type:**
  [`SendResult`](correspond.model.html.md#correspond.model.SendResult)

#### send(ref, draft, `*`, dry_run=False)

Send to `ref`’s address, with `In-Reply-To` and `References` when replying; `cc` in a header, `bcc` only on the envelope.

A `draft.notify` address that is neither the To address nor already in Cc is
added to Cc (and so leaves Bcc, which would hide it); the plan lists it under
`cc_added`.

* **Return type:**
  [`SendResult`](correspond.model.html.md#correspond.model.SendResult)

#### upload(ref, name, data, `*`, media_type='application/octet-stream', dry_run=False)

Email a file to `ref`’s address: a message with the file attached and its name as the subject.

* **Return type:**
  [`SendResult`](correspond.model.html.md#correspond.model.SendResult)

### correspond.channels.mail.LIST_LOCAL_PARTS *= ('list', 'all', 'team', 'dev', 'announce', 'info')*

Words that, as a part of an address’s local part (`dev-team@`), mark it as a possible mailing list.

### correspond.channels.mail.authenticity(message, trusted_authserv_ids)

`domain` only when the topmost Authentication-Results comes from a trusted server and DMARC passed for the From domain.

* **Return type:**
  [`Authenticity`](correspond.model.html.md#correspond.model.Authenticity)

### correspond.channels.mail.parse_message(raw, \*\*options)

`_parse_message()`, for any bytes a stranger may send: what cannot be parsed is a
message that says so (its `fallback_id`, no sender), never an error that stops a read.

* **Return type:**
  [`Message`](correspond.model.html.md#correspond.model.Message)
