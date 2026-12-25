"""Email: IMAP to read and listen, SMTP to send, with the standard library.

References:

- ``email:``: the whole folder (``INBOX`` unless configured), which is what ``listen`` watches.
- ``email:<address>``: the correspondence with one address: its messages in the folder,
  and sends to it.
- ``?folder=<name>`` after either picks the folder for this reference alone, so one process
  reads several (Gmail serves labels as folders: ``email:?folder=Newsletters/AI``).
  ``?from=<sender>,<sender>`` on ``email:`` keeps the messages from any of several senders,
  each an address or a whole domain (``@example.org``). Both together:
  ``email:?folder=News&from=ada@example.org,@example.net``. A value is percent-encoded
  where it has a space, ``&``, ``?`` or ``%`` (``email:?folder=%5BGmail%5D/All%20Mail``), and
  so is an address with one of those. A folder may be named as written (``Énergie``) or as
  the server lists it in modified UTF-7 (``&AMk-nergie``); both are one reference. On a
  command line, quote a reference with ``?`` or ``&``: ``correspond read 'email:?folder=News'``.
- A folder may also be named by its role (RFC 6154 special use), which the server says
  whatever the account's language: ``?folder=\\Junk`` is the spam folder (Gmail's
  ``[Gmail]/Spam``, ``[Gmail]/Pourriel``...), and ``\\Sent``, ``\\Drafts``, ``\\Trash``,
  ``\\Archive``, ``\\All`` and ``\\Flagged`` the others. A server that marks no folder with
  the role answers ``not_found``; ``native["folder"]`` names the folder that was read.
- ``?gmail=<search>`` adds Gmail's own search syntax (``X-GM-RAW``) on a server that
  advertises ``X-GM-EXT-1``, and is refused elsewhere:
  ``email:?gmail=category:promotions+newer_than:7d``. As in Gmail's own addresses, ``+``
  is a space (a plus sign is ``%2B``). It narrows the other keys; it replaces none of them,
  so ``?from=`` still checks each From exactly. Listening delivers a message only if it
  matches when the listen first passes it: a search whose answer changes later
  (``is:starred``, a label added afterwards, ``is:unread``) misses the mail that comes to
  match after newer mail has moved the cursor on.

A message's conversation is the correspondence with its sender (``email:<address>``), in
whichever folder it was read; ``native["folder"]`` says which.

Message ids are ``Message-ID`` headers, angle brackets included. A draft's ``reply_to`` is
one, and the send carries ``In-Reply-To`` and ``References``. Reading never marks a message
seen.

Authenticity is ``claimed`` unless the **topmost** ``Authentication-Results`` header was
added by a server you trust (``trusted_authserv_ids``) and records ``dmarc=pass`` for the
From domain: then it is ``domain``. Only the topmost header counts, even when the trusted
server added several: a lower one carrying the same authserv-id may have been written by the
sender (not every server strips those), so a result recorded lower down fails safe as
``claimed``.

>>> Email().parse_ref("Ada@Example.org").encoded
'email:ada@example.org'
>>> Email().parse_ref("?from=@Example.NET,ada@example.org&folder=News/AI").encoded
'email:?folder=News/AI&from=@example.net,ada@example.org'
"""

from __future__ import annotations

import base64
import hashlib
import imaplib
import re
import smtplib
import ssl
import subprocess
import time
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from email import policy
from email.message import EmailMessage
from email.parser import BytesParser
from email.utils import formatdate, getaddresses, make_msgid, parsedate_to_datetime
from html import unescape
from typing import Any
from urllib.parse import quote, unquote

from correspond.channels._http import file_name, urllib_http
from correspond.channels._oauth import OAuthClient, TokenSource, xoauth2_initial_response
from correspond.channels._http import media_type as _media_type
from correspond.errors import (
    ChannelError,
    InvalidRef,
    NotSupported,
    nothing_posted_yet,
)
from correspond.idempotency import text_hash
from correspond.listening import built
from correspond.model import (
    Account,
    Attachment,
    Audience,
    Authenticity,
    Capabilities,
    ChannelIdentity,
    ConversationRef,
    Draft,
    Event,
    Grade,
    HistoryDepth,
    Message,
    Scope,
    SendResult,
    Support,
)
from correspond.notify import with_copies
from correspond.ops import run_scope, window, with_final_cursor
from correspond.registry import require, value

__all__ = ["LIST_LOCAL_PARTS", "Email", "authenticity", "parse_message"]

NAME = "email"
ADDRESS_RE = re.compile(
    r"^[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?)+$"
)
MESSAGE_ID_RE = re.compile(r"^<[^<>\s]+@[^<>\s]+>$")
DOMAIN_RE = re.compile(
    r"^@[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?)+$"
)
#: The keys a reference takes after ``?``, in their canonical order.
REF_KEYS = ("folder", "from", "gmail")
#: The IMAP capability of a server that takes Gmail's search syntax (``X-GM-RAW``).
GMAIL_CAPABILITY = "X-GM-EXT-1"
_MUTF7_RUN_RE = re.compile(r"&([A-Za-z0-9+,]*)-")
#: Characters an address keeps unescaped in a canonical reference (``%``, ``?`` and ``&`` are escaped).
_ADDRESS_SAFE = "!#$*+-/=^_`{|}~.@"
#: Characters a folder name keeps unescaped in a canonical reference.
_FOLDER_SAFE = "/[]._-+:@!$()*,;="
#: The folder roles a reference may name instead of a folder (RFC 6154 special use), as written there.
FOLDER_ROLES = (
    "\\All",
    "\\Archive",
    "\\Drafts",
    "\\Flagged",
    "\\Junk",
    "\\Sent",
    "\\Trash",
)
#: Characters a Gmail search keeps unescaped in a canonical reference; a space is written ``+``.
_GMAIL_SAFE = ':/[]._-@!$()*,;"<>{}|~^'
#: Words that, as a part of an address's local part (``dev-team@``), mark it as a possible mailing list.
LIST_LOCAL_PARTS = ("list", "all", "team", "dev", "announce", "info")
_LOCAL_PART_SPLIT = re.compile(r"[-._+]")
#: About 25 MB once base64-encoded, the message limit of Gmail and most providers.
MAX_ATTACHMENT_BYTES = 18_000_000
#: How many files one email carries; together they stay within MAX_ATTACHMENT_BYTES.
MAX_ATTACHMENTS = 20
FETCH_BATCH = 50
DEFAULT_READ_LIMIT = 50
LISTEN_LOOKBACK = timedelta(days=1)
#: With ``delivery = idle``: how long a listen waits by default, and at most (RFC 2177: re-issue IDLE every 29 minutes).
DEFAULT_IDLE_WAIT_S, MAX_IDLE_WAIT_S = 25, 29 * 60
#: How many messages in Sent, newest first, ``read_drafts`` looks at for the fallback match of a draft.
FALLBACK_SCAN = 200
TIMEOUT_S = 60
_UID_RE = re.compile(rb"UID (\d+)")
_MONTHS = (
    "Jan",
    "Feb",
    "Mar",
    "Apr",
    "May",
    "Jun",
    "Jul",
    "Aug",
    "Sep",
    "Oct",
    "Nov",
    "Dec",
)


def _quote(text: str) -> str:
    return '"' + text.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _mailbox(name: str) -> str:
    """``name`` (a Unicode folder name) as IMAP says it on the wire: modified UTF-7 (RFC 3501 5.1.3).

    >>> _mailbox("News/AI"), _mailbox("Énergie"), _mailbox("R&D"), _mailbox("日本語")
    ('News/AI', '&AMk-nergie', 'R&-D', '&ZeVnLIqe-')
    """
    out, pending = [], []

    def flush():
        if pending:
            raw = "".join(pending).encode("utf-16-be")
            out.append(
                "&"
                + base64.b64encode(raw).decode("ascii").rstrip("=").replace("/", ",")
                + "-"
            )
            pending.clear()

    for char in name:
        if "\x20" <= char <= "\x7e":
            flush()
            out.append("&-" if char == "&" else char)
        else:
            pending.append(char)
    flush()
    return "".join(out)


def _folder_name(name: str) -> str:
    """The Unicode name of a folder given either way: as written, or as the server lists it.

    A name counts as the server's modified UTF-7 only when decoding it and encoding it back
    gives it exactly, so ``Q&A-2024`` stays literal while ``&AMk-nergie`` is ``Énergie``.

    >>> _folder_name("&AMk-nergie"), _folder_name("Q&A-2024"), _folder_name("R&-D")
    ('Énergie', 'Q&A-2024', 'R&D')
    """
    if "&" not in name or not name.isascii():
        return name

    def decode(match: re.Match) -> str:
        run = match.group(1)
        if not run:
            return "&"
        padded = run.replace(",", "/") + "=" * (-len(run) % 4)
        return base64.b64decode(padded, validate=True).decode("utf-16-be")

    try:
        decoded = _MUTF7_RUN_RE.sub(decode, name)
    except (ValueError, UnicodeDecodeError):
        return name
    return decoded if _mailbox(decoded) == name else name


@dataclass(frozen=True)
class _Scope:
    """What an email reference selects: an address (or none, the folder), a folder, senders."""

    address: str = ""
    folder: str | None = None
    senders: tuple[str, ...] = ()
    gmail: str | None = None

    @property
    def encoded(self) -> str:
        query = []
        if self.folder is not None:
            query.append(f"folder={quote(self.folder, safe=_FOLDER_SAFE)}")
        if self.senders:
            query.append(f"from={','.join(self.senders)}")
        if self.gmail is not None:
            query.append(
                f"gmail={quote(self.gmail, safe=_GMAIL_SAFE).replace('%20', '+')}"
            )
        address = quote(self.address, safe=_ADDRESS_SAFE)
        return address + ("?" + "&".join(query) if query else "")

    def keeps(self, senders: Iterable[str]) -> bool:
        """Whether a message from any of ``senders`` (its From addresses) is in scope.

        IMAP's ``FROM`` matches a substring of the header, display name included, so a
        search for ``ada@example.org`` also finds ``bada@example.org``; this check is exact.
        """
        wanted = self.senders or ((self.address,) if self.address else ())
        return not wanted or any(
            sender.lower().endswith(w) if w.startswith("@") else sender.lower() == w
            for sender in senders
            for w in wanted
        )


def _role(name: str, id: str = "") -> str:
    r"""A folder role as RFC 6154 writes it (``\Junk``), whatever its case; :class:`InvalidRef` for any other.

    >>> _role("\\junk")
    '\\Junk'
    """
    for role in FOLDER_ROLES:
        if role.lower() == name.lower():
            return role
    raise InvalidRef(
        f"{name} is not a folder role; the roles are {', '.join(FOLDER_ROLES)}"
        + (f" (in email:{id})" if id else "")
    )


def _scope(id: str) -> _Scope:
    """Parse an email reference's id; :class:`InvalidRef` says what is wrong.

    >>> _scope("ada@example.org?folder=inbox")
    _Scope(address='ada@example.org', folder='INBOX', senders=(), gmail=None)
    """
    raw_address, _, query = id.partition("?")
    try:
        address = unquote(raw_address, errors="strict")
    except UnicodeDecodeError:
        raise InvalidRef(f"email:{id} has a %-escape that is not UTF-8") from None
    if address and not ADDRESS_RE.match(address):
        raise InvalidRef(
            f"email references are email: (the folder) or email:<address>, not email:{id}"
        )
    fields: dict[str, str] = {}
    for item in query.split("&") if query else ():
        key, equals, raw = item.partition("=")
        if key not in REF_KEYS or not equals:
            raise InvalidRef(
                f"an email reference takes ?folder=<name>, ?from=<senders> and ?gmail=<search>, not {item!r} (in email:{id})"
            )
        if key in fields:
            raise InvalidRef(f"{key} is given twice in email:{id}")
        if key == "gmail":
            raw = raw.replace("+", " ")  # as in Gmail's own addresses; a plus is %2B
        try:
            text = unquote(raw, errors="strict")
        except UnicodeDecodeError:
            raise InvalidRef(
                f"{key} in email:{id} has a %-escape that is not UTF-8"
            ) from None
        if not text.strip() or any(ord(c) < 0x20 or c == "\x7f" for c in text):
            raise InvalidRef(f"{key} is empty or holds a control character in email:{id}")
        fields[key] = text
    folder = fields.get("folder")
    if folder is not None:
        folder = _folder_name(folder)
    if folder is not None and folder.upper() == "INBOX":
        folder = "INBOX"  # the one case-insensitive name (RFC 3501)
    if folder is not None and folder.startswith("\\"):
        folder = _role(folder, id)
    senders: tuple[str, ...] = ()
    if "from" in fields:
        if address:
            raise InvalidRef(
                f"email:{address} already names the sender; ?from= goes on email: (in email:{id})"
            )
        names = [part.strip().lower() for part in fields["from"].split(",")]
        bad = [n for n in names if not (ADDRESS_RE.match(n) or DOMAIN_RE.match(n))]
        if bad:
            raise InvalidRef(
                f"?from= takes addresses or domains (@example.org), not {', '.join(bad) or 'an empty name'}"
            )
        senders = tuple(sorted(set(names)))
    # Gmail reads a run of spaces as one, so one search has one reference (and one cursor).
    gmail = " ".join(fields["gmail"].split()) if "gmail" in fields else None
    return _Scope(address=address.lower(), folder=folder, senders=senders, gmail=gmail)


def _imap_date(moment: datetime) -> str:
    return f"{moment.day:02d}-{_MONTHS[moment.month - 1]}-{moment.year}"


def _csv(text: str | None) -> set[str]:
    return {part.strip().lower() for part in (text or "").split(",") if part.strip()}


def _domain(address: str) -> str:
    return address.rpartition("@")[2].lower()


def _is_own(address: str, own_domains: set[str]) -> bool:
    domain = _domain(address)
    return any(domain == own or domain.endswith(f".{own}") for own in own_domains)


def _list_reason(address: str, lists: set[str]) -> str | None:
    """Why ``address`` may be a mailing list, or ``None``.

    >>> _list_reason("dev-team@example.org", set())
    "its local part names a group ('team')"
    >>> _list_reason("ada@example.org", {"@example.org"}) is None
    False
    """
    address = address.lower()
    if address in lists or f"@{_domain(address)}" in lists:
        return "it is under lists in the config"
    words = set(_LOCAL_PART_SPLIT.split(address.rpartition("@")[0]))
    found = [w for w in LIST_LOCAL_PARTS if w in words]
    return f"its local part names a group ({found[0]!r})" if found else None


def _last(response: Any) -> str | None:
    values = [v for v in (response[1] if response else []) if v]
    if not values:
        return None
    found = values[-1]
    return found.decode() if isinstance(found, bytes) else str(found)


#: What starts a comment (group 1), a style or a script (group 2), or any other tag.
_OPENING_RE = re.compile(r"<(?:(!--)|(?=(style|script)[\s/>])|(?=[a-z/!?]))", re.I | re.A)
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
}
#: The tags that start a line.
_BREAK_RE = re.compile(r"<(?:br|p|div|li|tr|h[1-6])(?=[\s/>])", re.I | re.A)
#: A character number longer than ``int()`` reads (its limit is 640 digits or more).
_LONG_NUMBER_RE = re.compile(r"&#[0-9]{640,}+;?")


def _html_text(html: str) -> str:
    """The words of an HTML body, a block element starting a line. Never raises, and its time
    grows with the size of ``html`` alone, whatever a sender wrote.

    One pass from left to right, so a ``<!--`` in a script or a value starts no comment. What
    is never closed (a comment, a style, a script) hides nothing: its contents are words.

    >>> _html_text("<style>p {}</style><p title='a > b'>Hello, <b>A</b>da &amp; all</p><p>1 < 2")
    'Hello, Ada & all\\n1 < 2'
    """
    html = _LONG_NUMBER_RE.sub("\ufffd", html)
    words, at, look_from = [], 0, 0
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
        hides = kind == "!--" and not end or kind in ("style", "script") and end
        if hides and kind not in never_closed:
            after = end.end() if end else opening.end()
            if closing := _CLOSING_RES[kind].search(html, after):
                end = closing
            else:
                never_closed.add(kind)
        look_from = end.end() if end else opening.end()
        if end:
            words.append(unescape(html[at : opening.start()]))
            if _BREAK_RE.match(html, opening.start()):
                words.append("\n")
            at = look_from
    words.append(unescape(html[at:]))
    return re.sub(r"\n{3,}", "\n\n", "".join(words)).strip()


def _from_addresses(raw: bytes) -> list[str]:
    """Every address in a raw message's From header, lower-cased (the headers alone are parsed)."""
    parsed = BytesParser(policy=policy.default).parsebytes(raw, headersonly=True)
    return [address for _, address in _addresses(parsed, "From")]


def _addresses(message: EmailMessage, header: str) -> list[tuple[str, str]]:
    return [
        (name, addr.lower())
        for name, addr in getaddresses([str(v) for v in message.get_all(header, [])])
        if addr
    ]


#: A DMARC clause that ended up inside a comment or a quoted value.
_HIDDEN_CLAUSE_RE = re.compile(r";\s*dmarc\s*[=/]", re.I)


def _dmarc(results: str) -> tuple[str, str]:
    """``(result, header.from)`` of the one DMARC clause of an Authentication-Results value (RFC 8601).

    The header repeats words the sender chose (the envelope address, a DKIM identity), so
    only a clause that *begins* with ``dmarc=`` counts, outside comments. Anything a sender
    could use to end a value early (a stray quote or backslash, brackets that do not match, a
    second DMARC clause, a whole one inside a comment or quotes) makes the answer ``("unclear", "")``.

    >>> _dmarc("mx.example.net; spf=pass (ok) smtp.mailfrom=a@example.org; dmarc=pass (p=NONE) header.from=example.org")
    ('pass', 'example.org')
    >>> _dmarc("mx.example.net; spf=pass smtp.mailfrom=dmarc=pass@evil.example; dmarc=fail header.from=example.org")
    ('fail', 'example.org')
    """
    plain, hidden, depth, quoted = [], [], 0, False
    for char in results:
        if (
            char == "\\"
            or (char == '"' and depth)
            or (char == ")" and not (depth or quoted))
        ):
            return "unclear", ""
        if depth or quoted:
            hidden.append(char)
        if char == '"':
            quoted = not quoted
        elif quoted:  # nothing in a quoted value ends it, or looks like a clause
            plain.append("_" if char in " ;=()" else char)
        elif char in "()":
            depth += 1 if char == "(" else -1
            plain.append(" ")
        else:
            plain.append(" " if depth else char)
    # (Gmail repeats a forwarder's "dmarc=pass" in a comment; a whole clause hidden is another matter)
    if depth or quoted or _HIDDEN_CLAUSE_RE.search("".join(hidden)):
        return "unclear", ""
    clauses = [c.split() for c in "".join(plain).split(";")[1:]]
    found = [c for c in clauses if c and c[0].lower().startswith(("dmarc=", "dmarc/"))]
    if not found:
        return "none", ""
    if len(found) > 1:
        return "unclear", ""
    result = found[0][0].partition("=")[2].lower()
    domains = [
        w.partition("=")[2].lower()
        for w in found[0][1:]
        if w.lower().startswith("header.from=")
    ]
    return result, domains[0] if len(domains) == 1 else ""


def authenticity(
    message: EmailMessage, trusted_authserv_ids: Iterable[str]
) -> Authenticity:
    """``domain`` only when the topmost Authentication-Results comes from a trusted server and DMARC passed for the From domain."""
    trusted = {t.lower() for t in trusted_authserv_ids}
    senders = _addresses(message, "From")
    results = message.get_all("Authentication-Results") or []
    if not results:
        return Authenticity(
            grade=Grade.CLAIMED, evidence={"authentication_results": "none"}
        )
    top = " ".join(str(results[0]).split())
    authserv_id = (top.split(";", 1)[0].split() or [""])[0].lower()
    evidence: dict[str, Any] = {
        "authserv_id": authserv_id,
        "trusted": authserv_id in trusted,
    }
    if authserv_id not in trusted:
        return Authenticity(
            grade=Grade.CLAIMED,
            evidence={
                **evidence,
                "reason": "the topmost Authentication-Results header is not from a trusted server",
            },
        )
    dmarc, header_from = _dmarc(top)
    domain = senders[0][1].rpartition("@")[2] if len(senders) == 1 else ""
    evidence["dmarc"], evidence["header_from"] = dmarc, header_from
    if domain and evidence["dmarc"] == "pass" and evidence["header_from"] == domain:
        return Authenticity(grade=Grade.DOMAIN, evidence=evidence)
    return Authenticity(
        grade=Grade.CLAIMED,
        evidence={**evidence, "reason": "DMARC did not pass for the one From domain"},
    )


def _content(part: EmailMessage) -> str:
    try:
        return part.get_content()
    except (LookupError, UnicodeError):
        return (part.get_payload(decode=True) or b"").decode("utf-8", "replace")


_CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f]")

#: Mailing-list headers kept in ``native`` (RFC 2369 / 2919), as ``native`` key -> header.
LIST_HEADERS = {
    "list_id": "List-Id",
    "list_unsubscribe": "List-Unsubscribe",
    "list_post": "List-Post",
}


def _other_html(message: EmailMessage, body_format: str) -> str | None:
    """The raw HTML part when plain text won as the body; None when there is none.

    When HTML is the body (``body_format == "html"``) it is already in ``body``,
    so it is not carried a second time in ``native``.
    """
    if body_format == "html":
        return None
    part = message.get_body(preferencelist=("html",))
    return None if part is None else _content(part)


def _inline_images(message: EmailMessage) -> list[dict]:
    """The image parts that carry a Content-ID, as ``{"cid", "size"}``: how Outlook and Gmail "attach" a pasted screenshot (``<img src="cid:…">`` in a ``multipart/related``), which ``iter_attachments`` does not list."""
    found = []
    for part in message.walk():
        cid = str(part.get("Content-ID") or "").strip().strip("<>").strip()
        if cid and part.get_content_maintype() == "image":
            found.append({"cid": cid, "size": len(part.get_payload(decode=True) or b"")})
    return found


def _list_headers(message: EmailMessage) -> dict[str, str]:
    """The List-* headers present, unfolded and control-free; repeated ones are
    joined with ", "; absent or empty ones are left out."""
    found = {}
    for key, header in LIST_HEADERS.items():
        values = (
            " ".join(_CONTROL_CHARS.sub(" ", str(v)).split())
            for v in message.get_all(header, [])
        )
        joined = ", ".join(v for v in values if v)
        if joined:
            found[key] = joined
    return found


def _body(message: EmailMessage) -> tuple[str, str | None, str]:
    part = message.get_body(preferencelist=("plain", "html"))
    if part is None:
        return "", None, "plain"
    content = _content(part)
    if part.get_content_type() == "text/html":
        return _html_text(content), content, "html"
    return content.strip(), content, "plain"


def _part(attachment: Attachment, *, load: bool = True) -> tuple[str, Any, str, str]:
    """A draft's attachment as ``(name, bytes, maintype, subtype)``, its name and type checked.

    ``load=False`` (a dry run) fetches nothing: the bytes are replaced by the attachment
    itself, whose metadata the plan shows.
    """
    name = file_name(attachment.name or "file")
    maintype, _, subtype = _media_type(attachment.media_type).partition("/")
    return name, attachment.content() if load else attachment, maintype, subtype


def _with_notify(to: str, draft: Draft) -> tuple[Draft, tuple[str, ...]]:
    """``draft`` with its ``notify`` addresses in Cc (and out of Bcc), and the addresses added."""
    cc = with_copies(to, draft.cc, draft.notify)
    copied = {a.lower() for a in cc}
    bcc = tuple(a for a in draft.bcc if a.lower() not in copied)
    return replace(draft, cc=cc, bcc=bcc), cc[len(draft.cc) :]


def _header(raw: bytes, name: str) -> str | None:
    """One header of a raw message (or of its fetched headers), stripped; ``None`` when absent."""
    parsed = BytesParser(policy=policy.default).parsebytes(raw, headersonly=True)
    found = str(parsed.get(name) or "").strip()
    return found or None


def _header_addresses(raw: bytes, name: str) -> list[str]:
    parsed = BytesParser(policy=policy.default).parsebytes(raw, headersonly=True)
    return [address for _, address in _addresses(parsed, name)]


def _internal_date(head: bytes) -> datetime | None:
    """The ``INTERNALDATE`` in a FETCH response's first line: when the server stored the message, which a sender's clock cannot change (UTC), or ``None``."""
    try:
        stamp = imaplib.Internaldate2tuple(head) if b"INTERNALDATE" in head else None
        # a local struct_time of the instant the server wrote
        return (
            datetime.fromtimestamp(time.mktime(stamp), tz=timezone.utc) if stamp else None
        )
    except (
        KeyError,
        OverflowError,
        ValueError,
        OSError,
    ):  # a month the parser does not know, a date out of range
        return None


#: What stands for a message whose headers or parts the parser cannot read.
UNPARSED = b"Subject: (this message could not be parsed)\r\n\r\n"


def _parse_date(text: str | None) -> datetime | None:
    """A ``Date`` header's time, or ``None``: its sender writes it, so nothing in it may raise.

    >>> _parse_date("Mon, 07 Dec 2026 10:00:00 +0100").isoformat()
    '2026-12-07T10:00:00+01:00'
    >>> _parse_date("Mon, 07 Dec 2026 10:00:00 +" + "9" * 14), _parse_date("Fri, 31 Dec 9999 23:00:00 -1400")
    (None, None)
    """
    try:
        when = parsedate_to_datetime(text) if text else None
        if when is not None and when.tzinfo is None:
            when = when.replace(tzinfo=timezone.utc)
        if when is not None:
            when.astimezone(
                timezone.utc
            )  # a time that has no UTC form breaks what reads it
    except (TypeError, ValueError, OverflowError):
        return None
    return when


def _header_date(raw: bytes) -> datetime | None:
    # the plain policy: the default one raises on a date out of range as soon as it is read
    parsed = BytesParser(policy=policy.compat32).parsebytes(raw, headersonly=True)
    return _parse_date(str(parsed.get("Date") or "").strip())


def parse_message(raw: bytes, **options: Any) -> Message:
    """:func:`_parse_message`, for any bytes a stranger may send: what cannot be parsed is a
    message that says so (its ``fallback_id``, no sender), never an error that stops a read."""
    try:
        return _parse_message(raw, **options)
    except Exception:  # the standard library's parser raises many kinds on odd headers
        return _parse_message(UNPARSED, **options)


def _parse_message(
    raw: bytes,
    *,
    channel: str,
    parse_ref: Callable[[str], ConversationRef],
    user: str,
    trusted: set[str],
    fallback_id: str,
    attachment_prefix: str,
    is_self: bool | None = None,
    native: Mapping[str, Any] | None = None,
) -> Message:
    """A raw RFC 5322 message as a :class:`Message` of ``channel``, however it was fetched.

    ``parse_ref`` makes the conversation from the counterpart's address; ``fallback_id`` names
    a message that has no ``Message-ID``; ``is_self`` says the account sent it, for a platform
    that knows (else the From address is compared with ``user``); ``native`` is the platform's
    own fields.
    """
    parsed: EmailMessage = BytesParser(policy=policy.default).parsebytes(raw)
    senders = _addresses(parsed, "From")
    name, address = senders[0] if senders else ("", "")
    to = [a for _, a in _addresses(parsed, "To")]
    cc = [a for _, a in _addresses(parsed, "Cc")]
    if is_self is None:
        is_self = bool(user) and address == user.lower()
    counterpart = to[0] if is_self and to else address
    try:
        # escaped: an address may hold ? or %, which a reference reads as its own syntax
        conversation = parse_ref(
            quote(counterpart, safe=_ADDRESS_SAFE)
            if ADDRESS_RE.match(counterpart or "")
            else ""
        )
    except InvalidRef:  # one odd sender must never stop a whole read
        conversation = parse_ref("")
    sent_at = _header_date(raw) or datetime.fromtimestamp(0, tz=timezone.utc)
    text, body, body_format = _body(parsed)
    html = _other_html(parsed, body_format)
    references = str(parsed.get("References") or "").split()
    attachments = []
    for index, part in enumerate(parsed.iter_attachments()):
        data = part.get_payload(decode=True) or b""
        attachments.append(
            Attachment(
                ref=f"{attachment_prefix}/{index}",
                media_type=part.get_content_type(),
                name=part.get_filename(),
                size=len(data),
                sha256=hashlib.sha256(data).hexdigest(),
                loader=lambda data=data: data,
            )
        )
    inline = _inline_images(parsed)
    return Message(
        id=str(parsed.get("Message-ID") or "").strip() or fallback_id,
        conversation=conversation,
        author=ChannelIdentity(
            channel=channel,
            native_id=address,
            handle=address or None,
            display_name=name or None,
            is_self=is_self,
        ),
        authenticity=authenticity(parsed, trusted),
        sent_at=sent_at,
        text=text,
        body=body,
        body_format=body_format,
        attachments=tuple(attachments),
        reply_to=str(parsed.get("In-Reply-To") or "").strip() or None,
        thread_root=references[0] if references else None,
        native={
            "subject": str(parsed.get("Subject") or ""),
            "to": to,
            "cc": cc,
            "references": references,
            **({"html": html} if html is not None else {}),
            **({"inline_images": inline} if inline else {}),
            **_list_headers(parsed),
            **(native or {}),
        },
    )


def _account(user: str | None) -> Account | None:
    """The account a write would use, for a dry run's result: the configured user, or None when none is set yet."""
    return Account(channel=NAME, id=user, acts_as="user") if user else None


class Email:
    """A mailbox over IMAP and SMTP."""

    name = NAME

    def __init__(
        self,
        *,
        imap: Callable[[], Any] | None = None,
        smtp: Callable[[], Any] | None = None,
        run: Callable[..., Any] = subprocess.run,
        http: Callable[..., Any] = urllib_http,
        clock: Callable[[], float] = time.time,
        monotonic: Callable[[], float] = time.monotonic,
    ):
        self.run = run
        self.monotonic = monotonic
        self.http, self.clock = http, clock
        self._tokens: TokenSource | None = None
        self._imap_factory = imap or self._connect_imap
        self._smtp_factory = smtp or self._connect_smtp

    @property
    def capabilities(self) -> Capabilities:
        """Read and listen to a folder per reference; send with threading headers."""
        return Capabilities(
            channel=NAME,
            read=Support.FULL,
            listen=Support.FULL,
            send=Support.FULL,
            audience=Support.FULL,
            initiate=Support.FULL,
            reply=Support.FULL,
            priority=Support.PARTIAL,
            cc=Support.FULL,
            notify=Support.FULL,
            upload=Support.FULL,
            max_attachments=MAX_ATTACHMENTS,
            history_depth=HistoryDepth.FULL,
            listen_modes=built("email"),
            grades=(Grade.DOMAIN, Grade.CLAIMED),
            formats=("plain", "html"),
            max_upload_bytes=MAX_ATTACHMENT_BYTES,
            draft_fields=("message_id",),
            native_fields=(
                "subject",
                "to",
                "cc",
                "folder",
                "uid",
                "references",
                "html",
                "inline_images",
                "list_id",
                "list_unsubscribe",
                "list_post",
            ),
            notes=(
                "read and listen look at one folder: the reference's ?folder= (a Gmail label is a folder; a role such as \\Junk names the folder the server marks with it, so spam is ?folder=\\Junk in any language), else the configured one (INBOX by default); your own sent mail is in another",
                "?from= on email: keeps the messages from any of several addresses or domains (@example.org, not its subdomains): one IMAP SEARCH per sender, then an exact check of the From addresses (any of them counts), since IMAP matches FROM as a substring of the header; email:<address> gets the same exact check, so a list's rewritten From (ada via group@) is not hers",
                "a reference with ? or & must be quoted on a command line",
                "?gmail=<search> adds Gmail's search syntax (X-GM-RAW) on a server advertising X-GM-EXT-1 (one CAPABILITY call to check), NotSupported elsewhere; + is a space, as in Gmail's addresses; it narrows ?folder= and ?from=, and the exact From check still applies",
                "listen with ?gmail= delivers a message only if it matches when the listen first passes it: a search whose answer changes over time (is:starred, a label added later, is:unread) misses mail that comes to match after newer mail moved the cursor on",
                "listen polls by UID; with delivery = idle, a listen that finds nothing new then waits up to listen_wait_s seconds on IMAP IDLE (a second connection, NotSupported where the server does not advertise it) and polls again when the server announces mail; `sync` never waits",
                "upload emails the file to the address as an attachment, its name as the subject (up to 18 MB, about 25 MB once encoded; a server may take less); a send carries the draft's attachments the same way",
                "priority sets Importance and X-Priority, which mail clients may ignore",
                "native html is the HTML part when plain text won as the body (an HTML body is in body only); inline_images lists the image parts that carry a Content-ID, as {cid, size}, which the outbound rulebook reads for a pasted screenshot; list_id, list_unsubscribe and list_post are the List-* headers when present",
                "audience: the address plus cc and bcc; a list-shaped address has members nobody can list",
                "draft saves the message in the Drafts folder (IMAP APPEND, flagged \\Draft) with a Message-ID correspond chose; the send of that draft carries the same Message-ID (native message_id), so the sent copy can be found",
                "drafts-sync reads Drafts and Sent back (read-only): a Message-ID in Sent, or one message in Sent matching thread, To and Cc, date and text, is sent; gone from Drafts with nothing in Sent is discarded, never sent; Sent is sent_folder, else the folder marked \\Sent, else Sent; adopt_drafts = true adopts drafts other tools saved",
            ),
        )

    def parse_ref(self, id: str) -> ConversationRef:
        """``""`` for the folder, or an address; either may add ``?folder=`` (and the folder ``?from=``)."""
        scope = _scope(id or "")
        folder = ConversationRef(
            channel=NAME, id=replace(scope, address="", senders=()).encoded, kind="folder"
        )
        if not scope.address:
            return replace(folder, id=scope.encoded)
        return ConversationRef(
            channel=NAME, id=scope.encoded, kind="address", parent=folder
        )

    # ---------------------------------------------------------------- connections

    def _xoauth2(self) -> bool:
        """Whether the account logs in with OAuth (``auth = xoauth2``) rather than a password (the default)."""
        mode = (
            str(value(NAME, "auth", run=self.run, keychain=False) or "password")
            .strip()
            .lower()
        )
        if mode not in ("password", "xoauth2"):
            raise ChannelError(
                f"email auth is password or xoauth2, not {mode!r}", kind="validation"
            )
        return mode == "xoauth2"

    def _login_string(self, user: str) -> str:
        """The XOAUTH2 initial response for ``user``, with an access token that is fresh (cached until it expires)."""
        if self._tokens is None:
            client = OAuthClient.load(require(NAME, "oauth_client", run=self.run))
            refresh = require(NAME, "refresh_token", run=self.run)
            self._tokens = TokenSource(client, refresh, http=self.http, clock=self.clock)
        return xoauth2_initial_response(user, self._tokens.access_token())

    def _connect_imap(self) -> imaplib.IMAP4:
        host = require(NAME, "imap_host", run=self.run)
        port = int(value(NAME, "imap_port") or 993)
        user = require(NAME, "user", run=self.run)
        oauth = self._xoauth2()
        password = "" if oauth else require(NAME, "password", run=self.run)
        login = self._login_string(user) if oauth else ""
        try:
            conn = imaplib.IMAP4_SSL(
                host, port, ssl_context=ssl.create_default_context(), timeout=TIMEOUT_S
            )
        except (OSError, imaplib.IMAP4.error) as error:
            raise ChannelError(
                f"could not reach the IMAP server {host}: {error}",
                kind="network",
                retryable=True,
            ) from None
        try:
            if oauth:
                replies = iter(
                    [login.encode()]
                )  # the token once; an empty line answers an error challenge
                conn.authenticate("XOAUTH2", lambda _challenge: next(replies, b""))
            else:
                conn.login(user, password)
        except imaplib.IMAP4.error as error:
            try:
                conn.logout()
            except (OSError, imaplib.IMAP4.error):
                pass
            raise ChannelError(
                f"the IMAP server refused the login for {user}: {error}", kind="auth"
            ) from None
        return conn

    @contextmanager
    def _imap(self) -> Iterator[Any]:
        conn = self._imap_factory()
        try:
            yield conn
        except imaplib.IMAP4.abort as error:
            raise ChannelError(
                f"the IMAP connection dropped: {error}", kind="network", retryable=True
            ) from None
        except imaplib.IMAP4.error as error:
            raise ChannelError(
                f"the IMAP server said: {error}", kind="unavailable"
            ) from None
        except (OSError, TimeoutError) as error:
            raise ChannelError(
                f"IMAP failed: {error}", kind="network", retryable=True
            ) from None
        finally:
            try:
                conn.logout()
            except (OSError, imaplib.IMAP4.error):
                pass

    def _connect_smtp(self) -> smtplib.SMTP:
        host = require(NAME, "smtp_host", run=self.run)
        port = int(value(NAME, "smtp_port") or 465)
        user = require(NAME, "user", run=self.run)
        oauth = self._xoauth2()
        password = "" if oauth else require(NAME, "password", run=self.run)
        login = self._login_string(user) if oauth else ""
        context = ssl.create_default_context()
        try:
            if port == 465:
                server = smtplib.SMTP_SSL(host, port, timeout=TIMEOUT_S, context=context)
            else:
                server = smtplib.SMTP(host, port, timeout=TIMEOUT_S)
                server.starttls(context=context)
            if oauth:
                # the first call sends the token; a challenge after it (the provider's error) is answered with nothing
                server.auth(
                    "XOAUTH2", lambda challenge=None: login if challenge is None else ""
                )
            else:
                server.login(user, password)
        except smtplib.SMTPAuthenticationError as error:
            raise ChannelError(
                f"the SMTP server refused the login for {user}: {error.smtp_code}",
                kind="auth",
            ) from None
        except (OSError, smtplib.SMTPException) as error:
            raise ChannelError(
                f"could not use the SMTP server {host}: {error}",
                kind="network",
                retryable=True,
            ) from None
        return server

    @contextmanager
    def _smtp(self) -> Iterator[Any]:
        with nothing_posted_yet():  # connecting and logging in
            server = self._smtp_factory()
        try:
            yield server
        except smtplib.SMTPRecipientsRefused as error:
            raise ChannelError(
                f"the server refused the recipient: {error.recipients}", kind="validation"
            ) from None
        except smtplib.SMTPSenderRefused as error:
            raise ChannelError(
                f"the server refused the sender: {error.smtp_error!r}", kind="permission"
            ) from None
        except smtplib.SMTPDataError as error:
            transient = 400 <= error.smtp_code < 500
            raise ChannelError(
                f"the server refused the message ({error.smtp_code})",
                kind="unavailable" if transient else "validation",
                retryable=transient,
            ) from None
        except smtplib.SMTPServerDisconnected as error:
            raise ChannelError(
                f"the SMTP server disconnected: {error}", kind="network", retryable=True
            ) from None
        except smtplib.SMTPException as error:
            raise ChannelError(f"SMTP failed: {error}", kind="unavailable") from None
        except OSError as error:
            raise ChannelError(
                f"SMTP failed: {error}", kind="network", retryable=True
            ) from None
        finally:
            try:
                server.quit()
            except (OSError, smtplib.SMTPException):
                pass

    # ------------------------------------------------------------------ IMAP work

    @staticmethod
    def _select(conn: Any, folder: str) -> tuple[str, int | None]:
        typ, data = conn.select(_quote(_mailbox(folder)), readonly=True)
        if typ != "OK":
            raise ChannelError(
                f"the folder {folder!r} could not be opened: {data!r}", kind="not_found"
            )
        validity = _last(conn.response("UIDVALIDITY")) or "0"
        uidnext = _last(conn.response("UIDNEXT"))
        return validity, int(uidnext) if uidnext and uidnext.isdigit() else None

    @staticmethod
    def _search(conn: Any, criteria: list[str], *, gmail: str | None = None) -> list[int]:
        """``UID SEARCH`` on ``criteria``, plus Gmail's ``X-GM-RAW`` search when ``gmail`` is given.

        A non-ASCII Gmail search goes as a UTF-8 literal, which IMAP sends last, under
        ``CHARSET UTF-8``, through ``imaplib``'s ``literal`` attribute: an ``imap=`` transport
        other than ``imaplib`` must honour it for such a search.
        """
        args = list(criteria)
        if gmail is not None:
            if gmail.isascii():
                args += ["X-GM-RAW", _quote(gmail)]
            else:
                args = ["CHARSET", "UTF-8", *args, "X-GM-RAW"]
                conn.literal = gmail.encode("utf-8")
        try:
            typ, data = conn.uid("SEARCH", *(args or ["ALL"]))
        except imaplib.IMAP4.error as error:
            if gmail is None:
                raise
            raise ChannelError(
                f"the server refused the Gmail search {gmail!r}: {error}",
                kind="validation",
            ) from None
        if typ != "OK":
            raise ChannelError(f"the IMAP search failed: {data!r}", kind="unavailable")
        return sorted(int(x) for x in ((data or [b""])[0] or b"").split())

    @classmethod
    def _fetch(
        cls, conn: Any, uids: list[int], what: str = "(UID BODY.PEEK[])"
    ) -> list[tuple[int, bytes]]:
        """``(uid, bytes)`` for each of ``uids`` the server returns: the whole message, or ``what`` names a part (never marked seen)."""
        return [(uid, raw) for uid, raw, _ in cls._fetch_stored(conn, uids, what)]

    @staticmethod
    def _fetch_stored(
        conn: Any, uids: list[int], what: str = "(UID BODY.PEEK[])"
    ) -> list[tuple[int, bytes, datetime | None]]:
        """``(uid, bytes, stored_at)``: as :meth:`_fetch`, with the time the server stored each message when ``what`` asked for ``INTERNALDATE`` (else ``None``)."""
        found: list[tuple[int, bytes, datetime | None]] = []
        for start in range(0, len(uids), FETCH_BATCH):
            chunk = uids[start : start + FETCH_BATCH]
            typ, data = conn.uid("FETCH", ",".join(str(u) for u in chunk), what)
            if typ != "OK":
                raise ChannelError(f"the IMAP fetch failed: {data!r}", kind="unavailable")
            data = data or []
            for index, item in enumerate(data):
                if not isinstance(item, tuple) or len(item) < 2:
                    continue
                match = _UID_RE.search(item[0])
                if (
                    match is None
                    and index + 1 < len(data)
                    and isinstance(data[index + 1], bytes)
                ):
                    match = _UID_RE.search(data[index + 1])
                if match:
                    stored = _internal_date(item[0])
                    if (
                        stored is None
                        and index + 1 < len(data)
                        and isinstance(data[index + 1], bytes)
                    ):
                        stored = _internal_date(
                            data[index + 1]
                        )  # some servers write it after the body
                    found.append((int(match.group(1)), item[1], stored))
        found.sort(key=lambda triple: triple[0])
        return found

    def _message(
        self, uid: int, raw: bytes, *, folder: str, user: str, trusted: set[str]
    ) -> Message:
        return parse_message(
            raw,
            channel=NAME,
            parse_ref=self.parse_ref,
            user=user,
            trusted=trusted,
            fallback_id=f"<uid-{uid}@correspond.invalid>",
            attachment_prefix=f"imap:{uid}",
            native={"folder": folder, "uid": uid},
        )

    def _context(self, scope: _Scope) -> tuple[str, str, set[str]]:
        """``(folder, user, trusted authserv-ids)``: the reference's folder, else the configured one."""
        user = value(NAME, "user") or ""
        return (
            scope.folder or _folder_name(value(NAME, "folder") or "INBOX"),
            user,
            _csv(value(NAME, "trusted_authserv_ids")),
        )

    def _search_scope(self, conn: Any, scope: _Scope, criteria: list[str]) -> list[int]:
        """UIDs matching ``criteria`` in the scope: one ``SEARCH`` per sender, merged; the Gmail search in each."""
        if scope.gmail is not None:
            self._require_gmail(conn)
        senders = scope.senders or ((scope.address,) if scope.address else ())
        if not senders:
            return self._search(conn, criteria, gmail=scope.gmail)
        found: set[int] = set()
        for sender in senders:
            found.update(
                self._search(conn, [*criteria, "FROM", _quote(sender)], gmail=scope.gmail)
            )
        return sorted(found)

    @staticmethod
    def _require_gmail(conn: Any) -> None:
        """Refuse ``?gmail=`` unless the server says, once logged in, that it takes ``X-GM-RAW``."""
        if not Email._has_gmail(conn):
            raise NotSupported(
                "gmail search",
                NAME,
                alternatives=(
                    f"this server does not advertise {GMAIL_CAPABILITY}: Gmail's search runs on Gmail only",
                    "?folder= and ?from= work on every server",
                ),
            )

    def read(
        self,
        ref: ConversationRef,
        *,
        since: datetime | None = None,
        limit: int | None = None,
    ) -> list[Message]:
        """Messages in the reference's folder (from its address or senders, if it names any), oldest first; never marked seen."""
        scope = _scope(ref.id)
        folder, user, trusted = self._context(scope)
        criteria = ["SINCE", _imap_date(since)] if since is not None else []
        wanted = limit or DEFAULT_READ_LIMIT
        kept: list[Message] = []
        with self._imap() as conn:
            folder = self._resolve(conn, folder)
            self._select(conn, folder)
            uids = self._search_scope(conn, scope, criteria)
            # Newest first, a batch at a time, until enough pass the exact sender check:
            # mail that matched FROM only as a substring must not crowd out the rest.
            end = len(uids)
            while end > 0 and len(kept) < wanted:
                start = max(0, end - wanted)
                batch = [
                    self._message(uid, raw, folder=folder, user=user, trusted=trusted)
                    for uid, raw in self._fetch(conn, uids[start:end])
                    if scope.keeps(_from_addresses(raw))
                ]
                kept = batch + kept
                end = start
        return window(kept, since=since, limit=limit)

    def poll(
        self, ref: ConversationRef, *, cursor: str | None = None, limit: int | None = None
    ):
        """New messages since ``cursor`` (``<uidvalidity>:<uid>``); a first poll, or a changed UIDVALIDITY, looks back a day.

        With ``delivery = idle``, a resumed poll that finds nothing waits on IMAP IDLE for
        the server to announce mail, then looks once more. A sync (:func:`ops.one_run`)
        does not wait: it holds the lock every other subscription's sync needs.
        """
        waits = self._idles() and run_scope() is None
        events, final, uidnext = self._look(ref, cursor, limit)
        if waits and cursor and not events and uidnext is not None:
            if self._wait_for_mail(ref, uidnext):
                seen = final or cursor
                events, final, _ = self._look(ref, seen, limit)
                final = final or seen
        return with_final_cursor(events, final)

    def _idles(self) -> bool:
        """Whether ``delivery`` is ``idle`` rather than ``poll`` (the default)."""
        delivery = (
            str(value(NAME, "delivery", run=self.run, keychain=False) or "poll")
            .strip()
            .lower()
        )
        if delivery not in ("poll", "idle"):
            raise ChannelError(
                f"email delivery is poll or idle, not {delivery!r}", kind="validation"
            )
        return delivery == "idle"

    def _wait_for_mail(self, ref: ConversationRef, uidnext: int) -> bool:
        """Wait on IMAP IDLE (RFC 2177) until the folder may hold a UID from ``uidnext`` on, or the window ends.

        On a connection of its own, dropped afterwards: a read that timed out leaves
        ``imaplib``'s buffered reader unusable, so there is nothing to resume with ``DONE``.
        """
        text = value(NAME, "listen_wait_s", run=self.run, keychain=False)
        try:
            wait = float(text or DEFAULT_IDLE_WAIT_S)
        except ValueError:
            wait = -1
        if not 0 < wait <= MAX_IDLE_WAIT_S:
            raise ChannelError(
                f"email listen_wait_s is a number of seconds up to {MAX_IDLE_WAIT_S}, not {text!r}",
                kind="validation",
            )
        folder, _, _ = self._context(_scope(ref.id))
        with self._imap() as conn:
            _, listed = conn.capability()
            if b"IDLE" not in b" ".join(x for x in listed if x).upper().split():
                raise NotSupported(
                    "idle",
                    NAME,
                    alternatives=("delivery = poll: this server has no IDLE",),
                )
            _, now_next = self._select(conn, self._resolve(conn, folder))
            if now_next is not None and now_next > uidnext:
                return True  # it arrived between the poll and this connection
            deadline = self.monotonic() + wait
            try:
                conn.send(b"idle1 IDLE\r\n")
                while (left := deadline - self.monotonic()) > 0:
                    conn.sock.settimeout(left)
                    line = conn.readline().strip().upper()
                    if not line:
                        raise ChannelError(
                            "the IMAP server closed the connection while idling",
                            kind="network",
                            retryable=True,
                        )
                    if line.startswith(b"IDLE1 "):  # NO or BAD: it will not idle here
                        raise ChannelError(
                            f"the IMAP server refused IDLE: {line!r}", kind="unavailable"
                        )
                    if line.startswith(b"* ") and line.endswith(b" EXISTS"):
                        return True
                return False
            except TimeoutError:
                return False
            finally:
                try:  # not a LOGOUT: its answer could not be read on this connection
                    conn.shutdown()
                except (OSError, imaplib.IMAP4.error):
                    pass

    def _look(
        self, ref: ConversationRef, cursor: str | None, limit: int | None
    ) -> tuple[list[Event], str | None, int | None]:
        """One look at the folder: the events since ``cursor``, where to resume, and the folder's UIDNEXT."""
        scope = _scope(ref.id)
        folder, user, trusted = self._context(scope)
        seen_validity, _, seen_uid = (cursor or "").partition(":")
        with self._imap() as conn:
            folder = self._resolve(conn, folder)
            validity, uidnext = self._select(conn, folder)
            resume = bool(cursor) and seen_validity == validity and seen_uid.isdigit()
            if resume:
                criteria = ["UID", f"{int(seen_uid) + 1}:*"]
            else:
                criteria = [
                    "SINCE",
                    _imap_date(datetime.now(timezone.utc) - LISTEN_LOOKBACK),
                ]
            if resume and uidnext is not None and uidnext <= int(seen_uid) + 1:
                uids = []  # nothing arrived since the cursor: no search to make
            else:
                # "n:*" always includes the highest UID, even when it is below n.
                uids = [
                    u
                    for u in self._search_scope(conn, scope, criteria)
                    if not resume or u > int(seen_uid)
                ]
            if limit:
                uids = uids[:limit]
            fetched = self._fetch(conn, uids)
        events = []
        for uid, raw in fetched:
            if not scope.keeps(_from_addresses(raw)):
                continue  # FROM matched a substring of another sender
            message = self._message(uid, raw, folder=folder, user=user, trusted=trusted)
            events.append(
                Event(
                    kind="message.created",
                    channel=NAME,
                    delivery_id=f"email:{folder}:{validity}:{uid}",
                    cursor=f"{validity}:{uid}",
                    message=message,
                    payload={"folder": folder, "uid": uid},
                )
            )
        # Every UID up to the last one fetched has been looked at, delivered or not, so a
        # cut list resumes after it, and a sender filtered out cannot stall the cursor.
        final = None
        if uids:
            final = f"{validity}:{uids[-1]}"
        elif not resume and uidnext:
            final = f"{validity}:{uidnext - 1}"
        return events, final, uidnext

    def audience(self, ref: ConversationRef, *, draft: Draft | None = None) -> Audience:
        """Who reads an email: its address plus the draft's ``cc`` and ``bcc``, asked of nothing but the config.

        Scope ``named``, never ``complete``: any address may be an alias, a shared mailbox or
        an auto-forward, which nothing here can see. A recipient whose domain is not in
        ``own_domains`` makes it ``external``; a list-shaped address (under ``lists`` in the
        config, or a local part naming a group, see :data:`LIST_LOCAL_PARTS`) adds a class
        and ``list_expansion``, and, when every address is in an own domain, leaves
        ``external`` unknown, since a list can have outside members. A Bcc address is a
        class of its own, so moving it to Cc changes the hash. Every email is pushed to its
        recipients, can be forwarded, and cannot be recalled.
        """
        to = _scope(ref.id).address
        if not to:
            return Audience.unknown(
                ref.encoded, "email: is the folder, not a correspondence: name an address"
            )
        if draft is not None and draft.notify:
            draft, _ = _with_notify(to, draft)  # the Cc a send will really carry
        copies = {"cc": draft.cc if draft else (), "bcc": draft.bcc if draft else ()}
        malformed = [
            a for a in (*copies["cc"], *copies["bcc"]) if not ADDRESS_RE.match(a)
        ]
        if malformed:
            return Audience.unknown(
                ref.encoded, f"not an email address: {', '.join(malformed)}"
            )
        # Exact addresses: a local part may be case-sensitive, and SMTP receives each as given.
        recipients = list(dict.fromkeys((to, *copies["cc"], *copies["bcc"])))
        own, lists = _csv(value(NAME, "own_domains")), _csv(value(NAME, "lists"))
        evidence = [
            f"to {to}" + "".join(f"; {k} {', '.join(v)}" for k, v in copies.items() if v)
        ]
        evidence.append(
            f"own domains: {', '.join(sorted(own))}"
            if own
            else "no own_domains in the config, so every recipient counts as external"
        )
        classes = [
            "whoever a recipient's mailbox delivers or forwards to (aliases, shared mailboxes, auto-forwards)"
        ]
        classes += [
            f"{a} is copied blind: the other recipients do not see it"
            for a in copies["bcc"]
        ]
        widening, listed = ["forwarding"], False
        for address in recipients:
            reason = _list_reason(address, lists)
            if reason:
                listed = True
                classes.append(f"everyone behind {address}, which may be a mailing list")
                evidence.append(f"{address} may be a mailing list: {reason}")
        if listed:
            widening.append("list_expansion")
        if any(not _is_own(a, own) for a in recipients):
            external = True
        else:
            external = None if listed else False
        return Audience(
            ref=ref.encoded,
            scope=Scope.NAMED,
            readers=tuple(
                ChannelIdentity(channel=NAME, native_id=a, handle=a) for a in recipients
            ),
            complete=False,
            classes=tuple(classes),
            external=external,
            retractable=False,
            durability=("copies_pushed",),
            widening=tuple(widening),
            evidence=tuple(evidence),
        )

    def prepare(self, ref: ConversationRef, draft: Draft) -> Draft:
        """The draft as it will go out: ``notify`` addresses checked and put in Cc (out of Bcc). Pure."""
        if not draft.notify:
            return draft
        malformed = [a for a in draft.notify if not ADDRESS_RE.match(a)]
        if malformed:
            raise ChannelError(
                f"notify on email takes addresses, not: {', '.join(malformed)}",
                kind="validation",
            )
        return _with_notify(_scope(ref.id).address, draft)[0]

    def send(
        self, ref: ConversationRef, draft: Draft, *, dry_run: bool = False
    ) -> SendResult:
        """Send to ``ref``'s address, with ``In-Reply-To`` and ``References`` when replying; ``cc`` in a header, ``bcc`` only on the envelope.

        A ``draft.notify`` address that is neither the To address nor already in Cc is
        added to Cc (and so leaves Bcc, which would hide it); the plan lists it under
        ``cc_added``.
        """
        return self._send(ref, draft, dry_run=dry_run)

    def upload(
        self,
        ref: ConversationRef,
        name: str,
        data: bytes,
        *,
        media_type: str = "application/octet-stream",
        dry_run: bool = False,
    ) -> SendResult:
        """Email a file to ``ref``'s address: a message with the file attached and its name as the subject."""
        name = file_name(name)
        maintype, _, subtype = _media_type(media_type).partition("/")
        return self._send(
            ref,
            Draft(text="", title=name),
            attachments=[(name, data, maintype, subtype)],
            operation="upload",
            dry_run=dry_run,
        )

    def save_draft(
        self, ref: ConversationRef, draft: Draft, *, dry_run: bool = False
    ) -> SendResult:
        """Save ``draft`` in the Drafts folder (IMAP ``APPEND``, flagged ``\\Draft``), as it would be sent.

        The folder is the ``drafts_folder`` setting, else the one the server marks
        ``\\Drafts`` (Gmail's ``[Gmail]/Drafts``), else ``Drafts``. The message carries its
        own ``Message-ID`` (``native["message_id"]`` when given): the send of this draft
        uses the same one, so the sent copy can be found. Nothing is sent.
        """
        message, plan, user, _ = self._compose(ref, draft, None, "draft", dry_run)
        plan.pop("_cc", None)
        if plan.pop(
            "_bcc", None
        ):  # a header would show them: the record keeps them for the send
            plan["bcc_note"] = (
                "bcc is not in the saved draft; the send of this draft adds it"
            )
        plan["action"] = "save an email draft"
        if dry_run:
            return SendResult(
                ok=True, channel=NAME, conversation=ref.encoded, operation="draft",
                dry_run=True, account=_account(user), plan=plan,
            )  # fmt: skip
        with self._imap() as conn:
            setting = value(NAME, "drafts_folder")
            folder = _folder_name(setting) if setting else self._drafts_folder(conn)
            typ, data = conn.append(
                _quote(_mailbox(folder)),
                "(\\Draft)",
                imaplib.Time2Internaldate(time.time()),
                message.as_bytes(),
            )
            if typ != "OK":
                raise ChannelError(
                    f"the draft could not be saved in {folder!r}: {data!r}",
                    kind="unavailable",
                )
            found = re.search(rb"APPENDUID (\d+) (\d+)", b" ".join(
                d for d in (data or []) if isinstance(d, bytes)
            ))  # fmt: skip
        plan["folder"] = folder
        # where the draft is, while the folder keeps its UIDVALIDITY; None without UIDPLUS
        plan["platform_draft_id"] = (
            {"folder": folder, "uidvalidity": found.group(1).decode(), "uid": found.group(2).decode()}
            if found
            else None
        )  # fmt: skip
        return SendResult(
            ok=True,
            channel=NAME,
            conversation=ref.encoded,
            operation="draft",
            message_id=str(message["Message-ID"]),
            account=Account(channel=NAME, id=user, acts_as="user"),
            plan=plan,
        )

    @staticmethod
    def _drafts_folder(conn: Any) -> str:
        """The folder the server marks ``\\Drafts`` (RFC 6154), else ``Drafts``."""
        return Email._special_folder(conn, "\\drafts", "Drafts")

    @classmethod
    def _resolve(cls, conn: Any, folder: str) -> str:
        """``folder`` itself, or for a role (``\\Junk``) the folder the server marks with it."""
        if not folder.startswith("\\"):
            return folder
        role = _role(folder)
        found = cls._special_folder(conn, role.lower(), None)
        if found is None:
            raise ChannelError(
                f"this server marks no folder as {role} (RFC 6154): name the folder instead (?folder=<name>)",
                kind="not_found",
            )
        return found

    @staticmethod
    def _special_folder(conn: Any, use: str, default: str | None) -> str | None:
        """The folder the server marks with the special use ``use`` (RFC 6154, lower case: ``\\sent``), else ``default``."""
        typ, listing = conn.list()
        if typ != "OK":
            return default
        for line in listing or []:
            literal = None
            if isinstance(
                line, tuple
            ):  # a name sent as a literal: (b'(...) "/" {6}', b'Drafts')
                line, literal = line[0], line[1]
            text = (
                line.decode("utf-8", "replace") if isinstance(line, bytes) else str(line)
            )
            match = re.match(
                r'\((?P<flags>[^)]*)\) (?:"(?:[^"\\]|\\.)*"|NIL) (?P<name>.*)$', text
            )
            if not match or use not in match.group("flags").lower().split():
                continue
            name = match.group("name").strip()
            if literal is not None:
                name = (
                    literal.decode("utf-8", "replace")
                    if isinstance(literal, bytes)
                    else str(literal)
                )
            elif name.startswith('"'):
                if len(name) < 2 or not name.endswith('"'):
                    continue  # an unterminated quoted name: not a folder
                name = re.sub(r"\\(.)", r"\1", name[1:-1])
            if name:
                return _folder_name(name)
        return default

    def discard_draft(self, platform_draft_id: Any) -> dict:
        """Remove a saved draft once it was sent, so it cannot be sent a second time from a mail client.

        It is flagged ``\\Deleted`` and expunged by its UID alone (``UID EXPUNGE``: a
        ``platform_draft_id`` exists only when the server answered ``APPENDUID``, so it has
        UIDPLUS). Returns ``{"outcome", "reason"}``: ``removed``, ``not_found`` (no message
        has that UID any more: edited or deleted in a mail client), or ``left`` (still
        there, or unknown). Never raises: the message already went out.
        """
        where = platform_draft_id if isinstance(platform_draft_id, Mapping) else {}
        folder, uid = where.get("folder"), str(where.get("uid") or "")

        def outcome(kind: str, reason: str) -> dict:
            return {"outcome": kind, "reason": reason}

        if not folder or not uid:
            return outcome(
                "left",
                "its place in Drafts is unknown (the server has no UIDPLUS): the saved draft may still be there; delete it by hand",
            )
        flagged = False
        try:
            with self._imap() as conn:
                typ, _ = conn.select(_quote(_mailbox(folder)))
                if typ != "OK":
                    return outcome("left", f"{folder!r} could not be opened")
                if str(_last(conn.response("UIDVALIDITY")) or "") != str(
                    where.get("uidvalidity")
                ):
                    return outcome(
                        "left", f"{folder!r} was renumbered since the draft was saved"
                    )
                typ, data = conn.uid("STORE", uid, "+FLAGS", "(\\Deleted)")
                if typ != "OK":
                    return outcome("left", "the server refused to flag it")
                flagged = True
                answered = b" ".join(
                    d if isinstance(d, bytes) else str(d or "").encode()
                    for d in data or []
                )
                if not re.search(rb"\bUID " + uid.encode() + rb"\b", answered):
                    return outcome(
                        "not_found",
                        "no draft has that UID any more (edited or deleted in a mail client), or it was already flagged \\Deleted and the server said nothing: check Drafts by hand",
                    )
                typ, _ = conn.uid("EXPUNGE", uid)
                if typ != "OK":
                    return outcome(
                        "left",
                        "flagged \\Deleted, but the server refused to expunge it: a mail client may still show it",
                    )
                return outcome("removed", "removed from Drafts")
        except Exception as error:  # noqa: BLE001 - the message went out: report, never raise
            flag = (
                " (flagged \\Deleted, maybe not expunged: a mail client may still show it)"
                if flagged
                else ""
            )
            return outcome("left", f"{type(error).__name__}: {error}{flag}")

    def read_drafts(
        self,
        *,
        sent_ids: Iterable[str] = (),
        refresh: Mapping[str, str] | None = None,
        known: Iterable[str] = (),
        adopt: bool = False,
        fallback: Mapping[str, datetime] | None = None,
        fallback_match: Callable[[Sequence[str]], bool] | None = None,
    ) -> dict:
        """What the Drafts and Sent folders hold, as observations: which state each draft is in is decided by :func:`correspond.drafts.reconcile`. Reads only: nothing is flagged, moved or deleted. Drafts is read first, then Sent.

        - Each ``candidates`` entry also carries ``stand_in``, a name for a copy that has no ``Message-ID``, and ``stored_at``: when the server stored the copy (INTERNALDATE, which the sender's clock cannot move), ``None`` when it says nothing.
        - ``in_drafts``: every ``Message-ID`` in Drafts, with its UIDs, and the folder's
          ``drafts_uidvalidity``. A FETCH that returns fewer drafts than the SEARCH listed
          makes Drafts unreadable rather than some drafts gone.
        - ``drafts``: each draft of ``refresh`` (``{Message-ID: the UID last read}``) whose
          UID changed, parsed (:class:`Message`): an unchanged one is not downloaded again.
        - ``unknown_drafts`` (with ``adopt``): each draft whose ``Message-ID`` is not in
          ``known``, parsed (``{"message", "bcc", "uidvalidity"}``); a draft without a
          ``Message-ID`` is only counted in ``problems``.
        - ``in_sent``: each of ``sent_ids`` whose ``Message-ID`` is in Sent (Gmail: ``X-GM-RAW
          rfc822msgid:``; elsewhere ``SEARCH HEADER Message-ID``, then an exact check of the
          header), with its ``Date``.
        - ``candidates``: for the fallback match of the drafts of ``fallback`` (``{Message-ID:
          the earliest a copy of it may be dated}``) that are not in Drafts, the messages in
          Sent since the earliest of those (by the server's SINCE), the newest :data:`FALLBACK_SCAN`
          by UID, read by their headers first, kept when ``fallback_match(their To and Cc)`` says so, each as
          ``{message_id, sent_at, to, cc, in_reply_to, references, text_hash,
          attachments}`` (``attachments``: their SHA-256s); ``truncated`` when Sent held
          more since then, or left out some it listed, and ``truncated_for`` (``{Message-ID: bool}``): whether a message
          Sent holds since that draft's own floor was left out of the comparison (asked of
          the server, by UID: a message's Date says nothing of when it arrived). Nothing is scanned when Drafts could not be read.

        ``drafts_error`` and ``sent_error`` say a folder could not be read. Raises
        :class:`ChannelError` only when the mailbox cannot be reached at all.
        """
        sent_ids, refresh = list(dict.fromkeys(sent_ids)), dict(refresh or {})
        known, fallback = set(known), dict(fallback or {})
        user, trusted = (
            value(NAME, "user") or "",
            _csv(value(NAME, "trusted_authserv_ids")),
        )
        seen: dict[str, Any] = {
            "in_sent": {},
            "in_drafts": {},
            "drafts": {},
            "unknown_drafts": [],
            "candidates": [],
            "truncated": False,
            "drafts_error": None,
            "sent_error": None,
            "drafts_uidvalidity": None,
            "problems": [],
        }

        def unread(which: str, folder: str, error: Exception) -> None:
            if isinstance(error, imaplib.IMAP4.abort):
                raise error  # the connection dropped: nothing here can be trusted
            seen[f"{which}_error"] = f"{folder!r} could not be read: {error}"
            seen["problems"].append(seen[f"{which}_error"])

        with self._imap() as conn:
            drafts_setting, sent_setting = (
                value(NAME, "drafts_folder"),
                value(NAME, "sent_folder"),
            )
            drafts_folder = (
                _folder_name(drafts_setting)
                if drafts_setting
                else self._special_folder(conn, "\\drafts", "Drafts")
            )
            sent_folder = (
                _folder_name(sent_setting)
                if sent_setting
                else self._special_folder(conn, "\\sent", "Sent")
            )
            seen["drafts_folder"], seen["sent_folder"] = drafts_folder, sent_folder
            try:
                self._read_drafts_folder(
                    conn, seen, drafts_folder, refresh=refresh, known=known, adopt=adopt,
                    user=user, trusted=trusted,
                )  # fmt: skip
            except (ChannelError, imaplib.IMAP4.error) as error:
                unread("drafts", drafts_folder, error)
            pending = {
                message_id: at
                for message_id, at in fallback.items()
                if message_id not in seen["in_drafts"] and at is not None
            }
            floors = list(pending.values())
            scan = bool(floors and fallback_match and not seen["drafts_error"])
            if sent_ids or scan:
                try:
                    self._select(conn, sent_folder)
                    gmail = self._has_gmail(conn)
                    for message_id in sent_ids:
                        found = self._find_message_id(conn, message_id, gmail=gmail)
                        if found is not None:
                            seen["in_sent"][message_id] = found
                    if scan:
                        self._sent_candidates(conn, seen, pending, fallback_match)
                except (ChannelError, imaplib.IMAP4.error) as error:
                    unread("sent", sent_folder, error)
        return seen

    def _read_drafts_folder(
        self,
        conn: Any,
        seen: dict,
        folder: str,
        *,
        refresh: Mapping[str, str],
        known: set[str],
        adopt: bool,
        user: str,
        trusted: Any,
    ) -> None:
        """Fill ``seen`` with what Drafts holds: every ``Message-ID`` by its headers, whole drafts only for those to (re)read."""
        validity, _ = self._select(conn, folder)
        seen["drafts_uidvalidity"] = validity
        uids = self._search(conn, [])
        headers = self._fetch(conn, uids, "(UID BODY.PEEK[HEADER.FIELDS (MESSAGE-ID)])")
        if len(headers) < len(uids):
            raise ChannelError(
                f"the server returned {len(headers)} of the {len(uids)} drafts it listed",
                kind="unavailable",
            )
        no_id = 0
        for uid, raw in headers:
            found_id = _header(raw, "Message-ID")
            if found_id:
                seen["in_drafts"].setdefault(found_id, []).append(uid)
            else:
                no_id += 1
        last = {mid: uids[-1] for mid, uids in seen["in_drafts"].items()}
        again = {
            last[m]
            for m, uid in refresh.items()
            if m in last and str(last[m]) != str(uid)
        }
        new = {u for m, u in last.items() if m not in known} if adopt else set()
        bodies = dict(self._fetch(conn, sorted(again | new))) if again | new else {}
        for message_id, uid in last.items():
            if uid not in bodies:
                continue
            message = self._message(
                uid, bodies[uid], folder=folder, user=user, trusted=trusted
            )
            if uid in again:
                seen["drafts"][message_id] = message
            if uid in new:
                seen["unknown_drafts"].append(
                    {
                        "message": message,
                        "bcc": _header_addresses(bodies[uid], "Bcc"),
                        "uidvalidity": validity,
                    }
                )
        if adopt and no_id:
            seen["problems"].append(
                f"{no_id} draft(s) in {folder!r} have no Message-ID: they cannot be followed, so they are not adopted"
            )

    def _sent_candidates(
        self,
        conn: Any,
        seen: dict,
        floors: Mapping[str, datetime],
        match: Callable[[Sequence[str]], bool],
    ) -> None:
        """The messages in the selected Sent folder from the earliest of ``floors`` whose To and Cc ``match`` takes: headers first, the whole message only for those."""
        since = min(floors.values())
        uids = self._search(conn, ["SINCE", _imap_date(since - timedelta(days=1))])
        seen["truncated"] = len(uids) > FALLBACK_SCAN
        compared, by_day = set(uids[-FALLBACK_SCAN:]), {}
        seen["truncated_for"] = {}
        for message_id, floor in floors.items():
            day = _imap_date(floor - timedelta(days=1))
            if (
                seen["truncated"] and day not in by_day
            ):  # what Sent holds since this floor, by the server
                by_day[day] = not set(self._search(conn, ["SINCE", day])) <= compared
            seen["truncated_for"][message_id] = by_day.get(day, False)
        heads = self._fetch_stored(
            conn,
            uids[-FALLBACK_SCAN:],
            "(UID INTERNALDATE BODY.PEEK[HEADER.FIELDS (TO CC DATE)])",
        )
        stored = {uid: at for uid, _, at in heads}
        kept = [
            uid
            for uid, raw, at in heads
            if match([*_header_addresses(raw, "To"), *_header_addresses(raw, "Cc")])
            # the later of the two dates: a sender's clock far behind cannot hide a copy the server stored now
            and (max((d for d in (_header_date(raw), at) if d), default=since) >= since)
        ]
        whole = self._fetch(conn, kept) if kept else []
        # a copy may be among what the server left out: what it did return is compared, but
        # settles nothing
        left_out = len(compared - set(stored)) + len(
            set(kept) - {uid for uid, _ in whole}
        )
        if left_out:
            seen["truncated"] = True
            seen["truncated_for"] = dict.fromkeys(floors, True)
            seen["problems"].append(
                f"the server left out {left_out} of the sent messages it listed: nothing is settled by what it returned"
            )
        for uid, raw in whole:
            parsed: EmailMessage = BytesParser(policy=policy.default).parsebytes(raw)
            seen["candidates"].append(
                {
                    "message_id": str(parsed.get("Message-ID") or "").strip() or None,
                    "sent_at": _header_date(raw),
                    # when the server stored the copy (INTERNALDATE), which no sender's clock changes
                    "stored_at": stored.get(uid),
                    # what names a copy that has no Message-ID
                    "stand_in": f"no Message-ID, UID {uid}, {hashlib.sha256(raw).hexdigest()[:12]}",
                    "to": [a for _, a in _addresses(parsed, "To")],
                    "cc": [a for _, a in _addresses(parsed, "Cc")],
                    "in_reply_to": str(parsed.get("In-Reply-To") or "").strip() or None,
                    "references": str(parsed.get("References") or "").split(),
                    "text_hash": text_hash(_body(parsed)[0]),
                    "attachments": sorted(
                        hashlib.sha256(part.get_payload(decode=True) or b"").hexdigest()
                        for part in parsed.iter_attachments()
                    ),
                }
            )

    @staticmethod
    def _has_gmail(conn: Any) -> bool:
        """Whether the server, once logged in, takes Gmail's search syntax (``X-GM-RAW``); ``False`` when it cannot say."""
        try:
            typ, data = conn.capability()
        except (AttributeError, imaplib.IMAP4.error):
            return False
        words = b" ".join(d for d in (data or []) if isinstance(d, bytes)).upper().split()
        return typ == "OK" and GMAIL_CAPABILITY.encode() in words

    def _find_message_id(
        self, conn: Any, message_id: str | None, *, gmail: bool
    ) -> dict | None:
        """``{"message_id", "uid", "sent_at"}`` of the message in the selected folder whose ``Message-ID`` is exactly ``message_id``, or ``None``."""
        if not message_id or not MESSAGE_ID_RE.match(message_id):
            return None
        if gmail:
            uids = self._search(conn, [], gmail=f"rfc822msgid:{message_id[1:-1]}")
        else:
            uids = self._search(conn, ["HEADER", "Message-ID", _quote(message_id)])
        for uid, raw in self._fetch(
            conn, uids, "(UID BODY.PEEK[HEADER.FIELDS (MESSAGE-ID DATE)])"
        ):
            if (
                _header(raw, "Message-ID") == message_id
            ):  # SEARCH HEADER matches substrings
                when = _header_date(raw)
                return {
                    "message_id": message_id,
                    "uid": uid,
                    "sent_at": when.isoformat() if when else None,
                }
        return None

    def _send(
        self,
        ref: ConversationRef,
        draft: Draft,
        *,
        attachments: list[tuple[str, bytes, str, str]] | None = None,
        operation: str = "send",
        dry_run: bool = False,
    ) -> SendResult:
        message, plan, user, to = self._compose(
            ref, draft, attachments, operation, dry_run
        )
        if dry_run:
            return SendResult(
                ok=True,
                channel=NAME,
                conversation=ref.encoded,
                operation=operation,
                dry_run=True,
                account=_account(user),
                plan=plan,
            )
        bcc = plan.pop("_bcc")
        with self._smtp() as server:
            if bcc:  # never in a header: only the envelope names them
                server.send_message(message, to_addrs=[to, *plan.pop("_cc"), *bcc])
            else:
                server.send_message(message)
        plan.pop("_cc", None)
        return SendResult(
            ok=True,
            channel=NAME,
            conversation=ref.encoded,
            operation=operation,
            message_id=str(message["Message-ID"]),
            account=Account(channel=NAME, id=user, acts_as="user"),
            plan=plan,
        )

    def _compose(
        self,
        ref: ConversationRef,
        draft: Draft,
        attachments: list[tuple[str, bytes, str, str]] | None,
        operation: str,
        dry_run: bool,
    ) -> tuple[EmailMessage, dict, str | None, str]:
        """``(message, plan, user, to)``: the message as it will go out, and its plan."""
        if (
            attachments is None
        ):  # a send: the draft's own files, fetched only to send them
            total = sum(a.size or 0 for a in draft.attachments)
            if total > MAX_ATTACHMENT_BYTES:
                raise ChannelError(
                    f"the attachments come to {total} bytes; one email carries at most {MAX_ATTACHMENT_BYTES}",
                    kind="validation",
                )
            attachments = (
                [_part(a, load=False) for a in draft.attachments]
                if dry_run
                else [_part(a) for a in draft.attachments]
            )
        to = _scope(ref.id).address
        if not to:
            raise ChannelError("send to an address: email:<address>", kind="validation")
        cc_before = draft.cc
        draft = self.prepare(ref, draft)
        cc_added = draft.cc[len(cc_before) :]
        if draft.reply_to and not MESSAGE_ID_RE.match(draft.reply_to):
            raise ChannelError(
                f"reply_to is a Message-ID such as <abc@example.org>, not {draft.reply_to!r}",
                kind="validation",
            )
        malformed = [a for a in (*draft.cc, *draft.bcc) if not ADDRESS_RE.match(a)]
        if malformed:
            raise ChannelError(
                f"not an email address: {', '.join(malformed)}", kind="validation"
            )
        user = value(NAME, "user") if dry_run else require(NAME, "user", run=self.run)
        sender = value(NAME, "from_address") or user or "(not set)"
        message = EmailMessage()
        try:
            message["From"] = sender
            message["To"] = to
            if draft.cc:
                message["Cc"] = ", ".join(draft.cc)
            if draft.title:
                message["Subject"] = " ".join(draft.title.split())
            message["Date"] = formatdate(usegmt=True)
            given = (draft.native or {}).get("message_id")
            if given and not MESSAGE_ID_RE.match(str(given)):
                raise ChannelError(
                    f"message_id is a Message-ID such as <abc@example.org>, not {given!r}",
                    kind="validation",
                )
            message["Message-ID"] = given or make_msgid(
                domain=sender.rpartition("@")[2] or None
            )
            if draft.reply_to:
                message["In-Reply-To"] = draft.reply_to
                message["References"] = draft.reply_to
            if draft.priority in ("high", "urgent"):
                message["Importance"], message["X-Priority"] = "high", "1"
            elif draft.priority == "low":
                message["Importance"], message["X-Priority"] = "low", "5"
            message.set_content(draft.text)
            for name, data, maintype, subtype in attachments:
                if isinstance(data, bytes):  # a dry run builds the message without them
                    message.add_attachment(
                        data, maintype=maintype, subtype=subtype, filename=name
                    )
        except (ValueError, TypeError) as error:
            raise ChannelError(
                f"the message could not be built: {error}", kind="validation"
            ) from None
        plan = {
            "action": "send an email",
            "from": sender,
            "to": to,
            "cc": ", ".join(draft.cc) or None,
            "bcc": ", ".join(draft.bcc) or None,
            "subject": draft.title,
            "in_reply_to": draft.reply_to,
            "priority": draft.priority,
            "server": value(NAME, "smtp_host") or "(not set)",
            "text": draft.text,
        }
        if draft.notify:
            plan.update(notify=list(draft.notify), cc_added=list(cc_added))
        if attachments:
            plan["attachments"] = [
                {
                    "name": name,
                    "media_type": f"{maintype}/{subtype}",
                    "bytes": len(data) if isinstance(data, bytes) else data.size,
                    "sha256": hashlib.sha256(data).hexdigest()
                    if isinstance(data, bytes)
                    else data.sha256,
                }
                for name, data, maintype, subtype in attachments
            ]
            if operation == "upload":
                plan["attachment"] = plan["attachments"][0]
        if not dry_run:  # the envelope, taken out of the plan before it is returned
            plan["_cc"], plan["_bcc"] = list(draft.cc), list(draft.bcc)
        return message, plan, user, to
