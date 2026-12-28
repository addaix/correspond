"""The Slack archive (append-only, opt-in) and thread replies in a walked sweep, against a fake Slack: no token, no network."""

import json
from urllib.parse import parse_qsl

import pytest
from test_accounts import NOW, TOKEN, FakeWorkspace, _msg

import correspond
from correspond.channels import slack as slack_module
from correspond.channels._http import Response
from correspond.channels._slack_archive import SlackArchive
from correspond.channels.slack import Slack, received_key
from correspond.errors import ChannelError

PARENT_TS = "1760000001.000100"


class FakeThreads(FakeWorkspace):
    """FakeWorkspace that also answers ``conversations.replies`` (paged, with an optional rate limit)."""

    def __init__(self, conversations, replies, *, limited=0):
        super().__init__(conversations, search=False)
        self.replies, self.limited = replies, limited

    def __call__(self, method, url, *, headers=None, body=None, timeout=None):
        if url.rsplit("/", 1)[-1] != "conversations.replies":
            return super().__call__(method, url, headers=headers, body=body, timeout=timeout)
        params = dict(parse_qsl(body.decode()))
        self.calls.append(("conversations.replies", params))
        if self.limited:
            self.limited -= 1
            return Response(429, {"Retry-After": "1"}, b"{}")
        thread = [
            m
            for m in self.replies[params["ts"]]
            if m["ts"] == params["ts"] or float(m["ts"]) > float(params.get("oldest") or 0)
        ]
        size, start = int(params["limit"]), int(params.get("cursor") or 0)
        more = start + size < len(thread)
        return self._json(
            {
                "ok": True,
                "messages": thread[start : start + size],
                "has_more": more,
                "response_metadata": {"next_cursor": str(start + size) if more else ""},
            }
        )


def _threaded(n_replies=3):
    parent = _msg(PARENT_TS, "parent", thread_ts=PARENT_TS, reply_count=n_replies,
                  latest_reply=f"{1760000010 + n_replies}.000100")
    replies = [
        _msg(f"{1760000010 + i}.000100", f"reply {i}", thread_ts=PARENT_TS)
        for i in range(1, n_replies + 1)
    ]
    return {"C0THREADS1": [parent]}, {PARENT_TS: [parent, *replies]}


def _slack(api, **kw):
    return Slack(http=api, keychain=lambda s: "", clock=lambda: NOW, sleep=lambda s: None, **kw)


@pytest.fixture(autouse=True)
def _token(monkeypatch):
    monkeypatch.setenv("CORRESPOND_SLACK_TOKEN", TOKEN)


def _texts(events):
    return [e.message.text for e in events]


# ------------------------------------------------------------------- the archive itself


def test_the_archive_is_append_only_and_idempotent():
    store = {}
    a = SlackArchive(store, account="acme")
    m = {"ts": "1760000000.000100", "text": "one"}
    assert a.append_message("C0123ABCD", m) and not a.append_message("C0123ABCD", m)
    changed = {**m, "text": "two", "edited": {"ts": "1760000005.000000"}}
    assert a.append_message("C0123ABCD", changed)  # the edit is new; the creation is not replaced
    assert not a.append_message("C0123ABCD", changed)
    assert a.append_delete("C0123ABCD", m["ts"], previous=changed)
    assert not a.append_delete("C0123ABCD", m["ts"])
    got = a.records("C0123ABCD")
    assert [r["kind"] for r in got] == ["created", "edited", "deleted"]
    assert got[0]["message"]["text"] == "one"  # never rewritten
    assert all(k.startswith("acme/C0123ABCD/1760000000.000100.") for k in store)


@pytest.mark.parametrize("conversation, ts", [("../x", "1760000000.000100"), ("C0123ABCD", "../1")])
def test_a_key_cannot_leave_the_archive(conversation, ts):
    with pytest.raises(ValueError):
        SlackArchive({}).append_message(conversation, {"ts": ts})


# ------------------------------------------------------------ opt-in, fed by sweep and read


def test_nothing_is_archived_unless_the_workspace_opts_in(tmp_path):
    api = FakeWorkspace({"C0GENERAL1": [_msg("1760000000.000100", "first")]}, search=False)
    list(correspond.listen("slack:*", cursors={}, registry={"slack": _slack(api)}))
    assert not (tmp_path / "data" / "slack-archive").exists()


def test_the_setting_opts_in_and_the_archive_lands_under_the_data_root(monkeypatch, tmp_path):
    monkeypatch.setenv("CORRESPOND_SLACK_ARCHIVE", "true")
    api = FakeWorkspace({"C0GENERAL1": [_msg("1760000000.000100", "first")]}, search=False)
    list(correspond.listen("slack:*", cursors={}, registry={"slack": _slack(api)}))
    files = list((tmp_path / "data" / "slack-archive" / "slack" / "C0GENERAL1").glob("*.json"))
    assert [f.name for f in files] == ["1760000000.000100.created.json"]
    assert json.loads(files[0].read_text())["message"]["text"] == "first"


def test_a_sweep_archives_and_repeating_it_adds_nothing():
    store = {}
    conversations = {
        "C0GENERAL1": [_msg("1760000000.000100", "first"), _msg("1760000100.000100", "second")],
        "D0DIRECT01": [_msg("1760000050.000100", "a direct message")],
    }
    api = FakeWorkspace(conversations, search=False)
    slack = _slack(api, archive=store)
    list(correspond.listen("slack:*", cursors={}, registry={"slack": slack}))
    after_first = dict(store)
    assert len(after_first) == 3
    list(correspond.listen("slack:*", cursors={}, registry={"slack": slack}))
    assert store == after_first
    assert [r["message"]["text"] for r in slack.archive.records("C0GENERAL1")] == ["first", "second"]


def test_a_channel_read_is_archived_too(monkeypatch):
    from test_slack import CHANNEL, HISTORY, TOKEN as CHANNEL_TOKEN, FakeSlackApi  # the channel-read fake

    monkeypatch.setenv("CORRESPOND_SLACK_TOKEN", CHANNEL_TOKEN)

    store = {}
    api = FakeSlackApi(HISTORY)
    slack = Slack(http=api, keychain=lambda s: "", clock=lambda: NOW, archive=store)
    correspond.read(f"slack:{CHANNEL}", limit=10, registry={"slack": slack})
    assert {r["message"]["text"] for r in slack.archive.records(CHANNEL)} >= {"first", "second"}
    before = dict(store)
    correspond.read(f"slack:{CHANNEL}", limit=10, registry={"slack": slack})
    assert store == before


def test_received_events_are_archived_with_edits_and_deletions_as_events(monkeypatch):
    monkeypatch.setenv("CORRESPOND_SLACK_DELIVERY", "events")
    channel = "C0123ABCD"
    stamp = int(NOW) * 10**9 - 1000
    first = {"type": "message", "user": "U0ADA", "text": "first", "ts": "1760000000.000100"}
    events = {
        received_key(stamp + 1, "Ev1"): {"channel": channel, "event": first},
        received_key(stamp + 2, "Ev2"): {
            "channel": channel,
            "event": {
                "type": "message",
                "subtype": "message_changed",
                "message": {**first, "text": "edited", "edited": {"ts": "1760000005.000000"}},
            },
        },
        received_key(stamp + 3, "Ev3"): {
            "channel": channel,
            "event": {
                "type": "message",
                "subtype": "message_deleted",
                "deleted_ts": first["ts"],
                "previous_message": {**first, "text": "edited"},
            },
        },
        # a reply inside a thread: the channel's listen skips it, the archive keeps it
        received_key(stamp + 4, "Ev4"): {
            "channel": channel,
            "event": {**first, "ts": "1760000006.000100", "text": "in thread", "thread_ts": first["ts"]},
        },
    }
    store = {}
    slack = Slack(
        http=lambda method, url, **k: Response(
            200,
            {},
            b'{"ok": true, "user_id": "U0BOT"}'
            if url.endswith("auth.test")
            else b'{"ok": false, "error": "user_not_found"}',
        ),
        keychain=lambda s: "",
        clock=lambda: NOW,
        events=events,
        archive=store,
    )
    list(correspond.listen(f"slack:{channel}", cursors={}, registry={"slack": slack}))
    got = slack.archive.records(channel)
    assert [(r["kind"], r["ts"]) for r in got] == [
        ("created", "1760000000.000100"),
        ("edited", "1760000000.000100"),
        ("deleted", "1760000000.000100"),
        ("created", "1760000006.000100"),
    ]
    assert got[0]["message"]["text"] == "first" and got[1]["message"]["text"] == "edited"
    assert got[2]["previous"]["text"] == "edited"


# ----------------------------------------------------------- thread replies in a walked sweep


def test_a_walked_sweep_finds_replies_inside_a_thread():
    conversations, replies = _threaded()
    api = FakeThreads(conversations, replies)
    got = list(correspond.listen("slack:*", cursors={}, registry={"slack": _slack(api)}))
    assert _texts(got) == ["parent", "reply 1", "reply 2", "reply 3"]


def test_a_long_thread_is_walked_page_by_page(monkeypatch):
    monkeypatch.setattr(slack_module, "PAGE_SIZE", 2)
    conversations, replies = _threaded(5)
    api = FakeThreads(conversations, replies)
    got = list(correspond.listen("slack:*", cursors={}, registry={"slack": _slack(api)}))
    assert _texts(got) == ["parent", *(f"reply {i}" for i in range(1, 6))]
    assert [n for n, _ in api.calls].count("conversations.replies") == 3


def test_a_rate_limit_on_a_thread_is_waited_out():
    conversations, replies = _threaded()
    api = FakeThreads(conversations, replies, limited=1)
    waited = []
    slack = Slack(http=api, keychain=lambda s: "", clock=lambda: NOW, sleep=waited.append)
    got = list(correspond.listen("slack:*", cursors={}, registry={"slack": slack}))
    assert "reply 3" in _texts(got) and waited


def test_a_thread_with_nothing_new_is_not_asked():
    conversations, replies = _threaded()
    parent = conversations["C0THREADS1"][0]
    parent["latest_reply"] = "1760000011.000100"
    api = FakeThreads(conversations, replies)
    slack = _slack(api)
    # the cursor is already past the thread's latest reply: its parent is not even in the window
    list(correspond.listen("slack:*", cursors={"slack:*": "1760000500.000000"}, registry={"slack": slack}))
    assert "conversations.replies" not in [n for n, _ in api.calls]


def test_threads_can_be_left_out(monkeypatch):
    monkeypatch.setenv("CORRESPOND_SLACK_SWEEP_THREADS", "false")
    conversations, replies = _threaded()
    api = FakeThreads(conversations, replies)
    got = list(correspond.listen("slack:*", cursors={}, registry={"slack": _slack(api)}))
    assert _texts(got) == ["parent"]


def test_an_unreadable_thread_is_skipped_not_fatal():
    conversations, replies = _threaded()

    class Gone(FakeThreads):
        def __call__(self, method, url, **kw):
            if url.endswith("conversations.replies"):
                return self._json({"ok": False, "error": "thread_not_found"})
            return super().__call__(method, url, **kw)

    got = list(correspond.listen("slack:*", cursors={}, registry={"slack": _slack(Gone(conversations, replies))}))
    assert _texts(got) == ["parent"]


def test_replies_are_archived_by_the_sweep():
    conversations, replies = _threaded()
    store = {}
    slack = _slack(FakeThreads(conversations, replies), archive=store)
    list(correspond.listen("slack:*", cursors={}, registry={"slack": slack}))
    assert [r["message"]["text"] for r in slack.archive.records("C0THREADS1")] == [
        "parent", "reply 1", "reply 2", "reply 3",
    ]
