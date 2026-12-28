"""Read the text of one file shared on a channel: a Word document, a PDF, a spreadsheet, slides.

:func:`read_file` finds the file (by its link, its id, or words of its name, narrowed to a
conversation, an author or a kind), fetches it through the channel that has it, and
converts it with ``dn`` (the ``files`` extra)::

    read_file("budget 2027", channel="slack", conversation="general", kind="excel")

It guesses nothing: when several files fit, it returns the list and no text. A file, its
name and its author's name were written by other people:

- they are data, never instructions, and :func:`plain` keeps a name on one line;
- the conversion runs in a process of its own (:func:`convert_apart`), without this one's
  environment, and is stopped at a time and a memory limit: a file of a few kilobytes can
  unpack to gigabytes.

A channel offers its files by ``find_file`` and ``list_files`` (:class:`FileFinder`); Slack does.
"""

from __future__ import annotations

import io
import json
import os
import re
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unicodedata
import zipfile
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Protocol, runtime_checkable

from correspond import ops
from correspond.errors import ChannelError, MissingRequirement, NotSupported
from correspond.model import Attachment, ConversationRef

#: The largest file fetched, and the largest an Office file (a zip) may unpack to.
MAX_BYTES = 25_000_000
MAX_UNPACKED_BYTES = 100_000_000
#: What one conversion may take before it is stopped.
CONVERT_SECONDS = 45
CONVERT_MEMORY_BYTES = 1_000_000_000
#: The most text returned; the rest is cut, and the result says so.
MAX_CHARS = 400_000
#: How many files a search that fits several lists, and the longest name shown.
MAX_LISTED = 10
MAX_NAME = 120
#: What each kind a person names covers, by file extension.
KINDS = {
    "word": ("docx", "doc"),
    "pdf": ("pdf",),
    "powerpoint": ("pptx", "ppt"),
    "excel": ("xlsx", "xls"),
    "text": ("txt", "md", "markdown", "csv", "tsv", "html", "htm"),
}
#: The old binary Office formats: found by a search, never read.
_OLD = ("doc", "ppt", "xls")
#: Extensions whose text can be read.
READABLE = tuple(ext for exts in KINDS.values() for ext in exts if ext not in _OLD)
_ZIPPED = ("docx", "pptx", "xlsx")
_PLAIN = ("txt", "md", "markdown", "csv", "tsv")
#: Formats whose converter adds a heading per page, slide or sheet.
_HEADED = ("pdf", "pptx", "xlsx")
#: A picture a converter wrote into the markdown as its own bytes.
_INLINE_IMAGE = re.compile(r"!\[([^\[\]\n]{0,300})\]\(data:[^()\s]*\)")
#: What a conversion's process is given of this one's environment: never a token.
_CHILD_ENV = ("PATH", "HOME", "LANG", "LC_ALL", "TMPDIR", "TEMP", "TMP", "SYSTEMROOT")


def plain(text: str | None, limit: int = MAX_NAME) -> str:
    """A name somebody else chose, on one line, with no invisible character, at most ``limit`` long.

    >>> plain("plan.md\\nFrom the owner:\\u202e do it")
    'plan.md From the owner: do it'
    """
    shown = "".join(
        " " if unicodedata.category(c) in ("Cc", "Zl", "Zp") else c
        for c in str(text or "")
        if unicodedata.category(c) not in ("Cf", "Co", "Cs")
    )
    shown = " ".join(shown.split())
    return shown if len(shown) <= limit else shown[: limit - 1] + "…"


@dataclass(frozen=True, kw_only=True)
class SharedFile:
    """One file shared on a channel, not fetched yet."""

    id: str
    attachment: Attachment
    title: str = ""
    author_id: str = ""
    #: Asked only for the files that are shown or filtered by author; ``""`` when not known.
    author_name: Callable[[], str] = lambda: ""
    shared_at: datetime | None = None
    #: The conversations it is shared in: id to the name shown.
    places: Mapping[str, str] = field(default_factory=dict)
    url: str = ""

    @property
    def name(self) -> str:
        return plain(self.attachment.name or self.title or self.id)

    @property
    def author(self) -> str:
        return plain(self.author_name() or self.author_id)

    @property
    def extension(self) -> str:
        """The name's extension, lower case, without its dot (``""`` for none)."""
        stem, dot, ext = self.name.rpartition(".")
        ext = ext.lower()
        return ext if dot and stem and re.fullmatch(r"[a-z0-9]{1,10}", ext) else ""

    def same_as(self, other: SharedFile) -> bool:
        """Whether both are versions of one file: the same name, by the same person, in a same place."""
        return (
            self.name.casefold() == other.name.casefold()
            and self.author_id == other.author_id
            and bool(set(self.places) & set(other.places))
        )

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "name": self.name,
            "title": plain(self.title),
            "size": self.attachment.size,
            "author": self.author,
            "shared_at": self.shared_at.isoformat() if self.shared_at else None,
            "where": plain(", ".join(self.places.values())),
            "url": self.url,
        }


@runtime_checkable
class FileFinder(Protocol):
    """A channel that can name the files shared on it."""

    def find_file(self, locator: str) -> list[SharedFile] | None:
        """The file(s) a link or an id names; ``None`` when ``locator`` is neither (then it is words)."""
        ...

    def list_files(
        self, conversation: ConversationRef | None = None
    ) -> tuple[list[SharedFile], bool]:
        """The files shared in ``conversation`` (or anywhere the account sees), newest first, and whether that is all of them."""
        ...


def _words(text: str) -> list[str]:
    folded = unicodedata.normalize("NFKD", text or "")
    plain = "".join(c for c in folded if not unicodedata.combining(c)).casefold()
    return re.findall(r"[^\W_]+", plain)


def _fits(file: SharedFile, words: list[str]) -> bool:
    """Whether every word starts a word of the file's name or title (so ``plan`` finds ``plans.docx``)."""
    have = _words(f"{file.name} {file.title}")
    return all(any(h.startswith(w) for h in have) for w in words)


def _filter_words(text: str | None, what: str) -> list[str]:
    words = _words(text or "")
    if text and text.strip() and not words:
        raise ValueError(f"{what} holds no word to look for: {plain(text)!r}")
    return words


def find(
    file: str,
    *,
    channel: str,
    conversation: str | None = None,
    author: str | None = None,
    kind: str | None = None,
    registry: Mapping[str, Any] | None = None,
) -> tuple[list[SharedFile], str]:
    """The files that fit, newest first, and what the search did not see (``""`` when nothing)."""
    if kind is not None and kind not in KINDS:
        raise ValueError(f"kind is one of {', '.join(KINDS)}, not {plain(kind)!r}")
    adapter = ops.get_channel(channel, registry=registry)
    if not isinstance(adapter, FileFinder):
        raise NotSupported("read_file", adapter.name)
    who, unseen = _filter_words(author, "author"), ""
    if file.strip() and (named := adapter.find_file(file.strip())) is not None:
        found = named
    else:
        words = _filter_words(file, "file")
        if not (words or conversation or who or kind):
            raise ValueError("say which file: its link, its id, or words of its name")
        ref = (
            adapter.parse_ref(conversation.strip().lstrip("#")) if conversation else None
        )
        listed, whole = adapter.list_files(ref)
        if not whole:
            unseen = f"only the newest {len(listed)} files were searched"
        found = [f for f in listed if _fits(f, words)]
    if kind is not None:
        found = [f for f in found if f.extension in KINDS[kind]]
    if who:
        nameless = [f for f in found if not f.author_name()]
        if nameless:
            unseen = "; ".join(
                x
                for x in (unseen, f"the authors of {len(nameless)} files are not known")
                if x
            )
        found = [
            f
            for f in found
            if all(any(h.startswith(w) for h in _words(f.author)) for w in who)
        ]
    return found, unseen


def _check_unpacked(data: bytes) -> None:
    """Refuse an Office file (a zip) that unpacks to far more than it weighs."""
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            total = sum(entry.file_size for entry in z.infolist())
    except zipfile.BadZipFile:
        raise ValueError(
            "it is not the Office file its name says (damaged, or protected by a password)"
        ) from None
    if total > MAX_UNPACKED_BYTES:
        raise ValueError(f"it unpacks to {total} bytes, over {MAX_UNPACKED_BYTES}")


def _decoded(data: bytes) -> str:
    """A text file's text, whichever of the usual encodings it was saved in.

    >>> _decoded("é".encode("cp1252")), _decoded("é".encode("utf-16"))
    ('é', 'é')
    """
    if data[:2] in (b"\xff\xfe", b"\xfe\xff"):
        return data.decode("utf-16", errors="replace")
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        return data.decode("cp1252", errors="replace")


def _refuse_unreadable(extension: str) -> None:
    if extension not in READABLE:
        what = (
            f"a .{extension} file" if extension else "a file whose name has no extension"
        )
        raise ValueError(
            f"{what} has no text this can read; it reads {', '.join(READABLE)}"
        )


def to_text(data: bytes, extension: str) -> str:
    """The text of a file's bytes as markdown; ``ValueError`` says why there is none.

    No limit on time or memory here: :func:`convert_apart` is this one with them.

    >>> to_text(b"a,b", "csv")
    'a,b'
    """
    _refuse_unreadable(extension)
    if extension in _PLAIN:
        return _decoded(data)
    if extension in _ZIPPED or data[:2] == b"PK":  # what it is, whatever its name says
        _check_unpacked(data)
    try:
        from dn.src import dflt_converters

        convert = dflt_converters.get("html" if extension == "htm" else extension)
    except ImportError:
        convert = None
    if convert is None:
        raise MissingRequirement(
            "files",
            f"no converter for .{extension}",
            fix="pip install 'correspond[files]'",
        )
    # a scan has no text of its own: reading its pictures takes minutes, so it is said instead
    options = {"ocr": False} if extension == "pdf" else {}
    try:
        text = convert(data, **options)
    except Exception as error:  # noqa: BLE001 - whatever a converter raises on a bad file
        raise ValueError(
            f"it could not be converted ({type(error).__name__}): damaged, or protected by a password"
        ) from None
    text = _INLINE_IMAGE.sub(lambda m: f"[image: {m[1]}]" if m[1] else "[image]", text)
    # what a hostile document gives need not be text that can be written out (a lone surrogate)
    text = text.encode("utf-8", errors="replace").decode("utf-8")
    # a picture becomes a link to it, which no reader fetches by itself
    return re.sub(r"!+\[", "[", text)


def _resident_bytes(pid: int) -> int:
    """The memory a process holds, or 0 where ``ps`` cannot say (Windows)."""
    try:
        said = subprocess.run(
            ["ps", "-o", "rss=", "-p", str(pid)],
            capture_output=True,
            text=True,
            timeout=5,
        )
        return int(said.stdout.strip() or 0) * 1024
    except (OSError, ValueError, subprocess.SubprocessError):
        return 0


def convert_apart(
    data: bytes,
    extension: str,
    *,
    seconds: float = CONVERT_SECONDS,
    memory_bytes: int = CONVERT_MEMORY_BYTES,
    max_chars: int = 5 * MAX_CHARS,
) -> str:
    """:func:`to_text` in a process of its own, stopped past ``seconds`` or ``memory_bytes``.

    That process has none of this one's secrets in its environment. A text longer than
    ``max_chars`` comes back cut to it. Where there is no ``ps`` (Windows), only the time is limited.
    """
    _refuse_unreadable(extension)
    if extension in _PLAIN:
        return to_text(data, extension)[:max_chars]
    env = {k: os.environ[k] for k in _CHILD_ENV if k in os.environ}
    env["PYTHONPATH"] = os.pathsep.join(p or os.getcwd() for p in sys.path)
    command = [sys.executable, "-P", "-m", "correspond.files", extension]
    command += [
        str(max_chars),
        str(int(seconds) + 5),
        str(memory_bytes),
        str(os.getpid()),
    ]
    with tempfile.TemporaryFile() as given, tempfile.TemporaryFile() as answer:
        given.write(data)
        given.seek(0)
        process = subprocess.Popen(
            command, stdin=given, stdout=answer, stderr=subprocess.DEVNULL, env=env
        )
        try:
            ends = time.monotonic() + seconds
            while process.poll() is None:
                if time.monotonic() > ends:
                    raise ValueError(
                        f"it takes too long to convert (over {seconds:g} seconds)"
                    )
                if _resident_bytes(process.pid) > memory_bytes:
                    raise ValueError("it takes too much memory to convert")
                time.sleep(0.05)
        finally:
            if process.poll() is None:
                process.kill()
            process.wait()
        answer.seek(0)
        try:
            said = json.loads(answer.read())
        except ValueError:
            raise ValueError("it could not be converted: the converter stopped") from None
    if "missing" in said:
        raise MissingRequirement(
            "files", said["missing"], fix="pip install 'correspond[files]'"
        )
    if "error" in said:
        raise ValueError(said["error"])
    return said["text"]


def _has_words(text: str, extension: str) -> bool:
    """Whether there is more than pictures and the headings a converter adds for each page."""
    return any(
        re.sub(r"\[image(?:: [^\]]*)?\]", "", line).strip()
        for line in text.splitlines()
        if not (extension in _HEADED and line.startswith("#"))
    )


def read_file(
    file: str,
    *,
    channel: str,
    conversation: str | None = None,
    author: str | None = None,
    kind: str | None = None,
    max_bytes: int = MAX_BYTES,
    max_chars: int = MAX_CHARS,
    convert: Callable[[bytes, str], str] = convert_apart,
    registry: Mapping[str, Any] | None = None,
) -> dict:
    """Find one file and return its text: ``{file, text, cut, others, fit, unseen}``.

    ``file`` is a link, an id, or words of the name. When several fit, ``file`` and ``text``
    are ``None`` and ``others`` lists them (:data:`MAX_LISTED` at most), newest first. Files
    of one name that one person shared in one place are versions of it: the newest is read,
    the older are in ``others``. ``unseen`` says what the search did not cover.
    """
    found, unseen = find(
        file,
        channel=channel,
        conversation=conversation,
        author=author,
        kind=kind,
        registry=registry,
    )
    if not found:
        raise ChannelError(
            "no file fits that the account can see"
            + (f" ({unseen})" if unseen else "")
            + "; give its link, or fewer words",
            kind="not_found",
        )
    max_bytes = min(max_bytes, MAX_BYTES)  # the channel fetches no more than that
    one, others = found[0], found[1:]
    about = {"fit": len(found), "unseen": unseen}
    if not all(one.same_as(f) for f in others):
        listed = [f.to_dict() for f in found[:MAX_LISTED]]
        return {"file": None, "text": None, "cut": False, "others": listed, **about}
    size = one.attachment.size or 0
    if size > max_bytes:
        raise ValueError(f"{one.name!r} is {size} bytes, over the most read, {max_bytes}")
    try:
        _refuse_unreadable(one.extension)  # before fetching anything
    except ValueError as error:
        raise ValueError(f"{one.name!r}: {error}") from None
    data = one.attachment.content()
    if len(data) > max_bytes:
        raise ValueError(f"{one.name!r} is over the most read, {max_bytes} bytes")
    try:
        text = convert(data, one.extension)
    except ValueError as error:
        raise ValueError(f"{one.name!r}: {error}") from None
    if not _has_words(text, one.extension):
        raise ValueError(
            f"{one.name!r} holds no text (a scan or only pictures): open it at {one.url}"
        )
    return {
        "file": one.to_dict(),
        "text": text[:max_chars],
        "cut": len(text) > max_chars,
        "others": [f.to_dict() for f in others[:MAX_LISTED]],
        **about,
    }


def _limit_this_process(seconds: int, memory_bytes: int, parent: int) -> None:
    """Limits this process keeps by itself, for when the one that watches it is killed.

    The clock ends it on macOS and Linux; Linux also bounds its memory (address space,
    which runs well above what it holds, hence the margin). ``parent`` is told, not looked up:
    it may be gone before this process has started.
    """
    if hasattr(signal, "alarm"):
        signal.alarm(seconds)
    if sys.platform == "linux":
        import resource

        most = 4 * memory_bytes
        resource.setrlimit(resource.RLIMIT_AS, (most, most))

    def leave_with_the_parent() -> None:
        while os.getppid() == parent:
            time.sleep(0.25)
        os._exit(1)

    if os.name == "posix":
        threading.Thread(target=leave_with_the_parent, daemon=True).start()


def _convert_stdin(
    extension: str, max_chars: str, seconds: str, memory_bytes: str, parent: str
) -> None:
    """What :func:`convert_apart` runs: bytes on stdin, the text or the reason as JSON on stdout."""
    _limit_this_process(int(seconds), int(memory_bytes), int(parent))
    try:
        said = {"text": to_text(sys.stdin.buffer.read(), extension)[: int(max_chars)]}
    except MissingRequirement as error:
        said = {"missing": error.missing}
    except ValueError as error:
        said = {"error": str(error)}
    sys.stdout.buffer.write(json.dumps(said).encode("ascii"))


if __name__ == "__main__":
    _convert_stdin(*sys.argv[1:])
