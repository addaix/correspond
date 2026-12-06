"""Accounts (a channel configured again under another name: a second Slack workspace) and the Slack workspace reference."""

import json
from urllib.parse import parse_qsl

import pytest

import correspond
from correspond import registry, settings
from correspond import subscriptions as subs
from correspond.channels._http import Response
from correspond.channels.slack import Slack
from correspond.errors import CorrespondError, UnknownChannel

NOW = 1760003640.0
TOKEN = "example-token"


def _msg(ts, text="hello", user="U0ADA", **extra):
    return {"type": "message", "user": user, "text": text, "ts": ts, **extra}


class FakeWorkspace:
    """search.messages, users.conversations and conversations.history over a few conversations."""

    def __init__(self, conversations, *, search=True, errors=None, token=TOKEN):
        self.conversations = conversations  # {channel id: [message, ...]}
        self.search, self.errors, self.token = search, dict(errors or {}), token
        self.calls = []

    def __call__(self, method, url, *, headers=None, body=None, timeout=None):
        name = url.rsplit("/", 1)[-1]
        assert headers["Authorization"] == f"Bearer {self.token}"
        params = dict(parse_qsl(body.decode())) if body else {}
        self.calls.append((name, params))
        if name == "search.messages":
            if not self.search:
                return self._json(
                    {"ok": False, "error": "missing_scope", "needed": "search:read"}
                )
            matches = sorted(
                (
                    {
                        **m,
                        "channel": {"id": c},
                        "permalink": f"https://example.slack.com/archives/{c}/p{m['ts'].replace('.', '')}"
                        + (f"?thread_ts={m['thread_ts']}" if m.get("thread_ts") else ""),
                    }
                    for c, ms in self.conversations.items()
                    for m in ms
                ),
                key=lambda m: float(m["ts"]),
                reverse=True,
            )
            matches = [{k: v for k, v in m.items() if k != "thread_ts"} for m in matches]
            size, page = int(params["count"]), int(params["page"])
            pages = max(1, -(-len(matches) // size))
            return self._json(
                {
                    "ok": True,
                    "messages": {
                        "matches": matches[(page - 1) * size : page * size],
                        "paging": {"page": page, "pages": pages},
                    },
                }
            )
        if name == "users.conversations":
            if self.errors.get("list") and params["types"] != "public_channel":
                return self._json({"ok": False, "error": self.errors["list"]})
            return self._json(
                {
                    "ok": True,
                    "channels": [
                        {"id": c, "name": c.lower()[2:]} for c in self.conversations
                    ],
                    "response_metadata": {"next_cursor": ""},
                }
            )
        if name == "conversations.history":
            if params["channel"] in self.errors:
                return self._json({"ok": False, "error": self.errors[params["channel"]]})
            found = [
                m
                for m in self.conversations[params["channel"]]
                if float(params.get("oldest") or 0)
                < float(m["ts"])
                <= float(params.get("latest") or "inf")
            ]
            return self._json({"ok": True, "messages": found[::-1], "has_more": False})
        if name == "users.info":
            return self._json({"ok": False, "error": "user_not_found"})
        if name == "auth.test":
            return self._json(
                {"ok": True, "url": "https://example.slack.com/", "user_id": "U0SELF"}
            )
        raise AssertionError(name)

    @staticmethod
    def _json(data):
        return Response(200, {}, json.dumps(data).encode())


CONVERSATIONS = {
    "C0GENERAL1": [
        _msg("1760000000.000100", "first"),
        _msg("1760000100.000100", "second"),
    ],
    "D0DIRECT01": [_msg("1760000050.000100", "a direct message")],
    "C0THREADS1": [
        _msg("1760000070.000100", "a reply in a thread", thread_ts="1760000001.000100")
    ],
}


# ------------------------------------------------------------------------- accounts


def test_an_account_is_slack_under_its_own_name_and_settings(config_file, monkeypatch):
    config_file('[accounts.acme]\nchannel = "slack"\n')
    assert registry.accounts() == {"acme": "slack"}
    entry = registry.info("acme")
    assert (
        entry.account_of == "slack"
        and entry.setting("token").env == "CORRESPOND_ACME_TOKEN"
    )
    assert settings.keychain_service("acme", "token") == "correspond-acme-token"
    built = registry.build_registry()
    assert built["acme"].name == "acme"
    assert correspond.parse_ref("acme:General", registry=built).encoded == "acme:general"
    report = registry.check_requirements("acme", registry=built)
    assert "CORRESPOND_ACME_TOKEN" in report["text"]


def test_two_workspaces_read_side_by_side_with_their_own_tokens(config_file, monkeypatch):
    config_file('[accounts.acme]\nchannel = "slack"\n')
    monkeypatch.setenv("CORRESPOND_SLACK_TOKEN", "first-token")
    monkeypatch.setenv("CORRESPOND_ACME_TOKEN", "second-token")
    first = FakeWorkspace(
        {"C0GENERAL1": [_msg("1760000000.000100", "one")]}, token="first-token"
    )
    second = FakeWorkspace(
        {"C0GENERAL1": [_msg("1760000000.000200", "two")]}, token="second-token"
    )
    built = {
        "slack": Slack(http=first, clock=lambda: NOW),
        "acme": Slack(http=second, clock=lambda: NOW, name="acme"),
    }
    one = correspond.read("slack:C0GENERAL1", registry=built)
    two = correspond.read("acme:C0GENERAL1", registry=built)
    assert [m.text for m in one] == ["one"] and [m.text for m in two] == ["two"]
    assert two[0].conversation.channel == "acme" and two[0].author.channel == "acme"


@pytest.mark.parametrize(
    "toml, problem",
    [
        ('[accounts.acme]\nchannel = "github"\n', "takes no accounts"),
        ('[accounts.slack]\nchannel = "slack"\n', "built-in"),
        ("[accounts.acme]\n", "needs channel"),
        ('[accounts.Acme]\nchannel = "slack"\n', "a-z"),
        ('[accounts.slack-app]\nchannel = "slack"\n', "starting with it"),
        ('[accounts.deidentify]\nchannel = "slack"\n', "top-level config key"),
    ],
)
def test_a_wrong_account_is_refused_by_what_is_wrong(config_file, toml, problem):
    config_file(toml)
    with pytest.raises(CorrespondError, match=problem):
        registry.accounts()


def test_accounts_whose_variables_would_collide_are_refused(config_file):
    config_file(
        '[accounts.acme]\nchannel = "slack"\n[accounts.acme-app]\nchannel = "slack"\n'
    )
    with pytest.raises(CorrespondError, match="share environment variables"):
        registry.accounts()
    config_file(
        '[accounts.acme-eu]\nchannel = "slack"\n[accounts.acme_eu]\nchannel = "slack"\n'
    )
    assert list(registry.accounts(strict=False)) == ["acme-eu"]


def test_one_bad_account_never_stops_the_other_channels(config_file):
    config_file(
        '[accounts.acme]\nchannel = "github"\n[accounts.team]\nchannel = "slack"\n'
    )
    built = registry.build_registry()
    assert "github" in built and "team" in built and "acme" not in built
    from correspond import tools

    listed = tools.channels()
    assert listed["ok"] and "takes no accounts" in listed["text"]
    report = registry.check_requirements("acme", registry=built)
    assert not report["ok"] and "takes no accounts" in report["summary"]


def test_no_account_no_new_channel(config_file):
    config_file("")
    with pytest.raises(UnknownChannel):
        registry.info("acme")


def test_an_account_polls_and_has_no_webhooks(config_file, monkeypatch):
    config_file('[accounts.acme]\nchannel = "slack"\ndelivery = "socket"\n')
    monkeypatch.setenv("CORRESPOND_ACME_TOKEN", TOKEN)
    adapter = Slack(http=FakeWorkspace(CONVERSATIONS), clock=lambda: NOW, name="acme")
    with pytest.raises(correspond.ChannelError, match="an account polls"):
        list(correspond.listen("acme:C0GENERAL1", registry={"acme": adapter}))
    assert adapter._webhook("general") is None


# --------------------------------------------------------------- the whole workspace


@pytest.fixture
def token(monkeypatch):
    monkeypatch.setenv("CORRESPOND_SLACK_TOKEN", TOKEN)
    monkeypatch.setenv("CORRESPOND_SLACK_SWEEP", "search")


def test_the_workspace_reference_reads_every_conversation_through_search(token):
    api = FakeWorkspace(CONVERSATIONS)
    built = {"slack": Slack(http=api, clock=lambda: NOW)}
    assert correspond.parse_ref("slack:*", registry=built).kind == "workspace"
    messages = correspond.read("slack:*", since="2025-10-09T08:00:00Z", registry=built)
    assert [m.text for m in messages] == [
        "first",
        "a direct message",
        "a reply in a thread",
        "second",
    ]
    reply = messages[2]
    assert (
        reply.conversation.encoded == "slack:C0THREADS1"
        and reply.thread_root == "1760000001.000100"
    )
    assert reply.url.startswith("https://example.slack.com/archives/C0THREADS1/")
    assert {name for name, _ in api.calls} == {"search.messages", "users.info", "auth.test"}


def test_a_quiet_workspace_costs_one_search_request(token):
    api = FakeWorkspace(CONVERSATIONS)
    built = {"slack": Slack(http=api, clock=lambda: NOW)}
    stores = subs.memory_stores()
    subs.subscribe(
        "slack:*",
        name="team",
        since="2025-10-09T08:00:00Z",
        stores=stores,
        registry=built,
    )
    first = subs.sync(stores=stores, registry=built, deidentify=None)
    assert first.ok and first.results[0].new == 4
    api.calls.clear()
    again = subs.sync(stores=stores, registry=built, deidentify=None)
    assert again.ok and again.results[0].new == 0
    assert [name for name, _ in api.calls] == ["search.messages"]


def test_the_workspace_is_walked_by_default(monkeypatch):
    monkeypatch.setenv("CORRESPOND_SLACK_TOKEN", TOKEN)
    api = FakeWorkspace(CONVERSATIONS)
    built = {"slack": Slack(http=api, clock=lambda: NOW)}
    assert len(list(correspond.listen("slack:*", cursors={}, registry=built))) == 4
    assert "search.messages" not in {name for name, _ in api.calls}


def test_without_the_search_scope_the_workspace_is_walked(token):
    api = FakeWorkspace(
        CONVERSATIONS, search=False, errors={"C0GONE0001": "channel_not_found"}
    )
    api.conversations["C0GONE0001"] = []
    built = {"slack": Slack(http=api, clock=lambda: NOW)}
    events = list(correspond.listen("slack:*", cursors={}, registry=built))
    # the walk sees top-level messages; a conversation it cannot read is skipped
    assert [e.message.text for e in events] == [
        "first",
        "a direct message",
        "a reply in a thread",
        "second",
    ]
    names = [name for name, _ in api.calls]
    assert names[:2] == ["search.messages", "users.conversations"]
    assert names.count("conversations.history") == 4


def test_a_workspace_poll_resumes_after_its_cursor(token):
    api = FakeWorkspace(CONVERSATIONS)
    now = [NOW]
    built = {"slack": Slack(http=api, clock=lambda: now[0])}
    cursors = {}
    assert len(list(correspond.listen("slack:*", cursors=cursors, registry=built))) == 4
    api.conversations["C0GENERAL1"].append(_msg(f"{NOW + 100:.6f}", "third"))
    now[0] += 3600
    assert [
        e.message.text
        for e in correspond.listen("slack:*", cursors=cursors, registry=built)
    ] == ["third"]


def test_the_newest_minutes_wait_for_the_next_search(token):
    api = FakeWorkspace({"C0GENERAL1": [_msg(f"{NOW - 60:.6f}", "just now")]})
    built = {"slack": Slack(http=api, clock=lambda: NOW)}
    assert list(correspond.listen("slack:*", cursors={}, registry=built)) == []


def test_a_token_that_cannot_list_every_kind_walks_the_public_channels(monkeypatch):
    monkeypatch.setenv("CORRESPOND_SLACK_TOKEN", TOKEN)
    api = FakeWorkspace(CONVERSATIONS, errors={"list": "missing_scope"})
    built = {"slack": Slack(http=api, clock=lambda: NOW)}
    assert len(list(correspond.listen("slack:*", cursors={}, registry=built))) == 4
    assert [p["types"] for n, p in api.calls if n == "users.conversations"] == [
        "public_channel,private_channel,mpim,im",
        "public_channel",
    ]


def test_a_busier_search_than_a_poll_pages_through_falls_back_to_the_walk(
    token, monkeypatch
):
    import correspond.channels.slack as slack_module

    monkeypatch.setattr(slack_module, "SEARCH_PAGE", 1)
    monkeypatch.setattr(slack_module, "SEARCH_MAX_PAGES", 2)
    api = FakeWorkspace(CONVERSATIONS)
    built = {"slack": Slack(http=api, clock=lambda: NOW)}
    events = list(correspond.listen("slack:*", cursors={}, registry=built))
    assert len(events) == 4  # nothing lost to the page cap
    assert "conversations.history" in {n for n, _ in api.calls}


def test_walked_messages_carry_a_permalink_and_the_channel_name(monkeypatch):
    monkeypatch.setenv("CORRESPOND_SLACK_TOKEN", TOKEN)
    api = FakeWorkspace(CONVERSATIONS)
    built = {"slack": Slack(http=api, clock=lambda: NOW)}
    events = list(correspond.listen("slack:*", cursors={}, registry=built))
    first = events[0].message
    assert first.url == "https://example.slack.com/archives/C0GENERAL1/p1760000000000100"
    assert first.native["channel_name"] == "general1"
    reply = [e.message for e in events if e.message.text == "a reply in a thread"][0]
    assert reply.url.endswith("?thread_ts=1760000001.000100&cid=C0THREADS1")
    assert [n for n, _ in api.calls].count("auth.test") == 1
