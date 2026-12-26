"""Outbound drafts (#176): one record per message from draft to sent, attachments pinned by hash, all offline."""

import hashlib
from datetime import datetime, timedelta, timezone
from email import policy
from email.parser import BytesParser

import pytest

from correspond import drafts, ops, tools
from correspond.channels.mail import Email
from correspond.errors import ChannelError, NotSupported
from correspond.testing import FakeChannel, demo_channel, demo_message

NOW = datetime(2026, 11, 3, 10, 0, tzinfo=timezone.utc)
REF = "fake:example/demo"


class Files(FakeChannel):
    """The demo channel, taking files with a message; ``fail_next`` makes the next send fail that way."""

    fail_next = None
    fail_read = None

    def read(self, ref, *, since=None, limit=None):
        if self.fail_read:
            kind, self.fail_read = self.fail_read, None
            raise ChannelError("the conversation could not be read", kind=kind)
        return super().read(ref, since=since, limit=limit)

    land_then_fail = None  # the post lands, then the connection drops before the answer

    def send(self, ref, draft, *, dry_run=False):
        if self.fail_next and not dry_run:
            kind, self.fail_next = self.fail_next, None
            raise ChannelError("the connection dropped mid-send", kind=kind)
        if self.land_then_fail and not dry_run:
            kind, self.land_then_fail = self.land_then_fail, None
            import dataclasses

            super().send(ref, draft, dry_run=dry_run)
            thread = self.conversations[ref.id]  # posted now, as a real platform dates it
            thread[-1] = dataclasses.replace(thread[-1], sent_at=datetime.now(timezone.utc))
            raise ChannelError("the connection dropped after the post", kind=kind)
        return super().send(ref, draft, dry_run=dry_run)

    @property
    def capabilities(self):
        import dataclasses

        from correspond.model import Support

        caps = super().capabilities
        return dataclasses.replace(
            caps, upload=Support.FULL, max_attachments=5, max_upload_bytes=10_000
        )


@pytest.fixture
def fake():
    channel = Files("fake", conversations=demo_channel().conversations)
    return {"fake": channel}


def _draft(registry, store, text="Hello Ada, the export is fixed.", **kw):
    return drafts.draft(REF, text, store=store, registry=registry, now=NOW, **kw)


def _send(registry, store, draft_id, **kw):
    return drafts.send_draft(
        draft_id,
        store=store,
        registry=registry,
        sent_log=kw.pop("sent_log", {}),
        sends={},
        now=NOW,
        **kw,
    )


# ------------------------------------------------------------------ the draft-time rules


def test_a_draft_a_block_rule_stops_is_not_made_on_any_channel(fake, monkeypatch):
    store = {}
    made = _draft(fake, store, text="Hi [name], please find the report attached.")
    assert not made["ok"] and made["error_kind"] == "rulebook" and store == {}
    monkeypatch.setenv("CORRESPOND_EMAIL_USER", "me@example.org")
    imap = FakeDrafts()
    made = drafts.draft("email:ada@example.org", "Dear [Name], hello.", store=store,
                        registry={"email": Email(imap=lambda: imap)}, now=NOW)  # fmt: skip
    assert (
        not made["ok"]
        and made["error_kind"] == "rulebook"
        and imap.appended == []
        and store == {}
    )


def test_a_draft_record_keeps_its_text_out_of_listings_and_pins_files_by_hash(
    fake, tmp_path
):
    store = {}
    report = tmp_path / "report.pdf"
    report.write_bytes(b"%PDF first")
    made = _draft(fake, store, attachments=[_file(report)], send_by="2026-11-07", expects_reply=True,
                  intent="Get the numbers confirmed", preconditions=["the client confirmed the dates"])  # fmt: skip
    record = made["draft"]
    assert made["ok"] and "text" not in record and "text" in store[record["id"]]
    assert record["attachments"][0]["sha256"] == hashlib.sha256(b"%PDF first").hexdigest()
    assert record["attachments"][0]["path"] == str(report)
    assert record["state"] == "drafted"  # the precondition is not met yet
    with pytest.raises(
        NotSupported, match="attachments"
    ):  # as send: what the channel cannot carry
        drafts.draft(
            REF,
            "Here it is.",
            attachments=[_file(report)],
            store={},
            registry={"fake": demo_channel()},
        )
    assert (
        record["body_hash"]
        and record["origin"] == "correspond"
        and record["expects_reply"]
    )
    assert record["preconditions"] == [
        {"text": "the client confirmed the dates", "met": None}
    ]
    assert [d["id"] for d in drafts.drafts(store=store, state="drafted")] == [
        record["id"]
    ]
    marked = drafts.mark(
        record["id"], met={"1": True}, store=store, registry=fake, now=NOW
    )
    assert marked["draft"]["state"] == "ready"


def test_a_tailored_attachment_must_be_shown_before_the_record_is_ready(fake, tmp_path):
    store = {}
    cv = tmp_path / "cv.pdf"
    cv.write_bytes(b"%PDF tailored")
    made = _draft(
        fake,
        store,
        attachments=[_file(cv)],
        sources={"cv.pdf": "render-cv --for example"},
    )
    assert made["draft"]["state"] == "drafted"
    shown = drafts.mark(
        made["draft"]["id"],
        shown={"cv.pdf": "https://example.org/preview/1"},
        store=store,
        registry=fake,
    )
    assert (
        shown["draft"]["state"] == "ready" and shown["draft"]["attachments"][0]["shown"]
    )


# ------------------------------------------------------------------ the send-time checks


def test_send_draft_refuses_a_changed_or_missing_file(fake, tmp_path):
    store = {}
    report = tmp_path / "report.pdf"
    report.write_bytes(b"%PDF first")
    made = _draft(fake, store, text="Here is the report.", attachments=[_file(report)])
    report.write_bytes(b"%PDF second")
    changed = _send(fake, store, made["draft"]["id"])
    assert (
        not changed.ok
        and changed.error_kind == "rulebook"
        and "attachment.wrong-version" in changed.error
    )
    report.unlink()
    gone = _send(fake, store, made["draft"]["id"])
    assert not gone.ok and "attachment.intended-missing" in gone.error
    assert fake["fake"].sent == []


def test_send_draft_refuses_an_unmet_precondition_and_a_passed_send_by(fake):
    store = {}
    made = _draft(
        fake, store, preconditions=["the dates are confirmed"], send_by="2026-11-01"
    )
    result = _send(fake, store, made["draft"]["id"])
    assert not result.ok and result.error_kind == "rulebook"
    assert "draft.precondition-unmet" in result.error and "draft.expired" in result.error
    assert fake["fake"].sent == []


def test_a_stale_record_is_refused_until_the_operator_lifts_it(fake):
    store = {}
    made = _draft(fake, store, stale_when="2026-11-02")
    result = _send(fake, store, made["draft"]["id"])
    assert not result.ok and "conversation.moved" in result.error
    assert store[made["draft"]["id"]]["state"] == "stale"
    lifted = _send(fake, store, made["draft"]["id"],
                   override="conversation.moved: send although the conversation moved", reason="checked by hand")  # fmt: skip
    assert lifted.ok


def test_others_writing_after_the_draft_mark_it_stale(fake):
    store = {}
    made = _draft(fake, store, stale_when=drafts.CONVERSATION_MOVED, seen_through=NOW)
    later = demo_message(
        conversation=REF,
        text="Actually, hold on.",
        message_id="m9",
        sent_at=NOW + timedelta(hours=1),
    )
    fake["fake"].conversations["example/demo"].append(later)
    result = _send(fake, store, made["draft"]["id"])
    assert not result.ok and result.error_kind == "conversation_moved"
    assert store[made["draft"]["id"]]["state"] == "stale" and fake["fake"].sent == []


def test_a_sent_record_names_its_send_keeps_no_text_and_is_listed_for_replies(fake):
    store, log = {}, {}
    made = _draft(fake, store, expects_reply=True, intent="Get the export confirmed")
    result = _send(fake, store, made["draft"]["id"], sent_log=log)
    record = store[made["draft"]["id"]]
    assert result.ok and record["state"] == "sent" and "text" not in record
    assert (
        record["sent"] in log
        and log[record["sent"]]["rests_on"] == f"draft:{record['id']}"
    )
    awaited = drafts.drafts(store=store, state="sent", expects_reply=True)
    assert [d["id"] for d in awaited] == [record["id"]] and awaited[0]["recipients"] == []
    again = _send(fake, store, made["draft"]["id"])
    assert (
        not again.ok and again.error_kind == "validation" and len(fake["fake"].sent) == 1
    )


def test_a_dry_run_changes_nothing(fake):
    store = {}
    made = drafts.draft(REF, "Hello Ada.", store=store, registry=fake, dry_run=True)
    assert made["ok"] and store == {}
    real = _draft(fake, store)
    before = dict(store[real["draft"]["id"]])
    assert _send(fake, store, real["draft"]["id"], dry_run=True).ok
    assert store[real["draft"]["id"]] == before and fake["fake"].sent == []


def test_an_abandoned_record_is_never_sent(fake):
    store = {}
    made = _draft(fake, store)
    drafts.mark(made["draft"]["id"], abandon=True, store=store, registry=fake)
    result = _send(fake, store, made["draft"]["id"])
    assert not result.ok and result.error_kind == "validation"
    assert (
        drafts.mark(made["draft"]["id"], met={"1": True}, store=store)["error_kind"]
        == "validation"
    )


# ------------------------------------------------------------------ email: IMAP APPEND, one Message-ID


class FakeDrafts:
    """An IMAP server with a Drafts folder: LIST marks it, APPEND stores what is saved."""

    capabilities = ("IMAP4REV1",)  # as imaplib keeps them: from before the login

    def __init__(self, name="[Gmail]/Drafts"):
        self.name = name
        self.appended = []
        self.stored = []
        self.expunged = []

    def select(self, mailbox, readonly=False):
        return "OK", [b"1"]

    def response(self, code):
        return code, [b"7"] if code == "UIDVALIDITY" else [None]

    gone = False  # the draft was edited in a mail client: its UID no longer exists

    def uid(self, command, *args):
        (self.stored if command == "STORE" else self.expunged).append(args)
        if command == "STORE" and not self.gone:
            return "OK", [f"1 (UID {args[0]} FLAGS (\\Deleted \\Draft))".encode()]
        return "OK", [None]

    def list(self):
        return "OK", [
            b'(\\HasNoChildren) "/" "INBOX"',
            f'(\\HasNoChildren \\Drafts) "/" "{self.name}"'.encode(),
        ]

    def append(self, mailbox, flags, when, data):
        self.appended.append((mailbox, flags, data))
        return "OK", [b"[APPENDUID 7 42] APPEND completed"]

    def logout(self):
        pass


class FakeSmtp:
    def __init__(self):
        self.sent = []

    def send_message(self, message, to_addrs=None):
        self.sent.append((message, to_addrs))

    def quit(self):
        pass


def test_an_email_draft_is_appended_to_drafts_and_sent_with_the_same_message_id(
    monkeypatch,
):
    monkeypatch.setenv("CORRESPOND_EMAIL_USER", "me@example.org")
    imap, smtp, store = FakeDrafts(), FakeSmtp(), {}
    registry = {"email": Email(imap=lambda: imap, smtp=lambda: smtp)}
    made = drafts.draft("email:ada@example.org", "The export is fixed.", title="The export", cc=["grace@example.org"],
                        bcc=["audit@example.org"], expects_reply=True, store=store, registry=registry, now=NOW)  # fmt: skip
    assert made["ok"], made
    [(mailbox, flags, data)] = imap.appended
    saved = BytesParser(policy=policy.default).parsebytes(data)
    record = made["draft"]
    assert flags == "(\\Draft)" and "Drafts" in mailbox and "Bcc" not in saved
    assert record["message_id"] == saved["Message-ID"] and record[
        "platform_draft_id"
    ] == {"folder": "[Gmail]/Drafts", "uidvalidity": "7", "uid": "42"}
    assert record["recipients"] == [
        "email:ada@example.org",
        "email:grace@example.org",
        "email:audit@example.org",
    ]
    sends = {}
    result = drafts.send_draft(
        record["id"], store=store, registry=registry, sent_log={}, sends=sends, now=NOW
    )
    assert result.ok, result
    [(message, to_addrs)] = smtp.sent
    assert message["Message-ID"] == record["message_id"] == result.message_id
    assert "audit@example.org" in to_addrs and "Bcc" not in message
    # an approval bound to the record's body_hash matches the send
    assert [s["fingerprint"] for s in sends.values()] == [record["body_hash"]]
    # the saved copy leaves Drafts, so a mail client cannot send it a second time
    assert imap.stored == [("42", "+FLAGS", "(\\Deleted)")] and imap.expunged == [("42",)]
    assert store[record["id"]]["platform_draft"]["outcome"] == "removed"
    imap.gone = True
    assert (
        Email(imap=lambda: imap).discard_draft(record["platform_draft_id"])["outcome"]
        == "not_found"
    )

    class Broken(FakeDrafts):
        def select(self, mailbox, readonly=False):
            raise ValueError("a reply it could not parse")

    assert (
        Email(imap=lambda: Broken()).discard_draft(record["platform_draft_id"])["outcome"]
        == "left"
    )


def test_the_drafts_folder_setting_wins_and_a_server_without_one_gets_drafts(monkeypatch):
    monkeypatch.setenv("CORRESPOND_EMAIL_USER", "me@example.org")

    class Plain(FakeDrafts):
        def list(self):
            return "OK", [b'(\\HasNoChildren) "/" "INBOX"']

    imap = Plain()
    drafts.draft(
        "email:ada@example.org",
        "Hello.",
        store={},
        registry={"email": Email(imap=lambda: imap)},
        now=NOW,
    )
    assert imap.appended[0][0] == '"Drafts"' or imap.appended[0][0] == "Drafts"
    monkeypatch.setenv("CORRESPOND_EMAIL_DRAFTS_FOLDER", "Brouillons")
    drafts.draft(
        "email:ada@example.org",
        "Hello.",
        store={},
        registry={"email": Email(imap=lambda: imap)},
        now=NOW,
    )
    assert "Brouillons" in imap.appended[1][0]


# ------------------------------------------------------------------ the tools


def test_the_tools_draft_list_mark_and_send(monkeypatch, tmp_path):
    from correspond.registry import register_channel

    monkeypatch.setenv("CORRESPOND_DATA_DIR", str(tmp_path / "data"))
    channel = FakeChannel("fake")
    register_channel(channel, replace=True)
    made = tools.draft(
        REF, "Hello Ada.", precondition="the dates are confirmed", expects_reply=True
    )
    assert made["ok"] and made["draft"]["state"] == "drafted", made
    draft_id = made["draft"]["id"]
    assert [d["id"] for d in tools.drafts(state="drafted")["drafts"]] == [draft_id]
    blocked = tools.send_draft(draft_id)
    assert not blocked["ok"] and blocked["error_kind"] == "rulebook"
    assert tools.draft_mark(draft_id, met="1=true")["draft"]["state"] == "ready"
    sent = tools.send_draft(draft_id)
    assert (
        sent["ok"]
        and tools.drafts(state="sent", expects_reply=True)["drafts"][0]["id"] == draft_id
    )
    refused = tools.draft(REF, "TODO: write this")
    assert not refused["ok"] and refused["error_kind"] == "rulebook"


def _file(path):
    from correspond.model import Attachment

    data = path.read_bytes()
    return Attachment(ref=f"file:{path}", media_type="application/pdf", name=path.name, size=len(data),
                      sha256=hashlib.sha256(data).hexdigest(), loader=lambda: data)  # fmt: skip


def test_a_folder_listed_as_a_literal_or_escaped_and_a_setting_in_modified_utf7(
    monkeypatch,
):
    monkeypatch.setenv("CORRESPOND_EMAIL_USER", "me@example.org")

    class Literal(FakeDrafts):
        def list(self):
            return "OK", [(b'(\\Drafts) "/" {6}', b"Drafts"), b")"]

    class Escaped(FakeDrafts):
        def list(self):
            return "OK", [b'(\\Drafts) "/" "My \\"Drafts\\""']

    assert Email._drafts_folder(Literal()) == "Drafts"
    assert Email._drafts_folder(Escaped()) == 'My "Drafts"'
    monkeypatch.setenv("CORRESPOND_EMAIL_DRAFTS_FOLDER", "&AMk-bauches")
    imap = FakeDrafts()
    drafts.draft(
        "email:ada@example.org",
        "Hello.",
        store={},
        registry={"email": Email(imap=lambda: imap)},
        now=NOW,
    )
    assert imap.appended[0][0] == '"&AMk-bauches"'


def test_a_send_that_may_have_gone_out_is_retried_only_after_the_operator_says_so(fake):
    store, sends = {}, {}
    draft_id = _draft(fake, store)["draft"]["id"]
    fake["fake"].fail_next = "unavailable"
    first = drafts.send_draft(
        draft_id, store=store, registry=fake, sent_log={}, sends=sends, now=NOW
    )
    assert not first.ok and store[draft_id]["state"] == "failed"
    again = drafts.send_draft(
        draft_id, store=store, registry=fake, sent_log={}, sends=sends, now=NOW
    )
    assert not again.ok and "--retry" in again.error
    assert (
        drafts.mark(draft_id, retry=True, store=store, registry=fake)["draft"]["state"]
        == "ready"
    )
    assert drafts.send_draft(
        draft_id, store=store, registry=fake, sent_log={}, sends=sends, now=NOW
    ).ok
    assert sorted(sends) == [f"draft-{draft_id}", f"draft-{draft_id}-1"]
    assert drafts.mark(draft_id, retry=True, store=store)["error_kind"] == "validation"


def test_a_draft_refuses_what_could_never_be_sent(fake):
    from correspond.model import Attachment

    store = {}
    late = _draft(fake, store, send_by="next friday")
    assert not late["ok"] and "send_by" in late["error"]
    remote = Attachment(
        ref="https://example.org/a.pdf", media_type="application/pdf", name="a.pdf"
    )
    held = _draft(fake, store, text="Here it is.", attachments=[remote])
    assert not held["ok"] and "local files" in held["error"] and store == {}


def test_since_keeps_records_by_when_they_last_changed_or_were_made(fake):
    store = {}
    made = _draft(fake, store)
    store[made["draft"]["id"]]["state_at"] = None
    assert drafts.drafts(store=store, since=NOW - timedelta(days=1))
    assert drafts.drafts(store=store, since=NOW + timedelta(days=1)) == []


def test_pairs_take_a_command_with_semicolons_one_per_line_and_a_precondition_with_an_equals_sign():
    from correspond.tools import _pairs

    assert _pairs("cv.pdf=render --a; post\nletter.pdf=render-b", "source") == {
        "cv.pdf": "render --a; post",
        "letter.pdf": "render-b",
    }
    assert _pairs("price=42 confirmed=true", "met", last=True) == {
        "price=42 confirmed": "true"
    }
    assert _pairs("cv.pdf=https://example.org/p?a=1", "shown") == {
        "cv.pdf": "https://example.org/p?a=1"
    }


def test_a_failed_record_reads_back_before_any_retry_and_a_passed_date_does_not_hide_it(
    fake,
):
    store, sends = {}, {}
    draft_id = _draft(fake, store, stale_when="2026-11-04")["draft"]["id"]
    fake["fake"].fail_next = "unavailable"
    drafts.send_draft(
        draft_id, store=store, registry=fake, sent_log={}, sends=sends, now=NOW
    )
    later = NOW + timedelta(days=3)
    drafts.mark(draft_id, store=store, registry=fake, now=later)
    assert store[draft_id]["state"] == "failed"
    again = drafts.send_draft(
        draft_id, store=store, registry=fake, sent_log={}, sends=sends, now=later
    )
    assert not again.ok and again.error_kind == "unconfirmed" and fake["fake"].sent == []


def test_an_email_dry_run_has_no_body_hash_yet(monkeypatch):
    monkeypatch.setenv("CORRESPOND_EMAIL_USER", "me@example.org")
    made = drafts.draft("email:ada@example.org", "Hello.", dry_run=True, store={},
                        registry={"email": Email(imap=lambda: FakeDrafts())}, now=NOW)  # fmt: skip
    assert made["ok"] and made["draft"]["body_hash"] is None


def test_a_send_stopped_before_its_write_is_not_failed_and_stays_held_to_its_dates(fake):
    store, sends = {}, {}
    made = _draft(fake, store, stale_when="2026-11-04", seen_through=NOW)
    draft_id = made["draft"]["id"]
    fake["fake"].fail_read = "network"
    first = drafts.send_draft(
        draft_id, store=store, registry=fake, sent_log={}, sends=sends, now=NOW
    )
    assert not first.ok and sends == {} and store[draft_id]["state"] != "failed"
    assert "--retry" not in (first.error or "")
    later = drafts.send_draft(draft_id, store=store, registry=fake, sent_log={}, sends=sends,
                              now=NOW + timedelta(days=10))  # fmt: skip
    assert (
        not later.ok and store[draft_id]["state"] == "stale" and fake["fake"].sent == []
    )


def test_a_failed_send_keeps_its_send_record_and_the_plan_says_what_became_of_the_saved_draft(
    fake, monkeypatch
):
    store, sends, log = {}, {}, {}
    draft_id = _draft(fake, store)["draft"]["id"]
    fake["fake"].fail_next = "unavailable"
    drafts.send_draft(
        draft_id, store=store, registry=fake, sent_log=log, sends=sends, now=NOW
    )
    assert store[draft_id]["state"] == "failed" and store[draft_id]["sent"] in log
    monkeypatch.setenv("CORRESPOND_EMAIL_USER", "me@example.org")
    imap, smtp, store = FakeDrafts(), FakeSmtp(), {}
    registry = {"email": Email(imap=lambda: imap, smtp=lambda: smtp)}
    made = drafts.draft(
        "email:ada@example.org", "Hello.", store=store, registry=registry, now=NOW
    )
    sent = drafts.send_draft(
        made["draft"]["id"],
        store=store,
        registry=registry,
        sent_log={},
        sends={},
        now=NOW,
    )
    assert sent.plan["platform_draft"]["outcome"] == "removed"


# ------------------------------------------------------------------ review leftovers of #176 (#181)


def test_a_retry_that_reads_back_a_send_that_went_out_settles_its_log_entry(fake):
    store, sends, log = {}, {}, {}
    draft_id = _draft(fake, store)["draft"]["id"]
    fake["fake"].land_then_fail = "network"
    first = drafts.send_draft(draft_id, store=store, registry=fake, sent_log=log, sends=sends, now=NOW)
    assert not first.ok and store[draft_id]["state"] == "failed"
    entry = store[draft_id]["sent"]
    assert log[entry]["state"] == "unconfirmed" and not log[entry].get("message_id")
    again = drafts.send_draft(draft_id, store=store, registry=fake, sent_log=log, sends=sends, now=NOW)
    assert again.ok and "idempotency" in again.plan, again.error
    assert store[draft_id]["sent"] == entry and log[entry]["state"] == "sent"
    assert log[entry]["message_id"] == again.message_id and log[entry]["settled_by"] == "read_back"


def test_the_check_after_a_send_is_the_sends_own_verdict(fake):
    store = {}
    draft_id = _draft(fake, store)["draft"]["id"]
    result = _send(fake, store, draft_id)
    check = store[draft_id]["check"]
    assert result.ok and check["when"] == "send" and check["outcome"] == result.plan["rulebook_outcome"]
    assert check["line"] == result.plan["rulebook"] and check["rules"] == result.plan["rulebook_rules"]


def test_a_server_without_appenduid_still_says_the_saved_draft_may_be_in_drafts(monkeypatch):
    monkeypatch.setenv("CORRESPOND_EMAIL_USER", "me@example.org")

    class NoUidPlus(FakeDrafts):
        def append(self, mailbox, flags, when, data):
            self.appended.append((mailbox, flags, data))
            return "OK", [b"APPEND completed"]

    imap, smtp, store = NoUidPlus(), FakeSmtp(), {}
    registry = {"email": Email(imap=lambda: imap, smtp=lambda: smtp)}
    made = drafts.draft("email:ada@example.org", "Hello.", store=store, registry=registry, now=NOW)
    assert made["ok"] and not made["draft"]["platform_draft_id"]
    sent = drafts.send_draft(made["draft"]["id"], store=store, registry=registry, sent_log={}, sends={}, now=NOW)
    assert sent.ok and sent.plan["platform_draft"]["outcome"] == "left"
    assert "may still be there" in sent.plan["platform_draft"]["reason"]


def test_a_refused_expunge_says_the_draft_is_flagged_deleted(monkeypatch):
    monkeypatch.setenv("CORRESPOND_EMAIL_USER", "me@example.org")

    class NoExpunge(FakeDrafts):
        def uid(self, command, *args):
            if command == "EXPUNGE":
                return "NO", [b"not allowed"]
            return super().uid(command, *args)

    imap = NoExpunge()
    gone = Email(imap=lambda: imap).discard_draft({"folder": "[Gmail]/Drafts", "uidvalidity": "7", "uid": "42"})
    assert gone["outcome"] == "left" and "\\Deleted" in gone["reason"] and "may still show it" in gone["reason"]


class Unfinished(dict):
    """The send store when another call takes the key first (``at_claim``) and never finishes."""

    at_claim = True

    def claim(self, key, record):
        if self.at_claim or key in self:
            self[key] = record
            return False
        self[key] = record
        return True


def test_a_draft_whose_key_an_unfinished_call_has_is_failed_and_can_be_retried(fake):
    store, sends, log = {}, Unfinished(), {}
    draft_id = _draft(fake, store)["draft"]["id"]
    with_stores = dict(store=store, registry=fake, sent_log=log, sends=sends, now=NOW)
    first = drafts.send_draft(draft_id, **with_stores)
    assert (first.ok, first.error_kind) == (False, "unconfirmed")
    assert store[draft_id]["state"] == "failed" and "--retry" in first.error
    assert store[draft_id]["text"] and log == {} and fake["fake"].sent == []
    sends.at_claim = False
    assert not drafts.send_draft(draft_id, **with_stores).ok, "not before the operator looked"
    assert drafts.mark(draft_id, retry=True, store=store, registry=fake, now=NOW)["ok"]
    assert drafts.send_draft(draft_id, **with_stores).ok
    assert store[draft_id]["state"] == "sent" and (len(fake["fake"].sent), len(log)) == (1, 1)


def test_a_draft_whose_send_stopped_before_its_outcome_was_written_can_be_retried(fake):
    store, sends, log = {}, {}, {}
    draft_id = _draft(fake, store)["draft"]["id"]
    with_stores = dict(store=store, registry=fake, sent_log=log, sends=sends, now=NOW)

    def killed(ref, draft, *, dry_run=False):
        if not dry_run:
            raise KeyboardInterrupt
        return type(fake["fake"]).send(fake["fake"], ref, draft, dry_run=True)

    fake["fake"].send = killed
    with pytest.raises(KeyboardInterrupt):
        drafts.send_draft(draft_id, **with_stores)
    del fake["fake"].send
    again = drafts.send_draft(draft_id, **with_stores)
    assert again.error_kind == "unconfirmed" and store[draft_id]["state"] == "failed"
    assert drafts.mark(draft_id, retry=True, store=store, registry=fake, now=NOW)["ok"]
    assert drafts.send_draft(draft_id, **with_stores).ok
    assert (len(fake["fake"].sent), len(log)) == (1, 1)


def test_a_draft_that_the_other_call_sent_meanwhile_stays_sent(fake):
    store, log = {}, {}
    draft_id = _draft(fake, store)["draft"]["id"]

    class Finishes(Unfinished):
        def claim(self, key, record):
            store[draft_id] = {**store[draft_id], "state": "sent", "message_id": "m9"}
            return super().claim(key, record)

    result = drafts.send_draft(draft_id, store=store, registry=fake, sent_log=log, sends=Finishes(), now=NOW)
    assert (result.ok, result.message_id) == (True, "m9") and "nothing was sent again" in result.plan["release"]
    assert (store[draft_id]["state"], store[draft_id]["message_id"]) == ("sent", "m9")


@pytest.mark.parametrize("other", [{"state": "abandoned"}, {"state": "failed", "sent": "log-1"}, {"attempt": 1}], ids=["abandoned", "failed", "retried"])
def test_a_draft_that_changed_while_its_key_was_another_calls_is_left_as_it_is(fake, other):
    store = {}
    draft_id = _draft(fake, store)["draft"]["id"]

    class Changes(Unfinished):
        def claim(self, key, record):
            store[draft_id] = {k: v for k, v in {**store[draft_id], **other}.items() if k != "text"}
            return super().claim(key, record)

    result = drafts.send_draft(draft_id, store=store, registry=fake, sent_log={}, sends=Changes(), now=NOW)
    assert result.error_kind == "unconfirmed"
    assert "text" not in store[draft_id] and {**store[draft_id], **other} == store[draft_id]


@pytest.mark.parametrize("ends", ["rate_limited", "auth", "network"])
def test_a_slow_first_send_does_not_undo_the_retry_that_went_out(fake, ends):
    """While the first call waits, a second one cannot tell, the operator looks and retries, and the retry goes out."""
    store, channel = {}, fake["fake"]
    draft_id = _draft(fake, store)["draft"]["id"]
    with_stores = dict(store=store, registry=fake, sent_log={}, sends={}, now=NOW)
    post = channel.send

    def slow(ref, draft, *, dry_run=False):
        if dry_run:
            return post(ref, draft, dry_run=True)
        del channel.send  # only the first call is slow
        assert drafts.send_draft(draft_id, **with_stores).error_kind == "unconfirmed"
        assert drafts.mark(draft_id, retry=True, store=store, registry=fake, now=NOW)["ok"]
        assert drafts.send_draft(draft_id, **with_stores).ok
        raise ChannelError("the first call ends at last", kind=ends)

    channel.send = slow
    first = drafts.send_draft(draft_id, **with_stores)
    # only a call that cannot have posted may answer that nothing more was sent
    assert first.ok == (ends != "network") and first.plan.get("draft") == draft_id
    assert bool(first.plan.get("sent_record")) == (ends == "network")
    assert store[draft_id]["state"] == "sent" and "text" not in store[draft_id]
    drafts.send_draft(draft_id, **with_stores)
    assert len(channel.sent) == 1


@pytest.mark.parametrize("other", [{"state": "sent"}, {"state": "abandoned"}, {"attempt": 1}], ids=["sent", "abandoned", "retried"])
def test_a_send_that_fails_leaves_what_was_settled_meanwhile(fake, other):
    store, channel = {}, fake["fake"]
    draft_id = _draft(fake, store)["draft"]["id"]
    post = channel.send

    def slow(ref, draft, *, dry_run=False):
        if dry_run:
            return post(ref, draft, dry_run=True)
        store[draft_id] = {k: v for k, v in {**store[draft_id], **other}.items() if k != "text"}
        raise ChannelError("no", kind="auth")

    channel.send = slow
    drafts.send_draft(draft_id, store=store, registry=fake, sent_log={}, sends={}, now=NOW)
    assert "text" not in store[draft_id] and {**store[draft_id], **other} == store[draft_id]


@pytest.mark.parametrize("meanwhile", ["retried", "abandoned"])
def test_a_first_send_that_may_have_posted_says_so_on_a_draft_that_was_not_sent(fake, meanwhile):
    """The operator looked before the first message landed: the draft waits until they look again."""
    store, channel = {}, fake["fake"]
    draft_id = _draft(fake, store)["draft"]["id"]
    with_stores = dict(store=store, registry=fake, sent_log={}, sends={}, now=NOW)
    post = channel.send

    def slow(ref, draft, *, dry_run=False):
        if dry_run:
            return post(ref, draft, dry_run=True)
        del channel.send
        if meanwhile == "retried":
            assert drafts.send_draft(draft_id, **with_stores).error_kind == "unconfirmed"
            assert drafts.mark(draft_id, retry=True, store=store, registry=fake, now=NOW)["ok"]
        else:
            store[draft_id] = {**store[draft_id], "state": "abandoned"}
        post(ref, draft)
        raise ChannelError("the connection dropped after the post", kind="network")

    channel.send = slow
    assert drafts.send_draft(draft_id, **with_stores).error_kind == "network"
    assert store[draft_id]["state"] == "failed" and store[draft_id]["sent"]
    drafts.send_draft(draft_id, **with_stores)
    assert len(channel.sent) == 1


@pytest.mark.parametrize("ends", [None, "network"])
@pytest.mark.parametrize("error", [TimeoutError("busy"), ValueError("cut off")], ids=["disk", "damaged"])
def test_a_record_that_cannot_be_read_after_the_send_hides_nothing(fake, ends, error):
    class Unreadable(dict):
        posted = False

        def __getitem__(self, key):
            if self.posted:
                raise error
            return super().__getitem__(key)

        def get(self, key, default=None):
            return self[key] if key in self else default

    store, channel = Unreadable(), fake["fake"]
    draft_id = _draft(fake, store)["draft"]["id"]
    post = channel.send

    def send(ref, draft, *, dry_run=False):
        result = post(ref, draft, dry_run=dry_run)
        if not dry_run:
            store.posted = True
            if ends:
                raise ChannelError("no answer", kind=ends)
        return result

    channel.send = send
    result = drafts.send_draft(draft_id, store=store, registry=fake, sent_log={}, sends={}, now=NOW)
    assert (result.ok, result.error_kind) == (ends is None, ends)
    store.posted = False
    assert store[draft_id]["state"] == ("failed" if ends else "sent")


def test_a_send_that_may_have_gone_out_is_written_even_when_the_draft_changed(fake, monkeypatch):
    store = {}
    draft_id = _draft(fake, store)["draft"]["id"]

    def unsure(*args, **kwargs):
        store[draft_id] = {**store[draft_id], "note": "changed"}
        return ops.SendResult(ok=False, channel="fake", conversation=REF, error="no answer", error_kind="unconfirmed", plan={"sent_record": "log-9"})

    monkeypatch.setattr(ops, "send", unsure)
    drafts.send_draft(draft_id, store=store, registry=fake, sent_log={}, sends={}, now=NOW)
    assert (store[draft_id]["state"], store[draft_id]["sent"]) == ("failed", "log-9")


def test_a_send_log_that_cannot_be_settled_never_hides_a_send_that_went_out(fake):
    class Broken(dict):
        def __setitem__(self, key, value):
            if self.get(key, {}).get("state") == "unconfirmed":
                raise OSError("disk full")
            super().__setitem__(key, value)

    store, sends, log = {}, {}, Broken()
    draft_id = _draft(fake, store)["draft"]["id"]
    fake["fake"].land_then_fail = "network"
    drafts.send_draft(draft_id, store=store, registry=fake, sent_log=log, sends=sends, now=NOW)
    again = drafts.send_draft(draft_id, store=store, registry=fake, sent_log=log, sends=sends, now=NOW)
    assert again.ok and store[draft_id]["state"] == "sent", again
    assert again.plan["sent_log"].startswith("not settled: OSError")


def test_replaying_a_send_already_sent_does_not_relabel_its_log_entry(fake):
    store, sends, log = {}, {}, {}
    draft_id = _draft(fake, store)["draft"]["id"]
    before = dict(store[draft_id])
    first = drafts.send_draft(draft_id, store=store, registry=fake, sent_log=log, sends=sends, now=NOW)
    entry = store[draft_id]["sent"]
    store[draft_id] = before  # the store write after a good send was lost
    again = drafts.send_draft(draft_id, store=store, registry=fake, sent_log=log, sends=sends, now=NOW)
    assert first.ok and again.ok and "idempotency" in again.plan and "idempotency_outcome" not in again.plan
    assert "settled_by" not in log[entry]


# ------------------------------------------------------------------ the leftovers of #181 (#189)


def test_a_plain_replay_of_a_key_a_read_back_settled_is_not_reported_as_a_read_back(fake):
    store, sends, log = {}, {}, {}
    draft_id = _draft(fake, store)["draft"]["id"]
    fake["fake"].land_then_fail = "network"
    drafts.send_draft(draft_id, store=store, registry=fake, sent_log=log, sends=sends, now=NOW)
    again = drafts.send_draft(draft_id, store=store, registry=fake, sent_log=log, sends=sends, now=NOW)
    assert again.ok and again.plan["idempotency_outcome"] == "read_back"
    # the same key asked once more through ops.send: a plain replay, not another read-back
    from correspond import ops

    (key,) = sends
    replay = ops.send(
        REF, "Hello Ada, the export is fixed.", registry=fake, idempotency_key=key, sends=sends, sent_log=log
    )
    assert replay.ok and "idempotency_outcome" not in replay.plan and "already sent" in replay.plan["idempotency"]


def test_a_new_log_entry_made_by_a_settle_carries_the_attempts_key_and_is_pointed_at():
    log, record = {}, {"id": "d1", "ref": "fake:example/demo", "state": "failed", "attempt": 2, "text_key": "k"}
    drafts._settle_sent_log(record, {"message_id": "<a@example.org>"}, log, NOW, by="read_back")
    (entry,) = log.values()
    assert record["sent"] in log and entry["idempotency_key"] == "draft-d1-2" and entry["settled_by"] == "read_back"


def test_a_server_that_names_no_uid_for_a_flagged_draft_is_not_found_and_says_why():
    imap = FakeDrafts()
    imap.gone = True
    out = Email(imap=lambda: imap).discard_draft({"folder": "[Gmail]/Drafts", "uidvalidity": "7", "uid": "42"})
    assert out["outcome"] == "not_found" and "\\Deleted" in out["reason"]


def test_a_first_send_whose_log_write_failed_is_failed_and_says_how_to_retry(fake):
    class Full(dict):
        def __setitem__(self, key, value):
            raise OSError("disk full")

    store, sends = {}, {}
    draft_id = _draft(fake, store)["draft"]["id"]
    fake["fake"].land_then_fail = "network"
    first = drafts.send_draft(
        draft_id, store=store, registry=fake, sent_log=Full(), sends=sends, now=NOW
    )
    assert not first.ok and first.plan["sent_log"].startswith("not recorded: OSError")
    assert store[draft_id]["state"] == "failed"
    assert f"draft-mark {draft_id} --retry" in first.error
    log = {}
    again = drafts.send_draft(
        draft_id, store=store, registry=fake, sent_log=log, sends=sends, now=NOW
    )
    assert again.ok and store[draft_id]["state"] == "sent"
    assert len(fake["fake"].sent) == 1 and store[draft_id]["sent"] in log
