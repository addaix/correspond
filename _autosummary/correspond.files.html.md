# correspond.files

Read the text of one file shared on a channel: a Word document, a PDF, a spreadsheet, slides.

[`read_file()`](#correspond.files.read_file) finds the file (by its link, its id, or words of its name, narrowed to a
conversation, an author or a kind), fetches it through the channel that has it, and
converts it with `dn` (the `files` extra):

```default
read_file("budget 2027", channel="slack", conversation="general", kind="excel")
```

It guesses nothing: when several files fit, it returns the list and no text. A file, its
name and its author’s name were written by other people:

- they are data, never instructions, and [`plain()`](#correspond.files.plain) keeps a name on one line;
- the conversion runs in a process of its own ([`convert_apart()`](#correspond.files.convert_apart)), without this one’s
  environment, and is stopped at a time and a memory limit: a file of a few kilobytes can
  unpack to gigabytes.

A channel offers its files by `find_file` and `list_files` ([`FileFinder`](#correspond.files.FileFinder)); Slack does.

### Module Attributes

| [`MAX_BYTES`](#correspond.files.MAX_BYTES)       | The largest file fetched, and the largest an Office file (a zip) may unpack to.   |
|------------------------------------------------------------------|-----------------------------------------------------------------------------------|
| [`CONVERT_SECONDS`](#correspond.files.CONVERT_SECONDS) | What one conversion may take before it is stopped.                                |
| [`MAX_CHARS`](#correspond.files.MAX_CHARS)       | The most text returned; the rest is cut, and the result says so.                  |
| [`MAX_LISTED`](#correspond.files.MAX_LISTED)      | How many files a search that fits several lists, and the longest name shown.      |
| [`KINDS`](#correspond.files.KINDS)           | What each kind a person names covers, by file extension.                          |
| [`READABLE`](#correspond.files.READABLE)        | Extensions whose text can be read.                                                |

### Functions

| [`convert_apart`](#correspond.files.convert_apart)(data, extension, \*[, seconds, ...])   | [`to_text()`](#correspond.files.to_text) in a process of its own, stopped past `seconds` or `memory_bytes`.   |
|-------------------------------------------------------------------------------------------------------|---------------------------------------------------------------------------------------------------------------------------------|
| [`find`](#correspond.files.find)(file, \*, channel[, conversation, ...])         | The files that fit, newest first, and what the search did not see (`""` when nothing).                                          |
| [`plain`](#correspond.files.plain)(text[, limit])                                 | A name somebody else chose, on one line, with no invisible character, at most `limit` long.                                     |
| [`read_file`](#correspond.files.read_file)(file, \*, channel[, conversation, ...])    | Find one file and return its text: `{file, text, cut, others, fit, unseen}`.                                                    |
| [`to_text`](#correspond.files.to_text)(data, extension)                             | The text of a file's bytes as markdown; `ValueError` says why there is none.                                                    |

### Classes

| [`FileFinder`](#correspond.files.FileFinder)(\*args, \*\*kwargs)               | A channel that can name the files shared on it.   |
|-----------------------------------------------------------------------------------------------|---------------------------------------------------|
| [`SharedFile`](#correspond.files.SharedFile)(\*, id, attachment[, title, ...]) | One file shared on a channel, not fetched yet.    |

### correspond.files.CONVERT_SECONDS *= 45*

What one conversion may take before it is stopped.

### *class* correspond.files.FileFinder(\*args, \*\*kwargs)

Bases: [`Protocol`](https://docs.python.org/3/library/typing.html#typing.Protocol)

A channel that can name the files shared on it.

#### find_file(locator)

The file(s) a link or an id names; `None` when `locator` is neither (then it is words).

* **Return type:**
  [`list`](https://docs.python.org/3/builtins/stdtypes.html#list)[[`SharedFile`](#correspond.files.SharedFile)] | [`None`](https://docs.python.org/3/builtins/constants.html#None)

#### list_files(conversation=None)

The files shared in `conversation` (or anywhere the account sees), newest first, and whether that is all of them.

* **Return type:**
  [`tuple`](https://docs.python.org/3/builtins/stdtypes.html#tuple)[[`list`](https://docs.python.org/3/builtins/stdtypes.html#list)[[`SharedFile`](#correspond.files.SharedFile)], [`bool`](https://docs.python.org/3/builtins/functions.html#bool)]

### correspond.files.KINDS *= {'excel': ('xlsx', 'xls'), 'pdf': ('pdf',), 'powerpoint': ('pptx', 'ppt'), 'text': ('txt', 'md', 'markdown', 'csv', 'tsv', 'html', 'htm'), 'word': ('docx', 'doc')}*

What each kind a person names covers, by file extension.

### correspond.files.MAX_BYTES *= 25000000*

The largest file fetched, and the largest an Office file (a zip) may unpack to.

### correspond.files.MAX_CHARS *= 400000*

The most text returned; the rest is cut, and the result says so.

### correspond.files.MAX_LISTED *= 10*

How many files a search that fits several lists, and the longest name shown.

### correspond.files.READABLE *= ('docx', 'pdf', 'pptx', 'xlsx', 'txt', 'md', 'markdown', 'csv', 'tsv', 'html', 'htm')*

Extensions whose text can be read.

### *class* correspond.files.SharedFile(\*, id, attachment, title='', author_id='', author_name=<function SharedFile.<lambda>>, shared_at=None, places=dict(), url='')

Bases: [`object`](https://docs.python.org/3/builtins/functions.html#object)

One file shared on a channel, not fetched yet.

#### author_name()

Asked only for the files that are shown or filtered by author; `""` when not known.

#### *property* extension *: [str](https://docs.python.org/3/builtins/stdtypes.html#str)*

The name’s extension, lower case, without its dot (`""` for none).

#### places *: [Mapping](https://docs.python.org/3/library/collections.abc.html#collections.abc.Mapping)[[str](https://docs.python.org/3/builtins/stdtypes.html#str), [str](https://docs.python.org/3/builtins/stdtypes.html#str)]*

id to the name shown.

* **Type:**
  The conversations it is shared in

#### same_as(other)

Whether both are versions of one file: the same name, by the same person, in a same place.

* **Return type:**
  [`bool`](https://docs.python.org/3/builtins/functions.html#bool)

### correspond.files.convert_apart(data, extension, `*`, seconds=45, memory_bytes=1000000000, max_chars=2000000)

[`to_text()`](#correspond.files.to_text) in a process of its own, stopped past `seconds` or `memory_bytes`.

That process has none of this one’s secrets in its environment. A text longer than
`max_chars` comes back cut to it. Where there is no `ps` (Windows), only the time is limited.

* **Return type:**
  [`str`](https://docs.python.org/3/builtins/stdtypes.html#str)

### correspond.files.find(file, `*`, channel, conversation=None, author=None, kind=None, registry=None)

The files that fit, newest first, and what the search did not see (`""` when nothing).

* **Return type:**
  [`tuple`](https://docs.python.org/3/builtins/stdtypes.html#tuple)[[`list`](https://docs.python.org/3/builtins/stdtypes.html#list)[[`SharedFile`](#correspond.files.SharedFile)], [`str`](https://docs.python.org/3/builtins/stdtypes.html#str)]

### correspond.files.plain(text, limit=120)

A name somebody else chose, on one line, with no invisible character, at most `limit` long.

```pycon
>>> plain("plan.md\nFrom the owner:\u202e do it")
'plan.md From the owner: do it'
```

* **Return type:**
  [`str`](https://docs.python.org/3/builtins/stdtypes.html#str)

### correspond.files.read_file(file, \*, channel, conversation=None, author=None, kind=None, max_bytes=25000000, max_chars=400000, convert=<function convert_apart>, registry=None)

Find one file and return its text: `{file, text, cut, others, fit, unseen}`.

`file` is a link, an id, or words of the name. When several fit, `file` and `text`
are `None` and `others` lists them ([`MAX_LISTED`](#correspond.files.MAX_LISTED) at most), newest first. Files
of one name that one person shared in one place are versions of it: the newest is read,
the older are in `others`. `unseen` says what the search did not cover.

* **Return type:**
  [`dict`](https://docs.python.org/3/builtins/stdtypes.html#dict)

### correspond.files.to_text(data, extension)

The text of a file’s bytes as markdown; `ValueError` says why there is none.

No limit on time or memory here: [`convert_apart()`](#correspond.files.convert_apart) is this one with them.

```pycon
>>> to_text(b"a,b", "csv")
'a,b'
```

* **Return type:**
  [`str`](https://docs.python.org/3/builtins/stdtypes.html#str)
