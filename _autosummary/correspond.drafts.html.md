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

**States:** `drafted` → `ready` → `sent`, plus `stale`, `abandoned`, `failed` and
`held`. `ready` means the send-time rules pass, every pinned attachment is attached, and every
tailored attachment (one with a `source`, the command that rendered it) has been shown
(`shown` is a link to where the operator saw it). `sent` names the send’s record in
[`correspond.sendlog`](correspond.sendlog.html.md#module-correspond.sendlog) (`sent`), so the send is never stored twice. `stale` comes from
`stale_when`: a date, or `conversation_moved` (others wrote after the draft was made).
`held` is a write the operator’s `before_send` check held for approval
([`NeedsApproval`](correspond.errors.html.md#correspond.errors.NeedsApproval)): an open state, sent by [`release()`](#correspond.drafts.release) or once the
check lets it go, ended by `draft-mark --abandon` or by expiring.

**Held writes.** A real [`correspond.ops.send()`](correspond.ops.html.md#correspond.ops.send) that the check holds is kept here as a
record (`_keep_held()`), so it can go later exactly as it was: its text, title, reply,
priority, copies, native fields, `notify`, pinned files, and the send options that apply
again (`audience`, `require_check`, `seen_through`, `rests_on`, the caller’s
`idempotency_key`, the rulebook overrides its verdict used). No platform draft is made for
it. A draft whose own `send_draft` is held becomes `held` in place. The same write held
again with the same options reuses the open record (other options: a record of its own);
one whose text already went to the conversation within [`HELD_RESEND_DAYS`](#correspond.drafts.HELD_RESEND_DAYS) is kept and
shown like any other, its card saying so. When the config names a `held_command` (an argv
list), it runs with a fresh key
`<id>:<nonce>` as its last argument and [`card_text()`](#correspond.drafts.card_text) on stdin, to show the write on
the operator’s approval surface (its exit status is read: 0 shown, with an optional link on its first
line of output; `EXIT_SETTLED` the action is already settled, so nothing waits; `EXIT_OTHER_TEXT` a
card for it already waits with other text; any other status is a failure, `approval_error`); the key is a secret between correspond and that surface
(the record keeps only its hash), and [`release()`](#correspond.drafts.release) (`correspond release KEY`, the
operator’s command, never an agent tool) sends the write with it. An approval given
through the check itself also works: `send_draft` asks the check again, and any send of
the same text to the same conversation that goes out settles the held record `sent`. A
held write nobody released expires after [`HELD_DAYS`](#correspond.drafts.HELD_DAYS), when a write is next kept or a
release is asked (never by a listing, which only shows it `held (expired)`): one kept from
a plain send is `abandoned`, its text dropped, so declining needs no call; a draft the
operator made, held in place, goes back to `drafted` with its text, its key cleared.
`draft-mark --abandon` ends one at once. A held write whose send was cut short (its
idempotency key is taken, its outcome unknown) stays `held`, and a release only reads back:
the operator settles it, `draft-mark --sent` when it went, `--retry` when it did not (the
card’s key is withdrawn, and only the next send that is held shows a new one). A card for a
text that such a send may already have posted says so, and one shown before any other send of its
text posts nothing (`_other_sends()` finds the plain ones). Only `send` is kept: an edit, a reaction, an
upload or a close the check holds is not.

**Fields:** `id`, `ref`, `account`, `platform_draft_id`, `message_id`, `thread`,
`recipients` (`<channel>:<handle>`), `subject`, `body_hash` (the payload hash of
[`correspond.idempotency.fingerprint()`](correspond.idempotency.html.md#correspond.idempotency.fingerprint), which approvals bind to), `content_hash` (the
same without the `Message-ID`, only on a draft that has one: what says that two messages
have the same text), `attachments`
(`{name, path, sha256, source, shown}`), `intent`, `send_by`, `origin`
(`correspond`, `held` for a send kept when the check held it, or `adopted` for a draft
made elsewhere), `preconditions`
(`{text, met}`), `stale_when`, `seen_through`, `expects_reply` (a flag only: the
follow-up clock belongs to whoever runs it), `check` (the last verdict, with the rule
versions), `state`, `state_at`, `sent` and `history` (append-only). A held write
adds `priority`, `native`, `notify`, `audience`, `idempotency_key`, `rests_on`,
`override` and `override_reason` (the overrides the hold’s verdict used, and only those),
`rulebook` (only on a send kept when the check held it, and only when that send named one:
`RULEBOOK_NONE` or `RULEBOOK_GIVEN`; [`release()`](#correspond.drafts.release) applies it) and
`held` (`{reason, details, by, at}`, the check’s answer; `already_sent` when its text
went to the conversation lately; `may_have_gone`, when a send of its text was tried that was
never confirmed; `unconfirmed`, when its own was, as its last send found; `unreadable` and `unreadable_sends`, the records, and the keys and entries of the send log, it could not be compared with; `key_hash` and `binding` when it was shown; `revoked` and `withdrawn`, the keys that no longer work, and why; `approval`
or `approval_error` from the `held_command`; `settled_by` once it went); a released one
adds `released`.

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

| [`OPEN_STATES`](#correspond.drafts.OPEN_STATES)            | The states a record may still be sent from (`held` only by [`release()`](#correspond.drafts.release)).    |
|-------------------------------------------------------------------------|----------------------------------------------------------------------------------------------------------------------------|
| [`HELD_COMMAND_KEY`](#correspond.drafts.HELD_COMMAND_KEY)       | The top-level config key naming the command that shows a held write for approval (an argv list).                           |
| [`HELD_COMMAND_TIMEOUT_S`](#correspond.drafts.HELD_COMMAND_TIMEOUT_S) | How long the `held_command` may take, in seconds, before it counts as failed.                                              |
| [`CARD_TEXT_MAX`](#correspond.drafts.CARD_TEXT_MAX)          | a longer held write is kept but never put up for approval.                                                                 |
| [`HELD_DAYS`](#correspond.drafts.HELD_DAYS)              | How long a held write waits for the operator before it expires.                                                            |
| [`HELD_RESEND_DAYS`](#correspond.drafts.HELD_RESEND_DAYS)       | How far back a held write's card says its text already went to the conversation.                                           |
| [`CONVERSATION_MOVED`](#correspond.drafts.CONVERSATION_MOVED)     | `stale_when` naming a conversation that others wrote in after the draft was made.                                          |
| [`ADOPTED`](#correspond.drafts.ADOPTED)                | The `origin` of a record [`reconcile()`](#correspond.drafts.reconcile) made for a draft another tool saved. |

### Functions

| [`card_text`](#correspond.drafts.card_text)(record, text, \*[, masked])              | What the operator's approval surface shows of a held write: where it goes, why it waits, what is checked again, and its text.                              |
|-----------------------------------------------------------------------------------------------------|------------------------------------------------------------------------------------------------------------------------------------------------------------|
| [`draft`](#correspond.drafts.draft)(ref, text, \*[, title, reply_to, cc, ...])   | Make the outbound record for a message, and its platform draft where the channel has one.                                                                  |
| [`held_expired`](#correspond.drafts.held_expired)(record, \*[, now])                    | Whether `record` is `held` past [`HELD_DAYS`](#correspond.drafts.HELD_DAYS): computed, never written (a listing shows it `held (expired)`). |
| [`drafts`](#correspond.drafts.drafts)(\*[, state, expects_reply, since, ...])     | The records, oldest first, without their text: in one `state`, only those that do (or do not) `expects_reply`, changed since a time.                       |
| [`get`](#correspond.drafts.get)(draft_id, \*[, store])                         | The record `draft_id` as listed (without its text); `CorrespondError` when there is none.                                                                  |
| [`mark`](#correspond.drafts.mark)(draft_id, \*[, shown, met, abandon, ...])     | Record what an agent or the operator established about a draft, and recompute its state.                                                                   |
| [`hash_key`](#correspond.drafts.hash_key)(\*[, data_dir])                           | The key of the keyed hashes the records keep, made once under the data root (mode 600).                                                                    |
| [`held_command`](#correspond.drafts.held_command)(\*[, config])                         | The `held_command` of the config (an argv list of strings), or `None` when there is none.                                                                  |
| [`key_id`](#correspond.drafts.key_id)(key)                                        | A short name for a key, kept in each record it hashed: a record kept under another key is never compared (it would match nothing).                         |
| [`reconcile`](#correspond.drafts.reconcile)([account, store, sent_log, ...])         | Bring the records up to date with what the mailbox shows: `correspond drafts-sync`.                                                                        |
| [`release`](#correspond.drafts.release)(key, \*[, store, registry, rulebook, ...]) | Send the held write `key` names (`<id>:<nonce>`), which the operator approved.                                                                             |
| [`send_draft`](#correspond.drafts.send_draft)(draft_id, \*[, dry_run, store, ...])    | Send the record `draft_id`: every send-time check runs again, against the record.                                                                          |

### correspond.drafts.ADOPTED *= 'adopted'*

The `origin` of a record [`reconcile()`](#correspond.drafts.reconcile) made for a draft another tool saved.

### correspond.drafts.CARD_TEXT_MAX *= 40000*

a longer held write is kept but never put up for approval.

* **Type:**
  The longest text a card shows

### correspond.drafts.CONVERSATION_MOVED *= 'conversation_moved'*

`stale_when` naming a conversation that others wrote in after the draft was made.

### correspond.drafts.HELD_COMMAND_KEY *= 'held_command'*

The top-level config key naming the command that shows a held write for approval (an argv list).

### correspond.drafts.HELD_COMMAND_TIMEOUT_S *= 20*

How long the `held_command` may take, in seconds, before it counts as failed.

### correspond.drafts.HELD_DAYS *= 7*

How long a held write waits for the operator before it expires.

### correspond.drafts.HELD_RESEND_DAYS *= 7*

How far back a held write’s card says its text already went to the conversation.

### correspond.drafts.OPEN_STATES *= ('drafted', 'ready', 'stale', 'failed', 'held')*

The states a record may still be sent from (`held` only by [`release()`](#correspond.drafts.release)).

### correspond.drafts.card_text(record, text, `*`, masked=False)

What the operator’s approval surface shows of a held write: where it goes, why it waits, what is checked again, and its text.

Deterministic. Every header value is on one line (strings collapsed, structures as
compact JSON), so no value can add a line; the text follows the line
`CARD_TEXT_MARKER`, whole. `text` is the text as it will be sent or, with
`masked`, the version the check asked to show instead (secrets masked): then the
`Title`, `Reply to` and `With` values are not shown either (`MASKED_HEADER`).
The check’s reason (`Held:`) is shown as the check gave it, so a check must not quote
what it masks. A write
whose text already went to the conversation lately, or may have (a send of it was tried and
never confirmed), says so before the marker, and one kept beside records that cannot be
read names them there.

```pycon
>>> print(card_text({"ref": "fake:example/demo", "subject": "Export", "held": {"reason": "public\naudience"},
...                  "notify": ["ada"], "attachments": [{"name": "a.csv"}], "audience": "not-public"}, "Hello."))
Post to fake:example/demo
Held: public audience
Title: Export
With: notify: ada; attachments: a.csv
Checks at release: audience not-public
--- text (as it will be sent) ---
Hello.
```

* **Return type:**
  [`str`](https://docs.python.org/3/builtins/stdtypes.html#str)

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

### correspond.drafts.drafts(`*`, state=None, expects_reply=None, since=None, unreadable=None, store=None, now=None)

The records, oldest first, without their text: in one `state`, only those that do (or do not) `expects_reply`, changed since a time.

Reads only. A `held` record past [`HELD_DAYS`](#correspond.drafts.HELD_DAYS) is listed with `held_expired`
true ([`held_expired()`](#correspond.drafts.held_expired)); it is ended when a write is next kept or a release asked.

A record that cannot be read (its file is cut off, or holds something else) raises
`CorrespondError` naming it. Pass a list as `unreadable` to have the others
listed instead: the names of the damaged ones are added to it, whatever the filters.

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

### correspond.drafts.held_command(`*`, config=None)

The `held_command` of the config (an argv list of strings), or `None` when there is none.

A value that is not a non-empty list of non-empty strings, and a `held_command` inside a
table (where TOML puts a line written after one), raise `CorrespondError`.

```pycon
>>> held_command(config={}), held_command(config={"held_command": ["approve", "--card"]})
(None, ['approve', '--card'])
>>> held_command(config={"held_command": "approve --card"})
Traceback (most recent call last):
    ...
correspond.errors.CorrespondError: held_command in the config is an argv list of strings (e.g. ["/path/to/command", "--flag"]), not a str
```

* **Return type:**
  [`list`](https://docs.python.org/3/builtins/stdtypes.html#list)[[`str`](https://docs.python.org/3/builtins/stdtypes.html#str)] | [`None`](https://docs.python.org/3/builtins/constants.html#None)

### correspond.drafts.held_expired(record, `*`, now=None)

Whether `record` is `held` past [`HELD_DAYS`](#correspond.drafts.HELD_DAYS): computed, never written (a listing shows it `held (expired)`).

```pycon
>>> from datetime import timezone
>>> at = datetime(2026, 1, 1, tzinfo=timezone.utc)
>>> rec = {"state": "held", "held": {"at": at.isoformat()}}
>>> held_expired(rec, now=at + timedelta(days=1)), held_expired(rec, now=at + timedelta(days=8))
(False, True)
```

* **Return type:**
  [`bool`](https://docs.python.org/3/builtins/functions.html#bool)

### correspond.drafts.key_id(key)

A short name for a key, kept in each record it hashed: a record kept under another key is never compared (it would match nothing).

* **Return type:**
  [`str`](https://docs.python.org/3/builtins/stdtypes.html#str)

### correspond.drafts.mark(draft_id, `*`, shown=None, met=None, abandon=False, retry=False, sent=False, store=None, registry=None, rulebook=None, sent_log=None, sends=None, deidentify='configured', now=None)

Record what an agent or the operator established about a draft, and recompute its state.

`shown` maps an attachment’s name to a link to where the operator saw it; `met` maps a
precondition (its text, or its 1-based number) to whether it is met; `abandon` ends
the record. `retry` reopens a `failed` record whose send may have gone out, once
the operator has checked it did not: its next send gets a new idempotency key (the old
one stays bound to the attempt that may have gone out). On any open record it also
dismisses the messages in Sent that stopped its send because they have its text: the
operator looked, and none is its copy (one found later stops it again). Copies that no
refusal has named yet are named first, and nothing changes until it is asked again. A
`held` write is retried only when a send of it was tried and never confirmed (its key in
`sends`): the first call says when, and changes nothing (as for copies); the same call again withdraws
its card’s key and leaves it `held`, so that its next send asks the check, which shows a
new card if it holds it. `sent` is the way out of a
record the mailbox could not settle (“CHECK BY HAND”) when the operator found that it
went: the sent copy’s `Message-ID` (`True` keeps the draft’s own, which a copy the
mailbox could not match does not carry: give the copy’s), or, on a channel without
Message-IDs, the platform’s own id for it (`True` when it is not known). The record becomes `sent`
(no text kept, its promises read first) and its send-log entry is settled, dated from
when the draft last sat in Drafts so `replies --to draft:<id>` finds the answers;
`abandon` would have recorded the wrong state. A record found discarded can be marked
sent (it was wrong), and so can an abandoned or expired one whose send may have gone out; a sent or otherwise abandoned one changes no more. `sent` looks for
another record with that `Message-ID`: the damaged ones, which it cannot look in, are
named under `unreadable` in the answer (a damaged one whose `Message-ID` can be
read is compared all the same). The other `held` records of the same text to the same
conversation are settled with it, as by any send that goes out (`held_settled`): no card
of theirs posts it again (`held_not_settled`: those whose record could not be written).
One with a copy of its own in Drafts stays held. Off email, what is no `Message-ID` settles only a record whose
send was tried.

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
  then), never `sent` (one marked `--retry` is still to go, and one with a possible
  copy waits for the operator: neither is discarded); it is looked for in Sent by its `Message-ID` alone for
  `DISCARDED_FOLLOWED`, and reopened if it turns up in Drafts again. A `failed`
  > record stays failed: its send may have gone out with no copy in Sent;
- `unknown` (a folder not read, an ambiguous match): said in the record’s `mailbox`
  field and the report, and nothing else changes. One that only a person can settle is
  also listed `by_hand`, on every run: a message in Sent that could be it, a failed send
  gone from both folders, and one that stayed unknown for `DISCARDED_FOLLOWED`
  because Sent held more messages than are compared;
- changed by something else (a send, `draft-mark`, another run) while the mailbox was
  read: left as it is now, for the next run.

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
followed by its Message-ID only (a damaged record stops the run with an error that names
it: its Message-ID is not known, so its copy could be taken for another draft’s): on a server whose search cannot find a Message-ID, a copy
that reaches Sent more than `DISCARD_AFTER` after the draft left Drafts is not found.

* **Return type:**
  [`dict`](https://docs.python.org/3/builtins/stdtypes.html#dict)

### correspond.drafts.release(key, `*`, store=None, registry=None, rulebook=None, sent_log=None, sends=None, deidentify='configured', now=None)

Send the held write `key` names (`<id>:<nonce>`), which the operator approved.

The operator’s act, never an agent’s: the command line has it (`correspond release
KEY`, run by the approval surface the operator configured), no MCP tool does. The key
is a secret between correspond and the approval surface: whoever holds it can send the
write. It was the last argument of the `held_command` and is nowhere else: the record
keeps the SHA-256 of its nonce (`held.key_hash`) and an HMAC, keyed with the nonce,
of everything that decides what is sent and how it is checked again (`held.binding`,
`_bound()`). So a listing, a plan or a log line never gives it, and a record
without a `held_command` cannot be released here (it still goes out when the check
lets it, [`send_draft()`](#correspond.drafts.send_draft)).

What the key proves, and its limit: it keeps a held write from being released by
anything that only sees listings or goes through a confined tool surface (the MCP
tools, a session allowed only some commands). A process running as the operator that
wraps the send or replaces the config (and so the `held_command`) can obtain it, as
it could already send without the check. So the send log says what is proven,
`released with its key (<id>)`, not who released it.

Refused, nothing sent: a key that does not parse or names no record (raise
`CorrespondError`); a nonce whose hash is not the record’s; a record not `held`
(`failed` only after a release of its own, its send possibly out); one past
[`HELD_DAYS`](#correspond.drafts.HELD_DAYS) (expired first, here); one whose text another record sent, or may have,
since its card was shown (the key is withdrawn: the next card says so); a record changed since it was shown (its binding, computed
again from its text and files as they are now, differs).

The send is [`send_draft()`](#correspond.drafts.send_draft)’s, with one difference: the `before_send` check is not
asked again, since its answer was the hold and the release is the reply. The bypass is
internal: this function passes a check of its own (`_released_with_its_key()`,
which the plan names) to [`correspond.ops.send()`](correspond.ops.html.md#correspond.ops.send); no option of `send`,
`send-draft` or any tool lets a caller skip the check. Everything else runs again:
the outbound rulebook (against the record: pinned files re-read, dates, preconditions;
the overrides the held send’s verdict used, and only those; no rules for a send that was
given `rulebook=()`, the default ones for any other and for a draft; `rulebook` here
replaces both), the record’s `audience`
policy, `seen_through`. The send-log entry’s `approval` is `released with its key
(<id>)`.

Idempotent: the send carries the record’s idempotency key (the caller’s, else
`draft-<id>`). A record already `sent` (by a release, or by a send the check let
through) answers its message and posts nothing; a release that posted and then
crashed before the record changed is answered, the second time, from the key’s settled
send (or by reading the conversation back), never posted again. When neither says whether
it went, the answer is `unconfirmed` and the record stays `held` until the operator
settles it ([`mark()`](#correspond.drafts.mark), `sent` or `retry`). A stop by another
check leaves the record `held`.

* **Return type:**
  [`SendResult`](correspond.model.html.md#correspond.model.SendResult)

### correspond.drafts.send_draft(draft_id, \*, dry_run=False, store=None, registry=None, before_send=None, require_check=False, rulebook=None, override=None, reason=None, sent_log=None, sends=None, deidentify='configured', held_runner=<function run>, now=None)

Send the record `draft_id`: every send-time check runs again, against the record.

The pinned files are read again (a changed hash, or a file gone, stops it), a
`stale` record, a passed `send_by` and a precondition not marked met stop it (each
rule overridable as on `send`), `seen_through` stops it when others wrote since (and
marks the record stale), then the `before_send` check. The send carries the record’s
`Message-ID` where the channel takes one, an idempotency key bound to the record (a
retry never posts twice; a draft whose key another call took and never settled becomes
`failed`, for the operator to look and `--retry`), and `rests_on="draft:<id>"`, so `replies --to draft:<id>`
finds the answers. Once sent, the record names the send’s log entry and keeps no text.

A `held` record asks the check again: an approval given through the check itself
(it now lets the write go) sends it and the record becomes `sent`; a check that holds
it again leaves it `held`, shown no second time. A draft whose check holds it becomes
`held` (and is shown for approval where a `held_command` is configured;
`held_runner` runs it).

A draft whose text [`reconcile()`](#correspond.drafts.reconcile) last found in Sent, to its people, without being
able to say it is its copy, is not sent (`unconfirmed`): the operator may have sent it
from the mail client.

* **Return type:**
  [`SendResult`](correspond.model.html.md#correspond.model.SendResult)
