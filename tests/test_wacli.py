"""WhatsApp as a linked device, through wacli: a scripted wacli, read-only commands only, a cheap quiet poll."""

import json
import subprocess
from types import SimpleNamespace

import pytest

import correspond
from correspond import subscriptions as subs
from correspond.channels.wacli import WhatsAppLinked
from correspond.errors import ChannelError, InvalidRef, MissingRequirement
from correspond.model import Support

ADA = "15550000001@s.whatsapp.net"
GROUP = "120363000000000001@g.us"


def _row(chat, msg_id, when, text, **extra):
    return {
        "ChatJID": chat,
        "ChatName": "Example",
        "MsgID": msg_id,
        "SenderJID": chat,
        "SenderName": "Ada",
        "Timestamp": when,
        "FromMe": False,
        "Text": text,
        **extra,
    }


class FakeWacli:
    """Answers wacli's JSON envelope from a message list and a change journal."""

    def __init__(self, rows=(), *, linked=True, installed=True):
        self.rows, self.journal = list(rows), [("upsert", r) for r in rows]
        self.linked, self.installed = linked, installed
        self.calls = []

    def add(self, row, operation="upsert"):
        if operation == "upsert":
            self.rows = [r for r in self.rows if r["MsgID"] != row["MsgID"]] + [row]
        else:
            self.rows = [r for r in self.rows if r["MsgID"] != row["MsgID"]]
        self.journal.append((operation, row))

    def __call__(self, command, **kwargs):
        if not self.installed:
            raise FileNotFoundError(command[0])
        args = command[1:]
        self.calls.append(args)
        if args[0] == "sync":
            assert "--read-only" not in args and "--presence-mode" in args
            if not self.linked:
                return SimpleNamespace(returncode=0, stdout="", stderr="event logged_out")
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        assert args[:2] == ["--read-only", "--json"], args
        rest = args[2:]
        if rest[:2] == ["messages", "changes"]:
            if "--checkpoint" in rest:
                return self._ok({"next_checkpoint": str(len(self.journal))})
            start = int(rest[rest.index("--since") + 1])
            changes = [
                {
                    "operation": op,
                    "chat_jid": row["ChatJID"],
                    "msg_id": row["MsgID"],
                    "message_time": row["Timestamp"],
                }
                for op, row in self.journal[start:]
            ]
            return self._ok(
                {
                    "changes": changes,
                    "has_more": False,
                    "next_checkpoint": str(len(self.journal)),
                }
            )
        if rest[:2] == ["messages", "show"]:
            chat, msg_id = rest[rest.index("--chat") + 1], rest[rest.index("--id") + 1]
            found = [
                r for r in self.rows if r["ChatJID"] == chat and r["MsgID"] == msg_id
            ]
            if not found:
                return SimpleNamespace(
                    returncode=1,
                    stdout=json.dumps({"success": False, "error": "message not found"}),
                    stderr="",
                )
            return self._ok(found[0])
        if rest[:2] == ["messages", "list"]:
            rows = self.rows
            if "--chat" in rest:
                rows = [r for r in rows if r["ChatJID"] == rest[rest.index("--chat") + 1]]
            if "--after" in rest:
                after = correspond.model.parse_time(rest[rest.index("--after") + 1])
                rows = [
                    r for r in rows if correspond.model.parse_time(r["Timestamp"]) > after
                ]
            rows = sorted(rows, key=lambda r: r["Timestamp"], reverse="--asc" not in rest)
            start = int(rest[rest.index("--cursor") + 1]) if "--cursor" in rest else 0
            end = start + int(rest[rest.index("--limit") + 1])
            page = {"next_cursor": str(end)} if end < len(rows) else {}
            return self._ok({"messages": rows[start:end], "page": page})
        raise AssertionError(args)

    @staticmethod
    def _ok(data):
        return SimpleNamespace(
            returncode=0, stdout=json.dumps({"success": True, "data": data}), stderr=""
        )


ROWS = [
    _row(ADA, "M1", "2026-12-01T09:00:00Z", "hello"),
    _row(
        GROUP,
        "M2",
        "2026-12-01T10:00:00Z",
        "",
        MediaType="image",
        MimeType="image/jpeg",
        MediaCaption="the plan",
        SenderName="Bram",
        SenderJID="15550000002@s.whatsapp.net",
    ),
    _row(ADA, "M3", "2026-12-01T11:00:00Z", "a reaction", ReactionToID="M1"),
]


def _registry(fake):
    return {"whatsapp-linked": WhatsAppLinked(run=fake)}


def test_references_are_every_chat_or_a_jid():
    adapter = WhatsAppLinked(run=FakeWacli())
    assert adapter.parse_ref("*").kind == "account"
    assert (
        adapter.parse_ref(GROUP).kind == "group" and adapter.parse_ref(ADA).kind == "chat"
    )
    with pytest.raises(InvalidRef):
        adapter.parse_ref("ada")


def test_read_lists_messages_oldest_first_without_reactions():
    fake = FakeWacli(ROWS)
    messages = correspond.read(
        "whatsapp-linked:*", since="2026-11-30T00:00:00Z", registry=_registry(fake)
    )
    assert [(m.id, m.text) for m in messages] == [("M1", "hello"), ("M2", "the plan")]
    assert messages[1].attachments[0].media_type == "image/jpeg"
    assert (
        messages[1].author.display_name == "Bram"
        and messages[1].conversation.kind == "group"
    )
    one = correspond.read(f"whatsapp-linked:{GROUP}", registry=_registry(fake))
    assert [m.id for m in one] == ["M2"]


def test_a_quiet_poll_reads_only_the_local_journal():
    fake = FakeWacli(ROWS)
    built = _registry(fake)
    cursors = {}
    list(correspond.listen("whatsapp-linked:*", cursors=cursors, registry=built))
    fake.calls.clear()
    built["whatsapp-linked"]._synced_at = None
    assert (
        list(correspond.listen("whatsapp-linked:*", cursors=cursors, registry=built))
        == []
    )
    assert [c[0] if c[0] == "sync" else " ".join(c[2:4]) for c in fake.calls] == [
        "sync",
        "messages changes",
    ]


def test_a_poll_delivers_new_messages_and_deletions_from_the_journal():
    fake = FakeWacli(ROWS)
    built = _registry(fake)
    cursors = {}
    list(correspond.listen("whatsapp-linked:*", cursors=cursors, registry=built))
    fake.add(_row(ADA, "M4", "2026-12-02T08:00:00Z", "news"))
    fake.add(ROWS[0], operation="delete")
    events = list(correspond.listen("whatsapp-linked:*", cursors=cursors, registry=built))
    assert [
        (e.kind, e.message.id if e.message else e.payload["message_id"]) for e in events
    ] == [
        ("message.deleted", "M1"),
        ("message.created", "M4"),
    ]


def test_sync_runs_once_for_several_subscriptions(monkeypatch):
    fake = FakeWacli(ROWS)
    built = _registry(fake)
    stores = subs.memory_stores()
    subs.subscribe("whatsapp-linked:*", name="whatsapp", stores=stores, registry=built)
    subs.subscribe(
        f"whatsapp-linked:{GROUP}", name="group", stores=stores, registry=built
    )
    report = subs.sync(stores=stores, registry=built, deidentify=None)
    assert report.ok and sum(r.new for r in report.results) >= 2
    assert sum(c[0] == "sync" for c in fake.calls) == 1


def test_a_logged_out_link_is_an_auth_failure_and_a_missing_wacli_says_how_to_install():
    with pytest.raises(ChannelError) as raised:
        correspond.read("whatsapp-linked:*", registry=_registry(FakeWacli(linked=False)))
    assert raised.value.kind == "auth"
    with pytest.raises(MissingRequirement, match="brew install"):
        correspond.read(
            "whatsapp-linked:*", registry=_registry(FakeWacli(installed=False))
        )


def test_sync_can_be_left_to_a_running_follow(monkeypatch):
    monkeypatch.setenv("CORRESPOND_WHATSAPP_LINKED_SYNC", "false")
    fake = FakeWacli(ROWS)
    correspond.read("whatsapp-linked:*", registry=_registry(fake))
    assert not any(c[0] == "sync" for c in fake.calls)


def test_nothing_but_reads_and_the_one_shot_sync_is_ever_run():
    fake = FakeWacli(ROWS)
    built = _registry(fake)
    cursors = {}
    list(correspond.listen("whatsapp-linked:*", cursors=cursors, registry=built))
    correspond.read("whatsapp-linked:*", registry=built)
    for call in fake.calls:
        assert call[0] == "sync" or call[:2] == ["--read-only", "--json"]
    assert correspond.capabilities("whatsapp-linked", registry=built).send == Support.NONE


def test_an_old_message_edited_in_a_busy_chat_does_not_hide_new_ones():
    busy = [
        _row(
            ADA,
            f"B{i}",
            f"2026-11-{1 + i // 300:02d}T{(i // 60) % 24:02d}:{i % 60:02d}:00Z",
            f"m{i}",
        )
        for i in range(1200)
    ]
    fake = FakeWacli(busy)
    built = _registry(fake)
    cursors = {}
    list(correspond.listen("whatsapp-linked:*", cursors=cursors, registry=built))
    fake.add({**busy[0], "Text": "m0, corrected", "Edited": True})
    fake.add(_row(ADA, "NEW", "2026-12-02T08:00:00Z", "news"))
    events = list(correspond.listen("whatsapp-linked:*", cursors=cursors, registry=built))
    assert sorted((e.kind, e.message.text) for e in events) == [
        ("message.created", "news"),
        ("message.updated", "m0, corrected"),
    ]
    assert events[0].delivery_id != "whatsapp-linked:" + ADA + ":B0"


def test_a_read_with_a_limit_returns_the_newest_messages():
    fake = FakeWacli(ROWS)
    messages = correspond.read(
        "whatsapp-linked:*",
        since="2026-11-30T00:00:00Z",
        limit=1,
        registry=_registry(fake),
    )
    assert [m.id for m in messages] == ["M2"]
