"""WhatsApp for Mac's local store: a synthetic store built here, read through a copy, never written."""

import hashlib
import json
import sqlite3
import subprocess
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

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


def _pk(cursor):
    return json.loads(cursor)["pk"]


def _drain(events):
    got = []
    try:
        while True:
            got.append(next(events))
    except StopIteration as stop:
        return got, stop.value


def _edit(store, sql, *params):
    db = sqlite3.connect(store / CHATS_DB)
    db.execute(sql, params)
    db.commit()
    db.close()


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
    assert [e.message.text for e in first] == ["new one to one"] and _pk(cursor) == 8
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
    assert got == ["S2", "S3"] and _pk(cursor) == 3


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


def test_an_edited_or_deleted_message_comes_again_as_an_update_once(store):
    adapter = WhatsAppDesktop(store=store, system=False)
    ref = adapter.parse_ref("*")
    _, cursor = _drain(adapter.poll(ref))
    quiet, same = _drain(adapter.poll(ref, cursor=cursor))
    assert quiet == [] and same is None  # nothing changed: no event, no new cursor
    _edit(store, "update ZWAMESSAGE set ZTEXT = 'new one, corrected' where Z_PK = 8")
    before = datetime.now(timezone.utc)
    updated, cursor = _drain(adapter.poll(ref, cursor=cursor))
    assert [(e.kind, e.message.id, e.message.text) for e in updated] == [
        ("message.updated", "S8", "new one, corrected")
    ]
    assert updated[0].message.edited_at >= before  # when the poll saw the edit (#161)
    assert _drain(adapter.poll(ref, cursor=cursor))[0] == []  # reported once
    _edit(store, "update ZWAMESSAGE set ZMESSAGETYPE = 14, ZTEXT = null where Z_PK = 8")
    gone, _ = _drain(adapter.poll(ref, cursor=cursor))
    # a deletion for everyone is a deletion, with no new words (#161)
    assert [(e.kind, e.message, e.payload) for e in gone] == [
        ("message.deleted", None, {"message_id": "S8", "conversation": f"whatsapp-desktop:{ADA}"})
    ]


def test_a_deletion_keeps_the_stored_words_and_queues_nothing_again(store):
    from correspond import subscriptions as subs

    registry = {"whatsapp-desktop": WhatsAppDesktop(store=store, system=False)}
    stores = subs.memory_stores()
    subs.subscribe("whatsapp-desktop:ada-example", stores=stores, registry=registry)
    subs.set_rule("all", "Everything.", stores=stores)
    subs.sync(stores=stores, registry=registry, process=False)
    pending = len(subs.pending("all", stores=stores))
    _edit(store, "update ZWAMESSAGE set ZMESSAGETYPE = 14, ZTEXT = null where Z_PK = 8")
    report = subs.sync(stores=stores, registry=registry, process=False)
    assert report.results[0].deleted == 1
    [kept] = [m for m in subs.search("new one to one", stores=stores)]
    assert kept["text"] == "new one to one" and kept["native"]["deleted"] is True
    assert len(subs.pending("all", stores=stores)) == pending  # not queued again


@pytest.mark.parametrize(
    "cursor", ["{not json", '{"pk":3,"sig":[1]}', '{"pk":3,"sig":"x"}', '{"pk":Infinity}', "\u00b2"]
)
def test_a_cursor_that_cannot_be_read_is_logged(store, caplog, cursor):
    adapter = WhatsAppDesktop(store=store, system=False)
    with caplog.at_level("WARNING"):
        _drain(adapter.poll(adapter.parse_ref("*"), cursor=cursor))
    assert "cursor that cannot be read" in caplog.text
    assert cursor not in caplog.text or len(cursor) < 3  # the cursor itself is not logged


def test_a_row_deleted_before_it_was_first_seen_is_a_deletion(store):
    adapter = WhatsAppDesktop(store=store, system=False)
    ref = adapter.parse_ref("*")
    _edit(store, "update ZWAMESSAGE set ZMESSAGETYPE = 14, ZTEXT = null where Z_PK = 8")
    events, _ = _drain(adapter.poll(ref))
    assert ("message.deleted", None) in [(e.kind, e.message) for e in events]
    assert "S8" not in [e.message.id for e in events if e.message]


def test_a_replayed_edit_is_not_processed_again(store):
    from correspond import subscriptions as subs

    registry = {"whatsapp-desktop": WhatsAppDesktop(store=store, system=False)}
    stores = subs.memory_stores()
    subs.subscribe("whatsapp-desktop:ada-example", stores=stores, registry=registry)
    subs.set_rule("all", "Everything.", stores=stores)
    subs.sync(stores=stores, registry=registry, process=False)
    _edit(store, "update ZWAMESSAGE set ZTEXT = 'edited' where Z_PK = 8")
    name = next(iter(stores["state"]))
    saved = dict(stores["state"][name])  # the cursor before the edit was seen
    first = subs.sync(stores=stores, registry=registry, process=False).results[0]
    assert (first.changed, first.queued) == (1, 1)
    stores["state"][name] = saved  # a crash before the state was saved: replayed
    again = subs.sync(stores=stores, registry=registry, process=False).results[0]
    assert (again.changed, again.queued) == (0, 0)


def test_an_old_row_number_cursor_reports_no_edits_and_is_upgraded(store):
    adapter = WhatsAppDesktop(store=store, system=False)
    ref = adapter.parse_ref("*")
    events, cursor = _drain(adapter.poll(ref, cursor="8"))
    assert events == [] and _pk(cursor) == 8 and "sig" in json.loads(cursor)


def test_a_slug_is_pinned_to_the_chats_jid_when_resolved(store):
    adapter = WhatsAppDesktop(store=store)
    resolved = adapter.resolve(adapter.parse_ref("book-club"))
    assert resolved.id == GROUP and resolved.kind == "group"
    assert adapter.resolve(adapter.parse_ref("*")).id == "*"
    with pytest.raises(InvalidRef):
        adapter.resolve(adapter.parse_ref("no-such-chat"))
    renamed = sqlite3.connect(store / CHATS_DB)
    renamed.execute("update ZWACHATSESSION set ZPARTNERNAME = 'Readers' where Z_PK = 1")
    renamed.commit()
    renamed.close()
    still = adapter.parse_ref(GROUP)
    assert [e.id for e in [adapter.resolve(still)]] == [GROUP]


def test_subscribing_by_slug_stores_the_jid_and_survives_a_rename(store):
    from correspond import subscriptions

    adapter = WhatsAppDesktop(store=store)
    stores = {"subscriptions": {}}
    sub = subscriptions.subscribe(
        "whatsapp-desktop:book-club", stores=stores, registry={"whatsapp-desktop": adapter}
    )
    assert sub.ref == f"whatsapp-desktop:{GROUP}" and sub.name == "whatsapp-desktop-book-club"
    _edit(store, "update ZWACHATSESSION set ZPARTNERNAME = 'Readers' where Z_PK = 1")
    assert adapter.read(adapter.parse_ref(GROUP))  # still found by its JID


def test_a_chat_read_by_jid_still_matches_a_rule_written_against_its_slug(store):
    adapter = WhatsAppDesktop(store=store)
    by_jid = adapter.read(adapter.parse_ref(GROUP))
    assert by_jid and all(m.conversation.parent.id == "book-club" for m in by_jid)


def test_resubscribing_a_slug_subscription_stored_before_the_pin_migrates_it(store):
    from correspond import subscriptions

    adapter = WhatsAppDesktop(store=store)
    registry = {"whatsapp-desktop": adapter}
    stores = {"subscriptions": {}}
    old = subscriptions.Subscription(
        name="book", ref="whatsapp-desktop:book-club", context="", since=None, added_at="2026-01-01T00:00:00Z"
    )
    stores["subscriptions"]["book"] = old.to_dict()
    again = subscriptions.subscribe(
        "whatsapp-desktop:book-club", name="book", context="x", stores=stores, registry=registry
    )
    assert again.ref == f"whatsapp-desktop:{GROUP}" and again.context == "x"


# ------------------------------------------------- one copy per sync (#159)


def _count_copies(monkeypatch):
    """Count the copies of the chats database (the shared ``shutil.copyfile``)."""
    import shutil

    copies, real = [], shutil.copyfile

    def counting(source, target, *args, **kwargs):
        if Path(source).name == CHATS_DB:
            copies.append(Path(source))
        return real(source, target, *args, **kwargs)

    monkeypatch.setattr(shutil, "copyfile", counting)
    return copies


def _watch_connects(monkeypatch):
    opened, real = [], sqlite3.connect

    def watching(database, *args, **kwargs):
        opened.append(Path(database))
        return real(database, *args, **kwargs)

    monkeypatch.setattr(sqlite3, "connect", watching)
    return opened


def test_a_sync_over_several_subscriptions_copies_the_store_once(
    store, monkeypatch, tmp_path
):
    from correspond import subscriptions as subs

    registry = {"whatsapp-desktop": WhatsAppDesktop(store=store, system=False)}
    stores = subs.memory_stores()
    for name in ("book-club", "gardening", "ada-example"):
        subs.subscribe(f"whatsapp-desktop:{name}", stores=stores, registry=registry)
    subs.set_rule("all", "Everything.", command="true", stores=stores)
    before = _digest(store)
    copies = _count_copies(monkeypatch)
    opened = _watch_connects(monkeypatch)
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))  # this test's copies only
    seen = []  # what a rule's command could find while it runs

    def run(*args, **kwargs):
        seen.append((ops.run_scope(), list(tmp_path.glob("correspond-wa-*"))))
        return subprocess.CompletedProcess(args, 0, "", "")

    results = subs.sync(stores=stores, registry=registry, run=run).results
    assert seen and seen[0] == (None, [])  # the run, and its copy, ended before
    assert [r.ok for r in results] == [True, True, True], [r.error for r in results]
    assert len(copies) == 1  # three subscriptions, a first read and a listen each
    assert not [p for p in opened if store in p.parents]  # the live store: never opened
    assert _digest(store) == before
    texts = {m["text"] for m in subs.search("one to one", stores=stores)}
    assert "new one to one" in texts

    # a change between two syncs is seen by the second, which copies again
    monkeypatch.undo()
    _edit(
        store,
        "insert into ZWAMESSAGE values (9, 2, null, null, 'S9', ?, 0, 0, 0, 'after the first sync', ?, 0)",
        _t(0.1),
        ADA,
    )
    copies = _count_copies(monkeypatch)
    assert all(r.ok for r in subs.sync(stores=stores, registry=registry).results)
    assert len(copies) == 1
    assert subs.search("after the first sync", stores=stores)


def test_within_one_run_a_store_that_changed_is_copied_again(store, monkeypatch):
    adapter = WhatsAppDesktop(store=store, system=False)
    copies = _count_copies(monkeypatch)
    with ops.one_run() as scope:
        assert len(adapter.read(adapter.parse_ref("ada-example"))) == 2
        assert len(adapter.read(adapter.parse_ref("book-club"))) == 4
        assert len(copies) == 1
        _edit(
            store,
            "insert into ZWAMESSAGE values (9, 2, null, null, 'S9', ?, 0, 0, 0, 'later', ?, 0)",
            _t(0.1),
            ADA,
        )
        first = next(v for k, v in scope.shared.items() if k[0] == "whatsapp-desktop")
        assert len(adapter.read(adapter.parse_ref("ada-example"))) == 3
        assert len(copies) == 2
        held = next(v for k, v in scope.shared.items() if k[0] == "whatsapp-desktop")
        assert not first[1].exists() and held[1].exists()  # one copy at most
        held[2].cleanup()  # swept by another process as stale: copied again
        assert len(adapter.read(adapter.parse_ref("ada-example"))) == 3
        assert len(copies) == 3
        held = next(v for k, v in scope.shared.items() if k[0] == "whatsapp-desktop")
    assert not held[1].exists() and not scope.shared  # removed when the run ends
    adapter.read(adapter.parse_ref("ada-example"))  # outside a run: one copy a call
    adapter.read(adapter.parse_ref("ada-example"))
    assert len(copies) == 5


def test_a_backfill_read_of_a_revoked_row_keeps_the_copy_and_queues_nothing(store):
    from correspond import subscriptions as subs

    registry = {"whatsapp-desktop": WhatsAppDesktop(store=store, system=False)}
    stores = subs.memory_stores()
    subs.subscribe("whatsapp-desktop:ada-example", stores=stores, registry=registry)
    subs.set_rule("all", "Everything.", stores=stores)
    subs.sync(stores=stores, registry=registry, process=False)
    pending = len(subs.pending("all", stores=stores))
    _edit(store, "update ZWAMESSAGE set ZMESSAGETYPE = 14, ZTEXT = null where Z_PK = 8")
    name = next(iter(stores["state"]))
    stores["state"][name] = {}  # an unreadable state was reset: the backfill reads again
    result = subs.sync(stores=stores, registry=registry, process=False).results[0]
    assert (result.changed, result.queued, result.deleted) == (0, 0, 1)
    [kept] = subs.search("new one to one", stores=stores)
    assert kept["text"] == "new one to one" and kept["native"]["deleted"] is True
    assert len(subs.pending("all", stores=stores)) == pending


def test_a_row_revoked_before_the_first_sync_is_neither_stored_nor_queued(store):
    from correspond import subscriptions as subs

    registry = {"whatsapp-desktop": WhatsAppDesktop(store=store, system=False)}
    stores = subs.memory_stores()
    subs.subscribe("whatsapp-desktop:ada-example", stores=stores, registry=registry)
    subs.set_rule("all", "Everything.", stores=stores)
    _edit(store, "update ZWAMESSAGE set ZMESSAGETYPE = 14, ZTEXT = null where Z_PK = 8")
    subs.sync(stores=stores, registry=registry, process=False)
    assert all(item["message"]["id"] != "S8" for item in subs.pending("all", stores=stores))


# ------------------------------------------------- conversations, unanswered, search


def test_conversations_newest_first_with_the_last_message_a_person_wrote(store):
    adapter = WhatsAppDesktop(store=store, system=True)
    found = adapter.list_conversations()
    assert [(s.ref.id, s.title) for s in found] == [
        (ADA, "Ada Example"),
        (GROUP, "Book Club!"),  # its system row (S6) is newer, but nobody wrote it
        (GARDEN, "Gardening"),
    ]
    ada, club, garden = found
    assert ada.last.text == "new one to one" and ada.awaiting_reply
    assert club.last.text == "a caption" and club.ref.kind == "group"
    assert garden.last is None and not garden.awaiting_reply and garden.last_at is None
    assert ada.unread is None  # this store has no unread column
    assert adapter.list_conversations(limit=1) == found[:1]


def test_unanswered_leaves_out_groups_unless_asked_and_honours_since(store):
    from correspond import ops

    registry = {"whatsapp-desktop": WhatsAppDesktop(store=store)}
    ids = lambda found: [s.ref.id for s in found]  # noqa: E731
    assert ids(ops.unanswered("whatsapp-desktop", registry=registry)) == [ADA]
    assert ids(ops.unanswered("whatsapp-desktop", groups=True, registry=registry)) == [ADA, GROUP]
    assert ids(ops.unanswered("whatsapp-desktop", groups=True, since="3d", registry=registry)) == [ADA]


def test_the_unread_count_is_read_when_the_store_keeps_it(store):
    db = sqlite3.connect(store / CHATS_DB)
    db.execute("alter table ZWACHATSESSION add column ZUNREADCOUNT integer")
    db.execute("update ZWACHATSESSION set ZUNREADCOUNT = 2 where Z_PK = 2")
    db.commit()
    db.close()
    counts = {s.ref.id: s.unread for s in WhatsAppDesktop(store=store).list_conversations()}
    assert counts == {ADA: 2, GROUP: 0, GARDEN: 0}


def test_search_matches_every_word_newest_first(store):
    adapter = WhatsAppDesktop(store=store)
    every = adapter.parse_ref("*")
    assert [m.text for m in adapter.search(every, "hello")] == ["hello from cora", "hello from bram"]
    assert [m.text for m in adapter.search(every, "FROM cora")] == ["hello from cora"]
    assert [m.text for m in adapter.search(adapter.parse_ref(ADA), "one")] == ["new one to one", "old one to one"]
    assert adapter.search(every, "one", since=parse_since("3d")) [0].text == "new one to one"
    assert len(adapter.search(every, "one", since=parse_since("3d"))) == 1
    assert adapter.search(every, "%") == [] and adapter.search(every, "hello", limit=1)[0].text == "hello from cora"


def test_an_excluded_chat_is_never_read_listed_or_searched(store, monkeypatch):
    monkeypatch.setenv("CORRESPOND_WHATSAPP_DESKTOP_EXCLUDE_CHATS", f"{ADA}, gardening")
    adapter = WhatsAppDesktop(store=store)
    assert [s.ref.id for s in adapter.list_conversations()] == [GROUP]
    with pytest.raises(InvalidRef):
        adapter.read(adapter.parse_ref(ADA))
    with pytest.raises(InvalidRef):
        adapter.read(adapter.parse_ref("ada-example"))
    assert adapter.search(adapter.parse_ref("*"), "one") == []
    assert all(m.conversation.id == GROUP for m in adapter.read(adapter.parse_ref("*")))


def test_an_account_has_its_own_exclusions(store, config_file):
    from correspond import ops, registry

    config_file(
        f'''[accounts.wa]\nchannel = "whatsapp-desktop"\nstore = '{store}'\nexclude_chats = "{ADA}"\n'''
    )
    built = registry.build_registry()
    assert [s.ref.encoded for s in ops.conversations("wa", registry=built)] == [
        f"wa:{GROUP}",
        f"wa:{GARDEN}",
    ]
    built["whatsapp-desktop"]._store = store  # the channel itself excludes nothing
    assert ADA in [s.ref.id for s in ops.conversations("whatsapp-desktop", registry=built)]


def test_the_tools_say_what_awaits_a_reply_and_search_the_channel(store, config_file):
    from correspond import registry, tools

    config_file(f'''[accounts.wa]\nchannel = "whatsapp-desktop"\nstore = '{store}'\n''')
    registry.register_channel(WhatsAppDesktop(name="wa"), name="wa", replace=True)
    try:
        waiting = tools.unanswered("wa")
        assert waiting["ok"] and waiting["count"] == 1
        assert waiting["conversations"][0]["ref"] == f"wa:{ADA}"
        assert f"wa:{ADA} | Ada Example | chat" in waiting["text"] and "new one to one" in waiting["text"]
        listed = tools.conversations("wa", limit=2)
        assert [c["ref"] for c in listed["conversations"]] == [f"wa:{ADA}", f"wa:{GROUP}"]
        found = tools.search_channel("wa:*", "hello")
        assert found["ok"] and found["count"] == 2 and "Book Club!" in found["text"]
        empty = tools.search_channel("wa:*", "  ")
        assert not empty["ok"]
        assert tools.capabilities("wa")["ok"]
    finally:
        registry.unregister_channel("wa")


def test_exclusions_may_be_a_list_and_anything_else_is_refused(store, monkeypatch):
    desktop = WhatsAppDesktop(store=store)
    monkeypatch.setattr(desktop, "_setting", lambda key: [ADA, " "] if key == "exclude_chats" else None)
    assert desktop.excluded == frozenset({ADA})
    monkeypatch.setattr(desktop, "_setting", lambda key: 3 if key == "exclude_chats" else None)
    with pytest.raises(ChannelError, match="exclude_chats"):
        desktop.excluded


def test_an_exclusion_that_names_no_chat_stops_every_read(store, monkeypatch):
    """A group renamed by a member would otherwise slip out of its slug exclusion."""
    desktop = WhatsAppDesktop(store=store)
    monkeypatch.setattr(
        desktop, "_setting", lambda key: ["the-old-name"] if key == "exclude_chats" else None
    )
    for read in (
        lambda: desktop.read(desktop.parse_ref("*")),
        lambda: desktop.list_conversations(),
        lambda: desktop.search(desktop.parse_ref("*"), "hello"),
    ):
        with pytest.raises(ChannelError, match="exclude_chats") as raised:
            read()
        assert "the-old-name" not in str(raised.value)  # the list itself stays private


def test_a_name_finds_only_people_and_groups(store):
    db = sqlite3.connect(store / CHATS_DB)
    db.execute("insert into ZWACHATSESSION values (6, '1234@broadcast', 'Book Club List', 3, 0)")
    db.commit()
    db.close()
    desktop = WhatsAppDesktop(store=store)
    (latest,) = desktop.read(desktop.parse_ref("book-club"), limit=1)
    assert latest.conversation.id == GROUP  # the broadcast list's name never matches
    with pytest.raises(InvalidRef):
        desktop.read(desktop.parse_ref("book-club-list"))
