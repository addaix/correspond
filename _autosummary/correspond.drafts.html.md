# correspond.drafts

Outbound drafts: one record per message, from the draft to the send.

A record answers three questions about a message that is not out yet: is it still unsent,
is it still valid, and what does it carry. [`draft()`](#correspond.drafts.draft) runs the outbound rulebook at draft
time ([`correspond.rulebook`](correspond.rulebook.html.md#module-correspond.rulebook), `when="draft"`); on a pass it creates the platform draft
where the channel has one (email: an IMAP `APPEND` to the Drafts folder with the `\Draft`
flag and a `Message-ID` correspond chose, so the sent copy can be found again) and stores
the record. [`send_draft()`](#correspond.drafts.send_draft) re-runs every send-time check against the record and sends it
through [`correspond.ops.send()`](correspond.ops.html.md#correspond.ops.send); [`drafts()`](#correspond.drafts.drafts) lists the records. [`reconcile()`](#correspond.drafts.reconcile)
reads the records back from the mailbox (a draft sent or deleted in a mail client), and
adopts drafts other tools saved where the config allows it.

**States:** `drafted` → `ready` → `sent`, plus `stale`, `abandoned` and `failed`.
`ready` means the send-time rules pass, every pinned attachment is attached, and every
tailored attachment (one with a `source`, the command that rendered it) has been shown
(`shown` is a link to where the operator saw it). `sent` names the send’s record in
[`correspond.sendlog`](correspond.sendlog.html.md#module-correspond.sendlog) (`sent`), so the send is never stored twice. `stale` comes from
`stale_when`: a date, or `conversation_moved` (others wrote after the draft was made).

**Fields:** `id`, `ref`, `account`, `platform_draft_id`, `message_id`, `thread`,
`recipients` (`<channel>:<handle>`), `subject`, `body_hash` (the payload hash of
[`correspond.idempotency.fingerprint()`](correspond.idempotency.html.md#correspond.idempotency.fingerprint), which approvals bind to), `attachments`
(`{name, path, sha256, source, shown}`), `intent`, `send_by`, `origin`
(`correspond`, or `adopted` for a draft made elsewhere), `preconditions`
(`{text, met}`), `stale_when`, `seen_through`, `expects_reply` (a flag only: the
follow-up clock belongs to whoever runs it), `check` (the last verdict, with the rule
versions), `state`, `state_at`, `sent` and `history` (append-only).

The text of a draft is kept under the data root until it is sent, then only its hash: a
draft is words no conversation holds yet. The store is a `dol` mapping under the data root
(`correspond.stores.draft_store()`); a `dict` replaces it in tests.

```pycon
>>> from correspond.testing import demo_channel
>>> store, registry = {}, {"fake": demo_channel()}
>>> made = draft("fake:example/demo", "Hello Ada", expects_reply=True, store=store, registry=registry)
>>> made["ok"], made["draft"]["state"], "text" in made["draft"]
(True, 'ready', False)
>>> send_draft(made["draft"]["id"], store=store, registry=registry, sent_log={}, sends={}).ok
True
>>> [d["state"] for d in drafts(store=store, expects_reply=True)], "text" in store[made["draft"]["id"]]
(['sent'], False)
```

### Module Attributes

| [`OPEN_STATES`](#correspond.drafts.OPEN_STATES)        | The states a record may still be sent from.                                                                                |
|---------------------------------------------------------------------|----------------------------------------------------------------------------------------------------------------------------|
| [`CONVERSATION_MOVED`](#correspond.drafts.CONVERSATION_MOVED) | `stale_when` naming a conversation that others wrote in after the draft was made.                                          |
| [`ADOPTED`](#correspond.drafts.ADOPTED)            | The `origin` of a record [`reconcile()`](#correspond.drafts.reconcile) made for a draft another tool saved. |

### Functions

| [`draft`](#correspond.drafts.draft)(ref, text, \*[, title, reply_to, cc, ...])   | Make the outbound record for a message, and its platform draft where the channel has one.                                            |
|-----------------------------------------------------------------------------------------------------|--------------------------------------------------------------------------------------------------------------------------------------|
| [`drafts`](#correspond.drafts.drafts)(\*[, state, expects_reply, since, store])   | The records, oldest first, without their text: in one `state`, only those that do (or do not) `expects_reply`, changed since a time. |
| [`get`](#correspond.drafts.get)(draft_id, \*[, store])                         | The record `draft_id` as listed (without its text); `CorrespondError` when there is none.                                            |
| [`mark`](#correspond.drafts.mark)(draft_id, \*[, shown, met, abandon, ...])     | Record what an agent or the operator established about a draft, and recompute its state.                                             |
| [`hash_key`](#correspond.drafts.hash_key)(\*[, data_dir])                           | The key of the keyed hashes the records keep, made once under the data root (mode 600).                                              |
| [`key_id`](#correspond.drafts.key_id)(key)                                        | A short name for a key, kept in each record it hashed: a record kept under another key is never compared (it would match nothing).   |
| [`reconcile`](#correspond.drafts.reconcile)([account, store, sent_log, ...])         | Bring the records up to date with what the mailbox shows: `correspond drafts-sync`.                                                  |
| [`send_draft`](#correspond.drafts.send_draft)(draft_id, \*[, dry_run, store, ...])    | Send the record `draft_id`: every send-time check runs again, against the record.                                                    |

### correspond.drafts.ADOPTED *= 'adopted'*

The `origin` of a record [`reconcile()`](#correspond.drafts.reconcile) made for a draft another tool saved.

### correspond.drafts.CONVERSATION_MOVED *= 'conversation_moved'*

`stale_when` naming a conversation that others wrote in after the draft was made.

### correspond.drafts.OPEN_STATES *= ('drafted', 'ready', 'stale', 'failed')*

The states a record may still be sent from.

### correspond.drafts.draft(ref, text, `*`, title=None, reply_to=None, cc=(), bcc=(), attachments=(), sources=None, send_by=None, expects_reply=False, preconditions=(), intent=None, stale_when=None, seen_through=None, dry_run=False, require_check=False, store=None, registry=None, rulebook=None, now=None)

Make the outbound record for a message, and its platform draft where the channel has one.

The rulebook runs first with `when="draft"`: a `block` finding creates nothing, on
any channel (`error_kind` `rulebook`). `attachments` are pinned by hash;
`sources` names, per attachment name, the command that rendered a tailored one (it
must be shown before the record is `ready`: [`mark()`](#correspond.drafts.mark)). `send_by` is a date or
time the send-time rules hold it to; `stale_when` a date after which it is stale, or
`conversation_moved` (then `seen_through` defaults to now, and others writing in
the conversation after it make the send stop). `dry_run` checks and shows the record
without storing it or touching the platform. `require_check` is kept with the
record, and its send then requires a real `before_send` check.

* **Return type:**
  [`dict`](https://docs.python.org/3/builtins/stdtypes.html#dict)

### correspond.drafts.drafts(`*`, state=None, expects_reply=None, since=None, store=None)

The records, oldest first, without their text: in one `state`, only those that do (or do not) `expects_reply`, changed since a time.

* **Return type:**
  [`list`](https://docs.python.org/3/builtins/stdtypes.html#list)[[`dict`](https://docs.python.org/3/builtins/stdtypes.html#dict)]

### correspond.drafts.get(draft_id, `*`, store=None)

The record `draft_id` as listed (without its text); `CorrespondError` when there is none.

* **Return type:**
  [`dict`](https://docs.python.org/3/builtins/stdtypes.html#dict)

### correspond.drafts.hash_key(`*`, data_dir=None)

The key of the keyed hashes the records keep, made once under the data root (mode 600).

A plain hash of an address or a short text is reversed by trying likely ones; a hash
keyed with a secret that never leaves the machine is not. The file appears whole or not
at all (written aside, then linked into place), and one that is not exactly a key stops
the run: a record hashed under one key matches nothing under another.

* **Return type:**
  [`bytes`](https://docs.python.org/3/builtins/stdtypes.html#bytes)

### correspond.drafts.key_id(key)

A short name for a key, kept in each record it hashed: a record kept under another key is never compared (it would match nothing).

* **Return type:**
  [`str`](https://docs.python.org/3/builtins/stdtypes.html#str)

### correspond.drafts.mark(draft_id, `*`, shown=None, met=None, abandon=False, retry=False, sent=False, store=None, registry=None, rulebook=None, sent_log=None, deidentify='configured', now=None)

Record what an agent or the operator established about a draft, and recompute its state.

`shown` maps an attachment’s name to a link to where the operator saw it; `met` maps a
precondition (its text, or its 1-based number) to whether it is met; `abandon` ends
the record. `retry` reopens a `failed` record whose send may have gone out, once
the operator has checked it did not: its next send gets a new idempotency key (the old
one stays bound to the attempt that may have gone out). `sent` is the way out of a
record the mailbox could not settle (“CHECK BY HAND”) when the operator found that it
went: the sent copy’s `Message-ID` (`True` keeps the draft’s own, which a copy the
mailbox could not match does not carry: give the copy’s). The record becomes `sent`
(no text kept, its promises read first) and its send-log entry is settled, dated from
when the draft last sat in Drafts so `replies --to draft:<id>` finds the answers;
`abandon` would have recorded the wrong state. A record found discarded can be marked
sent (it was wrong); a sent or otherwise abandoned one changes no more.

* **Return type:**
  [`dict`](https://docs.python.org/3/builtins/stdtypes.html#dict)

### correspond.drafts.reconcile(account=None, `*`, store=None, sent_log=None, registry=None, rulebook=None, deidentify='configured', key=None, data_dir=None, cursors=None, now=None)

Bring the records up to date with what the mailbox shows: `correspond drafts-sync`.

For each channel with a `read_drafts` adapter (`account`, or every channel a record
to follow is on, plus every one whose `adopt_drafts` setting is true), the adapter
reports what Drafts and Sent hold and `_observe()` decides, record by record:

- found in Sent (by its `Message-ID`, or by the fallback match): `sent`, its text
  dropped, its send-log entry settled (or one made, `rests_on` `draft:<id>`), so
  `replies --to draft:<id>` finds the answers;
- still in Drafts: unchanged (an adopted one whose UID changed is read and checked again);
- gone from Drafts with nothing in Sent that could be it: `abandoned` with
  `discarded` once it has stayed so for `DISCARD_AFTER` (listed `gone` until
  then), never `sent`; it is looked for in Sent by its `Message-ID` alone for
  `DISCARDED_FOLLOWED`, and reopened if it turns up in Drafts again. A `failed`
  > record stays failed: its send may have gone out with no copy in Sent;
- `unknown` (a folder not read, an ambiguous match): said in the record’s `mailbox`
  field and the report, and nothing else changes.

With `adopt_drafts`, a draft in Drafts whose `Message-ID` no record knows becomes a
record with `origin` `adopted`: keyed hashes ([`hash_key()`](#correspond.drafts.hash_key)) of whom, which
thread and what text, its files’ SHA-256s and the ids of the rules that fire (never
the words they matched); its subject, recipients and file names through
`deidentify` (seam 6: the config’s, loaded only when there is a draft to adopt;
`None` keeps them as they are). Its text stays in the mailbox; correspond never edits,
deletes or sends it. Every blocked adopted draft still in Drafts is listed under
`reported` on every run. An adopted draft under a de-identifier names no conversation
(its `ref` is the bare channel), so `replies --to draft:<id>` has no thread to read.

Running it again with nothing changed in the mailbox changes nothing in the records or
the send log. `key` is the hashing key (default [`hash_key()`](#correspond.drafts.hash_key) under `data_dir`: pass
the data root of `store` with it). `cursors` keeps, per account, when Drafts was last
read (default `drafts-sync/` under `data_dir`): a draft found there then was not sent
before then, so no earlier message in Sent is taken as its copy. A discarded record is
followed by its Message-ID only: on a server whose search cannot find a Message-ID, a copy
that reaches Sent more than `DISCARD_AFTER` after the draft left Drafts is not found.

* **Return type:**
  [`dict`](https://docs.python.org/3/builtins/stdtypes.html#dict)

### correspond.drafts.send_draft(draft_id, `*`, dry_run=False, store=None, registry=None, before_send=None, require_check=False, rulebook=None, override=None, reason=None, sent_log=None, sends=None, deidentify='configured', now=None)

Send the record `draft_id`: every send-time check runs again, against the record.

The pinned files are read again (a changed hash, or a file gone, stops it), a
`stale` record, a passed `send_by` and a precondition not marked met stop it (each
rule overridable as on `send`), `seen_through` stops it when others wrote since (and
marks the record stale), then the `before_send` check. The send carries the record’s
`Message-ID` where the channel takes one, an idempotency key bound to the record (a
retry never posts twice), and `rests_on="draft:<id>"`, so `replies --to draft:<id>`
finds the answers. Once sent, the record names the send’s log entry and keeps no text.

* **Return type:**
  [`SendResult`](correspond.model.html.md#correspond.model.SendResult)
