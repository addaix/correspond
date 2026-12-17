# correspond.attachments

Save the files that came with a conversation’s messages into a folder on this machine.

[`save_attachments()`](#correspond.attachments.save_attachments) reads a conversation (as [`correspond.ops.read()`](correspond.ops.html.md#correspond.ops.read)), keeps the
messages in a time window, by an author and of a media type, and writes each attachment’s
bytes, fetched through the channel that produced it, under a name made from the message’s
time and author:

```default
save_attachments("fake:example/demo", "/tmp/files", since="1d", media_type="video/")
```

Original bytes are written unchanged. An existing file with other bytes is never
overwritten unless `overwrite`; the same bytes already there count as saved. An attachment
the channel cannot fetch (a file the app never downloaded, a reference from another
process) is reported as `missing`, and the rest are still saved.

### Module Attributes

| [`DEFAULT_TEMPLATE`](#correspond.attachments.DEFAULT_TEMPLATE)   | `time` (a datetime in `tz`), `author` and `name` (both made safe for a file name) and `index` (the attachment's place in its message, from 1).   |
|---------------------------------------------------------------------|--------------------------------------------------------------------------------------------------------------------------------------------------|
| [`SELF`](#correspond.attachments.SELF)               | The `author` filter that means the account correspond reads as.                                                                                  |

### Functions

| [`author_label`](#correspond.attachments.author_label)(message)                        | Who wrote `message`, as a file name shows it: `me` for the account's own messages.           |
|-----------------------------------------------------------------------------------------------|----------------------------------------------------------------------------------------------|
| [`file_part`](#correspond.attachments.file_part)(text, \*[, default])               | `text` made safe for one part of a file name: accents dropped, runs of anything else as `-`. |
| [`save_attachments`](#correspond.attachments.save_attachments)(ref, out, \*[, since, ...]) | Write the attachments of `ref`'s messages into the folder `out`; one record per attachment.  |

### correspond.attachments.DEFAULT_TEMPLATE *= '{time:%Y-%m-%d_%H%M%S}_{author}_{name}'*

`time` (a datetime in `tz`), `author` and `name` (both
made safe for a file name) and `index` (the attachment’s place in its message, from 1).

* **Type:**
  How a saved file is named

### correspond.attachments.SELF *= 'me'*

The `author` filter that means the account correspond reads as.

### correspond.attachments.author_label(message)

Who wrote `message`, as a file name shows it: `me` for the account’s own messages.

* **Return type:**
  [`str`](https://docs.python.org/3/builtins/stdtypes.html#str)

### correspond.attachments.file_part(text, `*`, default='unknown')

`text` made safe for one part of a file name: accents dropped, runs of anything else as `-`.

```pycon
>>> file_part("~Zoé Martin"), file_part("../x y.mp4"), file_part(None)
('Zoe-Martin', 'x-y.mp4', 'unknown')
```

* **Return type:**
  [`str`](https://docs.python.org/3/builtins/stdtypes.html#str)

### correspond.attachments.save_attachments(ref, out, `*`, since=None, until=None, author=None, media_type=None, limit=None, template='{time:%Y-%m-%d_%H%M%S}_{author}_{name}', tz=None, overwrite=False, dry_run=False, registry=None)

Write the attachments of `ref`’s messages into the folder `out`; one record per attachment.

`since` / `until` bound the messages’ time (an ISO time; `since` also takes an age
such as `14d`), `author` keeps one author’s (`me`, or part of a name, handle or id,
case ignored), `media_type` keeps attachments whose type starts with it (`video/`).
`limit` is the number of most recent messages read. Names follow `template` with the
time in `tz` (this machine’s zone by default). Each record has `status` (`saved`,
`exists`, `would-save`, `conflict` or `missing`), `path`, `size`, `sha256`,
`message_id`, `sent_at`, `author` and the attachment’s `ref`.

* **Return type:**
  [`list`](https://docs.python.org/3/builtins/stdtypes.html#list)[[`dict`](https://docs.python.org/3/builtins/stdtypes.html#dict)]
