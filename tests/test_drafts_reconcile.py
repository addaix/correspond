"""Reconciling outbound drafts against the mailbox (#177): a scripted IMAP server, nothing real is read or written."""

import copy
import os
import re
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from email.utils import format_datetime, parsedate_to_datetime

import pytest

from correspond import drafts, tools
from correspond.channels.mail import Email
from correspond.errors import ChannelError, CorrespondError

NOW = datetime(2026, 11, 3, 10, 0, tzinfo=timezone.utc)
LATER = NOW + timedelta(hours=2)
TO = "ada@example.org"


def _mail(
    text,
    *,
    message_id,
    to=TO,
    cc=None,
    bcc=None,
    subject="The export",
    in_reply_to=None,
    date=None,
    attachment=None,
):
    message = EmailMessage()
    message["From"], message["To"], message["Subject"] = "me@example.org", to, subject
    if cc:
        message["Cc"] = cc
    if bcc:
        message["Bcc"] = bcc
    if message_id:
        message["Message-ID"] = message_id
    if in_reply_to:
        message["In-Reply-To"] = in_reply_to
        message["References"] = in_reply_to
    message["Date"] = format_datetime(date or LATER)
    message.set_content(text)
    if attachment:
        message.add_attachment(
            attachment, maintype="application", subtype="pdf", filename="quote.pdf"
        )
    return message.as_bytes()


def _header(raw, name):
    head = raw.split(b"\r\n\r\n", 1)[0].split(b"\n\n", 1)[0]
    found = re.search(rb"(?im)^" + name.encode() + rb":[ \t]*(.*)$", head)
    return found.group(1).strip().decode() if found else None


_DEFAULT = object()


class FakeMailbox:
    """An IMAP server with folders (``[Gmail]/Drafts``, ``[Gmail]/Sent Mail``, ``INBOX``): APPEND, LIST, SEARCH (ALL, SINCE, HEADER, X-GM-RAW rfc822msgid:) and FETCH of a whole message or some headers.

    ``broken`` names folders that refuse SELECT. ``commands`` records what was asked, so a
    test can check nothing was ever flagged, expunged or appended by a read-back.
    """

    def __init__(self, *, gmail=True, broken=()):
        self.folders = {"INBOX": {}, "[Gmail]/Drafts": {}, "[Gmail]/Sent Mail": {}}
        self.validity = {name: "7" for name in self.folders}
        self.next_uid = 40
        self.gmail, self.broken = gmail, set(broken)
        self.selected = None
        self.commands = []
        self.stored = {}

    # what a mail client does
    def put(self, folder, raw, *, stored=_DEFAULT):
        """``stored``: when the server stored it (INTERNALDATE; the Date header's when not given; ``None`` for a server that says nothing)."""
        self.next_uid += 1
        self.folders[folder][self.next_uid] = raw
        if stored is not _DEFAULT:
            self.stored[(folder, self.next_uid)] = stored
        return self.next_uid

    def take(self, folder, message_id):
        for uid, raw in list(self.folders[folder].items()):
            if _header(raw, "Message-ID") == message_id:
                return self.folders[folder].pop(uid)
        raise AssertionError(f"{message_id} is not in {folder}")

    # the IMAP commands correspond uses
    def capability(self):
        return "OK", [b"IMAP4rev1 UIDPLUS" + (b" X-GM-EXT-1" if self.gmail else b"")]

    def list(self):
        return "OK", [
            b'(\\HasNoChildren) "/" "INBOX"',
            b'(\\HasNoChildren \\Drafts) "/" "[Gmail]/Drafts"',
            b'(\\HasNoChildren \\Sent) "/" "[Gmail]/Sent Mail"',
        ]

    def select(self, mailbox, readonly=False):
        name = mailbox.strip('"')
        self.commands.append(("SELECT", name, readonly))
        if name not in self.folders or name in self.broken:
            return "NO", [b"no such mailbox"]
        self.selected = name
        return "OK", [str(len(self.folders[name])).encode()]

    def response(self, code):
        if code == "UIDVALIDITY":
            return code, [self.validity[self.selected].encode()]
        return code, [None]

    def append(self, mailbox, flags, when, data):
        name = mailbox.strip('"')
        self.commands.append(("APPEND", name))
        uid = self.put(name, data)
        return "OK", [f"[APPENDUID {self.validity[name]} {uid}] APPEND completed".encode()]

    def uid(self, command, *args):
        self.commands.append((command, *args))
        messages = self.folders[self.selected]
        if command == "SEARCH":
            uids, tokens = sorted(messages), list(args)
            for i, token in enumerate(tokens):
                if token == "SINCE":
                    day = datetime.strptime(tokens[i + 1], "%d-%b-%Y").date()
                    uids = [u for u in uids if self._date(messages[u]) >= day]
                elif token == "HEADER":
                    needle = tokens[i + 2].strip('"')
                    uids = [u for u in uids if needle in (_header(messages[u], tokens[i + 1]) or "")]
                elif token == "X-GM-RAW":
                    assert self.gmail, "X-GM-RAW on a server without X-GM-EXT-1"
                    query = tokens[i + 1].strip('"')
                    assert query.startswith("rfc822msgid:"), query
                    wanted = query[len("rfc822msgid:") :].strip("<>")
                    uids = [u for u in uids if (_header(messages[u], "Message-ID") or "").strip("<>") == wanted]
            return "OK", [" ".join(map(str, uids)).encode()]
        if command == "FETCH":
            what, data = args[1], []
            for uid in (int(x) for x in args[0].split(",")):
                if uid not in messages:
                    continue
                raw = messages[uid]
                if "HEADER.FIELDS" in what:
                    names = re.search(r"\(([^()]*)\)\]", what).group(1).split()
                    raw = b"".join(
                        f"{n}: {_header(raw, n)}\r\n".encode() for n in names if _header(raw, n)
                    ) + b"\r\n"
                internal = ""
                if "INTERNALDATE" in what:
                    at = self.stored.get((self.selected, uid), _DEFAULT)
                    if at is _DEFAULT:  # the server stored it when its Date says, unless it has none
                        at = self._date_time(messages[uid])
                    if at:
                        internal = ' INTERNALDATE "' + at.astimezone(timezone.utc).strftime("%d-%b-%Y %H:%M:%S +0000") + '"'
                data += [(f"{uid} (UID {uid}{internal} BODY[] {{{len(raw)}}}".encode(), raw), b")"]
            return "OK", data
        raise AssertionError(f"a read-back must not {command}")

    def logout(self):
        pass

    @staticmethod
    def _date_time(raw):
        text = _header(raw, "Date")
        return parsedate_to_datetime(text) if text else None

    @classmethod
    def _date(cls, raw):
        found = cls._date_time(raw)
        return found.date() if found else datetime.max.date()  # no Date: SINCE (the server's own date) keeps it


class FakeSmtp:
    def __init__(self):
        self.sent = []

    def send_message(self, message, to_addrs=None):
        self.sent.append(message)

    def quit(self):
        pass


@pytest.fixture
def mailbox(monkeypatch):
    monkeypatch.setenv("CORRESPOND_EMAIL_USER", "me@example.org")
    monkeypatch.delenv("CORRESPOND_EMAIL_ADOPT_DRAFTS", raising=False)
    box = FakeMailbox()
    return {
        "box": box,
        "registry": {"email": Email(imap=lambda: box, smtp=FakeSmtp)},
        "store": {},
        "log": {},
    }


def _made(m, text="The export is fixed.", **kw):
    made = drafts.draft(f"email:{TO}", text, title="The export", store=m["store"],
                        registry=m["registry"], now=NOW, **kw)  # fmt: skip
    assert made["ok"], made
    return made["draft"]


def _sync(m, **kw):
    return drafts.reconcile(store=m["store"], sent_log=m["log"], registry=m["registry"],
                            deidentify=kw.pop("deidentify", None), now=kw.pop("now", LATER),
                            key=kw.pop("key", b"k" * 32), cursors=m.setdefault("cursors", {}),
                            **kw)  # fmt: skip


def _discard(m, **kw):
    """Two runs, :data:`drafts.DISCARD_AFTER` apart: a draft gone on both is discarded."""
    _sync(m, **kw)
    return _sync(m, now=LATER + drafts.DISCARD_AFTER, **kw)


def _sent_by_client(m, record, *, message_id=None, text=None):
    """What a mail client does when the operator presses Send on the saved draft."""
    raw = m["box"].take("[Gmail]/Drafts", record["message_id"])
    if message_id or text:
        raw = _mail(text or "The export is fixed.", message_id=message_id or record["message_id"],
                    in_reply_to=record.get("thread"))  # fmt: skip
    m["box"].put("[Gmail]/Sent Mail", raw)


# ------------------------------------------------------------------ the acceptance cases


def test_a_draft_sent_from_the_mail_client_with_its_message_id_is_sent(mailbox):
    record = _made(mailbox, expects_reply=True)
    _sent_by_client(mailbox, record)
    report = _sync(mailbox)
    [entry] = report["accounts"]
    assert report["ok"] and entry["sent"] == [record["id"]], report
    stored = mailbox["store"][record["id"]]
    assert stored["state"] == "sent" and "text" not in stored
    assert stored["mailbox"]["observed"]["by"] == "message_id"
    # the send log has an entry the replies of draft:<id> are found by
    [entry] = mailbox["log"].values()
    assert entry["rests_on"] == f"draft:{record['id']}"
    assert entry["message_id"] == record["message_id"] and entry["state"] == "sent"
    assert stored["sent"] in mailbox["log"]
    assert [d["id"] for d in drafts.drafts(store=mailbox["store"], state="sent", expects_reply=True)] == [record["id"]]


def test_the_card_of_a_draft_posts_nothing_once_its_text_is_found_sent_from_another(mailbox, monkeypatch):
    from types import SimpleNamespace

    from correspond.errors import NeedsApproval

    def hold(ref, draft, audience, **context):
        raise NeedsApproval("a person reads it")

    keys, cards, smtp = [], [], FakeSmtp()

    def run(argv, *, input, **kwargs):
        keys.append(argv[-1])
        cards.append(input)
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(drafts, "held_command", lambda **_: ["show"])
    monkeypatch.setattr(drafts, "_now", lambda now: now or LATER)
    mailbox["registry"] = {"email": Email(imap=lambda: mailbox["box"], smtp=lambda: smtp)}
    stores = {"store": mailbox["store"], "registry": mailbox["registry"], "sends": {}, "sent_log": mailbox["log"], "deidentify": None}
    first, second = _made(mailbox), _made(mailbox)
    drafts.send_draft(second["id"], before_send=hold, held_runner=run, now=LATER, **stores)
    _sent_by_client(mailbox, first)
    _sync(mailbox)
    assert mailbox["store"][first["id"]]["state"] == "sent"
    said = drafts.release(keys[0], now=LATER, **stores)
    assert "the same text was sent since it was shown" in said.error and smtp.sent == []
    drafts.send_draft(second["id"], before_send=hold, held_runner=run, now=LATER, **stores)
    assert len(cards) == 2 and "Same text already sent here" in cards[1]


def test_a_draft_sent_with_a_rewritten_message_id_is_found_by_the_fallback(mailbox):
    record = _made(mailbox, text="The export is fixed.\nAda", reply_to="<q1@example.org>")
    _sent_by_client(mailbox, record, message_id="<rewritten@mail.example.org>",
                    text="The export is fixed.  \r\nAda\n")  # fmt: skip
    report = _sync(mailbox)
    stored = mailbox["store"][record["id"]]
    assert stored["state"] == "sent", report
    assert stored["mailbox"]["observed"]["by"] == "fallback"
    assert stored["message_id"] == "<rewritten@mail.example.org>"


def test_a_draft_gone_from_drafts_with_nothing_in_sent_is_discarded_never_sent(mailbox):
    record = _made(mailbox)
    mailbox["box"].take("[Gmail]/Drafts", record["message_id"])
    first = _sync(mailbox)["accounts"][0]  # gone once: it may still sit in an outbox
    assert first["gone"] == [record["id"]] and mailbox["store"][record["id"]]["state"] == "ready"
    report = _discard(mailbox)
    stored = mailbox["store"][record["id"]]
    assert report["accounts"][0]["discarded"] == [record["id"]]
    assert stored["state"] == "abandoned" and stored["discarded"] is True
    assert stored["sent"] is None and mailbox["log"] == {}
    # it was only discarded in a client that keeps no Sent copy... and then it turns up
    mailbox["box"].put("[Gmail]/Sent Mail", _mail("The export is fixed.", message_id=record["message_id"]))
    assert _sync(mailbox)["accounts"][0]["sent"] == [record["id"]]
    assert mailbox["store"][record["id"]]["state"] == "sent"


def test_an_adopted_draft_with_a_placeholder_is_reported_and_its_text_stays_in_the_mailbox(
    mailbox, monkeypatch
):
    box = mailbox["box"]
    box.put("[Gmail]/Drafts", _mail("Dear [Name],\nthe quote is attached.", message_id="<client-1@mail.example.org>",
                                    cc="grace@example.org", bcc="audit@example.org", attachment=b"%PDF-1",
                                    in_reply_to="<q9@client.example.net>"))  # fmt: skip
    # not on the allowlist: nothing is adopted
    assert _sync(mailbox)["accounts"] == [] and mailbox["store"] == {}
    monkeypatch.setenv("CORRESPOND_EMAIL_ADOPT_DRAFTS", "true")
    seen = []

    def deidentify(texts, *, learn=True):
        seen.extend(texts)
        return [f"<S{i}>" for i, _ in enumerate(texts)]

    report = _sync(mailbox, deidentify=deidentify)
    [entry] = report["accounts"]
    [adopted_id] = entry["adopted"]
    record = mailbox["store"][adopted_id]
    assert record["origin"] == "adopted" and record["state"] == "drafted"
    assert [r["id"] for r in entry["reported"]] == [adopted_id]
    assert "placeholder.slot" in record["check"]["line"]
    # the subject, the recipients and the attachment name went through the de-identifier
    assert "The export" in seen and "email:audit@example.org" in seen and "quote.pdf" in seen
    assert record["subject"] == "<S0>" and record["ref"] == "email:"
    held = str({k: v for k, v in record.items() if k != "message_id"})
    assert "example.org" not in held and "client.example.net" not in held
    assert "[Name]" not in held  # the rules' ids are kept, never the words they matched
    assert "text" not in record and record["text_key"] and record["attachments"][0]["sha256"]
    # correspond never sends it
    refused = drafts.send_draft(adopted_id, store=mailbox["store"], registry=mailbox["registry"],
                                sent_log={}, sends={}, now=LATER)  # fmt: skip
    assert not refused.ok and "adopted" in refused.error
    # a second run adopts nothing more, and reports it again while it is in Drafts
    again = _sync(mailbox, deidentify=deidentify)["accounts"][0]
    assert again["adopted"] == [] and [r["id"] for r in again["reported"]] == [adopted_id]
    # once the operator sends it from the client, it is sent
    _sent_by_client(mailbox, record)
    assert _sync(mailbox, deidentify=deidentify)["accounts"][0]["sent"] == [adopted_id]


def test_an_unreadable_folder_leaves_every_record_as_it_was_and_says_unknown(mailbox):
    record = _made(mailbox)
    mailbox["box"].take("[Gmail]/Drafts", record["message_id"])
    mailbox["box"].broken = {"[Gmail]/Sent Mail"}
    report = _sync(mailbox)
    [entry] = report["accounts"]
    stored = mailbox["store"][record["id"]]
    assert entry["unknown"] == [record["id"]] and stored["state"] == "ready"
    assert stored["mailbox"]["observed"]["state"] == "unknown"
    assert any("could not be read" in p for p in entry["problems"])


def test_running_it_twice_changes_nothing_the_second_time(mailbox, monkeypatch):
    monkeypatch.setenv("CORRESPOND_EMAIL_ADOPT_DRAFTS", "true")
    sent, gone, kept = _made(mailbox), _made(mailbox, text="Another."), _made(mailbox, text="Kept.")
    _sent_by_client(mailbox, sent)
    mailbox["box"].take("[Gmail]/Drafts", gone["message_id"])
    mailbox["box"].put("[Gmail]/Drafts", _mail("TODO: the figures", message_id="<client-2@mail.example.org>"))
    failed = _made(mailbox, text="Failed.")
    mailbox["store"][failed["id"]] = {**mailbox["store"][failed["id"]], "state": "failed"}
    mailbox["box"].take("[Gmail]/Drafts", failed["message_id"])
    _discard(mailbox)
    before = copy.deepcopy((mailbox["store"], mailbox["log"]))
    again = _sync(mailbox, now=LATER + timedelta(days=1))  # a later run restamps nothing
    assert (mailbox["store"], mailbox["log"]) == before
    entry = again["accounts"][0]
    assert entry["sent"] == entry["discarded"] == entry["adopted"] == []
    assert mailbox["store"][kept["id"]]["state"] == "ready"
    # and the read-back never flagged, expunged or appended anything
    writes = [c for c in mailbox["box"].commands if c[0] in ("STORE", "EXPUNGE", "APPEND", "COPY", "MOVE")]
    assert len(writes) == 4  # the four drafts correspond saved, nothing else


# ------------------------------------------------------------------ what must never be guessed


def test_a_message_to_the_same_people_with_other_text_is_unknown_not_sent(mailbox):
    record = _made(mailbox)
    _sent_by_client(mailbox, record, message_id="<other@mail.example.org>", text="Edited in the client.")
    stored_before = dict(mailbox["store"][record["id"]])
    entry = _sync(mailbox)["accounts"][0]
    assert entry["unknown"] == [record["id"]]
    assert mailbox["store"][record["id"]]["state"] == stored_before["state"]


def test_two_matching_copies_are_ambiguous(mailbox):
    record = _made(mailbox)
    mailbox["box"].take("[Gmail]/Drafts", record["message_id"])
    for n in (1, 2):
        mailbox["box"].put("[Gmail]/Sent Mail", _mail("The export is fixed.", message_id=f"<copy{n}@mail.example.org>"))
    assert _sync(mailbox)["accounts"][0]["unknown"] == [record["id"]]


def test_a_copy_dated_before_the_draft_or_to_someone_else_is_not_its_copy(mailbox):
    record = _made(mailbox)
    mailbox["box"].take("[Gmail]/Drafts", record["message_id"])
    box = mailbox["box"]
    box.put("[Gmail]/Sent Mail", _mail("The export is fixed.", message_id="<old@x.example.org>", date=NOW - timedelta(days=2)))
    box.put("[Gmail]/Sent Mail", _mail("Lunch on Friday?", message_id="<else@x.example.org>", to="grace@example.org"))
    assert _discard(mailbox)["accounts"][0]["discarded"] == [record["id"]]


def test_a_failed_send_gone_from_drafts_stays_failed(mailbox):
    record = _made(mailbox)
    stored = mailbox["store"][record["id"]]
    mailbox["store"][record["id"]] = {**stored, "state": "failed"}
    mailbox["box"].take("[Gmail]/Drafts", record["message_id"])
    entry = _sync(mailbox)["accounts"][0]
    assert entry["unknown"] == [record["id"]]
    assert mailbox["store"][record["id"]]["state"] == "failed"


def test_a_failed_send_found_in_sent_settles_its_unconfirmed_log_entry(mailbox):
    record = _made(mailbox)
    mailbox["log"]["k1"] = {"state": "unconfirmed", "message_id": None, "rests_on": f"draft:{record['id']}"}
    stored = mailbox["store"][record["id"]]
    mailbox["store"][record["id"]] = {**stored, "state": "failed", "sent": "k1"}
    # the SMTP send went out and Gmail copied it to Sent; the saved draft is still there
    mailbox["box"].put("[Gmail]/Sent Mail", _mail("The export is fixed.", message_id=record["message_id"]))
    assert _sync(mailbox)["accounts"][0]["sent"] == [record["id"]]
    assert mailbox["log"]["k1"]["state"] == "sent" and mailbox["log"]["k1"]["message_id"] == record["message_id"]
    assert len(mailbox["log"]) == 1


def test_without_gmail_the_message_id_is_searched_by_header_and_checked_exactly(monkeypatch):
    monkeypatch.setenv("CORRESPOND_EMAIL_USER", "me@example.org")
    box = FakeMailbox(gmail=False)
    m = {"box": box, "registry": {"email": Email(imap=lambda: box, smtp=FakeSmtp)}, "store": {}, "log": {}}
    record = _made(m)
    _sent_by_client(m, record)
    assert _sync(m)["accounts"][0]["sent"] == [record["id"]]
    assert any(c[0] == "SEARCH" and "HEADER" in c for c in box.commands)


def test_a_discarded_record_found_in_drafts_again_is_reopened(mailbox):
    record = _made(mailbox)
    raw = mailbox["box"].take("[Gmail]/Drafts", record["message_id"])
    _discard(mailbox)
    mailbox["box"].put("[Gmail]/Drafts", raw)
    entry = _sync(mailbox, now=LATER + 2 * drafts.DISCARD_AFTER)["accounts"][0]
    assert entry["reopened"] == [record["id"]]
    assert mailbox["store"][record["id"]]["state"] == "ready"


def test_an_adopted_draft_edited_in_the_client_is_checked_again(mailbox, monkeypatch):
    monkeypatch.setenv("CORRESPOND_EMAIL_ADOPT_DRAFTS", "true")
    box = mailbox["box"]
    box.put("[Gmail]/Drafts", _mail("TODO: the figures", message_id="<client-3@mail.example.org>"))
    [adopted] = _sync(mailbox)["accounts"][0]["adopted"]
    assert mailbox["store"][adopted]["state"] == "drafted"
    box.take("[Gmail]/Drafts", "<client-3@mail.example.org>")
    box.put("[Gmail]/Drafts", _mail("The figures are attached.", message_id="<client-3@mail.example.org>"))
    entry = _sync(mailbox)["accounts"][0]
    assert entry["rechecked"] == [adopted] and mailbox["store"][adopted]["state"] == "ready"


def test_a_failing_de_identifier_adopts_nothing(mailbox, monkeypatch):
    monkeypatch.setenv("CORRESPOND_EMAIL_ADOPT_DRAFTS", "true")
    mailbox["box"].put("[Gmail]/Drafts", _mail("Hello.", message_id="<client-4@mail.example.org>"))

    def broken(texts, *, learn=True):
        raise RuntimeError("the model is not loaded")

    report = _sync(mailbox, deidentify=broken)
    assert not report["ok"] and mailbox["store"] == {}


def test_the_tool_and_the_scheduled_sync(monkeypatch, tmp_path):
    from correspond import registry

    monkeypatch.setattr(drafts, "DISCARD_AFTER", timedelta(0))  # one run is enough here
    monkeypatch.setenv("CORRESPOND_EMAIL_USER", "me@example.org")
    box = FakeMailbox()
    process = registry.build_registry()  # the process registry, with the scripted mailbox
    registry.register_channel(Email(imap=lambda: box, smtp=FakeSmtp), replace=True, registry=process)
    monkeypatch.setattr(registry, "channels", lambda: process)
    made = tools.draft(f"email:{TO}", "The export is fixed.", title="The export")
    assert made["ok"], made
    box.take("[Gmail]/Drafts", made["draft"]["message_id"])
    result = tools.drafts_sync()
    assert result["ok"] and "1 discarded" in result["summary"], result
    assert tools.drafts(state="abandoned")["drafts"][0]["discarded"] is True
    # the scheduler's sync runs it too, and a second run has nothing to say
    synced = tools.sync()
    assert synced["ok"] and "drafts:" not in synced["text"], synced


# ------------------------------------------------------------------ review round 1 (#177)


def test_a_discarded_draft_is_never_matched_by_the_fallback(mailbox):
    record = _made(mailbox, text="Thanks, see you Monday.")
    mailbox["box"].take("[Gmail]/Drafts", record["message_id"])
    assert _discard(mailbox)["accounts"][0]["discarded"] == [record["id"]]
    # weeks later the same words go to the same person from a phone, with a new Message-ID
    mailbox["box"].put("[Gmail]/Sent Mail", _mail("Thanks, see you Monday.", message_id="<phone@mail.example.org>",
                                                  date=LATER + timedelta(days=20)))  # fmt: skip
    _sync(mailbox, now=LATER + timedelta(days=21))
    assert mailbox["store"][record["id"]]["state"] == "abandoned"
    # and after DISCARDED_FOLLOWED it is not looked for at all
    later = LATER + drafts.DISCARDED_FOLLOWED + timedelta(days=1)
    assert _sync(mailbox, now=later)["accounts"] == []


def test_one_sent_copy_matching_two_drafts_settles_neither(mailbox):
    a, b = _made(mailbox), _made(mailbox)
    mailbox["box"].take("[Gmail]/Drafts", a["message_id"])
    _sent_by_client(mailbox, b, message_id="<rewritten@mail.example.org>")
    entry = _sync(mailbox)["accounts"][0]
    assert sorted(entry["unknown"]) == sorted([a["id"], b["id"]]) and mailbox["log"] == {}


def test_a_copy_with_other_files_is_unknown(mailbox, tmp_path):
    from correspond.model import Attachment

    path = tmp_path / "quote.pdf"
    path.write_bytes(b"%PDF-1 the quote")
    data = path.read_bytes()
    import hashlib

    pinned = Attachment(ref=f"file:{path}", media_type="application/pdf", name="quote.pdf",
                        size=len(data), sha256=hashlib.sha256(data).hexdigest(), loader=lambda: data)  # fmt: skip
    record = _made(mailbox, text="The quote is attached.", attachments=[pinned])
    mailbox["box"].take("[Gmail]/Drafts", record["message_id"])
    mailbox["box"].put("[Gmail]/Sent Mail", _mail("The quote is attached.", message_id="<other@mail.example.org>",
                                                  attachment=b"%PDF-1 another quote"))  # fmt: skip
    assert _sync(mailbox)["accounts"][0]["unknown"] == [record["id"]]
    mailbox["box"].take("[Gmail]/Sent Mail", "<other@mail.example.org>")
    mailbox["box"].put("[Gmail]/Sent Mail", _mail("The quote is attached.", message_id="<same@mail.example.org>",
                                                  attachment=data))  # fmt: skip
    assert _sync(mailbox)["accounts"][0]["sent"] == [record["id"]]


def test_one_match_among_more_than_were_compared_is_unknown(mailbox, monkeypatch):
    from correspond.channels import mail

    monkeypatch.setattr(mail, "FALLBACK_SCAN", 2)
    record = _made(mailbox)
    _sent_by_client(mailbox, record, message_id="<rewritten@mail.example.org>")
    for n in range(3):
        mailbox["box"].put("[Gmail]/Sent Mail", _mail(f"Other {n}.", message_id=f"<o{n}@x.example.org>", to="grace@example.org"))
    _sent_by_client_order = mailbox["box"].folders["[Gmail]/Sent Mail"]
    # the copy is the oldest of four: past the two compared, so nothing is said for sure
    assert len(_sent_by_client_order) == 4
    assert _sync(mailbox)["accounts"][0]["unknown"] == [record["id"]]


def test_an_unreadable_drafts_folder_or_a_short_fetch_changes_nothing(mailbox):
    record = _made(mailbox)
    mailbox["box"].broken = {"[Gmail]/Drafts"}
    entry = _sync(mailbox)["accounts"][0]
    assert entry["unknown"] == [record["id"]] and mailbox["store"][record["id"]]["state"] == "ready"
    mailbox["box"].broken = set()

    class Short(FakeMailbox):
        def uid(self, command, *args):
            if command == "FETCH" and self.selected == "[Gmail]/Drafts" and "MESSAGE-ID" in args[1]:
                return "OK", []
            return super().uid(command, *args)

    short = Short()
    short.folders = mailbox["box"].folders
    mailbox["registry"]["email"] = Email(imap=lambda: short, smtp=FakeSmtp)
    entry = _sync(mailbox)["accounts"][0]
    assert entry["unknown"] == [record["id"]] and entry["discarded"] == []


def test_the_fallback_without_gmail(monkeypatch):
    monkeypatch.setenv("CORRESPOND_EMAIL_USER", "me@example.org")
    box = FakeMailbox(gmail=False)
    m = {"box": box, "registry": {"email": Email(imap=lambda: box, smtp=FakeSmtp)}, "store": {}, "log": {}}
    record = _made(m)
    _sent_by_client(m, record, message_id="<rewritten@mail.example.org>")
    assert _sync(m)["accounts"][0]["sent"] == [record["id"]]


def test_a_connection_dropped_mid_read_is_a_retryable_failure_that_stores_nothing(mailbox):
    import imaplib

    record = _made(mailbox)
    before = copy.deepcopy(mailbox["store"])

    class Dropping(FakeMailbox):
        def uid(self, command, *args):
            raise imaplib.IMAP4.abort("socket error: EOF")

    dropping = Dropping()
    dropping.folders = mailbox["box"].folders
    mailbox["registry"]["email"] = Email(imap=lambda: dropping, smtp=FakeSmtp)
    report = _sync(mailbox)
    [entry] = report["accounts"]
    assert not report["ok"] and entry["retryable"] and entry["unknown"] == [record["id"]]
    assert mailbox["store"] == before


def test_the_hash_key_is_made_once_private_and_kept(tmp_path):
    import stat

    first = drafts.hash_key(data_dir=tmp_path)
    path = tmp_path.joinpath(*drafts.HASH_KEY_FILE)
    assert len(first) == 32 and drafts.hash_key(data_dir=tmp_path) == first
    assert os.name != "posix" or stat.S_IMODE(path.stat().st_mode) == 0o600  # Windows has no such modes


# ------------------------------------------------------------------ review round 2 (#177)


def test_its_text_sent_with_a_cc_added_or_without_its_thread_is_unknown_never_discarded(mailbox):
    cc = _made(mailbox, text="Here is the plan.")
    raw = mailbox["box"].take("[Gmail]/Drafts", cc["message_id"])
    assert raw
    mailbox["box"].put("[Gmail]/Sent Mail", _mail("Here is the plan.", message_id="<cc@mail.example.org>",
                                                  cc="grace@example.org"))  # fmt: skip
    threaded = _made(mailbox, text="Agreed, ship it.", reply_to="<q1@example.org>")
    mailbox["box"].take("[Gmail]/Drafts", threaded["message_id"])
    mailbox["box"].put("[Gmail]/Sent Mail", _mail("Agreed, ship it.", message_id="<nothread@mail.example.org>"))
    entry = _discard(mailbox)["accounts"][0]
    assert sorted(entry["unknown"]) == sorted([cc["id"], threaded["id"]]) and entry["discarded"] == []


def test_a_de_identified_adopted_draft_is_found_by_the_fallback_through_keyed_addresses(mailbox, monkeypatch):
    monkeypatch.setenv("CORRESPOND_EMAIL_ADOPT_DRAFTS", "true")
    box = mailbox["box"]
    box.put("[Gmail]/Drafts", _mail("See you at ten.", message_id="<client-9@mail.example.org>", date=NOW))
    surrogates = lambda texts, *, learn=True: [f"<S{i}>" for i, _ in enumerate(texts)]  # noqa: E731
    [adopted] = _sync(mailbox, deidentify=surrogates)["accounts"][0]["adopted"]
    assert "example.org" not in str(mailbox["store"][adopted]["recipients"])
    box.take("[Gmail]/Drafts", "<client-9@mail.example.org>")
    box.put("[Gmail]/Sent Mail", _mail("See you at ten.", message_id="<rewritten-9@mail.example.org>",
                                       date=LATER + timedelta(minutes=1)))  # fmt: skip
    entry = _sync(mailbox, deidentify=surrogates, now=LATER + timedelta(minutes=2))["accounts"][0]
    assert entry["sent"] == [adopted]


def test_a_record_kept_under_another_key_is_unknown_never_discarded(mailbox, monkeypatch):
    monkeypatch.setenv("CORRESPOND_EMAIL_ADOPT_DRAFTS", "true")
    mailbox["box"].put("[Gmail]/Drafts", _mail("See you at ten.", message_id="<client-8@mail.example.org>"))
    [adopted] = _sync(mailbox)["accounts"][0]["adopted"]
    mailbox["box"].take("[Gmail]/Drafts", "<client-8@mail.example.org>")
    for now in (LATER, LATER + drafts.DISCARD_AFTER):
        entry = drafts.reconcile(store=mailbox["store"], sent_log=mailbox["log"], registry=mailbox["registry"],
                                 deidentify=None, now=now, key=b"x" * 32)["accounts"][0]  # fmt: skip
    assert entry["unknown"] == [adopted] and mailbox["store"][adopted]["state"] != "abandoned"


def test_the_hash_key_file_is_whole_private_and_never_silently_replaced(tmp_path):
    import os
    import stat

    path = tmp_path.joinpath(*drafts.HASH_KEY_FILE)
    first = drafts.hash_key(data_dir=tmp_path)
    assert drafts.hash_key(data_dir=tmp_path) == first and not list(path.parent.glob(".*"))
    path.chmod(0o644)
    assert drafts.hash_key(data_dir=tmp_path) == first
    assert os.name != "posix" or stat.S_IMODE(path.stat().st_mode) == 0o600
    for damaged in ("zz", "ab" * 8):  # an empty file held no key: made again (below)
        path.write_text(damaged, encoding="ascii")
        with pytest.raises(drafts.CorrespondError, match="not a 32-byte key"):
            drafts.hash_key(data_dir=tmp_path)
    os.unlink(path)
    # another run's key linked first wins: ours is never written over it
    path.write_text("cd" * 32, encoding="ascii")
    assert drafts.hash_key(data_dir=tmp_path) == bytes.fromhex("cd" * 32)


def test_reconcile_keeps_its_key_beside_the_records(mailbox, tmp_path):
    record = _made(mailbox)
    assert record
    drafts.reconcile(store=mailbox["store"], sent_log=mailbox["log"], registry=mailbox["registry"],
                     deidentify=None, now=LATER, data_dir=tmp_path)  # fmt: skip
    assert tmp_path.joinpath(*drafts.HASH_KEY_FILE).is_file()


def test_an_old_draft_still_in_drafts_does_not_push_the_fallback_past_its_window(mailbox, monkeypatch):
    from correspond.channels import mail

    monkeypatch.setattr(mail, "FALLBACK_SCAN", 2)
    old = _made(mailbox, text="An old idea.")
    mailbox["store"][old["id"]] = {**mailbox["store"][old["id"]], "created_at": (NOW - timedelta(days=60)).isoformat()}
    for n in range(3):  # a month of other mail, before the new draft
        mailbox["box"].put("[Gmail]/Sent Mail", _mail(f"Other {n}.", message_id=f"<o{n}@x.example.org>",
                                                      to="grace@example.org", date=NOW - timedelta(days=30)))  # fmt: skip
    record = _made(mailbox)
    _sent_by_client(mailbox, record, message_id="<rewritten@mail.example.org>")
    assert _sync(mailbox)["accounts"][0]["sent"] == [record["id"]]


def test_an_unchanged_adopted_draft_is_not_downloaded_again(mailbox, monkeypatch):
    monkeypatch.setenv("CORRESPOND_EMAIL_ADOPT_DRAFTS", "true")
    mailbox["box"].put("[Gmail]/Drafts", _mail("TODO: the figures", message_id="<client-7@mail.example.org>"))
    _sync(mailbox)
    mailbox["box"].commands.clear()
    _sync(mailbox)
    whole = [c for c in mailbox["box"].commands if c[0] == "FETCH" and "BODY.PEEK[]" in str(c)]
    assert whole == []


def test_a_copy_correspond_itself_logged_is_no_other_drafts_copy(mailbox):
    record = _made(mailbox)
    mailbox["box"].take("[Gmail]/Drafts", record["message_id"])
    mailbox["box"].put("[Gmail]/Sent Mail", _mail("The export is fixed.", message_id="<logged@mail.example.org>"))
    mailbox["log"]["k9"] = {"state": "sent", "message_id": "<logged@mail.example.org>"}
    assert _discard(mailbox)["accounts"][0]["discarded"] == [record["id"]]


def test_a_discarded_record_seen_unknown_then_gone_again_says_so(mailbox):
    record = _made(mailbox)
    mailbox["box"].take("[Gmail]/Drafts", record["message_id"])
    _discard(mailbox)
    mailbox["box"].broken = {"[Gmail]/Drafts"}
    _sync(mailbox, now=LATER + timedelta(days=1))
    mailbox["box"].broken = set()
    _sync(mailbox, now=LATER + timedelta(days=2))
    assert mailbox["store"][record["id"]]["mailbox"]["observed"]["state"] == "gone"


def test_a_reported_draft_needs_the_operator():
    shown = tools._drafts_report({"ok": True, "accounts": [
        {"account": "email", "ok": True, "reported": [{"id": "d1", "line": "block: placeholder.marker"}]}]})  # fmt: skip
    assert shown["needs_operator"] and "REPORTED" in shown["summary"]


# ------------------------------------------------------------------ review round 3 (#177)


def test_its_own_copy_is_sent_even_when_the_server_cannot_search_message_ids(monkeypatch):
    class Blind(FakeMailbox):  # some servers do not index Message-ID for SEARCH HEADER
        def uid(self, command, *args):
            if command == "SEARCH" and "HEADER" in args:
                self.commands.append((command, *args))
                return "OK", [b""]
            return super().uid(command, *args)

    monkeypatch.setenv("CORRESPOND_EMAIL_USER", "me@example.org")
    box = Blind(gmail=False)
    m = {"box": box, "registry": {"email": Email(imap=lambda: box, smtp=FakeSmtp)}, "store": {}, "log": {}}
    record = _made(m)
    _sent_by_client(m, record)  # its own Message-ID, in Sent
    entry = _sync(m)["accounts"][0]
    assert entry["sent"] == [record["id"]] and m["store"][record["id"]]["state"] == "sent"


def test_a_copy_dated_before_the_draft_was_last_seen_in_drafts_is_never_its_copy(mailbox):
    record = _made(mailbox)
    # the same words go out separately while the draft still sits in Drafts...
    mailbox["box"].put("[Gmail]/Sent Mail", _mail("The export is fixed.", message_id="<separate@mail.example.org>",
                                                  date=LATER + timedelta(hours=1)))  # fmt: skip
    _sync(mailbox, now=LATER + timedelta(hours=2))  # ...and a run still finds the draft there
    mailbox["box"].take("[Gmail]/Drafts", record["message_id"])
    for hours in (3, 5, 8):  # the floor is frozen when it leaves Drafts: the verdict never flips
        entry = _sync(mailbox, now=LATER + timedelta(hours=hours))["accounts"][0]
        assert entry["sent"] == [] and entry["discarded"] == [] and mailbox["log"] == {}, entry
    kept = mailbox["store"][record["id"]]
    assert kept["mailbox"]["observed"]["state"] == "unknown" and "by hand" in kept["mailbox"]["observed"]["reason"]
    assert kept["mailbox"]["last_in_drafts"] == (LATER + timedelta(hours=2)).isoformat()


def test_a_copy_sent_from_a_phone_that_synced_late_is_never_discarded(mailbox):
    record = _made(mailbox)
    _sync(mailbox, now=LATER + timedelta(hours=3))  # still in Drafts on the server
    mailbox["box"].take("[Gmail]/Drafts", record["message_id"])  # the phone syncs: sent an hour after LATER
    mailbox["box"].put("[Gmail]/Sent Mail", _mail("The export is fixed.", message_id="<phone@mail.example.org>",
                                                  date=LATER + timedelta(hours=1)))  # fmt: skip
    for hours in (4, 6, 9):
        entry = _sync(mailbox, now=LATER + timedelta(hours=hours))["accounts"][0]
        assert entry["discarded"] == [] and entry["gone"] == [], entry
    assert mailbox["store"][record["id"]]["state"] != "abandoned"


def test_a_draft_unreadable_once_then_gone_keeps_its_floor(mailbox):
    record = _made(mailbox)
    _sync(mailbox, now=LATER + timedelta(hours=2))
    mailbox["box"].broken.add("[Gmail]/Drafts")
    _sync(mailbox, now=LATER + timedelta(hours=3))  # unknown: the floor is frozen at the +2h read
    mailbox["box"].broken.discard("[Gmail]/Drafts")
    assert mailbox["store"][record["id"]]["mailbox"]["last_in_drafts"] == (LATER + timedelta(hours=2)).isoformat()


def test_a_quoted_address_in_a_ref_is_compared_as_written():
    record = {"ref": "email:o%27brien@example.org", "cc": ["bob%41@example.org"]}
    assert drafts._to_and_cc(record) == ["o'brien@example.org", "bob%41@example.org"]  # cc as written


def test_a_file_system_without_hard_links_still_gets_one_key(tmp_path, monkeypatch):
    import errno
    import os

    def no_links(*args):
        raise OSError(errno.EPERM, "hard links are not supported")

    monkeypatch.setattr(os, "link", no_links)
    key = drafts.hash_key(data_dir=tmp_path)
    assert len(key) == 32 and drafts.hash_key(data_dir=tmp_path) == key
    assert [p.name for p in tmp_path.joinpath(*drafts.HASH_KEY_FILE).parent.iterdir()] == ["drafts-hmac"]


def test_an_empty_key_file_left_by_a_run_that_died_is_made_again(tmp_path, monkeypatch):
    monkeypatch.setattr(drafts, "_EMPTY_KEY_WAIT", 0)
    path = tmp_path.joinpath(*drafts.HASH_KEY_FILE)
    path.parent.mkdir(parents=True)
    path.write_bytes(b"")
    key = drafts.hash_key(data_dir=tmp_path)
    assert len(key) == 32 and drafts.hash_key(data_dir=tmp_path) == key


def test_a_leftover_empty_key_file_is_not_kept_for_ever(tmp_path, monkeypatch):
    monkeypatch.setattr(drafts, "_EMPTY_KEY_WAIT", 0)
    path = tmp_path.joinpath(*drafts.HASH_KEY_FILE)
    path.parent.mkdir(parents=True)
    path.write_bytes(b"")
    key = drafts.hash_key(data_dir=tmp_path)
    assert sorted(p.name for p in path.parent.iterdir()) == [path.name]
    assert drafts.hash_key(data_dir=tmp_path) == key


def test_a_cursor_that_cannot_be_written_is_a_problem_not_a_lost_report(mailbox):
    class Unwritable(dict):
        def __setitem__(self, k, v):
            raise PermissionError("read-only")

    _made(mailbox)
    mailbox["cursors"] = Unwritable()
    entry = _sync(mailbox)["accounts"][0]
    assert any("Drafts was read" in p for p in entry["problems"])


# ------------------------------------------------------------------ review of 2744e33 (#177)


def test_one_old_open_record_never_turns_the_fallback_off_for_the_newer_ones(mailbox, monkeypatch):
    from correspond.channels import mail

    monkeypatch.setattr(mail, "FALLBACK_SCAN", 2)
    old = _made(mailbox, text="An old idea.")
    mailbox["store"][old["id"]] = {**mailbox["store"][old["id"]], "created_at": (NOW - timedelta(days=30)).isoformat()}
    mailbox["box"].take("[Gmail]/Drafts", old["message_id"])  # left Drafts: its window is a month wide
    for n in range(3):
        mailbox["box"].put("[Gmail]/Sent Mail", _mail(f"Other {n}.", message_id=f"<o{n}@x.example.org>",
                                                      date=NOW - timedelta(days=20 - n)))  # fmt: skip
    record = _made(mailbox)
    _sent_by_client(mailbox, record, message_id="<rewritten@mail.example.org>")
    entry = _sync(mailbox)["accounts"][0]
    assert entry["sent"] == [record["id"]], entry
    assert old["id"] not in entry["sent"] and old["id"] not in entry["discarded"]


def test_a_twins_early_copy_is_never_given_to_the_other_twin(mailbox):
    first = _made(mailbox)
    _sync(mailbox, now=NOW + timedelta(minutes=60))  # first seen in Drafts at +60 min
    twin = _made(mailbox)
    mailbox["store"][twin["id"]] = {**mailbox["store"][twin["id"]], "created_at": (NOW + timedelta(minutes=50)).isoformat()}
    mailbox["box"].take("[Gmail]/Drafts", first["message_id"])
    mailbox["box"].take("[Gmail]/Drafts", twin["message_id"])
    mailbox["box"].put("[Gmail]/Sent Mail", _mail("The export is fixed.", message_id="<phone@mail.example.org>",
                                                  date=NOW + timedelta(minutes=52)))  # a phone 10 minutes slow
    report = _sync(mailbox, now=NOW + timedelta(hours=2))
    entry = report["accounts"][0]
    assert entry["sent"] == [] and mailbox["log"] == {}, entry
    assert {i["id"] for i in entry["by_hand"]} >= {first["id"]}
    assert tools._drafts_report(report)["needs_operator"]


def test_a_copy_from_a_sender_clock_far_behind_is_never_discarded(mailbox):
    record = _made(mailbox)
    mailbox["box"].take("[Gmail]/Drafts", record["message_id"])
    mailbox["box"].put("[Gmail]/Sent Mail", _mail("The export is fixed.", message_id="<slow@mail.example.org>",
                                                  date=NOW - timedelta(minutes=40)))  # fmt: skip
    entry = _discard(mailbox)["accounts"][0]
    assert entry["discarded"] == [] and mailbox["store"][record["id"]]["state"] != "abandoned", entry


def test_an_adopted_html_draft_is_checked_as_its_html_without_the_quote(mailbox, monkeypatch):
    monkeypatch.setenv("CORRESPOND_EMAIL_ADOPT_DRAFTS", "true")
    html = EmailMessage()
    html["From"], html["To"], html["Subject"] = "me@example.org", TO, "Re: figures"
    html["Message-ID"] = "<client-h@mail.example.org>"
    html.set_content("Thanks, done.\n\nTODO: send the figures\n")  # a flattened part keeps the quote as text
    html.add_alternative('<p>Thanks, done.</p><div class="gmail_quote">On Mon, Ada wrote:'
                         "<blockquote>TODO: send the figures</blockquote></div>", subtype="html")  # fmt: skip
    mailbox["box"].put("[Gmail]/Drafts", html.as_bytes())
    entry = _sync(mailbox)["accounts"][0]
    assert entry["adopted"] and entry["reported"] == [], entry


# ------------------------------------------------------------------ review of the per-record truncation (#177)


def test_a_late_upload_with_an_old_date_never_hides_a_records_copy(mailbox, monkeypatch):
    from correspond.channels import mail

    monkeypatch.setattr(mail, "FALLBACK_SCAN", 2)
    old = _made(mailbox, text="An old idea.")
    mailbox["store"][old["id"]] = {**mailbox["store"][old["id"]], "created_at": (NOW - timedelta(days=60)).isoformat()}
    mailbox["box"].take("[Gmail]/Drafts", old["message_id"])
    record = _made(mailbox)
    _sent_by_client(mailbox, record, message_id="<rewritten@mail.example.org>")
    for n, days in enumerate((1, 50)):  # arrived after its copy, one dated 50 days back (a phone's late upload)
        mailbox["box"].put("[Gmail]/Sent Mail", _mail(f"Other {n}.", message_id=f"<late{n}@x.example.org>",
                                                      to="grace@example.org", date=NOW - timedelta(days=days)))  # fmt: skip
    entry = _discard(mailbox)["accounts"][0]
    assert record["id"] not in entry["discarded"] and mailbox["store"][record["id"]]["state"] != "abandoned", entry


def test_another_text_to_the_same_person_the_day_before_is_not_its_copy(mailbox):
    record = _made(mailbox)
    mailbox["box"].put("[Gmail]/Sent Mail", _mail("Something else entirely.", message_id="<morning@x.example.org>",
                                                  date=NOW - timedelta(hours=3)))  # fmt: skip
    mailbox["box"].take("[Gmail]/Drafts", record["message_id"])
    entry = _discard(mailbox)["accounts"][0]
    assert entry["discarded"] == [record["id"]] and entry["by_hand"] == [], entry


def test_an_unknown_because_sent_was_too_full_is_not_an_operator_task(mailbox, monkeypatch):
    from correspond.channels import mail

    monkeypatch.setattr(mail, "FALLBACK_SCAN", 1)
    record = _made(mailbox)
    mailbox["box"].take("[Gmail]/Drafts", record["message_id"])
    for n in range(3):
        mailbox["box"].put("[Gmail]/Sent Mail", _mail(f"Other {n}.", message_id=f"<o{n}@x.example.org>",
                                                      to="grace@example.org", date=NOW + timedelta(minutes=n)))  # fmt: skip
    entry = _sync(mailbox)["accounts"][0]
    assert mailbox["store"][record["id"]]["mailbox"]["observed"]["state"] == "unknown" and entry["by_hand"] == []


def test_an_edited_send_dated_before_it_was_last_seen_in_drafts_is_never_discarded(mailbox):
    """An offline phone dates the copy when tapped; it reaches Sent after a run still saw the draft."""
    record = _made(mailbox)
    _sync(mailbox)  # seen in Drafts
    _sync(mailbox, now=LATER + timedelta(minutes=30))  # still there: the phone has not synced
    mailbox["box"].put("[Gmail]/Sent Mail", _mail("The export is fixed, edited on the phone.",
                                                  message_id="<phone@x.example.org>",
                                                  date=LATER + timedelta(minutes=10)),
                       stored=LATER + timedelta(minutes=40))  # fmt: skip  (the server stored it when the phone synced)
    mailbox["box"].take("[Gmail]/Drafts", record["message_id"])
    _sync(mailbox, now=LATER + timedelta(hours=1))
    entry = _sync(mailbox, now=LATER + timedelta(hours=1) + drafts.DISCARD_AFTER)["accounts"][0]
    assert entry["discarded"] == [] and [b["id"] for b in entry["by_hand"]] == [record["id"]], entry


def test_without_hard_links_a_key_another_run_made_meanwhile_is_kept(tmp_path, monkeypatch):
    import os

    path = tmp_path.joinpath(*drafts.HASH_KEY_FILE)
    path.parent.mkdir(parents=True)
    path.write_bytes(b"")  # a first run died while writing it
    monkeypatch.setattr(drafts, "_EMPTY_KEY_TRIES", 1)
    monkeypatch.setattr(drafts, "_EMPTY_KEY_WAIT", 0)
    theirs = "ab" * drafts.HASH_KEY_BYTES
    rename = os.rename

    def raced(src, dst):  # another run made its key just before this one took the "empty" file aside
        if str(src) == str(path):
            path.write_text(theirs, encoding="ascii")
        return rename(src, dst)

    def no_links(src, dst):
        raise OSError("no hard links on this file system")

    monkeypatch.setattr(drafts.os, "rename", raced)
    monkeypatch.setattr(drafts.os, "link", no_links)
    assert drafts.hash_key(data_dir=tmp_path) == bytes.fromhex(theirs)
    assert path.read_text(encoding="ascii") == theirs


def test_a_key_file_that_stays_empty_is_an_error_never_an_empty_key(tmp_path, monkeypatch):
    import os

    os_open = os.open
    from correspond.errors import CorrespondError

    monkeypatch.setattr(drafts, "_EMPTY_KEY_TRIES", 1)
    monkeypatch.setattr(drafts, "_EMPTY_KEY_WAIT", 0)

    def lost(src, dst):  # no hard links; the in-place create then finds a name that is gone again
        raise OSError("no hard links on this file system")

    monkeypatch.setattr(drafts.os, "link", lost)
    def raced(name, *args, **kwargs):  # the in-place write finds a file there that then vanishes
        if str(name).endswith(drafts.HASH_KEY_FILE[-1]):
            raise FileExistsError(name)
        return os_open(name, *args, **kwargs)

    monkeypatch.setattr(drafts.os, "open", raced)
    with pytest.raises(CorrespondError, match="could not be made"):
        drafts.hash_key(data_dir=tmp_path)


# ------------------------------------------------------------------ the leftovers of #177 (#186)


def test_other_text_stored_before_the_draft_was_last_seen_in_drafts_is_still_checked_by_hand(mailbox):
    """INTERNALDATE only widens: a client may set it, and a client may save to Sent before it deletes the draft."""
    record = _made(mailbox)
    box = mailbox["box"]
    box.put("[Gmail]/Sent Mail", _mail("Edited in the client.", message_id="<else@x.example.org>"),
            stored=LATER - timedelta(minutes=20))  # fmt: skip
    _sync(mailbox)  # a run finds the draft in Drafts
    box.take("[Gmail]/Drafts", record["message_id"])
    entry = _sync(mailbox, now=LATER + timedelta(hours=3) + drafts.DISCARD_AFTER)["accounts"][0]
    assert entry["discarded"] == [] and [i["id"] for i in entry["by_hand"]] == [record["id"]]


def test_other_text_stored_after_the_draft_left_drafts_is_checked_by_hand(mailbox):
    record = _made(mailbox)
    box = mailbox["box"]
    _sync(mailbox)
    box.take("[Gmail]/Drafts", record["message_id"])
    box.put("[Gmail]/Sent Mail", _mail("Edited in the client.", message_id="<other@x.example.org>"),
            stored=LATER + timedelta(minutes=5))  # fmt: skip
    entry = _sync(mailbox, now=LATER + timedelta(hours=1))["accounts"][0]
    assert entry["discarded"] == [] and [i["id"] for i in entry["by_hand"]] == [record["id"]]


def test_a_sender_clock_far_behind_cannot_hide_a_copy_the_server_stored_later(mailbox):
    record = _made(mailbox)
    _sync(mailbox)
    mailbox["box"].take("[Gmail]/Drafts", record["message_id"])
    mailbox["box"].put("[Gmail]/Sent Mail", _mail("Edited in the client.", message_id="<slow@mail.example.org>",
                                                  date=NOW - timedelta(hours=9)),
                       stored=LATER + timedelta(minutes=5))  # fmt: skip
    entry = _discard(mailbox)["accounts"][0]
    assert entry["discarded"] == [] and mailbox["store"][record["id"]]["state"] != "abandoned", entry


def test_a_copy_with_no_date_at_all_is_checked_by_hand_never_taken_as_sent_or_discarded(mailbox):
    record = _made(mailbox)
    mailbox["box"].take("[Gmail]/Drafts", record["message_id"])
    raw = _mail("The export is fixed.", message_id="<nodate@mail.example.org>", in_reply_to=record.get("thread"))
    # no Date header and a server that gives no INTERNALDATE: nothing says when it reached Sent
    mailbox["box"].put("[Gmail]/Sent Mail", re.sub(rb"(?m)^Date:.*\r?\n", b"", raw), stored=None)
    for hours in (1, 3):
        entry = _sync(mailbox, now=LATER + timedelta(hours=hours))["accounts"][0]
        assert entry["sent"] == [] and entry["discarded"] == [] and [i["id"] for i in entry["by_hand"]] == [record["id"]], entry


def test_draft_mark_sent_settles_a_record_left_to_check_by_hand_and_its_log_entry(mailbox):
    record = _made(mailbox)
    mailbox["box"].take("[Gmail]/Drafts", record["message_id"])
    mailbox["box"].put("[Gmail]/Sent Mail", _mail("Edited in the client.", message_id="<other@x.example.org>"))
    assert _sync(mailbox)["accounts"][0]["by_hand"]
    marked = drafts.mark(record["id"], sent="<other@x.example.org>", store=mailbox["store"],
                         sent_log=mailbox["log"], now=LATER + timedelta(hours=1))  # fmt: skip
    kept = mailbox["store"][record["id"]]
    assert marked["ok"] and kept["state"] == "sent" and kept["sent_via"] == "operator" and "text" not in kept
    (entry,) = mailbox["log"].values()
    assert entry["message_id"] == "<other@x.example.org>" and entry["rests_on"] == f"draft:{record['id']}"
    assert all(not e["by_hand"] for e in _sync(mailbox, now=LATER + timedelta(hours=2))["accounts"])
    assert drafts.mark(record["id"], sent=True, store=mailbox["store"], sent_log=mailbox["log"])["error_kind"] == "validation"


def test_draft_mark_sent_refuses_what_is_not_a_message_id_and_a_contradiction(mailbox):
    record = _made(mailbox)
    for bad in ("not an id", "<a b@c>", "<@x>"):
        assert drafts.mark(record["id"], sent=bad, store=mailbox["store"], sent_log=mailbox["log"])["error_kind"] == "validation"
    both = drafts.mark(record["id"], sent=True, abandon=True, store=mailbox["store"], sent_log=mailbox["log"])
    assert not both["ok"] and mailbox["store"][record["id"]]["state"] not in ("sent", "abandoned") and mailbox["log"] == {}


def test_draft_mark_sent_takes_a_long_message_id(mailbox):
    record = _made(mailbox)
    long = f"<{'a' * 220}@x.example.org>"
    assert drafts.mark(record["id"], sent=long, store=mailbox["store"], sent_log=mailbox["log"])["ok"]


def test_draft_mark_sent_is_dated_from_the_drafts_not_the_marking_and_keeps_the_promises(mailbox):
    record = _made(mailbox)
    stored = mailbox["store"][record["id"]]
    mailbox["store"][record["id"]] = {**stored, "text": "I'll send the figures by Friday.", "state": "drafted"}
    marked = drafts.mark(record["id"], sent="<other@x.example.org>", store=mailbox["store"], sent_log=mailbox["log"],
                         deidentify=None, now=LATER + timedelta(days=3))  # fmt: skip
    kept = mailbox["store"][record["id"]]
    assert marked["ok"] and kept["promises"] and "text" not in kept
    (entry,) = mailbox["log"].values()
    assert drafts.parse_time(entry["at"]) < LATER + timedelta(days=1)


def test_draft_mark_sent_corrects_a_discard_but_not_a_retry_or_a_missing_message_id(mailbox):
    record = _made(mailbox)
    stored = mailbox["store"][record["id"]]
    assert drafts.mark(record["id"], sent="<x@y.example.org>", retry=True, store=mailbox["store"], sent_log=mailbox["log"])["error_kind"] == "validation"
    mailbox["store"][record["id"]] = {k: v for k, v in stored.items() if k != "message_id"}
    assert drafts.mark(record["id"], sent=True, store=mailbox["store"], sent_log=mailbox["log"])["error_kind"] == "validation"
    mailbox["store"][record["id"]] = {**stored, "state": "abandoned", "discarded": True}
    assert drafts.mark(record["id"], sent="<x@y.example.org>", store=mailbox["store"], sent_log=mailbox["log"])["ok"]
    assert mailbox["store"][record["id"]]["state"] == "sent"
    mailbox["store"][record["id"]] = {**stored, "state": "abandoned"}
    assert not drafts.mark(record["id"], sent="<x@y.example.org>", store=mailbox["store"], sent_log=mailbox["log"])["ok"]


def test_an_unknown_month_in_an_internaldate_is_no_date_not_a_crash():
    from correspond.channels import mail

    assert mail._internal_date(b'1 (UID 1 INTERNALDATE "01-Mai-2026 10:00:00 +0000"') is None


def test_the_tool_marks_sent_with_a_flag_or_a_message_id(mailbox, monkeypatch, tmp_path):
    monkeypatch.setenv("CORRESPOND_DATA_DIR", str(tmp_path))
    from correspond.stores import draft_store

    store = draft_store(data_dir=tmp_path)
    store["d1"] = {"id": "d1", "ref": f"email:{TO}", "state": "drafted", "message_id": "<own@example.org>", "text": "Hi.", "history": []}
    done = tools.draft_mark("d1", sent="true")
    assert done["ok"] and store["d1"]["state"] == "sent" and store["d1"]["message_id"] == "<own@example.org>"


def test_a_by_hand_draft_never_turns_a_retryable_sync_failure_into_exit_2():
    report = {"accounts": [{"account": "email", "ok": True, "by_hand": [{"id": "d1", "reason": "x"}]}]}
    shown = tools._drafts_report(report)
    assert shown["attention"] and not shown["blocked"] and shown["needs_operator"]
    failing = tools._drafts_report({"accounts": [{"account": "email", "ok": False, "error": "x", "retryable": False}]})
    assert failing["blocked"] and not failing["attention"]


def test_two_clocks_never_decide_what_one_would_send_to_a_person(mailbox):
    """INTERNALDATE agreeing with the draft cannot turn a Date-says-early copy into 'sent'; far before it cannot hide a copy."""
    record = _made(mailbox)
    _sync(mailbox)
    _sync(mailbox, now=LATER + timedelta(minutes=30))  # last seen in Drafts then
    box = mailbox["box"]
    box.take("[Gmail]/Drafts", record["message_id"])
    # the same text, a rewritten Message-ID, dated before the draft was last seen by its Date, stored after by the server
    box.put("[Gmail]/Sent Mail", _mail("The export is fixed.", message_id="<rewritten@x.example.org>", date=LATER + timedelta(minutes=5)),
            stored=LATER + timedelta(minutes=40))  # fmt: skip
    entry = _sync(mailbox, now=LATER + timedelta(hours=1))["accounts"][0]
    assert entry["sent"] == [] and [i["id"] for i in entry["by_hand"]] == [record["id"]]


def test_a_copy_whose_server_date_is_long_before_the_draft_but_whose_date_header_is_after_is_not_dropped(mailbox):
    record = _made(mailbox)
    mailbox["box"].take("[Gmail]/Drafts", record["message_id"])
    mailbox["box"].put("[Gmail]/Sent Mail", _mail("Something else entirely.", message_id="<else@x.example.org>"),
                       stored=NOW - timedelta(hours=30))  # fmt: skip
    entry = _discard(mailbox)["accounts"][0]
    assert entry["discarded"] == [] and [i["id"] for i in entry["by_hand"]] == [record["id"]]


def test_draft_mark_sent_refuses_a_message_id_another_record_holds(mailbox):
    one = _made(mailbox)
    other = {**mailbox["store"][one["id"]], "id": "other", "message_id": "<taken@x.example.org>"}
    mailbox["store"]["other"] = other
    out = drafts.mark(one["id"], sent="<taken@x.example.org>", store=mailbox["store"], sent_log=mailbox["log"])
    assert out["error_kind"] == "validation" and mailbox["store"][one["id"]]["state"] != "sent"


def test_a_key_another_run_made_is_kept_when_it_cannot_be_put_back(tmp_path, monkeypatch):
    path = tmp_path.joinpath(*drafts.HASH_KEY_FILE)
    path.parent.mkdir(parents=True)
    path.write_bytes(b"")  # a run died while writing it
    monkeypatch.setattr(drafts, "_EMPTY_KEY_TRIES", 1)
    monkeypatch.setattr(drafts, "_EMPTY_KEY_WAIT", 0)
    theirs = "ab" * drafts.HASH_KEY_BYTES
    real_rename = os.rename

    def another_run_wrote_it_meanwhile(src, dst):
        real_rename(src, dst)
        if str(src) == str(path):
            open(dst, "w").write(theirs)  # their key lands in the file just taken aside

    monkeypatch.setattr(os, "rename", another_run_wrote_it_meanwhile)
    monkeypatch.setattr(os, "link", lambda *a, **k: (_ for _ in ()).throw(PermissionError("no links")))
    real_open = os.open

    def no_room(p, flags, *a, **k):
        if str(p) == str(path) and flags & os.O_CREAT:
            raise OSError(28, "no space")
        return real_open(p, flags, *a, **k)

    monkeypatch.setattr(os, "open", no_room)
    with pytest.raises(OSError, match="no space"):  # the real cause, not a masking message
        drafts.hash_key(data_dir=tmp_path)
    kept = [p for p in path.parent.iterdir() if p.read_text() == theirs]
    assert kept, "their key must still exist under some name"


# ------------------------------------------------------------ the third review of #186


def test_a_copy_dated_only_by_the_server_is_checked_by_hand_never_decided_sent(mailbox):
    record = _made(mailbox)
    _sync(mailbox)
    _sync(mailbox, now=LATER + timedelta(minutes=30))
    mailbox["box"].take("[Gmail]/Drafts", record["message_id"])
    raw = _mail("The export is fixed.", message_id="<rewritten@x.example.org>", in_reply_to=record.get("thread"))
    mailbox["box"].put("[Gmail]/Sent Mail", re.sub(rb"(?m)^Date:.*\r?\n", b"", raw), stored=LATER + timedelta(minutes=60))
    entry = _sync(mailbox, now=LATER + timedelta(hours=1))["accounts"][0]
    assert entry["sent"] == [] and [i["id"] for i in entry["by_hand"]] == [record["id"]]


def test_draft_mark_sent_on_a_retried_record_and_with_true_checks_the_same_claims(mailbox):
    record = _made(mailbox)
    own = mailbox["store"][record["id"]]["message_id"]
    # two log entries of the draft's own (a send retried), both with its Message-ID: neither is another's
    mailbox["log"]["k1"] = {"message_id": own, "rests_on": f"draft:{record['id']}", "state": "unconfirmed"}
    mailbox["log"]["k2"] = {"message_id": own, "rests_on": f"draft:{record['id']}", "state": "unconfirmed"}
    mailbox["store"][record["id"]] = {**mailbox["store"][record["id"]], "sent": "k2"}
    assert drafts.mark(record["id"], sent=own, store=mailbox["store"], sent_log=mailbox["log"])["ok"]
    other = _made(mailbox)
    mailbox["store"][other["id"]] = {**mailbox["store"][other["id"]], "message_id": "<held@x.example.org>"}
    mailbox["store"]["third"] = {**mailbox["store"][other["id"]], "id": "third", "message_id": "<held@x.example.org>"}
    assert drafts.mark(other["id"], sent=True, store=mailbox["store"], sent_log=mailbox["log"])["error_kind"] == "validation"


def test_a_key_copy_that_fails_is_not_taken_for_a_filesystem_without_links(tmp_path, monkeypatch):
    path = tmp_path.joinpath(*drafts.HASH_KEY_FILE)
    path.parent.mkdir(parents=True)
    path.write_bytes(b"")
    monkeypatch.setattr(drafts, "_EMPTY_KEY_TRIES", 1)
    monkeypatch.setattr(drafts, "_EMPTY_KEY_WAIT", 0)
    theirs = "cd" * drafts.HASH_KEY_BYTES
    real_rename = os.rename

    def theirs_lands(src, dst):
        real_rename(src, dst)
        if str(src) == str(path):
            open(dst, "w").write(theirs)

    monkeypatch.setattr(os, "rename", theirs_lands)
    real_write = type(path).write_text

    def disk_full(self, *a, **k):
        if ".drafts-hmac." in self.name or self.name.startswith(".") and "empty" not in self.name:
            raise OSError(28, "no space")
        return real_write(self, *a, **k)

    monkeypatch.setattr(type(path), "write_text", disk_full)
    with pytest.raises(drafts.CorrespondError, match="kept at"):
        drafts.hash_key(data_dir=tmp_path)
    assert any(p.read_text() == theirs for p in path.parent.iterdir())
    assert not path.exists() or path.read_bytes() != b""


# ------------------------------------------------------------------ the leftovers of #177 (#186)


def _send_draft(m, record, smtp, **kw):
    registry = {"email": Email(imap=lambda: m["box"], smtp=lambda: smtp)}
    return drafts.send_draft(record["id"], store=m["store"], registry=registry, sent_log=m["log"],
                             sends={}, now=LATER, deidentify=None, **kw)  # fmt: skip


def test_a_draft_whose_text_the_mailbox_shows_in_sent_is_not_sent_again(mailbox):
    record, smtp = _made(mailbox), FakeSmtp()
    mailbox["box"].take("[Gmail]/Drafts", record["message_id"])
    for n in (1, 2):
        mailbox["box"].put("[Gmail]/Sent Mail", _mail("The export is fixed.", message_id=f"<copy{n}@mail.example.org>"))
    _sync(mailbox)
    for dry_run in (True, False):
        result = _send_draft(mailbox, record, smtp, dry_run=dry_run)
        assert (result.ok, result.error_kind) == (False, "unconfirmed"), result
        assert "--sent" in result.error and "--retry" in result.error
    assert smtp.sent == [] and mailbox["store"][record["id"]]["state"] == "ready"
    assert drafts.mark(record["id"], sent="<copy1@mail.example.org>", store=mailbox["store"],
                       sent_log=mailbox["log"], deidentify=None)["ok"]  # fmt: skip


def test_other_text_to_the_same_people_does_not_stop_a_draft(mailbox):
    record, smtp = _made(mailbox), FakeSmtp()
    mailbox["box"].take("[Gmail]/Drafts", record["message_id"])
    mailbox["box"].put("[Gmail]/Sent Mail", _mail("Lunch on Friday?", message_id="<other@mail.example.org>",
                                                  date=NOW + timedelta(minutes=5)))  # fmt: skip
    assert _sync(mailbox)["accounts"][0]["by_hand"]
    assert _send_draft(mailbox, record, smtp).ok and len(smtp.sent) == 1


def test_a_failed_send_gone_from_both_folders_is_for_the_operator_until_settled(mailbox):
    record = _made(mailbox)
    mailbox["store"][record["id"]] = {**mailbox["store"][record["id"]], "state": "failed"}
    mailbox["box"].take("[Gmail]/Drafts", record["message_id"])
    for _ in range(2):  # every run
        [item] = _sync(mailbox)["accounts"][0]["by_hand"]
        assert item["id"] == record["id"] and "without a copy in Sent" in item["reason"]
    assert tools._drafts_report({"accounts": [{"account": "email", "ok": True, "by_hand": [item]}]})["attention"]
    drafts.mark(record["id"], abandon=True, store=mailbox["store"])
    assert _sync(mailbox)["accounts"] == []


def test_an_unknown_because_sent_was_too_full_goes_to_the_operator_after_a_month(mailbox, monkeypatch):
    from correspond.channels import mail

    monkeypatch.setattr(mail, "FALLBACK_SCAN", 1)
    record = _made(mailbox)
    mailbox["box"].take("[Gmail]/Drafts", record["message_id"])
    for n in range(3):
        mailbox["box"].put("[Gmail]/Sent Mail", _mail(f"Other {n}.", message_id=f"<o{n}@x.example.org>",
                                                      to="grace@example.org", date=NOW + timedelta(minutes=n)))  # fmt: skip
    assert _sync(mailbox)["accounts"][0]["by_hand"] == []
    month = LATER + drafts.DISCARDED_FOLLOWED
    assert _sync(mailbox, now=month)["accounts"][0]["by_hand"] == []
    [item] = _sync(mailbox, now=month + timedelta(hours=1))["accounts"][0]["by_hand"]
    assert item["id"] == record["id"] and "more messages" in item["reason"]


def test_a_record_changed_while_the_mailbox_was_read_is_not_overwritten(mailbox):
    record = _made(mailbox)
    mailbox["box"].take("[Gmail]/Drafts", record["message_id"])

    def sent_meanwhile():
        mailbox["store"][record["id"]] = {**mailbox["store"][record["id"]], "state": "sent", "sent": "k9"}

    mailbox["box"].logout = sent_meanwhile
    entry = _sync(mailbox)["accounts"][0]
    assert mailbox["store"][record["id"]]["state"] == "sent" and mailbox["log"] == {}
    assert any("changed while the mailbox was read" in p for p in entry["problems"]) and entry["ok"]


def test_a_draft_another_run_adopted_meanwhile_is_not_adopted_twice(mailbox, monkeypatch):
    monkeypatch.setenv("CORRESPOND_EMAIL_ADOPT_DRAFTS", "true")
    mailbox["box"].put("[Gmail]/Drafts", _mail("Hello Ada.", message_id="<theirs@mail.example.org>"))
    other = {"message_id": "<theirs@mail.example.org>", "id": "dother", "state": "ready", "ref": "email:"}
    mailbox["box"].logout = lambda: mailbox["store"].update(dother=other)
    assert _sync(mailbox)["accounts"][0]["adopted"] == [] and list(mailbox["store"]) == ["dother"]


@pytest.mark.parametrize(
    "error, retryable",
    [
        (OSError(5, "Input/output error"), True),
        (PermissionError(13, "Permission denied"), False),
        (OSError(28, "No space left on device"), False),
        (ConnectionResetError(54, "Connection reset by peer"), True),
        (FileExistsError(17, "File exists"), False),
        (CorrespondError("not a key: restore it from a backup"), False),
        (ChannelError("run again", kind="unavailable", retryable=True), True),
    ],
)
def test_a_read_back_that_did_not_run_exits_1_when_trying_again_may_help(monkeypatch, tmp_path, error, retryable):
    from correspond.render import exit_status

    def fails(*args, **kwargs):
        raise error

    monkeypatch.setattr(drafts, "reconcile", fails)
    for result in (tools.drafts_sync(), tools.sync(data_dir=str(tmp_path))):
        assert result["ok"] is False and result["needs_operator"] is not retryable
        assert exit_status(result) == (1 if retryable else 2)


def test_a_record_that_cannot_be_read_needs_the_operator(tmp_path, monkeypatch):
    from correspond.render import exit_status

    (tmp_path / "drafts").mkdir()
    (tmp_path / "drafts" / "d1.json").write_text('{"id": "d1", "ref": ')
    monkeypatch.setenv("CORRESPOND_DATA_DIR", str(tmp_path))
    assert exit_status(tools.sync()) == exit_status(tools.drafts_sync()) == 2


def _retry(m, record, *, named=True):
    """``draft-mark --retry``, once its copies were ``named`` (the first call only names them)."""
    def mark():
        return drafts.mark(record["id"], retry=True, store=m["store"], registry=m["registry"], now=LATER)

    first = mark()
    return mark() if named and first.get("error_kind") == "unconfirmed" else first


def _two_copies(m, record):
    m["box"].take("[Gmail]/Drafts", record["message_id"])
    for n in (1, 2):
        m["box"].put("[Gmail]/Sent Mail", _mail("The export is fixed.", message_id=f"<copy{n}@mail.example.org>"))


def _busy(m, n):
    for i in range(n):
        m["box"].put("[Gmail]/Sent Mail", _mail(f"Other {i}.", message_id=f"<o{i}@x.example.org>",
                                                to="grace@example.org", date=NOW + timedelta(minutes=i)))  # fmt: skip


@pytest.mark.parametrize("then", ["[Gmail]/Sent Mail", "[Gmail]/Drafts", "busy"])
def test_a_read_back_that_learns_less_does_not_let_a_stopped_draft_go(mailbox, monkeypatch, then):
    from correspond.channels import mail

    monkeypatch.setattr(mail, "FALLBACK_SCAN", 3)
    record, smtp = _made(mailbox), FakeSmtp()
    _two_copies(mailbox, record)
    _sync(mailbox)
    if then == "busy":
        _busy(mailbox, 4)
    else:
        mailbox["box"].broken = {then}
    assert [i["id"] for i in _sync(mailbox)["accounts"][0]["by_hand"]] == [record["id"]]
    assert _send_draft(mailbox, record, smtp).error_kind == "unconfirmed" and smtp.sent == []


def test_copies_moved_out_of_sent_still_stop_the_draft_until_someone_looked(mailbox):
    """Filed in another folder is no sign that they did not go out; nor is the draft discarded."""
    record, smtp = _made(mailbox), FakeSmtp()
    _two_copies(mailbox, record)
    _sync(mailbox)
    for n in (1, 2):
        mailbox["box"].take("[Gmail]/Sent Mail", f"<copy{n}@mail.example.org>")
    for hours in (0, 3):
        assert _sync(mailbox, now=LATER + timedelta(hours=hours))["accounts"][0]["by_hand"]
    assert _send_draft(mailbox, record, smtp).error_kind == "unconfirmed" and smtp.sent == []
    assert _retry(mailbox, record)["ok"] and _send_draft(mailbox, record, smtp).ok


def test_a_retry_dismisses_only_copies_it_or_a_refused_send_named(mailbox):
    record, smtp = _made(mailbox), FakeSmtp()
    mailbox["box"].take("[Gmail]/Drafts", record["message_id"])
    ids = [f"<copy{n}@mail.example.org>" for n in range(5)]
    for made in ids:
        mailbox["box"].put("[Gmail]/Sent Mail", _mail("The export is fixed.", message_id=made))
    _sync(mailbox)
    refused = _send_draft(mailbox, record, smtp)
    assert all(made in refused.error for made in ids)
    mailbox["box"].put("[Gmail]/Sent Mail", _mail("The export is fixed.", message_id="<new@mail.example.org>"))
    _sync(mailbox)
    first = _retry(mailbox, record, named=False)
    assert not first["ok"] and "<new@mail.example.org>" in first["error"]
    assert _send_draft(mailbox, record, smtp).error_kind == "unconfirmed" and smtp.sent == []
    assert _retry(mailbox, record, named=False)["ok"] and _send_draft(mailbox, record, smtp).ok


def test_one_drafts_dismissal_does_not_settle_its_twin(mailbox):
    one, two = _made(mailbox), _made(mailbox)
    for r in (one, two):
        mailbox["box"].take("[Gmail]/Drafts", r["message_id"])
    mailbox["box"].put("[Gmail]/Sent Mail", _mail("The export is fixed.", message_id="<c1@mail.example.org>"))
    _sync(mailbox)
    assert _retry(mailbox, one)["ok"]
    _sync(mailbox)
    assert mailbox["store"][two["id"]]["state"] == "ready" and mailbox["store"][two["id"]].get("text")


@pytest.mark.parametrize("what", ["INTERNALDATE", "BODY.PEEK[]"])
@pytest.mark.parametrize("left", [0, 2])
def test_a_server_that_returns_less_than_it_listed_takes_no_copy_back(mailbox, what, left):
    record = _made(mailbox)
    _two_copies(mailbox, record)
    _sync(mailbox)
    real = mailbox["box"].uid

    def short(command, *args):
        typ, data = real(command, *args)
        if command == "FETCH" and "Sent" in str(mailbox["box"].selected) and what in args[1]:
            data = data[:left]
        return typ, data

    mailbox["box"].uid = short
    entry = _sync(mailbox)["accounts"][0]
    assert entry["sent"] == entry["gone"] == [] and entry["problems"]
    assert _send_draft(mailbox, record, FakeSmtp()).error_kind == "unconfirmed"


def test_copies_are_seen_though_the_server_always_leaves_a_message_out(mailbox):
    record, smtp = _made(mailbox), FakeSmtp()
    _two_copies(mailbox, record)
    _busy(mailbox, 1)
    real = mailbox["box"].uid

    def short(command, *args):
        typ, data = real(command, *args)
        if command == "FETCH" and "Sent" in str(mailbox["box"].selected) and "INTERNALDATE" in args[1]:
            data = data[:4]
        return typ, data

    mailbox["box"].uid = short
    entry = _sync(mailbox)["accounts"][0]
    assert entry["by_hand"] and any("left out 1" in p for p in entry["problems"]), entry
    assert _send_draft(mailbox, record, smtp).error_kind == "unconfirmed" and smtp.sent == []


def test_the_only_match_seen_by_a_read_cut_short_settles_at_the_next_whole_one(mailbox):
    record = _made(mailbox)
    mailbox["box"].take("[Gmail]/Drafts", record["message_id"])
    mailbox["box"].put("[Gmail]/Sent Mail", _mail("The export is fixed.", message_id="<c1@mail.example.org>"))
    _busy(mailbox, 1)
    real = mailbox["box"].uid

    def short(command, *args):
        typ, data = real(command, *args)
        if command == "FETCH" and "Sent" in str(mailbox["box"].selected) and "INTERNALDATE" in args[1]:
            data = data[:2]
        return typ, data

    mailbox["box"].uid = short
    _sync(mailbox)
    first = copy.deepcopy(mailbox["store"][record["id"]])
    assert first["state"] == "ready"
    _sync(mailbox)
    assert mailbox["store"][record["id"]] == first  # the same mailbox changes nothing
    mailbox["box"].uid = real
    assert _sync(mailbox)["accounts"][0]["sent"] == [record["id"]]


@pytest.mark.parametrize("drafts_made", [1, 2])
def test_one_match_without_a_message_id(mailbox, drafts_made):
    made = [_made(mailbox) for _ in range(drafts_made)]
    for r in made:
        mailbox["box"].take("[Gmail]/Drafts", r["message_id"])
    lines = _mail("The export is fixed.", message_id="<c@mail.example.org>").split(b"\n")
    bare = b"\n".join(line for line in lines if not line.lower().startswith(b"message-id:"))
    mailbox["box"].put("[Gmail]/Sent Mail", bare, stored=LATER)
    assert _sync(mailbox)["ok"]
    states = [mailbox["store"][r["id"]]["state"] for r in made]
    assert states == (["sent"] if drafts_made == 1 else ["ready", "ready"])


@pytest.mark.parametrize("how", ["twin abandoned", "other copy moved"])
def test_what_the_operator_was_asked_no_later_run_answers(mailbox, how):
    record, other = _made(mailbox), None
    if how == "twin abandoned":
        other = _made(mailbox)
        mailbox["box"].take("[Gmail]/Drafts", other["message_id"])
    _two_copies(mailbox, record)
    if other:
        mailbox["box"].take("[Gmail]/Sent Mail", "<copy2@mail.example.org>")
    _sync(mailbox)
    if other:
        drafts.mark(other["id"], abandon=True, store=mailbox["store"])
    else:
        mailbox["box"].take("[Gmail]/Sent Mail", "<copy2@mail.example.org>")
    assert [i["id"] for i in _sync(mailbox)["accounts"][0]["by_hand"]] == [record["id"]]
    assert mailbox["store"][record["id"]]["state"] == "ready"


def test_a_refusal_does_not_write_over_a_record_settled_meanwhile(mailbox):
    record = _made(mailbox)
    _two_copies(mailbox, record)
    _sync(mailbox)

    class Store(dict):
        reads = 0

        def __getitem__(self, key):
            found = super().__getitem__(key)
            self.reads += 1
            if self.reads == 1:  # another process marks it sent right after this read
                self[key] = {**found, "state": "sent"}
            return found

    store = Store(mailbox["store"])
    assert not _send_draft({**mailbox, "store": store}, record, FakeSmtp()).ok
    assert dict(store)[record["id"]]["state"] == "sent"


def test_a_retried_draft_that_never_goes_is_listed_after_a_month(mailbox):
    record = _made(mailbox)
    mailbox["store"][record["id"]] = {**mailbox["store"][record["id"]], "state": "failed"}
    mailbox["box"].take("[Gmail]/Drafts", record["message_id"])
    assert _retry(mailbox, record)["ok"]
    assert _sync(mailbox, now=LATER + timedelta(days=29))["accounts"][0]["by_hand"] == []
    [item] = _sync(mailbox, now=LATER + timedelta(days=31))["accounts"][0]["by_hand"]
    assert "--abandon" in item["reason"] and "send-draft" in item["reason"]
    copy = _mail("The export is fixed.", message_id="<c@mail.example.org>", cc="grace@example.org")
    mailbox["box"].put("[Gmail]/Sent Mail", copy)
    _sync(mailbox, now=LATER + timedelta(days=32))
    mailbox["box"].take("[Gmail]/Sent Mail", "<c@mail.example.org>")
    [item] = _sync(mailbox, now=LATER + timedelta(days=33))["accounts"][0]["by_hand"]  # once
    assert "<c@mail.example.org>" in item["reason"]


@pytest.mark.parametrize("state", ["ready", "failed", "held"])
def test_a_retry_dismisses_the_copies_the_operator_looked_at_and_no_later_one(mailbox, state):
    record, smtp = _made(mailbox), FakeSmtp()
    _two_copies(mailbox, record)
    held = {"held": {"at": NOW.isoformat(), "reason": "x"}} if state == "held" else {}
    mailbox["store"][record["id"]] = {**mailbox["store"][record["id"]], "state": state, **held}
    _sync(mailbox)
    marked = _retry(mailbox, record)
    assert marked["ok"] and marked["draft"]["state"] == ("held" if state == "held" else "ready")
    _sync(mailbox)
    assert _send_draft(mailbox, record, smtp, dry_run=True).ok
    later = _mail("The export is fixed.", message_id="<copy3@mail.example.org>", cc="grace@example.org")
    mailbox["box"].put("[Gmail]/Sent Mail", later)
    _sync(mailbox)
    assert _send_draft(mailbox, record, smtp).error_kind == "unconfirmed" and smtp.sent == []


def test_the_one_match_that_comes_after_a_dismissal_is_its_copy(mailbox):
    record = _made(mailbox)
    _two_copies(mailbox, record)
    _sync(mailbox)
    assert _retry(mailbox, record)["ok"]
    mailbox["box"].put("[Gmail]/Sent Mail", _mail("The export is fixed.", message_id="<copy3@mail.example.org>"))
    _sync(mailbox)
    settled = mailbox["store"][record["id"]]
    assert (settled["state"], settled["message_id"]) == ("sent", "<copy3@mail.example.org>")


@pytest.mark.parametrize("differs", ["no date", "a cc", "a file", "no thread"])
def test_the_same_text_to_the_same_people_stops_a_draft_whatever_else_differs(mailbox, differs):
    record = _made(mailbox, **({"reply_to": "<q1@example.org>"} if differs == "no thread" else {}))
    smtp = FakeSmtp()
    mailbox["box"].take("[Gmail]/Drafts", record["message_id"])
    more = {"a cc": {"cc": "grace@example.org"}, "a file": {"attachment": b"%PDF"}}.get(differs, {})
    copy = _mail("The export is fixed.", message_id="<c@mail.example.org>", **more)
    if differs == "no date":
        copy = b"\n".join(line for line in copy.split(b"\n") if not line.startswith(b"Date:"))
    mailbox["box"].put("[Gmail]/Sent Mail", copy, stored=LATER)
    assert _sync(mailbox)["accounts"][0]["by_hand"]
    assert _send_draft(mailbox, record, smtp).error_kind == "unconfirmed" and smtp.sent == []


def test_a_month_unsettled_counts_the_runs_that_could_not_read_too(mailbox, monkeypatch):
    from correspond.channels import mail

    monkeypatch.setattr(mail, "FALLBACK_SCAN", 1)
    record = _made(mailbox)
    mailbox["box"].take("[Gmail]/Drafts", record["message_id"])
    _busy(mailbox, 3)
    for day in range(32):
        mailbox["box"].broken = {"[Gmail]/Sent Mail"} if day % 10 == 9 else set()
        entry = _sync(mailbox, now=LATER + timedelta(days=day))["accounts"][0]
    assert [i["id"] for i in entry["by_hand"]] == [record["id"]]


def test_a_failed_send_in_neither_folder_is_by_hand_when_sent_is_busy_too(mailbox, monkeypatch):
    from correspond.channels import mail

    monkeypatch.setattr(mail, "FALLBACK_SCAN", 1)
    record = _made(mailbox)
    mailbox["store"][record["id"]] = {**mailbox["store"][record["id"]], "state": "failed"}
    mailbox["box"].take("[Gmail]/Drafts", record["message_id"])
    _busy(mailbox, 3)
    assert [i["id"] for i in _sync(mailbox)["accounts"][0]["by_hand"]] == [record["id"]]


def test_a_draft_adopted_by_another_run_during_de_identification_is_not_adopted_twice(mailbox, monkeypatch):
    monkeypatch.setenv("CORRESPOND_EMAIL_ADOPT_DRAFTS", "true")
    mailbox["box"].put("[Gmail]/Drafts", _mail("Hello Ada.", message_id="<theirs@mail.example.org>"))
    other = {"message_id": "<theirs@mail.example.org>", "id": "dother", "state": "ready", "ref": "email:"}

    def slow(texts, *, learn=True):
        mailbox["store"].update(dother=other)
        return list(texts)

    assert _sync(mailbox, deidentify=slow)["accounts"][0]["adopted"] == [] and list(mailbox["store"]) == ["dother"]




def test_a_dismissed_copy_never_settles_the_draft(mailbox):
    """The operator looked, and it is not its copy: a deleted second one does not make it one."""
    record, smtp = _made(mailbox), FakeSmtp()
    _two_copies(mailbox, record)
    _sync(mailbox)
    assert _retry(mailbox, record)["ok"]
    mailbox["box"].take("[Gmail]/Sent Mail", "<copy2@mail.example.org>")
    for hours in (0, 3):  # nor is it discarded: it is still to go
        entry = _sync(mailbox, now=LATER + timedelta(hours=hours))["accounts"][0]
        assert entry["by_hand"] == [] and mailbox["store"][record["id"]]["state"] == "ready"
    assert _send_draft(mailbox, record, smtp).ok and len(smtp.sent) == 1


def test_two_drafts_of_one_text_are_settled_one_by_one(mailbox):
    one, two = _made(mailbox), _made(mailbox)
    mailbox["box"].take("[Gmail]/Drafts", two["message_id"])
    _two_copies(mailbox, one)
    _sync(mailbox)
    assert _retry(mailbox, one)["ok"]
    assert drafts.mark(two["id"], sent="<copy2@mail.example.org>", store=mailbox["store"],
                       sent_log=mailbox["log"], deidentify=None, now=LATER)["ok"]  # fmt: skip
    _sync(mailbox)
    assert [mailbox["store"][r["id"]]["state"] for r in (one, two)] == ["ready", "sent"]


def test_a_copy_seen_is_not_forgotten_when_the_draft_is_back_in_drafts(mailbox):
    record, smtp = _made(mailbox), FakeSmtp()
    raw = mailbox["box"].take("[Gmail]/Drafts", record["message_id"])
    for n in (1, 2):
        mailbox["box"].put("[Gmail]/Sent Mail", _mail("The export is fixed.", message_id=f"<copy{n}@mail.example.org>"))
    _sync(mailbox)
    mailbox["box"].put("[Gmail]/Drafts", raw)
    assert [i["id"] for i in _sync(mailbox)["accounts"][0]["by_hand"]] == [record["id"]]
    assert _send_draft(mailbox, record, smtp).error_kind == "unconfirmed" and smtp.sent == []


def test_a_copy_settled_as_anothers_no_longer_stops_a_draft(mailbox, monkeypatch):
    from correspond.channels import mail

    monkeypatch.setattr(mail, "FALLBACK_SCAN", 3)
    one, two = _made(mailbox), _made(mailbox)
    for r in (one, two):
        mailbox["box"].take("[Gmail]/Drafts", r["message_id"])
    mailbox["box"].put("[Gmail]/Sent Mail", _mail("The export is fixed.", message_id="<c1@mail.example.org>"))
    _sync(mailbox)
    assert drafts.mark(one["id"], sent="<c1@mail.example.org>", store=mailbox["store"],
                       sent_log=mailbox["log"], deidentify=None, now=LATER)["ok"]  # fmt: skip
    _busy(mailbox, 4)
    _sync(mailbox)
    smtp = FakeSmtp()
    assert _send_draft(mailbox, two, smtp).ok and len(smtp.sent) == 1


def test_copies_without_a_message_id_are_told_apart(mailbox):
    record = _made(mailbox)
    mailbox["box"].take("[Gmail]/Drafts", record["message_id"])

    def bare(**kw):
        lines = _mail("The export is fixed.", message_id="<c@mail.example.org>", **kw).split(b"\n")
        raw = b"\n".join(line for line in lines if not line.lower().startswith(b"message-id:"))
        mailbox["box"].put("[Gmail]/Sent Mail", raw, stored=LATER)

    bare(), bare()
    _sync(mailbox)
    assert "2 message(s)" in _send_draft(mailbox, record, FakeSmtp()).error
    assert _retry(mailbox, record)["ok"]
    bare(cc="grace@example.org")
    _sync(mailbox)
    result = _send_draft(mailbox, record, FakeSmtp())
    assert result.error_kind == "unconfirmed" and "1 message(s)" in result.error


def test_an_adopted_draft_with_a_possible_copy_is_offered_no_retry(mailbox):
    record = _made(mailbox)
    _two_copies(mailbox, record)
    mailbox["store"][record["id"]] = {**mailbox["store"][record["id"]], "origin": drafts.ADOPTED,
                                      "mailbox": {"copies": ["<c@x.example.org>"]}}  # fmt: skip
    assert not _retry(mailbox, record)["ok"]
    said = drafts._copies_said(mailbox["store"][record["id"]])
    assert "--retry" not in said and "--abandon" in said and "--sent" in said


def test_a_held_draft_past_its_stale_date_stays_held_when_its_copies_are_dismissed(mailbox):
    record = _made(mailbox)
    _two_copies(mailbox, record)
    held = {"state": "held", "held": {"at": NOW.isoformat()}, "stale_when": (LATER - timedelta(hours=1)).isoformat()}
    mailbox["store"][record["id"]] = {**mailbox["store"][record["id"]], **held}
    _sync(mailbox)
    assert _retry(mailbox, record)["draft"]["state"] == "held"
