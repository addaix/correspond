"""save_attachments: a conversation's files written into a folder, named by time and author."""

import hashlib
from pathlib import Path
from datetime import datetime, timedelta, timezone

import pytest

from correspond import tools
from correspond.attachments import save_attachments
from correspond.errors import CorrespondError
from correspond.model import (
    Attachment,
    Authenticity,
    ChannelIdentity,
    ConversationRef,
    Grade,
    Message,
)
from correspond.testing import FakeChannel

T0 = datetime(2026, 9, 11, 10, 30, tzinfo=timezone.utc)
CONV = ConversationRef(channel="fake", id="example/demo", kind="thread")


def _message(n, minutes, who, files, *, me=False):
    return Message(
        id=f"m{n}",
        conversation=CONV,
        author=ChannelIdentity(channel="fake", native_id=who, display_name=who, is_self=me),
        authenticity=Authenticity(grade=Grade.PLATFORM),
        sent_at=T0 + timedelta(minutes=minutes),
        text="",
        attachments=tuple(
            Attachment(
                ref=f"fake-media:{name}",
                media_type=kind,
                name=name,
                size=len(data) if data is not None else 99,
                loader=(lambda d=data: d) if data is not None else None,
            )
            for name, kind, data in files
        ),
    )


@pytest.fixture
def registry():
    messages = [
        _message(1, 0, "self", [("clip.mp4", "video/mp4", b"mine")], me=True),
        _message(2, 5, "~Ada Zoé", [("a.mp4", "video/mp4", b"ada-1"), ("a.mp4", "video/mp4", b"ada-2")]),
        _message(3, 6, "Bram", [("p.jpg", "image/jpeg", b"photo")]),
        _message(4, 7, "Ada Zoé", [("gone.mp4", "video/mp4", None)]),
    ]
    return {"fake": FakeChannel(conversations={"example/demo": messages})}


def test_saves_original_bytes_named_by_time_and_author(registry, tmp_path):
    found = save_attachments(
        "fake:example/demo", tmp_path, media_type="video/", tz=timezone.utc, registry=registry
    )
    assert [(r["status"], Path(r["path"]).name) for r in found] == [
        ("saved", "2026-09-11_103000_me_clip.mp4"),
        ("saved", "2026-09-11_103500_Ada-Zoe_a.mp4"),
        ("saved", "2026-09-11_103500_Ada-Zoe_a-2.mp4"),
        ("missing", "2026-09-11_103700_Ada-Zoe_gone.mp4"),
    ]
    assert (tmp_path / "2026-09-11_103500_Ada-Zoe_a-2.mp4").read_bytes() == b"ada-2"
    assert found[0]["sha256"] == hashlib.sha256(b"mine").hexdigest()
    assert not list(tmp_path.glob("*.part"))


def test_window_and_author_filters(registry, tmp_path):
    def names(**kw):
        found = save_attachments(
            "fake:example/demo", tmp_path, tz=timezone.utc, dry_run=True, registry=registry, **kw
        )
        return [r["path"].rsplit("_", 1)[1] for r in found]

    assert names(author="me") == ["clip.mp4"]
    assert names(author="ada") == ["a.mp4", "a-2.mp4", "gone.mp4"]
    assert names(since=T0.isoformat(), until=(T0 + timedelta(minutes=5)).isoformat()) == ["clip.mp4"]
    assert names(since=(T0 + timedelta(minutes=6)).isoformat(), author="bram") == ["p.jpg"]
    assert not list(tmp_path.iterdir())  # a dry run writes nothing
    with pytest.raises(CorrespondError):
        names(since=T0.isoformat(), until=T0.isoformat())


def test_never_overwrites_other_bytes(registry, tmp_path):
    target = tmp_path / "2026-09-11_103000_me_clip.mp4"
    target.write_bytes(b"other")
    kw = dict(author="me", tz=timezone.utc, registry=registry)
    assert save_attachments("fake:example/demo", tmp_path, **kw)[0]["status"] == "conflict"
    assert target.read_bytes() == b"other"
    assert save_attachments("fake:example/demo", tmp_path, overwrite=True, **kw)[0]["status"] == "saved"
    assert save_attachments("fake:example/demo", tmp_path, **kw)[0]["status"] == "exists"
    assert target.read_bytes() == b"mine"


def test_tool_reports_counts_and_is_never_on_mcp(registry, tmp_path, monkeypatch):
    from correspond import registry as registry_module
    from correspond.mcp import refs

    monkeypatch.setattr(registry_module, "channels", lambda: registry)
    result = tools.save_attachments("fake:example/demo", str(tmp_path), author="bram")
    assert result["ok"] and result["counts"] == {"saved": 1} and result["bytes"] == 5
    assert tools.SIDE_EFFECTS["save_attachments"] == "local-file"
    assert "correspond.tools:save_attachments" not in refs(allow_send=True)
