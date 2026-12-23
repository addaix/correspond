"""A read that fails before the write leaves the idempotency key free: nothing was posted, so the same key may send. A failed write still does not."""

import pytest

from correspond import drafts, ops
from correspond.channels.discord import Discord
from correspond.channels.github import GitHub
from correspond.channels.mail import Email
from correspond.channels.slack import Slack
from correspond.idempotency import ATTEMPTED, FAILED, SENT
from tests.test_discord import FakeBackend
from tests.test_github import REPO, WHOAMI, ScriptedGh, _issue
from tests.test_slack import CHANNEL, TOKEN, FakeSlackApi

REF = f"github:{REPO}#4"
BAD_GATEWAY = (502, {"message": "Bad Gateway"})
POSTED = (201, {"id": 77, "html_url": f"https://github.com/{REPO}/issues/4#c77"})

PULL_REQUEST = (200, {**_issue(4), "pull_request": {"url": "https://example.org/4"}})


def _once(first, then):
    """A route's reply: ``first`` the first time, ``then`` after it."""
    replies = iter([first])
    return lambda payload: next(replies, then)


def _gh(*, probe=(200, _issue(4)), post=POSTED):
    return ScriptedGh(
        WHOAMI,
        ("GET", rf"repos/{REPO}/issues/4", probe),
        ("GET", rf"repos/{REPO}/issues/4/comments\?.*", (200, [])),
        ("GET", rf"repos/{REPO}/pulls/comments/61", BAD_GATEWAY),
        ("POST", rf"repos/{REPO}/issues/4/comments", post),
        ("POST", "graphql", BAD_GATEWAY),
    )


def _send(registry, stores, ref=REF, text="The export is fixed.", **kw):
    sends, log = stores
    return ops.send(
        ref,
        text,
        registry=registry,
        idempotency_key="k-1",
        sends=sends,
        sent_log=log,
        **kw,
    )


def test_a_read_that_fails_before_the_comment_lets_the_same_key_post_once():
    gh = _gh(probe=_once(BAD_GATEWAY, (200, _issue(4))))
    registry, stores = {"github": GitHub(run=gh)}, ({}, {})
    sends, log = stores

    failed = _send(registry, stores)

    assert (failed.ok, failed.error_kind) == (False, "unavailable")
    assert failed.plan["nothing_posted"] is True
    assert sends["k-1"]["state"] == FAILED
    assert log == {}, "a send that cannot have gone out is not in the sent log"

    again = _send(registry, stores)

    assert again.ok and sends["k-1"]["state"] == SENT
    assert _send(registry, stores).message_id == again.message_id
    assert gh.paths("POST") == [f"repos/{REPO}/issues/4/comments"]


def test_a_comment_whose_own_post_fails_is_never_posted_anew():
    gh, stores = _gh(post=_once(BAD_GATEWAY, POSTED)), ({}, {})
    registry = {"github": GitHub(run=gh)}

    failed = _send(registry, stores)

    assert failed.error_kind == "unavailable" and "nothing_posted" not in failed.plan
    assert stores[0]["k-1"]["state"] == ATTEMPTED
    assert [r["state"] for r in stores[1].values()] == ["unconfirmed"]
    assert _send(registry, stores).error_kind == "unconfirmed"
    assert len(gh.paths("POST")) == 1


@pytest.mark.parametrize(
    "ref, options, probe",
    [
        (REF, {}, (404, {})),  # a discussion: its id is looked up
        (REF, {"reply_to": "discussion_r61"}, PULL_REQUEST),
        (f"github:{REPO}", {"title": "Ideas", "native": {"category": "Ideas"}}, None),
    ],
    ids=["discussion", "review thread", "new discussion"],
)
def test_every_lookup_github_makes_before_a_write_leaves_the_key_free(
    ref, options, probe
):
    gh, stores = _gh(probe=probe), ({}, {})

    failed = _send({"github": GitHub(run=gh)}, stores, ref, **options)

    assert failed.error_kind == "unavailable" and failed.plan["nothing_posted"] is True
    assert stores[0]["k-1"]["state"] == FAILED


def test_a_discussion_comment_whose_mutation_fails_stays_unconfirmed():
    def graphql(payload):
        if "addDiscussionComment" in payload["query"]:
            return BAD_GATEWAY
        return 200, {"data": {"repository": {"discussion": {"id": "D_4"}}}}

    gh, stores = (
        ScriptedGh(
            WHOAMI,
            ("GET", rf"repos/{REPO}/issues/4", (404, {})),
            ("POST", "graphql", graphql),
        ),
        ({}, {}),
    )

    failed = _send({"github": GitHub(run=gh)}, stores)

    assert failed.error_kind == "unavailable" and "nothing_posted" not in failed.plan
    assert stores[0]["k-1"]["state"] == ATTEMPTED


def test_a_mail_server_that_cannot_be_reached_leaves_the_key_free(monkeypatch):
    from correspond.errors import ChannelError
    from tests.test_email import FakeSmtp

    monkeypatch.setenv("CORRESPOND_EMAIL_USER", "me@example.org")
    smtp, stores, tries = FakeSmtp(), ({}, {}), []

    def connect():
        tries.append(1)
        if len(tries) == 1:
            raise ChannelError("could not use the SMTP server", kind="network")
        return smtp

    registry = {"email": Email(smtp=connect)}
    failed = _send(registry, stores, "email:ada@example.org")
    assert failed.error_kind == "network" and stores[0]["k-1"]["state"] == FAILED
    assert _send(registry, stores, "email:ada@example.org").ok and len(smtp.sent) == 1


def test_a_discord_channel_that_cannot_be_looked_up_leaves_the_key_free():
    class NoList(FakeBackend):
        def channels(self, guild):
            raise OSError("connection reset")

    backend, stores = NoList(), ({}, {})
    failed = _send(
        {"discord": Discord(backend=backend)}, stores, "discord:100000000000000009/#dev"
    )
    assert not failed.ok and failed.plan["nothing_posted"] is True, failed
    assert stores[0]["k-1"]["state"] == FAILED and backend.sent == []


def test_a_slack_channel_that_cannot_be_looked_up_leaves_the_key_free(monkeypatch):
    monkeypatch.setenv("CORRESPOND_SLACK_TOKEN", TOKEN)
    channels = [{"id": CHANNEL, "name": "dev"}]
    api = FakeSlackApi(channels=channels, errors={"conversations.list": "internal_error"})
    registry, stores = {"slack": Slack(http=api, keychain=lambda service: "")}, ({}, {})
    failed = _send(registry, stores, "slack:dev")
    assert not failed.ok and failed.plan["nothing_posted"] is True, failed
    assert stores[0]["k-1"]["state"] == FAILED
    api.errors.clear()
    _send(registry, stores, "slack:dev")
    assert [name for name, _ in api.calls].count("chat.postMessage") == 1


def test_a_draft_whose_read_failed_before_the_write_stays_ready_and_goes_next_time():
    gh = _gh(probe=_once(BAD_GATEWAY, (200, _issue(4))))
    registry, store, sends, log = {"github": GitHub(run=gh)}, {}, {}, {}
    made = drafts.draft(REF, "The export is fixed.", store=store, registry=registry)
    draft_id = made["draft"]["id"]

    def send():
        return drafts.send_draft(
            draft_id, store=store, registry=registry, sends=sends, sent_log=log
        )

    failed = send()
    assert not failed.ok and store[draft_id]["state"] == "ready"
    assert "--retry" not in failed.error, "there is nothing to check"
    assert send().ok and store[draft_id]["state"] == "sent"
    assert len(gh.paths("POST")) == 1
