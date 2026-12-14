# correspond.promises

What a sent message promised: short gists with a resolved date, never the text.

A reader that keeps a ledger of what the operator owes (acquaint’s asks ledger) needs, per
sent message, `promises: [{"gist", "complete_by", "basis"}]`: what was promised, in 25
words or fewer, and the day it is due when the message said one. [`find()`](#correspond.promises.find) reads the text
the way the outbound rulebook does (quoted replies, signatures, code and links removed) and
finds first-person commitments in English and French (`I'll send the deck by Friday`,
`je vous enverrai le devis demain`). A date phrase is resolved against the send time to
`YYYY-MM-DD` with `basis: "inferred"`; a phrase it cannot resolve without guessing
(`next week`, `next Friday`) leaves the promise without a date, never with a wrong one.

```pycon
>>> from datetime import datetime, timezone
>>> sent = datetime(2026, 12, 14, 9, 0, tzinfo=timezone.utc)  # a Monday
>>> find("Thanks! I'll send the deck by Friday.", now=sent)
[{'gist': 'Send the deck', 'complete_by': '2026-12-18', 'basis': 'inferred'}]
>>> find("I will call you tomorrow. See you.", now=sent)[0]["complete_by"]
'2026-12-15'
>>> find("I'll send it sometime", now=sent)
[{'gist': 'Send it sometime', 'basis': 'inferred'}]
>>> find("Could you send it? If I find it I'll forward it.", now=sent)
[]
```

### Module Attributes

| [`MAX_GIST_WORDS`](#correspond.promises.MAX_GIST_WORDS)     | A gist is at most this many words (the asks ledger's limit).                                                  |
|---------------------------------------------------------------------|---------------------------------------------------------------------------------------------------------------|
| [`MAX_GIST_CHARS`](#correspond.promises.MAX_GIST_CHARS)     |                                                                                                               |
| [`MAX_PROMISES`](#correspond.promises.MAX_PROMISES)       | A message that promises more than this many things keeps the first of them.                                   |
| [`STRIPPED`](#correspond.promises.STRIPPED)           | quoted replies, signatures, code, links.                                                                      |
| [`BASIS`](#correspond.promises.BASIS)              | it was read off the text, not stated as data.                                                                 |
| [`MAX_AHEAD_DAYS`](#correspond.promises.MAX_AHEAD_DAYS)     | A date written without its year is read as the next one within this many days; farther is a date just passed. |
| [`REJECT`](#correspond.promises.REJECT)             | What a resolver answers when the phrase it matched is not a date after all.                                   |
| [`MAX_SENTENCE_CHARS`](#correspond.promises.MAX_SENTENCE_CHARS) | a promise comes early, and a hostile body must not cost more.                                                 |

### Functions

| [`find`](#correspond.promises.find)(text, \*, now[, tz])   | The promises `text` makes, in order: `[{"gist", "complete_by"?, "basis"}]`.   |
|------------------------------------------------------------------------------|-------------------------------------------------------------------------------|

### correspond.promises.BASIS *= 'inferred'*

it was read off the text, not stated as data.

* **Type:**
  The only basis a date here ever has

### correspond.promises.MAX_AHEAD_DAYS *= 183*

A date written without its year is read as the next one within this many days; farther is a date just passed.

### correspond.promises.MAX_GIST_CHARS *= 200*

… and at most this many characters (the asks ledger’s limit).

### correspond.promises.MAX_GIST_WORDS *= 25*

A gist is at most this many words (the asks ledger’s limit).

### correspond.promises.MAX_PROMISES *= 10*

A message that promises more than this many things keeps the first of them.

### correspond.promises.MAX_SENTENCE_CHARS *= 2000*

a promise comes early, and a hostile body must not cost more.

* **Type:**
  A sentence is read to this length only

### correspond.promises.REJECT *= <object object>*

What a resolver answers when the phrase it matched is not a date after all.

### correspond.promises.STRIPPED *= ('quoted', 'signature', 'code', 'urls')*

quoted replies, signatures, code, links.

* **Type:**
  What is cut from the text before it is read

### correspond.promises.find(text, `*`, now, tz=None)

The promises `text` makes, in order: `[{"gist", "complete_by"?, "basis"}]`.

`now` is the send time: the day a phrase like `Friday` or `tomorrow` is resolved
from, in `tz` (the sender’s zone) or else `now`’s own. A gist is the committed
action without its date phrase, 25 words and 200 characters at most, never the
sentence’s other words, an address or a handle. The same promise twice is one.

* **Return type:**
  [`list`](https://docs.python.org/3/builtins/stdtypes.html#list)[[`dict`](https://docs.python.org/3/builtins/stdtypes.html#dict)]
