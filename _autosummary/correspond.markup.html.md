# correspond.markup

HTML that a stranger wrote, read in one pass: its words ([`html_words()`](#correspond.markup.html_words)), or its words and tags in turn ([`html_pieces()`](#correspond.markup.html_pieces), [`tag_of()`](#correspond.markup.tag_of)).

For the mail reader and the outbound rulebook, in place of `html.parser`, which on some
Python versions raises on odd markup, or takes a time that grows with the square of its size.
Nothing here raises, and the time grows with the size of the HTML alone.

### Module Attributes

| [`LONG_NUMBER_RE`](#correspond.markup.LONG_NUMBER_RE)   | A character number longer than `int()` reads (its limit is 640 digits or more).   |
|-------------------------------------------------------------------|-----------------------------------------------------------------------------------|

### Functions

| [`html_pieces`](#correspond.markup.html_pieces)(html)   | `(words, markup)` from left to right: the words up to a tag, then that tag as it is written.   |
|----------------------------------------------------------------------|------------------------------------------------------------------------------------------------|
| [`html_words`](#correspond.markup.html_words)(html)    | The words of an HTML body, a block element starting a line.                                    |
| [`tag_of`](#correspond.markup.tag_of)(markup)      | The tag that a piece of markup is, or `None` for a declaration and for no markup.              |

### Classes

| [`Tag`](#correspond.markup.Tag)(name, closes, attributes)   | One tag: its name in lower case, whether it closes an element, and its attributes.   |
|----------------------------------------------------------------------------------|--------------------------------------------------------------------------------------|

### correspond.markup.LONG_NUMBER_RE *= re.compile('&#[0-9]{640,}+;?')*

A character number longer than `int()` reads (its limit is 640 digits or more).

### *class* correspond.markup.Tag(name, closes, attributes)

Bases: [`NamedTuple`](https://docs.python.org/3/library/typing.html#typing.NamedTuple)

One tag: its name in lower case, whether it closes an element, and its attributes.

#### attributes *: [dict](https://docs.python.org/3/builtins/stdtypes.html#dict)[[str](https://docs.python.org/3/builtins/stdtypes.html#str), [str](https://docs.python.org/3/builtins/stdtypes.html#str)]*

Alias for field number 2

#### closes *: [bool](https://docs.python.org/3/builtins/functions.html#bool)*

Alias for field number 1

#### name *: [str](https://docs.python.org/3/builtins/stdtypes.html#str)*

Alias for field number 0

### correspond.markup.html_pieces(html)

`(words, markup)` from left to right: the words up to a tag, then that tag as it is written.

The markup is `""` after the last words, and for what no reader sees: a comment, and a
style or a script with its contents (a `<!--` in one, or in a value, starts no comment).
A title has words alone: what looks like a tag or a comment in it is one of them.
What is never closed hides nothing: its contents are words.

```pycon
>>> list(html_pieces("<p>1 &lt; 2<!-- <b> --></p>3"))
[('', '<p>'), ('1 < 2', ''), ('', '</p>'), ('3', '')]
```

* **Return type:**
  [`Iterator`](https://docs.python.org/3/library/collections.abc.html#collections.abc.Iterator)[[`tuple`](https://docs.python.org/3/builtins/stdtypes.html#tuple)[[`str`](https://docs.python.org/3/builtins/stdtypes.html#str), [`str`](https://docs.python.org/3/builtins/stdtypes.html#str)]]

### correspond.markup.html_words(html)

The words of an HTML body, a block element starting a line.

```pycon
>>> html_words("<style>p {}</style><p title='a > b'>Hello, <b>A</b>da &amp; all</p><p>1 < 2")
'Hello, Ada & all\n1 < 2'
```

* **Return type:**
  [`str`](https://docs.python.org/3/builtins/stdtypes.html#str)

### correspond.markup.tag_of(markup)

The tag that a piece of markup is, or `None` for a declaration and for no markup. An attribute given twice keeps its first value, as in a browser.

```pycon
>>> tag_of('<A HREF="x?a=1&amp;b" title=it\'s hidden>')
Tag(name='a', closes=False, attributes={'href': 'x?a=1&b', 'title': "it's", 'hidden': ''})
>>> tag_of("</p>"), tag_of("<!doctype html>"), tag_of("")
(Tag(name='p', closes=True, attributes={}), None, None)
```

* **Return type:**
  [`Tag`](#correspond.markup.Tag) | [`None`](https://docs.python.org/3/builtins/constants.html#None)
