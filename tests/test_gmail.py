"""The gmail channel against a scripted Gmail API: references, reading, listening, read-only, accounts, consent. No network."""

import base64
import json
from datetime import datetime, timezone
from urllib.parse import parse_qs, urlsplit

import pytest

import correspond
from correspond import registry
from correspond.auth import auth_main
from correspond.channels._http import Response
from correspond.channels.gdrive import GoogleDrive
from correspond.channels.gmail import MAX_PAGES, MAX_WAIT_S, RATE_WAITS_S, Gmail
from correspond.errors import ChannelError, InvalidRef, MissingRequirement, NotSupported

NOW = 1_800_000_000


def raw(frm="Ada <ada@example.org>", to="me@example.org", subject="Hi", mid="<1@example.org>", extra="", body="hello"):
    return (
        f"{extra}From: {frm}\r\nTo: {to}\r\nSubject: {subject}\r\nMessage-ID: {mid}\r\n"
        f"Date: Mon, 07 Dec 2026 10:00:00 +0000\r\n\r\n{body}\r\n"
    ).encode()


class FakeGmail:
    """Messages by id with the time Google received them; lists newest first and honours ``after:``."""

    def __init__(self, page=2):
        self.mail, self.calls, self.page, self.unordered = {}, [], page, False

    def add(self, id, at, data=None, labels=("INBOX",)):
        self.mail[id] = (at, data or raw(mid=f"<{id}@example.org>"), list(labels))

    def __call__(self, method, url, *, headers=None, body=None, timeout=None):
        assert method == "GET", "the channel is read only"
        assert headers["Authorization"] == "Bearer example-access"
        parts, query = urlsplit(url), parse_qs(urlsplit(url).query)
        self.calls.append((parts.path, query))
        tail = parts.path.rpartition("/messages")[2].strip("/")
        if tail:
            if tail not in self.mail:
                return Response(404, {}, b"{}")
            at, data, labels = self.mail[tail]
            if query["format"] == ["minimal"]:
                return Response(200, {}, json.dumps({"id": tail, "internalDate": str(int(at * 1000))}).encode())
            answer = {
                "id": tail,
                "threadId": "t1",
                "labelIds": labels,
                "internalDate": str(int(at * 1000)),
                "raw": base64.urlsafe_b64encode(data).decode().rstrip("="),
            }
        else:
            after = [int(w[6:]) for w in query["q"][0].split() if w.startswith("after:")]
            ids = [i for i, m in self.mail.items() if not after or m[0] > after[0]]
            if not self.unordered:
                ids.sort(key=lambda i: -self.mail[i][0])
            start = int(query.get("pageToken", ["0"])[0])
            answer = {"messages": [{"id": i} for i in ids[start : start + self.page]]}
            if start + self.page < len(ids):
                answer["nextPageToken"] = str(start + self.page)
        return Response(200, {}, json.dumps(answer).encode())


class Token:
    def access_token(self):
        return "example-access"


@pytest.fixture
def server():
    return FakeGmail()


def channel(server, now=NOW, **kwargs):
    return Gmail(http=server, tokens=Token(), clock=lambda: now, **kwargs)


def listen(gmail, ref="gmail:", cursor=None, limit=None):
    """The events and the cursor a poll ends with."""
    events, poll = [], gmail.poll(gmail.parse_ref(ref.partition(":")[2]), cursor=cursor, limit=limit)
    while True:
        try:
            events.append(next(poll))
        except StopIteration as end:
            return events, end.value


# --------------------------------------------------------------------- references


@pytest.mark.parametrize(
    "given, canonical",
    [
        ("", "gmail:"),
        ("Ada@Example.org", "gmail:ada@example.org"),
        ("?q=in:inbox  -from:me", "gmail:?q=in:inbox+-from:me"),
        ("ada@example.org?q=a%2Bb", "gmail:ada@example.org?q=a%2Bb"),
    ],
)
def test_a_reference_has_one_form_and_survives_a_round_trip(given, canonical):
    ref = Gmail().parse_ref(given)
    assert ref.encoded == canonical
    assert Gmail().parse_ref(ref.id).encoded == canonical


@pytest.mark.parametrize("bad", ["not an address", "?folder=News", "?q=", "?q=a&q=b", "?q=%FF", "?q=a)+OR+(b", '?q="a'])
def test_a_wrong_reference_is_refused(bad):
    with pytest.raises(InvalidRef):
        Gmail().parse_ref(bad)


# ------------------------------------------------------------------------ reading


def test_read_parses_as_email_does_and_adds_gmails_own_fields(server):
    trusted = "Authentication-Results: mx.google.com; dmarc=pass header.from=example.org\r\n"
    server.add("a", NOW - 50, raw(extra=trusted))
    [message] = correspond.read("gmail:", registry={"gmail": channel(server)})
    assert (message.id, message.text.strip()) == ("<1@example.org>", "hello")
    assert message.conversation.encoded == "gmail:ada@example.org"
    assert message.author.channel == "gmail" and not message.author.is_self
    assert message.authenticity.grade == "domain"
    assert message.native["labels"] == ["INBOX"] and message.native["thread_id"] == "t1"


def test_a_sent_message_is_the_persons_own_and_files_under_its_recipient(server):
    server.add("a", NOW, raw(frm="me@example.org", to="ada@example.org"), labels=["SENT"])
    [message] = channel(server).read(Gmail().parse_ref(""))
    assert message.author.is_self and message.conversation.encoded == "gmail:ada@example.org"


def test_an_address_is_matched_exactly_and_both_ways(server):
    server.add("a", NOW - 3, raw())
    server.add("b", NOW - 2, raw(frm="bada@example.org", mid="<2@example.org>"))
    server.add("c", NOW - 1, raw(frm="me@example.org", to="Ada@example.org", mid="<3@example.org>"), labels=["SENT"])
    found = channel(server).read(Gmail().parse_ref("ada@example.org"))
    assert {m.id for m in found} == {"<1@example.org>", "<3@example.org>"}


def test_the_newest_are_kept_and_no_more_are_fetched_than_needed(server):
    for n in range(6):
        server.add(f"m{n}", NOW - 100 + n)
    found = channel(server).read(Gmail().parse_ref(""), limit=2)
    assert {m.id for m in found} == {"<m4@example.org>", "<m5@example.org>"}
    assert len([p for p, _ in server.calls if not p.endswith("/messages")]) == 2


def test_drafts_are_left_out_and_spam_is_read_only_when_asked(server):
    gmail = channel(server)
    gmail.read(gmail.parse_ref("?q=a+OR+b"))
    gmail.read(gmail.parse_ref("?q=in:spam"))
    first, second = (query for _, query in server.calls)
    assert first["q"] == ["(a OR b) -in:drafts"] and "includeSpamTrash" not in first
    assert second["includeSpamTrash"] == ["true"]


def test_too_many_matches_are_an_error_not_a_part(server):
    server.page = 1
    for n in range(MAX_PAGES + 1):
        server.add(f"m{n}", NOW - 10)
    with pytest.raises(ChannelError, match="narrow"):
        listen(channel(server))


def test_nothing_can_be_written(server):
    with pytest.raises(NotSupported):
        correspond.send("gmail:ada@example.org", "hi", registry={"gmail": channel(server)})


def test_a_refusal_names_no_token_and_no_search():
    gmail = Gmail(http=lambda *a, **k: Response(403, {}, b"{}"), tokens=Token())
    with pytest.raises(ChannelError) as caught:
        gmail.read(gmail.parse_ref("?q=private"))
    assert "private" not in str(caught.value) and "example-access" not in str(caught.value)


def refused(reason=None, message="Quota exceeded", status="PERMISSION_DENIED", code=403, headers=None, detail=None):
    """A refusal as Google sends it: a reason in ``errors``, one in ``details``, and a message that names the project."""
    error = {
        "code": code,
        "message": f"{message} for consumer 'project_number:123'.",
        "errors": [{"message": message, "domain": "usageLimits", "reason": reason}] if reason else None,
        "status": status,
        "details": [{"domain": "googleapis.com", "reason": detail}] if detail else [None, {}],
    }
    return Response(code, headers or {}, json.dumps({"error": error}).encode())


def test_a_quota_per_minute_is_waited_out_and_nothing_read_is_lost(server):
    for n in range(3):
        server.add(f"m{n}", NOW - 10 - n)
    waits, asked = [], []

    def http(method, url, **kwargs):
        asked.append(url)
        return refused("rateLimitExceeded") if len(asked) in (3, 4) else server(method, url, **kwargs)

    gmail = Gmail(http=http, clock=lambda: NOW, tokens=Token(), sleep=waits.append)
    assert len(list(gmail.read(gmail.parse_ref("")))) == 3
    assert waits == list(RATE_WAITS_S[:2])


def test_a_whole_read_and_a_whole_listen_wait_no_longer_than_the_most_allowed(server):
    for n in range(20):
        server.add(f"m{n}", NOW - 10 - n)
    waits, asked = [], []

    def http(method, url, **kwargs):  # every call is refused three times before it is answered
        asked.append(url)
        return server(method, url, **kwargs) if len(asked) % 4 == 0 else refused("rateLimitExceeded")

    gmail = Gmail(http=http, clock=lambda: NOW, tokens=Token(), sleep=waits.append)
    for look in (lambda: gmail.read(gmail.parse_ref("")), lambda: list(gmail.poll(gmail.parse_ref("")))):
        waits.clear()
        with pytest.raises(ChannelError, match="rate-limiting"):
            look()
        assert MAX_WAIT_S / 2 < sum(waits) <= MAX_WAIT_S


@pytest.mark.parametrize(
    "answer",
    [
        refused("rateLimitExceeded"),
        refused("userRateLimitExceeded"),
        refused(detail="RATE_LIMIT_EXCEEDED"),
        refused(status="RESOURCE_EXHAUSTED", code=429),
    ],
)
def test_a_quota_that_stays_used_up_is_a_rate_limit_and_not_a_permission(answer):
    waits = []
    gmail = Gmail(http=lambda *a, **k: answer, tokens=Token(), sleep=waits.append)
    with pytest.raises(ChannelError, match="rate-limiting") as caught:
        gmail.read(gmail.parse_ref(""))
    assert (caught.value.kind, caught.value.retryable, caught.value.retry_after) == ("rate_limited", True, 60)
    assert waits == list(RATE_WAITS_S) and "123" not in str(caught.value)


@pytest.mark.parametrize(
    "answer",
    [
        refused("dailyLimitExceeded"),
        refused("rateLimitExceeded", "Quota exceeded and limit 'Queries per day'"),
        refused("rateLimitExceeded", "Queries per day", headers={"retry-after": "3"}),
        refused("rateLimitExceeded", code=429, headers={"retry-after": "900"}),
        refused("rateLimitExceeded", "User-rate limit exceeded. Retry after 2099-01-02T10:00:00.000Z", code=429),
    ],
)
def test_a_long_wait_is_reported_and_not_sat_through(answer):
    gmail = Gmail(http=lambda *a, **k: answer, tokens=Token(), sleep=lambda s: pytest.fail("waited"))
    with pytest.raises(ChannelError) as caught:
        gmail.read(gmail.parse_ref(""))
    assert caught.value.kind == "rate_limited" and caught.value.retry_after > 60


@pytest.mark.parametrize(
    "reason, says",
    [
        ("insufficientPermissions", "gmail.readonly"),
        ("accessNotConfigured", "not enabled"),
        ("somethingElse", "refused"),
    ],
)
def test_a_missing_permission_is_still_a_refusal_and_says_which(reason, says):
    gmail = Gmail(http=lambda *a, **k: refused(reason), tokens=Token(), sleep=lambda s: pytest.fail("waited"))
    with pytest.raises(ChannelError, match=says) as caught:
        gmail.read(gmail.parse_ref(""))
    assert caught.value.kind == "permission" and not caught.value.retryable


# ---------------------------------------------------------------------- listening


def test_a_first_listen_looks_back_a_day_and_the_next_delivers_only_what_is_new(server):
    server.add("old", NOW - 2 * 86400)
    server.add("a", NOW - 100)
    events, cursor = listen(channel(server))
    assert [e.message.id for e in events] == ["<a@example.org>"]
    assert listen(channel(server), cursor=cursor)[0] == []
    server.add("b", NOW + 5)
    events, _ = listen(channel(server, NOW + 10), cursor=cursor)
    assert [e.message.id for e in events] == ["<b@example.org>"]


def test_mail_filed_a_little_late_is_still_delivered_once(server):
    server.add("a", NOW - 10)
    _, cursor = listen(channel(server))
    server.add("late", NOW - 200)
    events, cursor = listen(channel(server), cursor=cursor)
    assert [e.message.id for e in events] == ["<late@example.org>"]
    assert listen(channel(server), cursor=cursor)[0] == []


def test_a_cut_listen_resumes_with_the_rest_from_the_last_event(server):
    for n in range(5):
        server.add(f"m{n}", NOW - 50 + n)
    seen, cursor = [], None
    for _ in range(3):
        events, _ = listen(channel(server), cursor=cursor, limit=2)
        seen += [e.message.id for e in events]
        cursor = events[-1].cursor
    assert seen == [f"<m{n}@example.org>" for n in range(5)]


def test_a_quiet_first_listen_still_leaves_a_cursor_that_loses_nothing(server):
    _, cursor = listen(channel(server))
    server.add("a", NOW + 1)
    assert len(listen(channel(server, NOW + 9), cursor=cursor)[0]) == 1


def test_mail_from_others_moves_the_cursor_of_an_address_without_being_delivered(server):
    server.add("a", NOW - 5, raw(frm="bada@example.org"))
    events, cursor = listen(channel(server), "gmail:ada@example.org")
    assert events == [] and json.loads(cursor)["t"] == NOW - 5


def test_a_message_deleted_before_it_is_read_is_skipped(server):
    server.add("a", NOW - 5)
    gmail = channel(server)
    gmail._ids = lambda scope, after: iter(["gone", "a"])
    assert len(listen(gmail)[0]) == 1


def test_a_message_at_the_edge_of_the_overlap_is_not_delivered_again(server):
    server.add("a", NOW - 700.5)
    server.add("b", NOW - 100)
    _, cursor = listen(channel(server))
    for _ in range(3):
        events, cursor = listen(channel(server), cursor=cursor)
        assert events == []


def test_the_second_look_never_goes_back_further_than_the_first(server):
    server.add("before", NOW - 86400 - 300)
    events, cursor = listen(channel(server))
    assert events == []
    assert listen(channel(server, NOW + 60), cursor=cursor)[0] == []


def test_a_message_dated_in_the_future_does_not_silence_the_mailbox(server):
    server.add("future", NOW + 30 * 86400)
    events, cursor = listen(channel(server))
    assert len(events) == 1
    server.add("a", NOW + 50)
    events, cursor = listen(channel(server, NOW + 60), cursor=cursor)
    assert [e.message.id for e in events] == ["<a@example.org>"]
    assert listen(channel(server, NOW + 90), cursor=cursor)[0] == []


def test_a_cut_listen_takes_the_oldest_whatever_order_gmail_lists(server):
    server.unordered = True
    server.add("old", NOW - 5000)
    server.add("new", NOW - 10)
    events, cursor = listen(channel(server), limit=1)
    assert [e.message.id for e in events] == ["<old@example.org>"]
    assert [e.message.id for e in listen(channel(server), cursor=cursor)[0]] == ["<new@example.org>"]


@pytest.mark.parametrize("sender", ["a?b@example.org", "a%ff@example.org", "a%41@example.org", "a&q=x@example.org"])
def test_an_odd_sender_address_stops_nothing_and_keeps_its_own_conversation(server, sender):
    server.add("a", NOW - 5, raw(frm=sender))
    server.add("b", NOW - 4)
    events, _ = listen(channel(server))
    assert len(events) == 2 and events[0].message.author.native_id == sender
    ref = events[0].message.conversation
    assert Gmail().parse_ref(ref.id) == ref and len(listen(channel(server), ref.encoded)[0]) == 1


@pytest.mark.parametrize("date", ["Mon, 07 Dec 2026 10:00:00 +" + "9" * 14, "Fri, 31 Dec 9999 23:00:00 -1400", "never"])
def test_a_date_no_clock_can_hold_stops_nothing(server, date):
    import re

    server.add("a", NOW - 5, re.sub(rb"(?m)^Date: .*$", b"Date: " + date.encode(), raw()))
    server.add("b", NOW - 4)
    events, _ = listen(channel(server))
    assert [int(e.message.sent_at.timestamp()) for e in events][0] == int(NOW - 5)
    assert len(events) == 2


def test_a_message_nobody_can_parse_is_delivered_as_such(server, monkeypatch):
    from correspond.channels import mail

    body = mail._body
    monkeypatch.setattr(mail, "_body", lambda m: 1 / 0 if m["Subject"] == "odd" else body(m))
    server.add("a", NOW - 5, raw(subject="odd"))
    server.add("b", NOW - 4)
    events, _ = listen(channel(server))
    assert len(events) == 2
    assert "could not be parsed" in events[0].message.native["subject"]


def test_trusting_nobody_cannot_be_forged(server, monkeypatch):
    monkeypatch.setenv("CORRESPOND_GMAIL_TRUSTED_AUTHSERV_IDS", "none")
    forged = b"Authentication-Results: none; dmarc=pass header.from=example.org\r\n" + raw()
    server.add("a", NOW - 5, forged)
    gmail = channel(server)
    [message] = gmail.read(gmail.parse_ref(""))
    assert message.authenticity.grade == "claimed"


def test_a_forged_from_is_never_the_owners_own(two_accounts, server):
    server.add("a", NOW - 5, raw(frm="home@example.org", to="ada@example.org"))
    [message] = channel(server, name="home").read(Gmail(name="home").parse_ref(""))
    assert not message.author.is_self and message.authenticity.grade == "claimed"


@pytest.mark.parametrize(
    "q, opened, closed",
    [
        ("from:ada+-in:trash", False, ""),
        ('"in:spam"', False, ""),
        ("-(in:spam+OR+in:trash)", False, ""),
        ("in:spam", True, "-in:trash"),
        ("in:anywhere", True, ""),
    ],
)
def test_spam_and_trash_open_only_when_asked_and_one_at_a_time(server, q, opened, closed):
    gmail = channel(server)
    gmail.read(gmail.parse_ref(f"?q={q}"))
    [(_, query)] = server.calls
    assert ("includeSpamTrash" in query) is opened
    assert query["q"][0].endswith(f"{closed} -in:drafts".strip())


def test_read_since_counts_only_what_it_returns(server):
    server.add("dated", NOW - 50, raw(mid="<dated@example.org>"))
    late = raw(mid="<late@example.org>").replace(b"07 Dec 2026", b"07 Dec 2020")
    server.add("late", NOW - 5, late)
    since = datetime(2026, 12, 1, tzinfo=timezone.utc)
    server.mail = {k: (since.timestamp() + 9e5 + v[0] - NOW, *v[1:]) for k, v in server.mail.items()}
    assert [m.id for m in channel(server).read(Gmail().parse_ref(""), since=since, limit=1)] == ["<dated@example.org>"]


# ------------------------------------------------------------- accounts and consent

CLIENT = {"installed": {"client_id": "example-id", "client_secret": "example-secret", "token_uri": "https://oauth.example.org/token", "auth_uri": "https://oauth.example.org/auth"}}


@pytest.fixture
def two_accounts(tmp_path, config_file):
    client = tmp_path / "client.json"
    client.write_text(json.dumps(CLIENT))
    client = client.as_posix()  # a Windows path's backslashes are escapes in TOML
    config_file(
        "".join(
            f'[accounts.{name}]\nchannel = "gmail"\noauth_client = "{client}"\nuser = "{name}@example.org"\n'
            for name in ("home", "club")
        )
        + f'[accounts.files]\nchannel = "gdrive"\nauth = "oauth"\noauth_client = "{client}"\n'
    )


def test_two_mailboxes_are_two_accounts_with_their_own_keys(two_accounts, monkeypatch, server):
    monkeypatch.setenv("CORRESPOND_HOME_REFRESH_TOKEN", "home-key")
    monkeypatch.setenv("CORRESPOND_CLUB_REFRESH_TOKEN", "club-key")
    used = []

    def http(method, url, *, headers=None, body=None, timeout=None):
        if method == "POST":
            used.append(parse_qs(body.decode())["refresh_token"][0])
            return Response(200, {}, b'{"access_token": "example-access", "expires_in": 3600}')
        return server(method, url, headers=headers)

    server.add("a", NOW, raw(frm="home@example.org", to="ada@example.org"), labels=["SENT"])
    [mine] = Gmail(name="home", http=http).read(Gmail(name="home").parse_ref(""))
    [theirs] = Gmail(name="club", http=http).read(Gmail(name="club").parse_ref(""))
    assert used == ["home-key", "club-key"]
    assert theirs.conversation.encoded == "club:ada@example.org"
    assert mine.conversation.encoded == "home:ada@example.org"
    assert {"home", "club"} <= set(registry.build_registry())


@pytest.mark.parametrize("base, account, scope", [("gmail", "club", "gmail.readonly"), ("gdrive", "files", "drive.readonly")])
def test_the_consent_of_an_account_asks_for_reading_only_and_keeps_its_own_key(two_accounts, tmp_path, base, account, scope):
    asked, said = {}, []

    def callback(url, redirect_uri):
        asked.update(parse_qs(urlsplit(url).query))
        return {"code": "c", "state": asked["state"][0]}

    status = auth_main(
        [base, "--account", account],
        callback=callback,
        http=lambda *a, **k: Response(200, {}, b'{"refresh_token": "example-refresh-token"}'),
        run=lambda *a, **k: (_ for _ in ()).throw(OSError()),
        data_dir=tmp_path,
        out=said.append,
    )
    assert status == 0 and asked["scope"] == [f"https://www.googleapis.com/auth/{scope}"]
    assert (tmp_path / f"{account}-oauth" / "refresh_token").read_text() == "example-refresh-token"
    assert "example-refresh-token" not in " ".join(said)
    assert f"CORRESPOND_{account.upper()}_REFRESH_TOKEN" in " ".join(said)


@pytest.mark.parametrize("args", [["gmail", "--account", "nobody"], ["gmail", "--account", "files"], ["gforms", "--account", "home"]])
def test_a_consent_for_an_account_that_is_not_one_is_refused(two_accounts, args):
    assert auth_main(args, callback=lambda *a: pytest.fail("asked"), out=lambda text: None) == 2


def test_drive_as_yourself_is_built_from_the_consent_read_only(two_accounts, monkeypatch):
    base = pytest.importorskip("pydrivedol.base")
    monkeypatch.setenv("CORRESPOND_FILES_REFRESH_TOKEN", "files-key")
    monkeypatch.setattr(base, "drive_from_google_credentials", lambda credentials: credentials)
    credentials = GoogleDrive(name="files").drive
    assert credentials.refresh_token == "files-key" and credentials.scopes == ["https://www.googleapis.com/auth/drive.readonly"]


def test_an_expired_consent_is_an_auth_error():
    from correspond.channels.gdrive import _error_kind, _reason

    class RefreshError(Exception):
        """google-auth's, which carries no HTTP code."""

    assert _error_kind(RefreshError("invalid_grant")) == "auth"
    assert "correspond auth gdrive --account files" in _reason(RefreshError("x"), "files")


def test_an_accounts_missing_key_names_the_accounts_own_variable(config_file):
    config_file('[accounts.files]\nchannel = "gdrive"\n')
    with pytest.raises(MissingRequirement) as caught:
        GoogleDrive(name="files").drive
    assert "CORRESPOND_FILES_SERVICE_ACCOUNT_FILE" in str(caught.value.fix)


def test_drive_still_asks_for_a_service_account_by_default():
    with pytest.raises(MissingRequirement, match="service_account_file"):
        GoogleDrive().drive


def test_read_since_uses_the_time_asked(server):
    channel(server).read(Gmail().parse_ref(""), since=datetime.fromtimestamp(NOW, tz=timezone.utc))
    assert f"after:{NOW - 1}" in server.calls[0][1]["q"][0]
