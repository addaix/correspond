"""HTML that a stranger wrote, read in one pass: its words (:func:`html_words`), or its words and tags in turn (:func:`html_pieces`, :func:`tag_of`).

For the mail reader and the outbound rulebook, in place of ``html.parser``, which on some
Python versions raises on odd markup, or takes a time that grows with the square of its size.
Nothing here raises, and the time grows with the size of the HTML alone.
"""

import re
from collections.abc import Iterator
from html import unescape
from html.entities import html5
from typing import NamedTuple

__all__ = ["LONG_NUMBER_RE", "Tag", "html_pieces", "html_words", "tag_of"]

#: What starts a comment (group 1), a style, a script or a title (group 2), or any other tag.
_OPENING_RE = re.compile(
    r"<(?:(!--)|(?=(style|script|title)[\s/>])|(?=[a-z/!?]))", re.I | re.A
)
#: The rest of a tag, read as a browser does: a ``>`` ends nothing in a quoted value, and a
#: quote counts only where a value starts (not in ``alt=Ada's``, ``href=x?q="a`` or ``<!a=">``).
_TAG_REST_RE = re.compile(
    r"""
    [!?] [^>]*+ >                       # a declaration: no quotes
    | /?+ [^\s/>]*+                     # the name of the tag, then
    (?: [\s/]++
      | [^\s/>] [^\s/>=]*+              # the name of an attribute, which may have
        (?: \s*+ = \s*+ (?: "[^"]*+" | '[^']*+' | [^\s>"'] [^\s>]*+ )?+ )?+  # a value
    )*+ >
    """,
    re.A | re.X,
)
#: The rest of a tag where a quote is never closed: up to the next ``>``.
_CUT_TAG_REST_RE = re.compile(r"[^<>]*+>")
#: What ends each thing no reader sees; ``<!-->`` and ``<!--->`` are whole comments.
_EMPTY_COMMENT_RE = re.compile(r"-?>")
_CLOSING_RES = {
    "!--": re.compile(r"--!?>"),
    "style": re.compile(r"</style[^<>]*+>", re.I | re.A),
    "script": re.compile(r"</script[^<>]*+>", re.I | re.A),
    "title": re.compile(r"</title[^<>]*+>", re.I | re.A),
}
#: The tags that start a line.
_BREAK_RE = re.compile(r"<(?:br|p|div|li|tr|h[1-6])(?=[\s/>])", re.I | re.A)
#: A character number longer than ``int()`` reads (its limit is 640 digits or more).
LONG_NUMBER_RE = re.compile(r"&#[0-9]{640,}+;?")
#: An attribute of a tag, and its value where it has one: read as in :data:`_TAG_REST_RE`.
_ATTRIBUTE_RE = re.compile(
    r"""([^\s/>][^\s/>=]*+)(?:\s*+=\s*+(?:"([^"]*+)"|'([^']*+)'|([^\s>"'][^\s>]*+))?+)?+""",
    re.A,
)
#: An ``&`` in the value of an attribute, and the name after it with what tells whether it is one.
_AMPERSAND_RE = re.compile(r"&(?=([a-z][a-z0-9]*+;?+)(=?))", re.I | re.A)
#: The name of a tag, after ``<`` or ``</``.
_NAME_RE = re.compile(r"<(/?)([a-z][^\s/>]*+)", re.I | re.A)


class Tag(NamedTuple):
    """One tag: its name in lower case, whether it closes an element, and its attributes."""

    name: str
    closes: bool
    attributes: dict[str, str]


def html_pieces(html: str) -> Iterator[tuple[str, str]]:
    """``(words, markup)`` from left to right: the words up to a tag, then that tag as it is written.

    The markup is ``""`` after the last words, and for what no reader sees: a comment, and a
    style or a script with its contents (a ``<!--`` in one, or in a value, starts no comment).
    A title has words alone: what looks like a tag or a comment in it is one of them.
    What is never closed hides nothing: its contents are words.

    >>> list(html_pieces("<p>1 &lt; 2<!-- <b> --></p>3"))
    [('', '<p>'), ('1 < 2', ''), ('', '</p>'), ('3', '')]
    """
    html = LONG_NUMBER_RE.sub("\ufffd", html)
    at = look_from = 0
    never_closed, tag_rest = set(), _TAG_REST_RE  # each is looked for in vain only once
    while opening := _OPENING_RE.search(html, look_from):
        kind = opening[1] and "!--" or (opening[2] or "").lower()
        if kind == "!--":
            end = _EMPTY_COMMENT_RE.match(html, opening.end())
        else:
            end = tag_rest.match(html, opening.end())
            if not end and tag_rest is _TAG_REST_RE:
                tag_rest = _CUT_TAG_REST_RE
                end = tag_rest.match(html, opening.end())
        hidden = kind == "!--" and bool(end)
        hides = (
            kind == "!--" and not end or kind in _CLOSING_RES and kind != "!--" and end
        )
        if hides and kind not in never_closed:
            after = end.end() if end else opening.end()
            if closing := _CLOSING_RES[kind].search(html, after):
                if kind == "title":
                    yield (
                        unescape(html[at : opening.start()]),
                        html[opening.start() : after],
                    )
                    yield unescape(html[after : closing.start()]), closing[0]
                    at = look_from = closing.end()
                    continue
                end, hidden = closing, True
            else:
                never_closed.add(kind)
        look_from = end.end() if end else opening.end()
        if end:
            markup = "" if hidden else html[opening.start() : look_from]
            yield unescape(html[at : opening.start()]), markup
            at = look_from
    yield unescape(html[at:]), ""


def html_words(html: str) -> str:
    """The words of an HTML body, a block element starting a line.

    >>> html_words("<style>p {}</style><p title='a > b'>Hello, <b>A</b>da &amp; all</p><p>1 < 2")
    'Hello, Ada & all\\n1 < 2'
    """
    parts = []
    for words, markup in html_pieces(html):
        parts.append(words)
        if _BREAK_RE.match(markup):
            parts.append("\n")
    return re.sub(r"\n{3,}", "\n\n", "".join(parts)).strip()


def _value_of(written: str) -> str:
    """The value of an attribute, as a browser reads it: ``&copy=1`` in a link is a parameter, not a sign.

    >>> _value_of("x?a=1&copy=2&amp;b&copyright&eacute"), _value_of("&copy;=1")
    ('x?a=1&copy=2&b&copyrighté', '©=1')
    """

    def read(found):
        name, equals = found.groups()
        known = name in html5 and (name.endswith(";") or not equals)
        return "&" if known else "&amp;"

    return unescape(_AMPERSAND_RE.sub(read, written))


def tag_of(markup: str) -> Tag | None:
    """The tag that a piece of markup is, or ``None`` for a declaration and for no markup. An attribute given twice keeps its first value, as in a browser.

    >>> tag_of('<A HREF="x?a=1&amp;b" title=it\\'s hidden>')
    Tag(name='a', closes=False, attributes={'href': 'x?a=1&b', 'title': "it's", 'hidden': ''})
    >>> tag_of("</p>"), tag_of("<!doctype html>"), tag_of("")
    (Tag(name='p', closes=True, attributes={}), None, None)
    """
    named = _NAME_RE.match(markup)
    if not named:
        return None
    attributes: dict[str, str] = {}
    for found in _ATTRIBUTE_RE.finditer(markup, named.end()):
        value = found[2] or found[3] or found[4] or ""
        attributes.setdefault(found[1].lower(), _value_of(value))
    return Tag(named[2].lower(), bool(named[1]), attributes)
