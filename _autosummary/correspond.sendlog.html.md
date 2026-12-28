# correspond.sendlog

The record of every real send: what correspond already said, and where.

A send is recorded when it goes out (`state` `sent`; a write that failed in a way that may still have posted is recorded `unconfirmed`), with or without an `idempotency_key`: the
conversation, the time, the message id and link, the draft’s fingerprint
([`correspond.idempotency.fingerprint()`](correspond.idempotency.html.md#correspond.idempotency.fingerprint)) and the `approval` and `rests_on`
references the caller passed, untouched, and the outbound rulebook findings it overrode, with
their reasons. A file sent alone ([`correspond.upload()`](correspond.html.md#correspond.upload)) is recorded the same way, with
`operation` `upload` and without its name. **The text is never kept**: the fingerprint says
whether a draft is one already sent, and the conversation itself holds the words.
[`sent()`](#correspond.sendlog.sent) lists the records (`correspond sent <ref> [--since]`). The default store is
files under the data root ([`correspond.stores.sent_store()`](correspond.stores.html.md#correspond.stores.sent_store)); a `dict` replaces it in
tests. A send made with another tool leaves no record: post through [`correspond.send()`](correspond.html.md#correspond.send).

```pycon
>>> log = {}
>>> _ = record_send(log, "fake:a/b", {"message_id": "m1"}, fingerprint="f", at=parse_time("2026-09-22T12:00:00Z"))
>>> [r["message_id"] for r in sent(log, "fake:a/b")], sent(log, "fake:other")
(['m1'], [])
```

### Functions

| [`record_send`](#correspond.sendlog.record_send)(log, conversation, result, \*, ...)   | Add one record to `log` and return it, with its `key` in the log; `result` is the [`SendResult`](correspond.model.html.md#correspond.model.SendResult) as a dict.   |
|----------------------------------------------------------------------------------------------------|----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------|
| [`sent`](#correspond.sendlog.sent)(log[, conversation, since])                  | The records of `log`, oldest first, for one `conversation` (encoded) and from `since` on.                                                                                              |

### correspond.sendlog.record_send(log, conversation, result, `*`, fingerprint, at, approval=None, rests_on=None, idempotency_key=None, state='sent', overrides=None, operation='send', content_hash=None)

Add one record to `log` and return it, with its `key` in the log; `result` is the [`SendResult`](correspond.model.html.md#correspond.model.SendResult) as a dict.

`overrides` are the outbound rulebook findings the send lifted, each `{rule, reason}`
([`correspond.rulebook`](correspond.rulebook.html.md#module-correspond.rulebook)), kept as `rulebook_overrides` when there are any.
`operation` is kept when it is not a plain send (`upload`: a file sent alone).
`content_hash` is the fingerprint of the same draft without a `Message-ID` of its own and with
its files’ hashes, kept when it is another one: what a held write of the same text is compared with.

* **Return type:**
  [`dict`](https://docs.python.org/3/builtins/stdtypes.html#dict)[[`str`](https://docs.python.org/3/builtins/stdtypes.html#str), [`Any`](https://docs.python.org/3/library/typing.html#typing.Any)]

### correspond.sendlog.sent(log, conversation=None, `*`, since=None)

The records of `log`, oldest first, for one `conversation` (encoded) and from `since` on.

* **Return type:**
  [`list`](https://docs.python.org/3/builtins/stdtypes.html#list)[[`dict`](https://docs.python.org/3/builtins/stdtypes.html#dict)[[`str`](https://docs.python.org/3/builtins/stdtypes.html#str), [`Any`](https://docs.python.org/3/library/typing.html#typing.Any)]]
