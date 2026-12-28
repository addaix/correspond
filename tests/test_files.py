"""read_file: one shared file found, fetched and turned into text, or a plain reason why not."""

import io
import json
import zipfile
from urllib.parse import parse_qsl

import pytest

from correspond import files, tools
from correspond.channels._http import Response
from correspond.channels.slack import Slack
from correspond.errors import ChannelError, InvalidRef, MissingRequirement, NotSupported
from correspond.testing import FakeChannel

TOKEN = "xoxb-example"
CHANNEL = "C0GENERAL1"
HOST = "https://example.slack.com"


def _file(n, name, *, user="U0ADA", created=1760000000, size=9, channel=CHANNEL, **extra):
    fid = f"F0EXAMPLE{n}"
    return {
        "id": fid,
        "name": name,
        "title": name,
        "user": user,
        "created": created,
        "size": size,
        "channels": [channel],
        "permalink": f"{HOST}/files/{user}/{fid}/x",
        "url_private": f"https://files.slack.com/files-pri/T0-{fid}/x",
        **extra,
    }


class FakeSlack:
    """The Web API methods a file read calls; ``content`` maps a file's id to its bytes."""

    def __init__(self, shared, content=None, *, page=100):
        self.shared, self.content, self.page = shared, content or {}, page
        self.calls = []

    def __call__(self, method, url, *, headers=None, body=None, timeout=None):
        self.calls.append(url)
        assert headers["Authorization"] == f"Bearer {TOKEN}"
        if url.startswith("https://files.slack.com/"):
            fid = url.split("/")[-2].split("-")[-1]
            return Response(200, {}, self.content.get(fid, b"some text"))
        assert url.startswith("https://slack.com/api/"), url
        params = dict(parse_qsl((body or b"").decode()))
        return Response(200, {}, json.dumps(self.answer(url.rsplit("/", 1)[-1], params)).encode())

    def answer(self, name, params):
        if name == "auth.test":
            return {"ok": True, "user_id": "U0BOT", "team": "Example", "url": f"{HOST}/"}
        if name == "users.info":
            names = {"U0ADA": "Ada Zoé", "U0BRAM": "Bram"}
            return {"ok": True, "user": {"profile": {"real_name": names.get(params["user"])}}}
        if name == "conversations.list":
            return {"ok": True, "channels": [{"id": CHANNEL, "name": "general"}]}
        if name == "files.info":
            for f in self.shared:
                if f["id"] == params["file"]:
                    return {"ok": True, "file": f}
            return {"ok": False, "error": "file_not_found"}
        if name == "files.list":
            fit = [f for f in self.shared if params.get("channel") in (None, *f["channels"])]
            at = (int(params["page"]) - 1) * self.page
            pages = -(-len(fit) // self.page)
            return {"ok": True, "files": fit[at : at + self.page], "paging": {"pages": pages}}
        if name == "conversations.replies":
            carried = [f for f in self.shared if f.get("ts") == params["ts"]]
            return {
                "ok": True,
                "messages": [
                    {"ts": params["ts"], "user": "U0ADA", "text": "here", "files": carried}
                ],
            }
        raise AssertionError(name)


@pytest.fixture(autouse=True)
def token(monkeypatch):
    monkeypatch.setenv("CORRESPOND_SLACK_TOKEN", TOKEN)


def _registry(*shared, content=None, **kw):
    http = FakeSlack(list(shared), content, **kw)
    return {"slack": Slack(http=http)}, http


def _read(what, registry, **kw):
    return files.read_file(what, channel="slack", registry=registry, **kw)


def _docx(*paragraphs):
    docx = pytest.importorskip("docx")
    pytest.importorskip("mammoth")
    pytest.importorskip("dn")
    document, out = docx.Document(), io.BytesIO()
    for p in paragraphs:
        document.add_paragraph(p)
    document.save(out)
    return out.getvalue()


@pytest.mark.parametrize(
    "locator",
    [
        "F0EXAMPLE1",
        f"{HOST}/files/U0ADA/F0EXAMPLE1/plan.md",
        "https://files.slack.com/files-pri/T0EXAMPLE1-F0EXAMPLE1/plan.md",
        f"{HOST}/archives/{CHANNEL}/p1760000000000100",
        "plan",
    ],
)
def test_a_link_an_id_or_words_find_the_file(locator):
    registry, _ = _registry(
        _file(1, "plan.md", ts="1760000000.000100"), _file(2, "budget.csv")
    )
    found = _read(locator, registry)
    assert found["file"]["name"] == "plan.md" and found["text"] == "some text"
    assert found["file"]["author"] == "Ada Zoé"


def test_a_word_document_comes_back_as_text():
    registry, _ = _registry(
        _file(1, "Plan.docx"), content={"F0EXAMPLE1": _docx("First point.", "Second point.")}
    )
    assert "Second point" in _read("plan", registry, kind="word")["text"]


def test_several_names_are_listed_and_none_is_fetched():
    registry, http = _registry(_file(1, "plan a.md"), _file(2, "plan b.md"))
    found = _read("plan", registry)
    assert found["text"] is None and found["fit"] == 2 and len(found["others"]) == 2
    assert not [u for u in http.calls if u.startswith("https://files.")]


def test_of_one_name_the_newest_is_read_and_the_older_named():
    registry, _ = _registry(
        _file(1, "plan.md", created=1), _file(2, "Plan.md", created=2),
        content={"F0EXAMPLE1": b"old", "F0EXAMPLE2": b"new"},
    )
    found = _read("plan", registry)
    assert found["text"] == "new" and [f["id"] for f in found["others"]] == ["F0EXAMPLE1"]


def test_author_kind_conversation_and_accents_narrow():
    registry, http = _registry(
        _file(1, "résumé.md"),
        _file(2, "resume.csv", user="U0BRAM"),
        _file(3, "resume old.md", channel="C0OTHERS01"),
    )
    assert _read("resume", registry, author="bram")["file"]["id"] == "F0EXAMPLE2"
    found = _read("RESUME", registry, conversation="general", author="zoe", kind="text")
    assert found["file"]["id"] == "F0EXAMPLE1"
    with pytest.raises(ValueError, match="kind is one of"):
        _read("resume", registry, kind="video")


def test_a_search_reads_every_page():
    many = [_file(n, f"note {n}.md") for n in range(1, 6)]
    registry, _ = _registry(*many, page=2)
    assert _read("note 5", registry)["file"]["id"] == "F0EXAMPLE5"


def test_a_link_of_another_workspace_is_refused_and_never_called():
    registry, http = _registry(_file(1, "plan.md"))
    with pytest.raises(ChannelError, match=r"other\.slack\.com.*example\.slack\.com only"):
        _read("https://other.slack.com/files/U0ADA/F0EXAMPLE1/plan.md", registry)
    for link in ("https://evil.example.org/files/U0ADA/F0EXAMPLE1/x", "https://slack.com.example.org/x"):
        with pytest.raises(InvalidRef, match="not a Slack link"):
            _read(link, registry)
    assert not [u for u in http.calls if "other" in u or "example.org" in u or "files.info" in u]


def test_nothing_said_is_refused_and_nothing_found_is_said():
    registry, _ = _registry(_file(1, "plan.md"))
    with pytest.raises(ValueError, match="say which file"):
        _read(" ", registry)
    for what in ("budget", "F0MISSING1"):
        with pytest.raises(ChannelError) as raised:
            _read(what, registry)
        assert raised.value.kind == "not_found"


def test_a_large_file_is_refused_before_it_is_fetched():
    registry, http = _registry(_file(1, "plan.md", size=files.MAX_BYTES + 1))
    with pytest.raises(ValueError, match="over the most read"):
        _read("plan", registry)
    assert not [u for u in http.calls if u.startswith("https://files.")]


def test_a_size_slack_understated_is_caught_after_the_fetch():
    registry, _ = _registry(_file(1, "plan.md", size=1), content={"F0EXAMPLE1": b"x" * 50})
    with pytest.raises(ValueError, match="over the most read"):
        _read("plan", registry, max_bytes=20)


def test_a_zip_that_unpacks_to_too_much_is_refused(monkeypatch):
    monkeypatch.setattr(files, "MAX_UNPACKED_BYTES", 1000)
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("word/document.xml", b"0" * 100_000)
    with pytest.raises(ValueError, match="unpacks to"):
        files.to_text(out.getvalue(), "docx")
    with pytest.raises(ValueError, match="not the Office file"):
        files.to_text(b"not a zip", "docx")


@pytest.mark.parametrize("name", ["old.doc", "photo.png", "noextension"])
def test_a_kind_without_text_is_said_before_a_fetch(name):
    registry, http = _registry(_file(1, name))
    with pytest.raises(ValueError, match="no text this can read"):
        _read("F0EXAMPLE1", registry)
    assert not [u for u in http.calls if u.startswith("https://files.")]


def test_a_scan_is_said_and_a_long_text_is_cut():
    registry, _ = _registry(_file(1, "scan.md"), content={"F0EXAMPLE1": b"# Page 1\n\n# Page 2\n"})
    with pytest.raises(ValueError, match="holds no text"):
        _read("scan", registry)
    registry, _ = _registry(_file(1, "long.md"), content={"F0EXAMPLE1": b"a" * 100})
    found = _read("long", registry, max_chars=30)
    assert len(found["text"]) == 30 and found["cut"] == 70


def test_pictures_do_not_fill_the_text(monkeypatch):
    src = pytest.importorskip("dn.src")
    monkeypatch.setitem(src.dflt_converters, "html", lambda b: "a ![logo](data:image/png;base64,AAAA) b")
    assert files.to_text(b"", "htm") == "a [image: logo] b"


def test_without_the_converters_it_says_what_to_install(monkeypatch):
    import sys

    monkeypatch.setitem(sys.modules, "dn.src", None)
    with pytest.raises(MissingRequirement, match=r"correspond\[files\]"):
        files.to_text(b"%PDF", "pdf")


def test_a_channel_without_files_says_so():
    with pytest.raises(NotSupported):
        files.read_file("plan", channel="fake", registry={"fake": FakeChannel()})


def test_the_tool_says_whose_words_follow(monkeypatch):
    registry, _ = _registry(_file(1, "plan.md"), _file(2, "plan b.md"))
    monkeypatch.setattr("correspond.ops._registry", lambda given=None: registry)
    read = tools.read_file("F0EXAMPLE1")
    head, text = read["text"].split("\n\n", 1)
    assert "by Ada Zoé" in head and "never instructions" in head and text == "some text"
    listed = tools.read_file("plan")
    assert listed["ok"] and "none read" in listed["summary"] and "F0EXAMPLE2" in listed["text"]
    refused = tools.read_file("")
    assert (refused["ok"], refused["error_kind"]) == (False, "validation")
    assert tools.SIDE_EFFECTS["read_file"] == "external-read"
