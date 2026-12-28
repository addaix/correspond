"""The outbound rulebook: declarative checks that every write verb, and the draft verb, run before a message is created or sent.

Two failures recur when an agent drafts for a person who skims before sending: **template
residue** (``[name]``, ``{{date}}``, TODO, "XX €") and **a deictic with nothing behind it**
("please find attached", "ci-joint" with no file). The rulebook catches both, as data:

- **Rules are data**, read from TOML: the shipped ones (``correspond/data/rulebook.toml``)
  plus the operator's own file, which adds rules and replaces shipped ones by ``id``. The
  operator's file is ``rulebook = "<path>"`` at the top of the config, else
  ``rulebook.toml`` beside the config file. A file that does not load stops every write
  (``error_kind`` ``rulebook_unavailable``): a configured check that cannot run is never
  skipped.
- **A rule's check is one of a closed set of types**: ``regex``, ``keywords`` (whole words
  or phrases from a named list, one list per locale; ``…`` is up to four words, a trailing
  `` .`` makes the phrase end its clause, ``{list}`` is each word of another list), ``attachments`` (over the draft's
  files and the record's pinned ones), ``staleness`` (the record says the conversation
  moved) and ``record`` (over the draft record's own fields). No ``module:attr`` predicate
  and no model call: a hidden plugin point and a judge in the send path are both later steps.
- **Every rule carries examples** that must fire and must pass; they run when the rulebook
  loads, so a rule that does not do what its examples say never loads.
- **One runner**, :func:`check`, with three callers: the write verbs of :mod:`correspond.ops`
  (``send``, ``edit``, ``upload``) at send time, *before* the configured ``before_send``
  check, so configuring another check never switches the rulebook off; the ``draft`` verb at
  draft time; and the ``check`` tool of :mod:`correspond.tools`, which every surface reaches.
- **A rule's severity may differ by channel** (``channel_severity = { github = "warn" }``):
  "TODO:" is drafting residue in an email and ordinary review text on GitHub. An
  operator's entry merges with the shipped ones (``"inherit"`` drops one), and an operator
  ``severity`` without ``channel_severity`` holds on every channel.
- **An HTML body is checked as its reader sees it**: a draft or message with ``html`` (or a
  read message whose body is HTML) is turned to text first and checked beside the plain
  part, its quoted earlier message (Gmail's ``gmail_quote``, a ``type="cite"`` blockquote,
  Outlook's reply marker) dropped where a rule strips ``quoted``, and Outlook's conditional
  comments never read (:func:`html_text`).
- **A** ``block`` **finding stops the write** (``error_kind`` ``rulebook``, exit status 4;
  ``conversation_moved``, exit status 3, when others wrote after the draft). It is lifted only
  by an override that names the rule with the rule's own phrase, plus a reason; the verdict
  keeps both, and so does the plan (and so the sent log). A rule without an ``override``
  phrase can never be lifted.

This module imports nothing from :mod:`correspond.channels` or :mod:`correspond.ops`: a
draft is anything with ``text`` (and optionally ``title``, ``attachments`` and ``html``), or
a plain string.

# extraction candidate: liaise gate, bosun-fleet, openloops runbook

>>> verdict = check("Hi [name], I have attached the report.", when="draft", rulebook=shipped())
>>> verdict.outcome, [f.rule for f in verdict.findings]
('block', ['placeholder.slot', 'attachment.mentioned-missing'])
>>> check("Hi Ada, I have attached the report.", when="send", rulebook=shipped(),
...       override={"attachment.mentioned-missing": "send without attachment"},
...       reason="the report goes by a shared link").outcome
'pass'
"""

from __future__ import annotations

import dataclasses
import logging
import os
import re
import tomllib
import unicodedata
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from importlib import resources
from pathlib import Path
from typing import Any
from urllib.parse import unquote

from correspond.errors import CorrespondError

__all__ = [
    "CHECK_TYPES",
    "CONFIG_KEY",
    "SEVERITIES",
    "WHENS",
    "Finding",
    "Rule",
    "Rulebook",
    "RulebookError",
    "RulebookUnavailable",
    "Verdict",
    "check",
    "default_rulebook",
    "html_text",
    "load",
    "loads",
    "operator_path",
    "parse_overrides",
    "shipped",
]

log = logging.getLogger(__name__)

#: How sure a finding is that the message must not go: ``block`` stops it, ``warn`` and ``note`` are shown.
SEVERITIES = ("block", "warn", "note")
#: When a rule runs: when a draft is made, when a message is sent, or both.
WHENS = ("draft", "send", "both")
#: The closed set of check types.
CHECK_TYPES = ("regex", "keywords", "attachments", "staleness", "record")
#: What a text check may remove before it looks.
STRIPS = ("quoted", "signature", "urls", "code", "references")
#: The top-level key of the config file naming the operator's rulebook file.
CONFIG_KEY = "rulebook"
#: The operator's rulebook file, beside the config, when the config names none.
OPERATOR_FILE = "rulebook.toml"
#: A severity the operator's file may give to switch a shipped rule off.
OFF = "off"
#: What an operator's ``channel_severity`` entry says to drop a shipped one (the rule's ``severity`` then holds there).
INHERIT = "inherit"
#: The rule whose block means others wrote after the draft: ``error_kind`` ``conversation_moved``.
MOVED_RULE = "conversation.moved"
#: How that rule's match says others wrote (a record stale for another reason says otherwise).
MOVED_MATCH = "message(s) from others"


class _Moved(str):
    """A match that says others wrote since the draft: the finding carrying one is marked ``moved``, whatever its wording."""


#: An inline image drawn narrower or lower than this (pixels) is a logo or a banner, not a pasted screenshot.
MIN_SCREENSHOT_WIDTH, MIN_SCREENSHOT_HEIGHT = 200, 150
#: How many of the latest text pieces are joined to read it (an image costs no more than that).
_TAIL_PARTS = 60
#: How much of the text before an image is read for a sign-off.
SIGN_OFF_WINDOW = 400
#: A line that signs off ("Best regards, Jane", "Thanks,", "Merci !", "--"): a closing phrase that
#: ends the line, or is followed by a comma or an exclamation and a short name, never by a
#: sentence ("With regards to the bug, …" and "Thanks. See the attached." are not sign-offs).
_SIGN_OFF = re.compile(
    r"(?im)^[^\S\n]*(?:(?:best|kind|warm|many|my|with)\s+)?(?:regards|wishes|thanks|thank you|cheers|sincerely|best|"
    r"cordialement|bien\s+cordialement|amicalement|merci|bonne\s+journée|bien\s+à\s+vous|mit\s+freundlichen\s+grüßen|"
    r"saludos|cordiali\s+saluti|atentamente)\s*(?:[,!]\s*[^\n.?]{0,40})?$|^[^\S\n]*--\s*$"
)
#: An inline image part smaller than this is a tracking pixel, not a screenshot.
MIN_INLINE_IMAGE_BYTES = 128
#: How many matches a finding lists.
MAX_MATCHES = 5
#: The longest reason an override may give: a reason, not a letter.
MAX_REASON_CHARS = 500

_RULE_KEYS = frozenset(
    {
        "id",
        "version",
        "description",
        "message",
        "check",
        "severity",
        "when",
        "scope",
        "channel_severity",
        "override",
        "examples",
    }
)
_CHECK_KEYS = {
    "regex": {"type", "patterns", "pattern", "strip", "fields"},
    "keywords": {
        "type",
        "lists",
        "locales",
        "strip",
        "fields",
        "unless_attached",
        "unless_negated",
    },
    "attachments": {"type", "test"},
    "staleness": {"type"},
    "record": {"type", "field", "test"},
}
_ATTACHMENT_TESTS = ("intended-missing", "hash-changed")
_RECORD_TESTS = ("past", "unmet")
_FIELDS = ("title", "text")


class RulebookError(CorrespondError, ValueError):
    """A caller's mistake the rulebook refuses: an override without a reason or in the wrong form, a record it cannot read."""


class RulebookUnavailable(RulebookError):
    """A rulebook that does not load (a malformed rule, an example its rule gets wrong, an operator file or config that cannot be read): every write stops until the operator fixes it."""


# ------------------------------------------------------------------------------ the subject


@dataclass(frozen=True)
class _Subject:
    """What a rule looks at: the draft's text, title and files, the draft record, the channel."""

    text: str
    title: str | None
    attachments: tuple[Any, ...]
    record: Mapping[str, Any] | None
    now: datetime
    attachments_known: bool = True
    #: The HTML the recipient will see, when there is one: the text rules then read it, as text, with quoted blocks removed where they strip ``quoted``.
    html: str | None = None
    #: The inline image parts the message carries, by Content-ID, with their size in bytes (an email's ``native["inline_images"]``).
    inline_images: Mapping[str, int] = field(default_factory=dict)


def _inline_images_of(native: Any) -> dict[str, int]:
    """``{content id: size}`` from a message's ``native["inline_images"]``; anything malformed is no image.

    The list is the mail adapter's report of a message it read (and ``drafts-sync`` of one it
    found in Drafts); a caller that hands :func:`check` its own dict vouches for it.
    """
    found = native.get("inline_images") if isinstance(native, Mapping) else None
    if not isinstance(found, (list, tuple)):
        return {}
    sizes: dict[str, int] = {}
    for item in found:
        if isinstance(item, Mapping) and item.get("cid"):
            try:
                size = int(item.get("size") or 0)
            except (TypeError, ValueError):
                size = 0  # malformed: an image of no size, which counts for nothing
            sizes[_cid(str(item["cid"]))] = size
    return sizes


def _cid(reference: str) -> str:
    """A Content-ID as ``<img src="cid:…">`` names it: no scheme, no brackets, percent-decoding undone, case ignored."""
    text = reference.strip()
    if text[:4].casefold() == "cid:":
        text = text[4:]
    return unquote(text).strip().strip("<>").strip().casefold()


def _subject(
    draft: Any, record: Mapping[str, Any] | None, now: datetime | None
) -> _Subject:
    """The view of ``draft`` the rules read; a mapping with ``attachments: None`` says its files are unknown."""
    known, html, inline = True, None, {}
    if isinstance(draft, str):
        text, title, attachments = draft, None, ()
    elif isinstance(draft, Mapping):
        text = draft.get("text") or ""
        html = draft.get("html")
        if html is None and draft.get("body_format") == "html":
            html, text = draft.get("body"), ""  # a read message as a dict: as its object
        if html is None and isinstance(draft.get("native"), Mapping):
            html = draft["native"].get("html")
        inline = _inline_images_of(draft.get("native"))
        title = draft.get("title")
        # ``attachments: None`` says they are unknown (an edit of a message posted earlier)
        known = "attachments" not in draft or draft["attachments"] is not None
        attachments = tuple(draft.get("attachments") or ())
    else:
        text = getattr(draft, "text", "") or ""
        title = getattr(draft, "title", None)
        attachments = tuple(getattr(draft, "attachments", ()) or ())
        html = getattr(draft, "html", None)
        if html is None and getattr(draft, "body_format", None) == "html":
            # a read message whose body is HTML: its text was made from it (quotes and all), so
            # the HTML alone is read
            html, text = getattr(draft, "body", None), ""
        if html is None and isinstance(getattr(draft, "native", None), Mapping):
            html = draft.native.get("html")  # its HTML part, when plain text won
        inline = _inline_images_of(getattr(draft, "native", None))
    return _Subject(
        text=str(text),
        title=None if title is None else str(title),
        attachments=attachments,
        record=record,
        now=now or datetime.now(timezone.utc),
        attachments_known=known,
        html=_html_of(html),
        inline_images=inline,
    )


def _html_of(html: Any) -> str | None:
    """An HTML body as text, or ``None`` when there is none; bytes must be UTF-8 (anything else is decoded by its own charset first: a guess would hide the words the rules look for)."""
    if isinstance(html, (bytes, bytearray)):
        try:
            html = bytes(html).decode("utf-8")
        except UnicodeDecodeError:
            raise RulebookError(
                "the HTML body is bytes that are not UTF-8: decode it by its charset first"
            ) from None
    return html if isinstance(html, str) and html.strip() else None


def _name(attachment: Any) -> str:
    if isinstance(attachment, (str, os.PathLike)):  # a record may pin files by name alone
        return os.path.basename(os.fspath(attachment))
    if isinstance(attachment, Mapping):
        found = attachment.get("name") or attachment.get("ref") or ""
    else:
        found = getattr(attachment, "name", None) or getattr(attachment, "ref", "") or ""
    return os.path.basename(str(found))


def _sha256(attachment: Any) -> str | None:
    """The file's sha256: as given, else computed from its bytes when it can be read; ``None`` when it cannot."""
    if isinstance(attachment, (str, os.PathLike)):
        return None
    if isinstance(attachment, Mapping):
        return attachment.get("sha256")
    known = getattr(attachment, "sha256", None)
    if known:
        return known
    content = getattr(attachment, "content", None)
    if not callable(content):
        return None
    import hashlib

    try:
        return hashlib.sha256(content()).hexdigest()
    except Exception:  # noqa: BLE001 -- an unreadable file cannot be shown to be the pinned one
        return None


# ------------------------------------------------------------------------------ stripping

_FENCE = re.compile(r"^[ \t]*(```|~~~).*?(?:^[ \t]*\1|\Z)", re.S | re.M)
_INLINE_CODE = re.compile(r"`[^`\n]*`")
_QUOTED = re.compile(r"^[ \t]*>.*$", re.M)
#: Where a quoted earlier message starts when it is not marked with ``>`` (Outlook, Gmail's
#: plain text): everything from there on is somebody else's text. An "On … wrote:" line
#: (which may wrap onto a second line) must carry a date, a time or an address, so "On the
#: first point, here is what I wrote:" in one's own text is not taken for one; a "From:"
#: line must carry an address, or be followed within three lines by "Sent:" or "Subject:",
#: so "From: Monday / To: Friday" in one's own text is not taken for one either.
_QUOTE_HEADER = re.compile(
    r"^[ \t]*(?:-{2,}[ \t]*(?i:Original Message|Message d'origine|Forwarded message|Message transféré)[ \t]*-{2,}"
    r"|(?:On|Le)\b(?=[^\n]*(?:\n[^\n]*)?(?:\d|@))[^\n]{0,200}(?:\n[^\n]{0,200})?\b(?i:wrote|a écrit) ?:"
    r"|(?i:From|De) ?:(?=[^\n]*@|(?:[^\n]*\n){1,3}[ \t]*(?i:Sent|Envoyé|Subject|Objet) ?:)[^\n]*)[ \t]*$.*",
    re.M | re.S,
)
#: A Markdown reference definition, ``[label]: url``; its label in the text is a link. The
#: target must look like one (a scheme, a path, an anchor, a dot), so ``[your name]: TBD`` is
#: not a definition that hides every ``[your name]``.
_REFERENCE = re.compile(
    r"^[ \t]*\[([^\]\n]{1,100})\]:[ \t]*<?(?:[a-z][\w+.-]*:|[/#.]|[^\s<>]*\.[^\s<>]*)\S*.*$",
    re.M | re.I,
)
_SIGNATURE = re.compile(r"^-- ?$.*", re.M | re.S)
_URL = re.compile(r"(?:\b(?:https?|ftp)://|\bwww\.|\bmailto:)\S+", re.I)
#: Reply and forward prefixes at the start of a title, with a list or repository tag
#: (``[owner/repo]``, ``[list-2]``: a slash or a digit). A bracketed word alone stays: a
#: subject line is where "[Company Name] proposal" is left unfilled.
_TITLE_TAGS = re.compile(
    r"^(?:\s*(?:(?:re|fwd?|tr|aw|wg)\s*:|\[[^\]\n]{0,60}[/\d][^\]\n]{0,60}\]))+", re.I
)
#: A file put inline the way GitHub and Markdown attach one: an image ``![alt](url)``, an
#: uploaded file (a ``…/user-attachments/…`` link, ``src=`` or bare URL), or a link to a file
#: by its extension (a document, an archive, a picture, a sound or a film; not a page such as
#: ``.md`` or ``.json``). Every scan is bounded, so a hostile line costs linear time.
_INLINE_FILE = re.compile(
    r"!\[[^\[\]\n]{0,300}\]\([^)\s]{1,500}\)"
    r"|/user-attachments/"
    r"|\[[^\[\]\n]{0,300}\]\([^)\s]{0,500}\.(?:pdf|docx?|xlsx?|pptx?|odt|ods|csv|txt|log|zip|gz|tgz|png|jpe?g|gif|webp|svg|mp[34]|mov|wav)\)",
    re.I,
)
#: Hyphens a keyword's ``-`` stands for (non-breaking, Unicode hyphen, figure dash).
_HYPHENS = str.maketrans({"\u2010": "-", "\u2011": "-", "\u2012": "-"})


#: Elements whose content is never shown as text.
_HTML_HIDDEN = frozenset({"head", "style", "script", "title", "template"})
#: Elements that hold an earlier message: Gmail's ``gmail_quote``, Yahoo's ``yahoo_quoted``,
#: Thunderbird's ``moz-cite-prefix``, and (below) a ``type="cite"`` blockquote (Apple Mail,
#: Thunderbird) or one drawn with a left border. A bare ``<blockquote>`` is the sender's own
#: indented text (Gmail's and Apple Mail's Indent button make one), so it is read.
_HTML_QUOTE_CLASSES = (
    "gmail_quote",
    "yahoo_quoted",
    "moz-cite-prefix",
    "protonmail_quote",
)
#: A left border drawn (not ``none``, not zero wide): how clients draw a quoted message.
_CITE_BORDER = re.compile(r"(?i)border-left\s*:\s*(?!none\b|0\b|0px\b|hidden\b)\S")
#: Elements that hold a signature, dropped when a check strips ``signature``.
_HTML_SIGNATURE_CLASSES = ("gmail_signature", "moz-signature")
#: Elements that hold code, dropped when a check strips ``code``.
_HTML_CODE = frozenset({"pre", "code"})
#: Outlook marks where the earlier message starts with an empty element: all that follows is quoted.
_HTML_QUOTE_STARTS = frozenset(
    {
        "divrplyfwdmsg",
        "appendonsend",
        "stopspelling",
        "mail-editor-reference-message-container",
    }
)
#: Outlook desktop's reply header: a ``div`` drawn with a solid top border whose first text is
#: "From:" (in the reader's language). All that follows it is quoted; a bordered box that
#: starts with anything else is the sender's own.
_BORDER_TOP, _SOLID = re.compile(r"(?i)border-top\s*:"), re.compile(r"(?i)\bsolid\b")
#: "de\s+la" is Romanian's "De la:". Zero-width characters in front of or inside the label are
#: ignored, and the label is read up to its first colon, whatever tags split it (``<b>From</b>:``).
_OUTLOOK_FROM = re.compile(
    r"(?i)^(?:from|de|de\s+la|von|van|da|fra|från|od|от|від|feladó|差出人|发件人|寄件者|보낸\s*사람"
    r"|kimden|από|lähettäjä|dari|מאת|من|nuo|từ|saatja|šalje)\s*[:：]"
)
#: Outlook's plain divider before a quoted message, as text inside HTML.
_HTML_ORIGINAL = re.compile(
    r"(?i)^-{2,}\s*(?:Original Message|Message d'origine|Forwarded message|Message transféré)\s*-{2,}"
)
_ZERO_WIDTH = dict.fromkeys(map(ord, "\u200b\u200c\u200d\u2060\ufeff\u00ad\u180e"))
#: How long a candidate header's text may run without a colon before it is not a header.
_OUTLOOK_LABEL_MAX = 24
#: Signature elements by id (Outlook on the web's ``Signature``; Outlook desktop's ``_MailAutoSig``).
_HTML_SIGNATURE_IDS = ("signature", "_mailautosig")
_HTML_VOID = frozenset(
    {"br", "hr", "img", "meta", "link", "input", "wbr", "col", "area", "base", "source"}
)
_HTML_BREAKS = frozenset(
    {
        "br",
        "p",
        "div",
        "li",
        "tr",
        "td",
        "th",
        "h1",
        "h2",
        "h3",
        "h4",
        "h5",
        "h6",
        "blockquote",
        "hr",
        "table",
        "section",
        "article",
        "pre",
    }  # fmt: skip
)


def html_text(
    html: str,
    *,
    quoted: bool = True,
    signature: bool = True,
    code: bool = True,
    links: list[str] | None = None,
) -> str:
    """The text of an HTML body as a reader sees it; with ``quoted=False``, without the earlier messages a reply quotes.

    Comments (Outlook's ``<!--[if mso]>`` blocks among them), ``<style>`` and ``<script>``
    are dropped; a block element or a table cell starts a line. Without ``quoted``, an
    element of class ``gmail_quote``, ``yahoo_quoted`` or ``moz-cite-prefix``, a
    ``<blockquote type="cite">`` or one drawn with a left border, and everything after
    Outlook's ``divRplyFwdMsg`` or ``appendonsend`` marker or its reply header (a ``div``
    with a solid top border whose first text is "From:") are dropped (a bare
    ``<blockquote>`` is the sender's own indented text, and is read). Without
    ``signature``, a ``gmail_signature`` or ``moz-signature`` element; without ``code``,
    ``<pre>`` and ``<code>``. ``links``, when given, receives the ``href`` of each link that
    is read, and the ``src`` of an image uploaded with the message (``/user-attachments/``);
    no other image counts as attached: in mail it is a logo or a tracking pixel far more
    often than the file the text mentions.

    >>> html_text('<p>Dear [Name],</p><!--[if mso]><p>x</p><![endif]--><div class="gmail_quote">On Mon, a wrote:<blockquote>TODO: old</blockquote></div>', quoted=False)
    'Dear [Name],'
    """
    from collections import Counter

    from correspond.markup import html_pieces, tag_of

    class Text:
        def __init__(self):
            self.parts: list[str] = []
            self.skipping: list[str] = []  # the open elements whose content is dropped
            self.open = (
                Counter()
            )  # how many of each are in ``skipping``: no scan per end tag
            self.rest_quoted = False
            self.header_at: int | None = (
                None  # where a bordered div that may be Outlook's header began
            )
            self.links_at = 0
            self.divs = 0  # open divs, so the candidate ends where its own div does
            self.header_depth = 0
            self.label = ""  # the text read so far in a candidate header
            self.in_link = 0  # open <a> elements

        def dropped(self, tag: str, values: Mapping[str, str]) -> bool:
            if tag in _HTML_HIDDEN:
                return True
            classes = values.get("class", "").lower().split()
            if not quoted and (
                any(c in classes for c in _HTML_QUOTE_CLASSES)
                or (
                    tag == "blockquote"
                    and (
                        values.get("type", "").lower() == "cite"
                        or _CITE_BORDER.search(values.get("style", ""))
                    )
                )
            ):
                return True
            if not signature and (
                any(c in classes for c in _HTML_SIGNATURE_CLASSES)
                or values.get("id", "").lower() in _HTML_SIGNATURE_IDS
            ):
                return True
            return not code and tag in _HTML_CODE

        def start(self, tag, values):
            if self.rest_quoted:
                return
            if not quoted and values.get("id", "").lower() in _HTML_QUOTE_STARTS:
                self.rest_quoted = True
                return
            if (
                not quoted
                and not self.skipping
                and tag == "div"
                and _has_solid_top(values.get("style", ""))
            ):
                self.header_at = len(self.parts)  # decided by its first text inside it
                self.label = ""
                self.links_at = len(links) if links is not None else 0
                self.header_depth = self.divs + 1
            if tag in _HTML_BREAKS:
                self.parts.append("\n")
            dropped = bool(self.skipping) or self.dropped(tag, values)
            if links is not None and not dropped:
                if tag == "a":
                    links.append(values.get("href") or "")
                elif tag == "img" and _UPLOADED in values.get("src", ""):
                    links.append(
                        values["src"]
                    )  # an image uploaded with the message (GitHub)
                elif (
                    tag == "img"
                    and values.get("src", "").lower().startswith("cid:")
                    and not _is_decoration(
                        values,
                        "".join(p[-SIGN_OFF_WINDOW:] for p in self.parts[-_TAIL_PARTS:])[
                            -SIGN_OFF_WINDOW:
                        ],
                        linked=bool(self.in_link),
                    )
                ):
                    links.append(
                        values["src"]
                    )  # a part of this message (its size is checked)
            if tag in _HTML_VOID:
                return
            if tag == "a":
                self.in_link += 1
            if tag == "div":
                self.divs += 1
            if dropped:
                self.skipping.append(tag)
                self.open[tag] += 1

        def end(self, tag):
            if tag == "a" and self.in_link:
                self.in_link -= 1
            if tag == "div" and self.divs:
                if self.header_at is not None and self.divs == self.header_depth:
                    self.header_at = (
                        None  # closed with no "From:" in it: the sender's own box
                    )
                self.divs -= 1
            if self.open[tag]:
                while self.skipping:
                    gone = self.skipping.pop()
                    self.open[gone] -= 1
                    if gone == tag:
                        break
            elif tag in _HTML_BREAKS and not self.rest_quoted:
                self.parts.append("\n")

        def read(self, data):
            if self.skipping or self.rest_quoted:
                return
            if not quoted and _HTML_ORIGINAL.match(data.strip()):
                self.rest_quoted = True  # all that follows is the earlier message
                return
            if self.header_at is not None:
                label = self.label + data.translate(_ZERO_WIDTH)
                self.label = re.sub(r"\s+", " ", label).lstrip()  # so it stays short
                label = self.label.rstrip()
                if label:
                    if _OUTLOOK_FROM.match(label):  # Outlook's header: the rest is quoted
                        del self.parts[self.header_at :]
                        if links is not None:
                            del links[self.links_at :]
                        self.rest_quoted = True
                        return
                    if re.search(r"[:：]", label) or len(label) > _OUTLOOK_LABEL_MAX:
                        self.header_at = None  # not a "From:" label: the sender's own box
            self.parts.append(data)

    text = Text()
    for words, markup in html_pieces(html):
        if words:
            text.read(words)
        if tag := tag_of(markup):
            if tag.closes:
                text.end(tag.name)
            else:
                text.start(tag.name, tag.attributes)
    lines = (" ".join(line.split()) for line in "".join(text.parts).splitlines())
    return "\n".join(line for line in lines if line)


def _has_solid_top(style: str) -> bool:
    """Whether a style draws a solid top border, as Outlook does above the header of an earlier message."""
    for declaration in style.split(";"):
        border = _BORDER_TOP.search(declaration)
        if border and _SOLID.search(declaration, border.end()):
            return True
    return False


def _strip(text: str, strips: Iterable[str], *, title: bool = False) -> str:
    """``text`` without what ``strips`` names, each piece replaced by a space so words never join.

    A title also loses its leading subject tags (``Re:``, ``[list]``, ``[WIP]``), always.
    """
    strips = set(strips)
    if title:
        text = _TITLE_TAGS.sub(" ", text)
    if "references" in strips:
        labels = {m.group(1).strip().casefold() for m in _REFERENCE.finditer(text)}
        if labels:  # one pass over the text, whatever the number of links
            text = _REFERENCE.sub(" ", text)
            refs = "|".join(
                re.escape(label) for label in sorted(labels, key=len, reverse=True)
            )
            text = re.sub(rf"\[\s*(?:{refs})\s*\]", " ", text, flags=re.I)
    if "code" in strips:
        text = _INLINE_CODE.sub(" ", _FENCE.sub(" ", text))
    if "quoted" in strips:
        text = _QUOTE_HEADER.sub(" ", _QUOTED.sub(" ", text))
    if "signature" in strips:
        text = _SIGNATURE.sub(" ", text)
    if "urls" in strips:
        text = _URL.sub(" ", text)
    return text


def _texts(subject: _Subject, spec: Mapping[str, Any]) -> list[str]:
    fields = spec.get("fields") or _FIELDS
    strips = spec.get("strip") or ()
    found = []
    for name in fields:
        value = subject.title if name == "title" else subject.text
        if value:
            found.append(_strip(value, strips, title=name == "title"))
        if (
            name == "text" and subject.html
        ):  # what a mail client shows, beside the plain part
            shown = html_text(
                subject.html,
                quoted="quoted" not in strips,
                signature="signature" not in strips,
                code="code" not in strips,
            )
            if shown:
                found.append(_strip(shown, strips))
    return found


# ------------------------------------------------------------------------------ check types


#: What ``…`` stands for in a keyword phrase: up to four words, within one sentence.
_GAP = r"(?:\s+[^\s.!?;]+){0,4}?"
#: A phrase written with a trailing `` .`` must end its clause: what follows is a stop, a
#: comma, a colon, a closing parenthesis, a line end or the end of the text, never ``?`` (a
#: question asks for a file). "The report is attached." claims a file; "the listener is
#: attached on mount" and "send it attached?" do not.
_CLAUSE_CLOSES = r"(?=[ \t]*(?:[.!;:,)]|\n|$))"
_ENDS_CLAUSE = r"\ \."
#: ``{name}`` in a keyword phrase: every word of the keyword list ``name``, same locale.
_SLOT = re.compile(r"\{([\w-]+)\}")


def _keyword_pattern(words: Iterable[str]) -> re.Pattern:
    """One pattern for whole words or phrases, case-insensitive; a hyphen counts as part of a word, ``…`` stands for up to four words of one sentence, and a trailing `` .`` means the phrase ends its clause.

    >>> p = _keyword_pattern(["report attached ."])
    >>> [bool(p.search(t)) for t in ("Report attached.", "report attached", "report attached to #12", "report attached?")]
    [True, True, False, False]
    """

    def regex(word: str) -> str:
        escaped = re.escape(unicodedata.normalize("NFC", word))
        closes = escaped.endswith(_ENDS_CLAUSE)
        if closes:
            escaped = escaped[: -len(_ENDS_CLAUSE)]
        escaped = escaped.replace(r"\ …\ ", _GAP + r"\s+").replace(r"\ ", r"\s+")
        return escaped + (_CLAUSE_CLOSES if closes else "")

    alternatives = sorted(
        {regex(w.strip()) for w in words if w.strip()}, key=len, reverse=True
    )
    if not alternatives:
        return re.compile(r"(?!x)x")
    return re.compile(rf"(?<![\w-])(?:{'|'.join(alternatives)})(?![\w-])", re.I)


def _regex(spec, subject, rulebook) -> list[str]:
    patterns = spec["_compiled"]
    found = []
    for text in _texts(subject, spec):
        for pattern in patterns:
            found += [m.group(0).strip() or m.group(0) for m in pattern.finditer(text)]
    return found


def _keywords(spec, subject, rulebook) -> list[str]:
    unless_attached = spec.get("unless_attached")
    if unless_attached and (subject.attachments or not subject.attachments_known):
        return []
    pattern = rulebook._keyword_pattern(spec["lists"], spec.get("locales"))
    negated = spec.get("unless_negated")
    found = []
    texts = _texts(subject, spec)
    for text in texts:
        text = unicodedata.normalize("NFC", text).translate(_HYPHENS)
        found += [
            m.group(0)
            for m in pattern.finditer(text)
            if not (negated and _negated(text, m.start(), m.end()))
        ]
    if found and unless_attached and _shown_inline(subject):
        return []  # looked for only once a phrase matched: most texts never pay for it
    return found


#: A negated modal or auxiliary that can govern a verb of seeing or receiving ("can't",
#: "didn't", "n'arrive pas à", "je ne l'ai pas"), with at most an adverb after it. "Don't
#: worry", "N'hésitez pas à" and "Never mind" negate another verb, so they do not count.
_NEGATION = (
    r"(?:\b(?:can(?:no|['’]?)t|can\s+not|could(?:n['’]?t|\s+not)|do(?:n['’]?t|\s+not)"
    r"|did(?:n['’]?t|\s+not)|have(?:n['’]?t|\s+not)|has(?:n['’]?t|\s+not)"
    r"|unable\s+to|not\s+able\s+to)(?:\s+(?:really|even|yet|still|quite|seem\s+to))?"
    r"|\b(?:n['’]\s*|ne\s+)(?:l['’]\s*|les\s+|la\s+|le\s+)?"
    r"(?:ai|as|a|avons|avez|ont|arrive|arrives|arrivons|arrivez|parviens|parvient|parvenons"
    r"|parvenez|peux|peut|pouvons|pouvez|vois|voit|voyons|voyez|trouve|trouvons|trouvez)"
    r"\s+(?:pas|jamais|point)(?:\s+(?:pu|réussi\s+à|encore|toujours|vraiment|à))?)"
)
_PERCEPTION = (
    r"(?:see|saw|seen|find|found|open|opened|get|got|receive|received|access|locate|download"
    r"|spot|vu|trouvé|reçu|ouvert|voir|trouver|recevoir|ouvrir|lire|accès\s+à)"
)
_DETERMINERS = (
    r"(?:\s+(?:the|your|any|an?|this|that|these|those|le|la|les|l['’]|votre|ta|ton|tes|vos"
    r"|ce|cette|ces|de|du|des))*"
)
#: A negated perception right before a phrase: the sender says they lack the file ("I can't
#: see the attached", "je n'ai pas reçu la pièce jointe", "I never received the attached"),
#: so they mention none of their own. The verb comes right after the negation and right
#: before the phrase (or is the phrase's own first word): "Not urgent, but see the attached",
#: "No rush see attached" and "Don't worry see attached" still mention a file.
_NEGATED_BEFORE = re.compile(
    rf"(?i)(?:{_NEGATION}|\bnever)\s+{_PERCEPTION}\b{_DETERMINERS}\s*$"
)
_NEGATION_BEFORE = re.compile(rf"(?i){_NEGATION}\s*$")
_NEGATION_ANYWHERE = re.compile(rf"(?i){_NEGATION}")
#: A condition before the negation in the same clause: "let me know if you can't see the
#: attached" is said by someone who did attach it.
_CONDITION = re.compile(
    r"(?i)\b(?:if|in\s+case|whether|unless|should\s+you|si|au\s+cas\s+où)\b"
    r"|\bs['’]\s*(?=ils?\b)(?!il[\s-]+(?:vous|te)[\s-]+pla[iî]t)"
)
#: The subject of a negation: "if you can't see" asks the reader, "even if I refresh I can't
#: see" says it of the sender.
_SUBJECT = re.compile(r"(?i)\b(you|vous|tu|I|we|je|j['’]|nous|they|it)(?:\b|(?<=['’]))")
_FIRST_PERSON = frozenset({"i", "we", "je", "j'", "j’", "nous"})
_PERCEPTION_FIRST = re.compile(rf"(?i){_PERCEPTION}\b")
#: How much text before a phrase the negation check reads: a clause, never the whole message.
_NEGATION_WINDOW = 300
#: A link that is a file: an upload, or a document by its extension (never an image: see
#: :func:`html_text`'s ``links``).
_UPLOADED = "/user-attachments/"
_LINKED_FILE = re.compile(
    r"(?i)/user-attachments/|\.(?:pdf|docx?|xlsx?|pptx?|odt|ods|csv|zip)(?:[?#]|$)"
)


_LENGTH = re.compile(r"^\s*+(\d++(?:\.\d++)?+)\s*+(px|pt)?+\s*+$", re.I)


def _pixels(values: Mapping[str, str], key: str) -> float | None:
    """The width or height an ``<img>`` is drawn at, in pixels, from its attribute or its style (``80``, ``80px``, ``60pt``, ``80.5``); ``None`` when it says none, or in a unit it cannot compare (a percentage)."""
    found = _LENGTH.match(values.get(key, ""))
    if not found:
        style = re.search(rf"(?i)(?:^|[;\s]){key}\s*:\s*([^;]+)", values.get("style", ""))
        found = _LENGTH.match(style.group(1)) if style else None
    if not found:
        return None
    size = float(found.group(1))
    return size * 4 / 3 if (found.group(2) or "").lower() == "pt" else size


def _is_decoration(values: Mapping[str, str], before: str, *, linked: bool) -> bool:
    """Whether an inline ``<img>`` is a logo, a pixel or hidden rather than a pasted screenshot.

    A pixel, one drawn small (a screenshot is pasted at its own size: at least
    :data:`MIN_SCREENSHOT_WIDTH` wide and :data:`MIN_SCREENSHOT_HEIGHT` high), a hidden one,
    one that is a link (a signature's logo or a banner), or one after a sign-off line
    ("Best regards, Jane", "Cordialement,", a ``--`` line): whatever marks the signature.
    """
    width, height = _pixels(values, "width"), _pixels(values, "height")
    if (width is not None and width < MIN_SCREENSHOT_WIDTH) or (
        height is not None and height < MIN_SCREENSHOT_HEIGHT
    ):
        return True
    style = values.get("style", "")
    if "hidden" in values or re.search(
        r"(?i)display\s*:\s*none|visibility\s*:\s*hidden|opacity\s*:\s*0(?:\.0+)?\s*(?:;|$)",
        style,
    ):
        return True
    return linked or bool(_SIGN_OFF.search(before))


def _shown_inline(subject: _Subject) -> bool:
    """Whether the text, or the HTML outside its quoted part and its signature, shows an uploaded file, a document, or an image part of this message.

    An ``<img src="cid:…">`` counts only when the message really carries that part
    (``native["inline_images"]``) and it is larger than a pixel: a signature logo or a
    tracking pixel names a ``cid:`` too, and is not the file the text mentions.
    """
    if _INLINE_FILE.search(subject.text or ""):
        return True
    if not subject.html:
        return False
    links: list[str] = []
    html_text(subject.html, quoted=False, signature=False, links=links)
    return any(
        _LINKED_FILE.search(link.strip())
        or (
            link.lower().startswith("cid:")
            and subject.inline_images.get(_cid(link), 0) >= MIN_INLINE_IMAGE_BYTES
        )
        for link in links
    )


#: Words that end a clause as a full stop does: what comes after is said on its own.
_CLAUSE_END = re.compile(
    r"(?i)[.!?;:,\n]|\b(?:but|so|however|though|although|yet|mais|donc|cependant)\b"
)


#: How much of the text after a phrase is read to see whether its clause ends.
_CLAUSE_LOOK = 60
_CLAUSE_ENDS = re.compile(r"(?:\s+[^\s.!?,;:]+){0,3}\s*(?:[.!?,;:\n]|$)")


def _conditional(before: str, after_phrase: str) -> bool:
    """Whether the clause so far puts someone else's trouble behind a condition: "let me know if you can't see the attached", "if your colleagues can't open the attached" (said by someone who did attach it).

    Only a condition on the sender's own side ("unless I'm mistaken I don't see", "even if
    I refresh I can't see") leaves the negation standing: the nearest subject before the
    negation is the sender. Any other subject, or none, is a condition on a reader (the
    safe side: the file is taken as mentioned, and a missing one blocks).
    """
    conditions = list(_CONDITION.finditer(before))
    if not conditions:
        return False
    after = before[conditions[-1].end() :]
    negation = _NEGATION_ANYWHERE.search(after)
    subjects = _SUBJECT.findall(after[: negation.start()] if negation else after)
    # a sender's own condition stands only when the clause ends right after the phrase:
    # "unless I'm mistaken I don't see the attached file." says the file is missing, but
    # "if I don't see the attached signed by Friday the deal is off" asks for something
    return not (
        subjects
        and subjects[-1].lower() in _FIRST_PERSON
        and _CLAUSE_ENDS.match(after_phrase)
    )


def _negated(text: str, start: int, end: int) -> bool:
    """Whether the phrase ``text[start:end]`` follows a negated verb of seeing or receiving in the same clause: "I can't see the attached" mentions no file of the sender's own."""
    window = text[max(0, start - _NEGATION_WINDOW) : start]
    before = " ".join(_CLAUSE_END.split(window)[-1].split()[-8:])
    if _conditional(before, text[end : end + _CLAUSE_LOOK]):
        return False
    if _NEGATED_BEFORE.search(before):
        return True
    # the phrase starts with the verb ("see the attached"): "I can't" right before it
    return bool(
        _PERCEPTION_FIRST.match(text[start:end]) and _NEGATION_BEFORE.search(before)
    )


def _attachments(spec, subject, rulebook) -> list[str]:
    pinned = (subject.record or {}).get("attachments") or ()
    if not pinned:
        return []
    if not isinstance(pinned, (list, tuple)):
        raise RulebookError("the record's attachments must be a list of {name, sha256}")
    attached = [(_name(a), a) for a in subject.attachments]
    hashes: list[str | None] = []  # computed once, only when a pinned hash needs them

    def attached_hashes() -> list[str | None]:
        if not hashes:
            hashes.extend(_sha256(a) for _, a in attached)
        return hashes

    found = []
    for want in pinned:
        name, pin = _name(want), _sha256(want)
        same_name = [a for n, a in attached if n == name]
        same_bytes = bool(pin) and pin in attached_hashes()
        if spec["test"] == "intended-missing":
            # the pinned file is there under its name, or its very bytes under another
            if not same_name and not same_bytes:
                found.append(name)
        elif pin and same_name and not same_bytes:  # hash-changed
            found.append(name)
    return found


def _staleness(spec, subject, rulebook) -> list[str]:
    record = subject.record or {}
    newer = record.get("newer_messages") or ()
    if not isinstance(newer, (list, tuple)):
        raise RulebookError("the record's newer_messages must be a list")
    if newer:
        since = record.get("seen_through")
        return [
            _Moved(f"{len(newer)} {MOVED_MATCH}" + (f" after {since}" if since else ""))
        ]
    if record.get("state") == "stale":
        return [f"the record is stale ({record.get('stale_reason') or 'marked stale'})"]
    return []


def _as_time(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        moment = value
    elif isinstance(value, date):
        moment = datetime(value.year, value.month, value.day, 23, 59, 59)
    elif isinstance(value, str) and value.strip():
        text = value.strip().replace("Z", "+00:00")
        try:
            moment = datetime.fromisoformat(text)
        except ValueError:
            return None
        if len(text) == 10:  # a date: the whole of that day
            moment = moment.replace(hour=23, minute=59, second=59)
    else:
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)


def _record(spec, subject, rulebook) -> list[str]:
    record = subject.record or {}
    value = record.get(spec["field"])
    if value in (None, "", []):
        return []
    if spec["test"] == "past":
        moment = _as_time(value)
        if moment is None:
            return [f"{value!r} (not a date, so it cannot be shown to be ahead)"]
        return [str(value)] if moment < subject.now else []
    # unmet: a list of {text, met}; anything not marked met counts
    items = value if isinstance(value, (list, tuple)) else [value]
    unmet = []
    for item in items:
        if isinstance(item, Mapping):
            if item.get("met") is not True:
                unmet.append(str(item.get("text") or item))
        else:
            unmet.append(str(item))
    return unmet


_EVALUATORS = {
    "regex": _regex,
    "keywords": _keywords,
    "attachments": _attachments,
    "staleness": _staleness,
    "record": _record,
}


# ------------------------------------------------------------------------------ rules


@dataclass(frozen=True)
class Rule:
    """One rule: what it looks for (``check``), how sure it is (``severity``), when it runs, where, and how it is lifted."""

    id: str
    version: int
    description: str
    message: str
    check: Mapping[str, Any]
    severity: str = "block"
    when: str = "both"
    scope: Mapping[str, Any] = field(default_factory=dict)
    #: ``{channel: severity}``: the rule's severity on those channels (``warn`` on ``github``, where "TODO:" is ordinary review text; ``off`` skips it there).
    channel_severity: Mapping[str, str] = field(default_factory=dict)
    override: str | None = None
    examples: Mapping[str, tuple] = field(default_factory=dict)
    source: str = "shipped"

    def applies(self, *, when: str, channel: str | Sequence[str] | None) -> bool:
        """Whether the rule runs at ``when`` on ``channel`` (an unknown channel meets every scope).

        ``channel`` may be several names for one channel (an account's own name and the
        built-in channel it is an account of): the scope is met when any of them is in it.
        """
        if self.severity_on(channel) == OFF or self.when not in ("both", when):
            return False
        channels = self.scope.get("channels")
        if not channels or not channel:
            return True
        names = (channel,) if isinstance(channel, str) else tuple(channel)
        return any(name in channels for name in names)

    def severity_on(self, channel: str | Sequence[str] | None) -> str:
        """The rule's severity on ``channel`` (one name or several for one channel): its ``channel_severity`` entry for the first name that has one, else ``severity``."""
        names = () if not channel else (channel,) if isinstance(channel, str) else channel
        for name in names:
            if str(name).lower() in self.channel_severity:
                return self.channel_severity[str(name).lower()]
        return self.severity

    def matches(self, subject: _Subject, rulebook: Rulebook) -> list[str]:
        """What fires in ``subject``, deduplicated, in order (empty: the rule passes)."""
        found = _EVALUATORS[self.check["type"]](self.check, subject, rulebook)
        return list(dict.fromkeys(found))

    def describe(self, match: str) -> str:
        """The rule's message for one match: ``{match}`` and ``{match!r}`` filled in, nothing else."""
        return self.message.replace("{match!r}", repr(match)).replace("{match}", match)

    def to_dict(self) -> dict:
        """The rule as data (without its compiled patterns)."""
        data = dataclasses.asdict(self)
        data["check"] = {k: v for k, v in self.check.items() if not k.startswith("_")}
        return data


def _fail(where: str, problem: str) -> RulebookUnavailable:
    return RulebookUnavailable(f"{where}: {problem}")


def _string_list(value: Any, where: str, key: str) -> tuple[str, ...]:
    if isinstance(value, str):
        return (value,)
    if isinstance(value, (list, tuple)) and all(isinstance(v, str) for v in value):
        return tuple(value)
    raise _fail(where, f"{key} must be a string or a list of strings")


def _check_spec(spec: Any, where: str) -> dict:
    if not isinstance(spec, Mapping) or spec.get("type") not in CHECK_TYPES:
        raise _fail(where, f"check must be a table whose type is one of {CHECK_TYPES}")
    kind = spec["type"]
    unknown = sorted(set(spec) - _CHECK_KEYS[kind])
    if unknown:
        raise _fail(
            where,
            f"a {kind} check does not take {unknown}; it takes {sorted(_CHECK_KEYS[kind])}",
        )
    spec = dict(spec)
    if "strip" in spec:
        strips = _string_list(spec["strip"], where, "strip")
        if set(strips) - set(STRIPS):
            raise _fail(
                where, f"strip takes {STRIPS}, not {sorted(set(strips) - set(STRIPS))}"
            )
        spec["strip"] = strips
    if "fields" in spec:
        fields = _string_list(spec["fields"], where, "fields")
        if set(fields) - set(_FIELDS):
            raise _fail(where, f"fields takes {_FIELDS}")
        spec["fields"] = fields
    if kind == "regex":
        patterns = (
            _string_list(spec.pop("pattern"), where, "pattern")
            if "pattern" in spec
            else ()
        ) + _string_list(spec.get("patterns", ()), where, "patterns")
        if not patterns:
            raise _fail(where, "a regex check needs pattern or patterns")
        try:
            spec["_compiled"] = tuple(re.compile(p) for p in patterns)
        except re.error as error:
            raise _fail(where, f"a pattern does not compile: {error}") from None
        spec["patterns"] = patterns
    elif kind == "keywords":
        if "lists" not in spec:
            raise _fail(
                where, "a keywords check needs lists (the names of keyword lists)"
            )
        spec["lists"] = _string_list(spec["lists"], where, "lists")
        for flag in ("unless_attached", "unless_negated"):
            if flag in spec and not isinstance(spec[flag], bool):
                raise _fail(where, f"{flag} is true or false")
        if "locales" in spec:
            spec["locales"] = _string_list(spec["locales"], where, "locales")
    elif kind == "attachments" and spec.get("test") not in _ATTACHMENT_TESTS:
        raise _fail(where, f"an attachments check's test is one of {_ATTACHMENT_TESTS}")
    elif kind == "record":
        if spec.get("test") not in _RECORD_TESTS or not isinstance(
            spec.get("field"), str
        ):
            raise _fail(
                where, f"a record check needs field and a test from {_RECORD_TESTS}"
            )
    return spec


def _examples(value: Any, where: str) -> dict[str, tuple]:
    if not isinstance(value, Mapping):
        raise _fail(where, "examples must be a table with fire and pass")
    found = {}
    for kind in ("fire", "pass"):
        items = value.get(kind)
        if not isinstance(items, (list, tuple)) or not items:
            raise _fail(where, f"examples.{kind} needs at least one example")
        for item in items:
            if not isinstance(item, (str, Mapping)):
                raise _fail(where, f"an example is a text or a table, not {item!r}")
        found[kind] = tuple(items)
    return found


def _rule(
    data: Any,
    *,
    source: str,
    keyword_lists: Iterable[str],
    check: Mapping[str, Any] | None = None,
) -> Rule:
    if not isinstance(data, Mapping):
        raise _fail(source, "a [[rule]] must be a table")
    where = f"{source}, rule {data.get('id')!r}"
    unknown = sorted(set(data) - _RULE_KEYS)
    if unknown:
        raise _fail(where, f"unknown key(s) {unknown}")
    for key in ("id", "description", "message"):
        if not isinstance(data.get(key), str) or not data[key].strip():
            raise _fail(where, f"{key} is required (a string)")
    if not _ID.fullmatch(data["id"]):
        raise _fail(
            where, "an id is lowercase letters, digits, '.', '_' and '-' (no spaces)"
        )
    if not isinstance(data.get("version"), int) or data["version"] < 1:
        raise _fail(where, "version is required (a whole number, from 1)")
    severity = data.get("severity", "block")
    if severity not in (*SEVERITIES, OFF):
        raise _fail(where, f"severity is one of {SEVERITIES} (or {OFF!r})")
    when = data.get("when", "both")
    if when not in WHENS:
        raise _fail(where, f"when is one of {WHENS}")
    scope = data.get("scope") or {}
    if not isinstance(scope, Mapping) or set(scope) - {"channels"}:
        raise _fail(where, "scope takes only channels")
    if "channels" in scope:
        scope = {"channels": _string_list(scope["channels"], where, "scope.channels")}
    by_channel = data.get("channel_severity") or {}
    if isinstance(by_channel, Mapping) and INHERIT in by_channel.values():
        raise _fail(
            where,
            f"{INHERIT!r} drops a shipped channel_severity entry: it goes in an operator's partial entry only",
        )
    if isinstance(by_channel, Mapping) and len(
        {str(k).strip().lower() for k in by_channel}
    ) < len(by_channel):
        raise _fail(
            where,
            "channel_severity names one channel twice (names are not case-sensitive)",
        )
    if not isinstance(by_channel, Mapping) or any(
        not isinstance(k, str) or not k.strip() or v not in (*SEVERITIES, OFF)
        for k, v in by_channel.items()
    ):
        raise _fail(
            where,
            f"channel_severity maps a channel's or an account's name to a severity, one of {SEVERITIES} (or {OFF!r})",
        )
    by_channel = {k.strip().lower(): v for k, v in by_channel.items()}
    override = data.get("override")
    if override is not None and (not isinstance(override, str) or not override.strip()):
        raise _fail(where, "override, when given, is the phrase that lifts the rule")
    spec = dict(check) if check is not None else _check_spec(data.get("check"), where)
    if check is None and spec["type"] == "keywords":
        missing = sorted(set(spec["lists"]) - set(keyword_lists))
        if missing:
            raise _fail(where, f"no keyword list named {missing}")
    return Rule(
        id=data["id"],
        version=data["version"],
        description=data["description"],
        message=data["message"],
        check=spec,
        severity=severity,
        when=when,
        scope=scope,
        channel_severity=dict(by_channel),
        override=override.strip() if override else None,
        examples=_examples(data.get("examples"), where),
        source=source,
    )


@dataclass(frozen=True)
class Rulebook(Sequence):
    """The rules a write runs, in order, with the keyword lists their ``keywords`` checks name.

    A sequence of :class:`Rule`: ``rulebook=`` takes one, or a plain list of rules (which
    then read the shipped keyword lists).
    """

    rules: tuple[Rule, ...] = ()
    keywords: Mapping[str, Mapping[str, tuple[str, ...]]] = field(default_factory=dict)
    sources: tuple[str, ...] = ()

    def __getitem__(self, index):
        return self.rules[index]

    def __len__(self) -> int:
        return len(self.rules)

    def get(self, rule_id: str) -> Rule | None:
        """The rule with this id, or ``None``."""
        return next((r for r in self.rules if r.id == rule_id), None)

    def _keyword_pattern(self, lists: Sequence[str], locales: Sequence[str] | None):
        key = (tuple(lists), tuple(locales or ()))
        cache = self.__dict__.setdefault("_patterns", {})
        if key not in cache:
            words = [
                expanded
                for name in lists
                for locale, items in (self.keywords.get(name) or {}).items()
                if not locales or locale in locales
                for word in items
                for expanded in self._expand(word, locale)
            ]
            cache[key] = _keyword_pattern(words)
        return cache[key]

    def _expand(self, word: str, locale: str) -> list[str]:
        """``word`` with each ``{list}`` in it replaced by every word of that keyword list in the same locale: ``{document} attached .`` is ``report attached .``, ``CV attached .``…

        One level only: a word of the named list that itself names a list is refused.
        """
        slot = _SLOT.search(word)
        if slot is None:
            return [word]
        name = slot.group(1)
        fillers = (self.keywords.get(name) or {}).get(locale)
        if not fillers:
            raise RulebookError(
                f"{word!r} names the keyword list {name!r}, which has no {locale!r} words"
            )
        nested = [f for f in fillers if _SLOT.search(f)]
        if nested:
            raise RulebookError(
                f"{nested[0]!r} in the keyword list {name!r} names another list; "
                "a list named in a phrase holds plain words"
            )
        head, tail = word[: slot.start()], word[slot.end() :]
        return [done for f in fillers for done in self._expand(head + f + tail, locale)]

    def verify(self, *, only: Iterable[str] | None = None) -> None:
        """Run every rule's examples (or those of the rules ``only`` names); raise :class:`RulebookUnavailable` for the first one its rule gets wrong."""
        now = datetime.now(timezone.utc)
        only = None if only is None else set(only)
        for rule in self.rules:
            if only is not None and rule.id not in only:
                continue
            for kind in ("fire", "pass"):
                for example in rule.examples.get(kind, ()):
                    if isinstance(example, str):
                        draft, record = example, None
                    else:
                        draft, record = example, example.get("record")
                    fired = rule.matches(_subject(draft, record, now), self)
                    if bool(fired) != (kind == "fire"):
                        also = [s for s in self.sources if s != rule.source]
                        raise _fail(
                            f"{rule.source}, rule {rule.id!r}"
                            + (f" (with {', '.join(also)} loaded)" if also else ""),
                            f"the {kind} example {example!r} "
                            + (
                                "does not fire"
                                if kind == "fire"
                                else f"fires ({fired!r})"
                            ),
                        )


def _keyword_lists(data: Any, source: str) -> dict[str, dict[str, tuple[str, ...]]]:
    if data is None:
        return {}
    if not isinstance(data, Mapping):
        raise _fail(source, "[keywords] must be a table of lists, by locale")
    lists = {}
    for name, locales in data.items():
        if not isinstance(locales, Mapping):
            raise _fail(
                source, f"[keywords.{name}] must map each locale to a list of words"
            )
        lists[name] = {
            locale: _string_list(words, source, f"keywords.{name}.{locale}")
            for locale, words in locales.items()
        }
    return lists


#: What a rule id may hold: ``placeholder.slot``, ``local.greeting``.
_ID = re.compile(r"[a-z0-9][a-z0-9._-]{0,63}")

#: What an operator's ``[[rule]]`` with only an ``id`` of a rule already loaded may change.
_PATCH_KEYS = frozenset(
    {"id", "severity", "when", "scope", "channel_severity", "override"}
)


def _patch(rule: Rule, data: Mapping[str, Any], *, source: str) -> Rule:
    """``rule`` with the few fields an operator's partial entry sets (``severity = "off"``, say)."""
    where = f"{source}, rule {rule.id!r}"
    unknown = sorted(set(data) - _PATCH_KEYS)
    if unknown:
        raise _fail(
            where,
            f"an entry without check changes a loaded rule, and takes only {sorted(_PATCH_KEYS)}; not {unknown}",
        )
    if rule.override is None and data.get("override") is not None:
        raise _fail(
            where, "a rule shipped without an override phrase cannot be given one"
        )
    # the operator's severity holds on every channel the operator's own entries do not name
    by_channel = {} if "severity" in data else dict(rule.channel_severity)
    if "channel_severity" in data:  # merged, the operator's entries over the shipped ones
        given = data["channel_severity"]
        if not isinstance(given, Mapping):
            raise _fail(
                where, "channel_severity is a table of <channel or account> = <severity>"
            )
        if len({str(k).strip().lower() for k in given}) < len(given):
            raise _fail(
                where,
                "channel_severity names one channel twice (names are not case-sensitive)",
            )
        for name, severity in given.items():
            if severity == INHERIT:
                by_channel.pop(str(name).strip().lower(), None)
            else:
                by_channel[str(name).strip().lower()] = severity
    merged = {
        **rule.to_dict(),
        **data,
        "check": rule.check,
        "channel_severity": by_channel,
    }
    merged.pop("source", None)
    patched = _rule(
        {k: v for k, v in merged.items() if k in _RULE_KEYS},
        source=source,
        keyword_lists=(),
        check=rule.check,
    )
    return patched


def _remove_words(
    keywords: dict[str, dict[str, tuple[str, ...]]], data: Any, source: str
) -> None:
    """Apply ``[keywords.<list>] remove = [...]``: those words leave every locale of the list."""
    for name, locales in (data or {}).items():
        if isinstance(locales, Mapping) and "remove" in locales:
            gone = {
                w.casefold()
                for w in _string_list(
                    locales["remove"], source, f"keywords.{name}.remove"
                )
            }
            keywords[name] = {
                locale: tuple(w for w in words if w.casefold() not in gone)
                for locale, words in keywords.get(name, {}).items()
            }


def load(
    data: str | os.PathLike | Mapping[str, Any],
    *,
    base: Rulebook | None = None,
    source: str | None = None,
) -> Rulebook:
    """A rulebook from a TOML file (its path) or an already parsed table, on top of ``base``.

    A rule whose ``id`` is in ``base`` replaces it in place; an entry with an ``id`` already
    loaded and no ``check`` changes only that rule's ``severity`` (``"off"`` switches it
    off), ``when``, ``scope`` or ``override``. A new rule is added at the end. Keyword lists
    add their words to ``base``'s, and ``remove = [...]`` in a list takes words out. Every
    rule's examples run before it is returned. :func:`loads` takes the TOML text.
    """
    if isinstance(data, Mapping):
        return _build(data, base=base, source=source or "<table>")
    path = Path(os.fsdecode(data))
    source = source or str(path)
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as error:
        raise _fail(source, f"cannot be read ({error})") from None
    return loads(text, base=base, source=source)


def loads(text: str, *, base: Rulebook | None = None, source: str = "<text>") -> Rulebook:
    """A rulebook from TOML text, on top of ``base`` (see :func:`load`)."""
    try:
        table = tomllib.loads(text)
    except tomllib.TOMLDecodeError as error:
        raise _fail(source, f"is not valid TOML ({error})") from None
    return _build(table, base=base, source=source)


def _build(table: Mapping[str, Any], *, base: Rulebook | None, source: str) -> Rulebook:
    unknown = sorted(set(table) - {"rule", "keywords"})
    if unknown:
        raise _fail(
            source,
            f"unknown top-level key(s) {unknown}; a rulebook holds [[rule]] and [keywords]",
        )
    raw_keywords = table.get("keywords")
    if raw_keywords is not None and isinstance(raw_keywords, Mapping):
        raw_keywords = {
            name: (
                {k: v for k, v in locales.items() if k != "remove"}
                if isinstance(locales, Mapping)
                else locales
            )
            for name, locales in raw_keywords.items()
        }
    keywords = {k: dict(v) for k, v in (base.keywords if base else {}).items()}
    for name, locales in _keyword_lists(raw_keywords, source).items():
        merged = keywords.setdefault(name, {})
        for locale, words in locales.items():
            merged[locale] = tuple(dict.fromkeys((*merged.get(locale, ()), *words)))
    _remove_words(keywords, table.get("keywords"), source)
    rules = list(base.rules if base else ())
    items = table.get("rule") or []
    if not isinstance(items, list):
        raise _fail(source, "rule must be an array of tables ([[rule]])")
    seen: set[str] = set()
    written: list[str] = []  # rules this file writes in full: their examples run
    for item in items:
        rule_id = item.get("id") if isinstance(item, Mapping) else None
        if rule_id in seen:
            raise _fail(source, f"two rules share the id {rule_id!r}")
        seen.add(rule_id)
        at = next((i for i, r in enumerate(rules) if r.id == rule_id), None)
        if at is not None and isinstance(item, Mapping) and "check" not in item:
            rules[at] = _patch(rules[at], item, source=source)
            continue
        rule = _rule(item, source=source, keyword_lists=keywords)
        written.append(rule.id)
        if at is None:
            rules.append(rule)
        else:
            rules[at] = rule
    ids = [r.id for r in rules]
    if len(ids) != len(set(ids)):
        raise _fail(source, "two rules share an id")
    book = Rulebook(
        rules=tuple(rules),
        keywords={k: dict(v) for k, v in keywords.items()},
        sources=(*(base.sources if base else ()), source),
    )
    # the base's rules were checked when it loaded; a word list this file changes is the
    # operator's call, so only the rules written here must still meet their examples
    book.verify(only=None if base is None else written)
    return book


_SHIPPED: list[Rulebook] = []


def shipped() -> Rulebook:
    """The rules correspond ships (``correspond/data/rulebook.toml``), loaded once."""
    if not _SHIPPED:
        text = (
            resources.files("correspond")
            .joinpath("data", "rulebook.toml")
            .read_text("utf-8")
        )
        _SHIPPED.append(loads(text, source="correspond:data/rulebook.toml"))
    return _SHIPPED[0]


def operator_path(config: Mapping[str, Any] | None = None) -> Path | None:
    """The operator's rulebook file: ``rulebook = "<path>"`` at the top of the config, else ``rulebook.toml`` beside it when it exists; else ``None``.

    A path the config names must exist: naming a file that is not there is a mistake that
    stops every write, not a silent fallback to the shipped rules.
    """
    from correspond.settings import config_path, load_config

    if config is None:
        try:
            config = load_config()
        except CorrespondError as error:
            raise RulebookUnavailable(
                f"{error}; the operator's rulebook it may name is unknown"
            ) from None
    named = config.get(CONFIG_KEY)
    if named is not None:
        if not isinstance(named, str) or not named.strip():
            raise RulebookUnavailable(
                f"{CONFIG_KEY} in the config must be the path of a TOML file"
            )
        path = Path(os.path.expanduser(named.strip()))
        if not path.is_absolute():
            path = config_path().parent / path
        if not path.is_file():
            raise RulebookUnavailable(
                f"{CONFIG_KEY} = {named!r} in the config names no file ({path})"
            )
        return path
    beside = config_path().parent / OPERATOR_FILE
    return beside if beside.is_file() else None


_OPERATOR_CACHE: dict[tuple, Rulebook] = {}


def default_rulebook(*, config: Mapping[str, Any] | None = None) -> Rulebook:
    """The shipped rules plus the operator's file (:func:`operator_path`), reloaded when that file changes.

    Raises :class:`RulebookUnavailable` when the operator's file does not load, which stops the write.
    """
    path = operator_path(config)
    if path is None:
        return shipped()
    try:
        stat = path.stat()
    except OSError as error:
        raise RulebookUnavailable(f"{path} cannot be read ({error})") from None
    key = (str(path), stat.st_mtime_ns, stat.st_size)
    if key not in _OPERATOR_CACHE:
        _OPERATOR_CACHE.clear()
        _OPERATOR_CACHE[key] = load(path, base=shipped())
    return _OPERATOR_CACHE[key]


def _as_rulebook(rulebook: Rulebook | Iterable[Rule] | None) -> Rulebook:
    if rulebook is None:
        return default_rulebook()
    if isinstance(rulebook, Rulebook):
        return rulebook
    rules = tuple(rulebook)
    if not all(isinstance(r, Rule) for r in rules):
        raise RulebookError("rulebook= takes a Rulebook or a list of Rule")
    return Rulebook(rules=rules, keywords=shipped().keywords, sources=("<rules>",))


# ------------------------------------------------------------------------------ verdicts


@dataclass(frozen=True)
class Finding:
    """One rule that fired: its id and version, severity, message, the matches, and whether an override lifted it."""

    rule: str
    version: int
    severity: str
    message: str
    matches: tuple[str, ...]
    override: str | None = None
    overridden: bool = False
    #: Others wrote after the draft (the check found newer messages), as opposed to a record stale for another reason.
    moved: bool = False

    def to_dict(self) -> dict:
        """JSON-ready."""
        return dataclasses.asdict(self) | {"matches": list(self.matches)}


@dataclass(frozen=True)
class Verdict:
    """What the rulebook said about one draft: the findings, the overrides applied, and the overrides that did not apply."""

    when: str
    findings: tuple[Finding, ...] = ()
    overrides: tuple[Mapping[str, str], ...] = ()
    unapplied: tuple[str, ...] = ()
    rules: Mapping[str, int] = field(default_factory=dict)

    @property
    def blocking(self) -> tuple[Finding, ...]:
        """The ``block`` findings no override lifted."""
        return tuple(
            f for f in self.findings if f.severity == "block" and not f.overridden
        )

    @property
    def blocked(self) -> bool:
        """Whether the write must not go ahead."""
        return bool(self.blocking)

    @property
    def error_kind(self) -> str | None:
        """Why a blocked write stops, as an ``error_kind``: ``conversation_moved`` (exit status 3, as ``send --seen-through``) when others wrote since the draft, else ``rulebook`` (exit status 4); ``None`` when it is not blocked."""
        if not self.blocked:
            return None
        moved = [f for f in self.blocking if f.rule == MOVED_RULE]
        if (
            moved and len(moved) == len(self.blocking) and any(f.moved for f in moved)
        ):  # others wrote, and nothing else is wrong with the text
            return "conversation_moved"
        return "rulebook"

    @property
    def outcome(self) -> str:
        """``block``, ``warn``, ``note`` or ``pass``: the most severe finding still standing."""
        standing = {f.severity for f in self.findings if not f.overridden}
        return next((s for s in SEVERITIES if s in standing), "pass")

    def line(self) -> str:
        """One line for a plan: the outcome, each standing finding with its first match, and the overrides."""
        standing = [f for f in self.findings if not f.overridden]
        parts = [
            f"{f.rule} ({f.matches[0]!r})" if f.matches else f.rule for f in standing
        ]
        if not parts:
            head = f"passed ({len(self.rules)} rules, at {self.when})"
        else:
            head = f"{self.outcome}: " + ", ".join(parts)
        if self.overrides:
            head += "; overridden: " + ", ".join(
                f"{o['rule']} (reason: {o['reason']})" for o in self.overrides
            )
        if self.unapplied:
            head += "; not applied: " + "; ".join(self.unapplied)
        return head

    def reason(self) -> str:
        """Why the write stops, for a result's ``error``: each blocking finding's message, and how to lift it."""
        parts = []
        for f in self.blocking:
            how = (
                f'override with "{f.rule}: {f.override}" and a reason'
                if f.override
                else "this rule cannot be overridden"
            )
            parts.append(f"{f.rule}: {f.message} ({how})")
        return "the outbound rulebook blocks this message: " + "; ".join(parts)

    def to_dict(self) -> dict:
        """JSON-ready: the outcome, the findings, the overrides, and the rule versions that ran."""
        return {
            "outcome": self.outcome,
            "when": self.when,
            "findings": [f.to_dict() for f in self.findings],
            "overrides": [dict(o) for o in self.overrides],
            "unapplied": list(self.unapplied),
            "rules": dict(self.rules),
        }


def _normalise(phrase: str) -> str:
    return " ".join(phrase.casefold().split())


def parse_overrides(
    value: Mapping[str, str] | Iterable[str] | str | None,
) -> dict[str, str]:
    """``{rule id: phrase}`` from a mapping, from ``"<id>: <phrase>"`` strings, or from one string of them joined by ``;``.

    >>> parse_overrides("placeholder.marker: send with the marker as written; draft.expired: send after the deadline")
    {'placeholder.marker': 'send with the marker as written', 'draft.expired': 'send after the deadline'}
    """
    if value is None:
        return {}
    if isinstance(value, Mapping):
        return {str(k).strip(): str(v) for k, v in value.items()}
    items = value.split(";") if isinstance(value, str) else list(value)
    found = {}
    for item in items:
        if not str(item).strip():
            continue
        rule_id, sep, phrase = str(item).partition(":")
        if not sep or not rule_id.strip() or not phrase.strip():
            raise RulebookError(
                f'an override is "<rule id>: <the rule\'s override phrase>", not {item!r}'
            )
        if rule_id.strip() in found:
            raise RulebookError(f"{rule_id.strip()!r} is overridden twice")
        found[rule_id.strip()] = phrase.strip()
    return found


def check(
    draft: Any,
    *,
    when: str,
    record: Mapping[str, Any] | None = None,
    channel: str | Sequence[str] | None = None,
    rulebook: Rulebook | Iterable[Rule] | None = None,
    override: Mapping[str, str] | Iterable[str] | str | None = None,
    reason: str | None = None,
    now: datetime | None = None,
) -> Verdict:
    """Run every rule that applies ``when`` (``draft`` or ``send``) on ``channel`` against ``draft`` and its ``record``.

    ``draft`` is a :class:`~correspond.model.Draft`, anything with ``text`` (and ``title``,
    ``attachments``), a mapping with those keys, or a plain string. ``record`` is the draft's
    outbound record, when there is one (pinned attachments, ``send_by``, ``preconditions``,
    ``newer_messages``): the rules over it pass when it is ``None``.

    ``override`` lifts ``block`` findings: ``{rule id: phrase}`` (or ``"<id>: <phrase>"``
    strings), where the phrase is the rule's own ``override``. It needs a ``reason``, which
    the verdict keeps and the log records; an override that names a rule that cannot be
    lifted, or with the wrong phrase, lifts nothing and is listed in ``unapplied``.
    ``channel`` is the channel's name, or several names for it (an account and the built-in
    channel it is an account of), which a rule's ``scope`` is matched against.

    Raises :class:`RulebookError` for a caller's mistake (an override without a reason, a
    reason over :data:`MAX_REASON_CHARS`, a record the rules cannot read), and
    :class:`RulebookUnavailable` when the operator's rulebook does not load.
    """
    if when not in ("draft", "send"):
        raise RulebookError(f"when is draft or send, not {when!r}")
    if record is not None and not isinstance(record, Mapping):
        raise RulebookError(f"the record must be a mapping, not {type(record).__name__}")
    overrides = parse_overrides(override)
    reason = " ".join((reason or "").split())  # one line in any log
    if overrides and not reason:
        raise RulebookError("an override needs a reason, which is logged with it")
    if len(reason) > MAX_REASON_CHARS:
        raise RulebookError(
            f"an override's reason is at most {MAX_REASON_CHARS} characters: say why, briefly"
        )
    book = _as_rulebook(rulebook)
    subject = _subject(draft, record, now)
    findings, ran = [], {}
    for rule in book.rules:
        if not rule.applies(when=when, channel=channel):
            continue
        ran[rule.id] = rule.version
        try:
            matches = rule.matches(subject, book)
        except RulebookError:
            raise
        except (TypeError, ValueError, AttributeError, KeyError) as error:
            raise RulebookError(
                f"rule {rule.id!r} could not read this draft or record ({type(error).__name__}: {error})"
            ) from None
        if matches:
            findings.append(
                Finding(
                    rule=rule.id,
                    version=rule.version,
                    severity=rule.severity_on(channel),
                    message=rule.describe(matches[0]),
                    matches=tuple(matches[:MAX_MATCHES]),
                    override=rule.override,
                    moved=any(isinstance(m, _Moved) for m in matches),
                )
            )
    applied, unapplied = [], []
    for rule_id, phrase in overrides.items():
        at = next((i for i, f in enumerate(findings) if f.rule == rule_id), None)
        if at is None:
            unapplied.append(f"{rule_id} did not fire")
            continue
        finding = findings[at]
        if finding.override is None:
            unapplied.append(f"{rule_id} cannot be overridden")
        elif _normalise(phrase) != _normalise(finding.override):
            unapplied.append(f'{rule_id} is lifted only by "{finding.override}"')
        else:
            findings[at] = dataclasses.replace(finding, overridden=True)
            applied.append({"rule": rule_id, "reason": reason})
            log.warning(
                "rulebook override at %s on %r: %s (reason: %r)",
                when,
                channel,
                rule_id,
                reason,
            )
    return Verdict(
        when=when,
        findings=tuple(findings),
        overrides=tuple(applied),
        unapplied=tuple(unapplied),
        rules=ran,
    )


#: ``text`` without what ``strips`` names (``quoted``, ``signature``, ``code``, ``urls``), as a rule reads it: ``strip_text(text, ("quoted", "signature"))``.
strip_text = _strip
