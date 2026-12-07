"""WhatsApp for Mac's local store: a synthetic store built here, read through a copy, never written."""

import hashlib
import sqlite3
from datetime import datetime, timedelta, timezone

import pytest

from correspond import ops
from correspond.channels.whatsapp_desktop import (
    APPLE_EPOCH,
    CHATS_DB,
    CONTACTS_DB,
    WhatsAppDesktop,
    slug,
)
from correspond.errors import (
    ChannelError,
    CorrespondError,
    InvalidRef,
    MissingRequirement,
)
from correspond.model import parse_since

GROUP = "120363000000000001@g.us"
GARDEN = "120363000000000003@g.us"
OTHER_CLUB = "120363000000000004@g.us"
ADA = "15550000001@s.whatsapp.net"
LID_BRAM = "100000000000001@lid"
LID_CORA = "100000000000002@lid"
LID_DAN = "100000000000003@lid"
NOW = datetime.now(timezone.utc)


def _t(days_ago: float) -> float:
    return (NOW - timedelta(days=days_ago)).timestamp() - APPLE_EPOCH


def _build(folder):
    chats = sqlite3.connect(folder / CHATS_DB)
    chats.executescript(
        """
        create table ZWACHATSESSION (Z_PK integer primary key, ZCONTACTJID varchar, ZPARTNERNAME varchar,
            ZSESSIONTYPE integer, ZREMOVED integer);
        create table ZWAGROUPMEMBER (Z_PK integer primary key, ZCHATSESSION integer, ZMEMBERJID varchar,
            ZCONTACTNAME varchar, ZFIRSTNAME varchar, ZISACTIVE integer);
        create table ZWAPROFILEPUSHNAME (Z_PK integer primary key, ZJID varchar, ZPUSHNAME varchar);
        create table ZWAMEDIAITEM (Z_PK integer primary key, ZMESSAGE integer, ZTITLE varchar,
            ZMEDIALOCALPATH varchar, ZFILESIZE integer);
        create table ZWAMESSAGE (Z_PK integer primary key, ZCHATSESSION integer, ZGROUPMEMBER integer,
            ZMEDIAITEM integer, ZSTANZAID varchar, ZMESSAGEDATE timestamp, ZISFROMME integer,
            ZMESSAGETYPE integer, ZGROUPEVENTTYPE integer, ZTEXT varchar, ZFROMJID varchar, ZSTARRED integer);
        """
    )
    chats.executemany(
        "insert into ZWACHATSESSION values (?,?,?,?,0)",
        [
            (1, GROUP, "Book Club!", 1),
            (2, ADA, "Ada Example", 0),
            (3, GARDEN, "Gardening", 1),
        ],
    )
    chats.executemany(
        "insert into ZWAGROUPMEMBER values (?,?,?,'',?,1)",
        [(10, 1, LID_BRAM, None), (11, 1, LID_CORA, None), (12, 1, LID_DAN, "Dan")],
    )
    chats.execute("insert into ZWAPROFILEPUSHNAME values (1, ?, 'Cora C')", (LID_CORA,))
    chats.execute(
        "insert into ZWAMEDIAITEM values (1, 5, 'a caption', 'Media/x/photo.jpg', 3)"
    )
    chats.executemany(
        "insert into ZWAMESSAGE values (?,?,?,?,?,?,?,?,?,?,?,0)",
        [
            (1, 1, None, None, "S1", _t(20), 0, 6, 1, '{"created": 1}', GROUP),
            (2, 1, 10, None, "S2", _t(10), 0, 0, 2, "hello from bram", GROUP),
            (3, 1, 11, None, "S3", _t(9), 0, 0, 2, "hello from cora", GROUP),
            (4, 1, None, None, "S4", _t(8), 1, 0, 0, "my own reply", None),
            (5, 1, 12, 1, "S5", _t(7), 0, 1, 2, None, GROUP),
            (6, 1, None, None, "S6", _t(6), 0, 10, 2, None, GROUP),
            (7, 2, None, None, "S7", _t(30), 0, 0, 0, "old one to one", ADA),
            (8, 2, None, None, "S8", _t(0.5), 0, 0, 0, "new one to one", ADA),
        ],
    )
    chats.commit()
    chats.close()
    contacts = sqlite3.connect(folder / CONTACTS_DB)
    contacts.execute(
        "create table ZWAADDRESSBOOKCONTACT (Z_PK integer primary key, ZFULLNAME varchar, ZLID varchar, ZWHATSAPPID varchar)"
    )
    contacts.executemany(
        "insert into ZWAADDRESSBOOKCONTACT values (?,?,?,?)",
        [(1, "Bram Book", LID_BRAM, None), (2, "Ada Lovelace", None, ADA)],
    )
    contacts.commit()
    contacts.close()


@pytest.fixture
def store(tmp_path):
    folder = tmp_path / "group.container"
    folder.mkdir()
    _build(folder)
    (folder / "Message" / "Media" / "x").mkdir(parents=True)
    (folder / "Message" / "Media" / "x" / "photo.jpg").write_bytes(b"jpg")
    return folder


def _digest(folder):
    return {
        p.name: hashlib.sha256(p.read_bytes()).hexdigest()
        for p in sorted(folder.iterdir())
        if p.is_file()
    }


def test_a_group_reads_with_sender_names_from_every_source(store):
    adapter = WhatsAppDesktop(store=store, system=False)
    messages = adapter.read(adapter.parse_ref("book-club"))
    who = [(m.author.display_name, m.text) for m in messages]
    assert who == [
        ("Bram Book", "hello from bram"),  # address book, by LID
        ("~Cora C", "hello from cora"),  # profile name
        (None, "my own reply"),
        ("Dan", "a caption"),  # the group row's first name; a caption is the text
    ]
    assert messages[2].author.is_self
    assert all(
        m.conversation.id == GROUP and m.conversation.kind == "group" for m in messages
    )


def test_system_rows_are_left_out_unless_asked_for(store):
    with_system = WhatsAppDesktop(store=store, system=True)
    types = [
        m.native["message_type"] for m in with_system.read(with_system.parse_ref(GROUP))
    ]
    assert types[0] == "group-event" and "system" in types


def test_media_are_referenced_in_place_and_read_only_on_demand(store):
    adapter = WhatsAppDesktop(store=store, system=False)
    photo = adapter.read(adapter.parse_ref(GROUP))[-1]
    (attachment,) = photo.attachments
    # a reference inside the store, never an absolute path (it would name the home folder)
    assert attachment.ref == "whatsapp-desktop-media:Media/x/photo.jpg"
    assert photo.native["media_path"] == "Media/x/photo.jpg"
    assert attachment.media_type == "image/jpeg" and attachment.content() == b"jpg"
    assert photo.native["message_type"] == "image"


def test_since_and_limit(store):
    adapter = WhatsAppDesktop(store=store, system=False)
    ref = adapter.parse_ref(ADA)
    assert [m.text for m in adapter.read(ref, since=parse_since("14d"))] == [
        "new one to one"
    ]
    assert [m.text for m in adapter.read(ref, limit=1)] == ["new one to one"]
    (first,) = adapter.read(ref, limit=1)
    assert (
        first.author.display_name == "Ada Lovelace" and first.conversation.kind == "chat"
    )


def test_the_live_store_is_never_written(store):
    before = _digest(store)
    adapter = WhatsAppDesktop(store=store, system=True)
    adapter.read(adapter.parse_ref("*"))
    adapter.audience(adapter.parse_ref(GROUP))
    list(adapter.poll(adapter.parse_ref("*")))
    assert _digest(store) == before
    assert sorted(p.name for p in store.iterdir() if p.is_file()) == [
        CHATS_DB,
        CONTACTS_DB,
    ]


def test_poll_returns_what_is_new_since_its_cursor(store):
    adapter = WhatsAppDesktop(store=store, system=False)
    ref = adapter.parse_ref("*")
    events = adapter.poll(ref)
    first = []
    try:
        while True:
            first.append(next(events))
    except StopIteration as stop:
        cursor = stop.value
    assert [e.message.text for e in first] == ["new one to one"] and cursor == "8"
    db = sqlite3.connect(store / CHATS_DB)
    db.execute(
        "insert into ZWAMESSAGE values (9, 2, null, null, 'S9', ?, 0, 0, 0, 'newer', ?, 0)",
        (_t(0), ADA),
    )
    db.commit()
    db.close()
    assert [e.message.text for e in adapter.poll(ref, cursor=cursor)] == ["newer"]


def test_references(store):
    adapter = WhatsAppDesktop(store=store)
    assert slug("Book Club!  2026") == "book-club-2026"
    assert adapter.parse_ref("*").kind == "account"
    with pytest.raises(InvalidRef):
        adapter.parse_ref("Book Club")  # a name is written as its slug
    with pytest.raises(InvalidRef, match="no chat"):
        adapter.read(adapter.parse_ref("nobody-here"))
    # a part of a slug works when only one chat has it
    assert adapter.read(adapter.parse_ref("garden")) == []


def test_an_ambiguous_name_lists_the_jids(store):
    db = sqlite3.connect(store / CHATS_DB)
    db.execute(
        "insert into ZWACHATSESSION values (4, ?, 'Book Club', 1, 0)", (OTHER_CLUB,)
    )
    db.commit()
    db.close()
    adapter = WhatsAppDesktop(store=store)
    with pytest.raises(InvalidRef, match="2 chats match"):
        adapter.read(adapter.parse_ref("book-club"))


def test_a_missing_store_says_how_to_fix_it(tmp_path):
    adapter = WhatsAppDesktop(store=tmp_path / "nothing")
    with pytest.raises(MissingRequirement, match="WhatsApp for Mac"):
        adapter.read(adapter.parse_ref("*"))


def test_a_store_macos_refuses_says_full_disk_access(store):
    def refused(_):
        raise PermissionError("Operation not permitted")

    adapter = WhatsAppDesktop(store=store, open_store=refused)
    with pytest.raises(MissingRequirement, match="Full Disk Access"):
        adapter.read(adapter.parse_ref("*"))


def test_a_group_audience_lists_its_members(store):
    adapter = WhatsAppDesktop(store=store)
    audience = adapter.audience(adapter.parse_ref(GROUP))
    assert audience.scope == "group" and len(audience.readers) == 3


def test_the_channel_is_registered_and_read_only():
    caps = ops.capabilities("whatsapp-desktop")
    assert caps.read and caps.listen
    adapter = WhatsAppDesktop(store="/nonexistent")
    assert not hasattr(adapter, "send")


def test_a_media_path_cannot_leave_the_media_folder(store):
    adapter = WhatsAppDesktop(store=store)
    with pytest.raises(InvalidRef):
        adapter._media("../../ChatStorage.sqlite")


def test_a_live_write_ahead_log_is_read_and_left_alone(store):
    """The real store runs in WAL mode with rows still in the log: the copy must see them."""
    live = sqlite3.connect(store / CHATS_DB)
    live.execute("pragma journal_mode=wal")
    live.execute("pragma wal_autocheckpoint=0")
    live.execute(
        "insert into ZWAMESSAGE values (20, 2, null, null, 'S20', ?, 0, 0, 0, 'only in the log', ?, 0)",
        (_t(0.1), ADA),
    )
    live.commit()
    assert (store / (CHATS_DB + "-wal")).stat().st_size > 0
    log_before = (store / (CHATS_DB + "-wal")).read_bytes()
    adapter = WhatsAppDesktop(store=store, system=False)
    assert adapter.read(adapter.parse_ref(ADA), limit=1)[0].text == "only in the log"
    assert (store / (CHATS_DB + "-wal")).read_bytes() == log_before
    live.close()


def test_a_store_that_never_holds_still_is_refused(store, monkeypatch):
    import correspond.channels.whatsapp_desktop as module

    ticks = iter(range(1000))
    monkeypatch.setattr(module, "_signature", lambda paths: next(ticks))
    adapter = WhatsAppDesktop(store=store)
    with pytest.raises(ChannelError, match="kept writing"):
        adapter.read(adapter.parse_ref("*"))


def test_every_chat_leaves_out_status_posts_and_a_slug_ref_is_kept_as_parent(store):
    db = sqlite3.connect(store / CHATS_DB)
    db.execute("insert into ZWACHATSESSION values (5, 'status@broadcast', null, 2, 0)")
    db.execute(
        "insert into ZWAMESSAGE values (30, 5, null, null, 'S30', ?, 0, 0, 0, 'a status post', 'status@broadcast', 0)",
        (_t(0.2),),
    )
    db.commit()
    db.close()
    adapter = WhatsAppDesktop(store=store, system=False)
    texts = [m.text for m in adapter.read(adapter.parse_ref("*"))]
    assert "a status post" not in texts and "new one to one" in texts
    (latest,) = adapter.read(adapter.parse_ref("book-club"), limit=1)
    assert latest.conversation.id == GROUP
    assert latest.conversation.parent.encoded == "whatsapp-desktop:book-club"


def test_poll_honours_limit_and_resumes_after_the_last_row_it_gave(store):
    adapter = WhatsAppDesktop(store=store, system=True)
    ref = adapter.parse_ref("*")
    events = adapter.poll(ref, cursor="1", limit=2)
    got = []
    try:
        while True:
            got.append(next(events).message.id)
    except StopIteration as stop:
        cursor = stop.value
    assert got == ["S2", "S3"] and cursor == "3"


def test_accented_names_slug_to_plain_letters():
    assert slug("Fête de l'Équipe") == "fete-de-l-equipe"
    assert slug("Клуб") == "клуб"


def test_ages_and_their_units():
    now = datetime(2026, 9, 15, tzinfo=timezone.utc)
    assert parse_since("30MIN", now=now) == now - timedelta(minutes=30)
    with pytest.raises(CorrespondError, match="unit"):
        parse_since("6m", now=now)
    with pytest.raises(CorrespondError, match="too far"):
        parse_since("99999999999w", now=now)
