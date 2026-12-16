"""``send(audience="owner-only")``: a send goes only to a private repository nobody but its owner can read, with GitHub faked."""

import pytest
from test_github import (
    WHOAMI,
    RATE_LIMITED,
    ScriptedGh,
    _issue,
    _org_repository,
    _repository,
    _user,
)

import correspond
from correspond import policies
from correspond.channels.github import GitHub

REPO = "example/app"
REF = f"github:{REPO}#12"
PROBE = ("GET", rf"repos/{REPO}/issues/12", (200, _issue()))
POST = (
    "POST",
    rf"repos/{REPO}/issues/12/comments",
    (201, {"id": 99, "html_url": "https://example.org/c99"}),
)


@pytest.fixture(autouse=True)
def fresh_cache():
    policies.clear_cache()
    yield
    policies.clear_cache()


def _repo_route(visibility="private", *, admin=True, owner="example"):
    return (
        "GET",
        rf"repos/{owner}/app",
        (200, _repository(visibility, owner=owner, owner_id=10, admin=admin)),
    )


def _collaborators(*users, invited=()):
    """The collaborators route and the pending-invitations route (empty unless ``invited``)."""
    return (
        (
            "GET",
            rf"repos/{REPO}/collaborators\?per_page=100&page=1",
            (200, list(users)),
        ),
        (
            "GET",
            rf"repos/{REPO}/invitations\?per_page=100&page=1",
            (200, [{"invitee": u} for u in invited]),
        ),
    )


def _send(gh, ref=REF, **kwargs):
    return correspond.send(
        ref, "hello", audience="owner-only", registry={"github": GitHub(run=gh)}, **kwargs
    )


def _posted(gh):
    return gh.paths("POST")


def test_a_public_repository_is_refused():
    gh = ScriptedGh(WHOAMI, _repo_route("public"), POST)
    result = _send(gh)
    assert (result.ok, result.error_kind) == (False, "refused")
    assert "owner-only" in result.error and _posted(gh) == []


def test_a_private_repository_with_a_collaborator_is_refused():
    gh = ScriptedGh(
        WHOAMI,
        _repo_route(),
        *_collaborators(_user("example", 10), _user("ada", 3)),
        POST,
    )
    result = _send(gh)
    assert (result.ok, result.error_kind) == (False, "refused")
    assert "ada" in result.error and _posted(gh) == []


def test_a_private_repository_with_no_other_collaborator_is_allowed():
    gh = ScriptedGh(
        WHOAMI, PROBE, _repo_route(), *_collaborators(_user("example", 10)), POST
    )
    result = _send(gh)
    assert result.ok and len(_posted(gh)) == 1


def test_the_owner_is_compared_without_case():
    gh = ScriptedGh(
        WHOAMI, PROBE, _repo_route(), *_collaborators(_user("Example", 7)), POST
    )
    assert _send(gh, "github:Example/app#12").ok


def test_a_failed_lookup_refuses():
    for reply in ((404, {"message": "Not Found"}), RATE_LIMITED):
        gh = ScriptedGh(WHOAMI, ("GET", rf"repos/{REPO}", reply), POST)
        result = _send(gh)
        assert (result.ok, result.error_kind) == (False, "refused"), reply
        assert _posted(gh) == []


def test_unlisted_collaborators_refuse():
    """An account that cannot write cannot list collaborators, so nobody can show there are none."""
    gh = ScriptedGh(WHOAMI, _repo_route(admin=False), POST)
    result = _send(gh)
    assert (result.ok, result.error_kind) == (False, "refused")
    assert "cannot be listed" in result.error and _posted(gh) == []


def test_an_organisations_repository_and_another_channel_are_refused(fake):
    gh = ScriptedGh(WHOAMI, _org_repository(admin=True), POST)
    assert _send(gh, "github:example-org/app#12").error_kind == "refused"
    assert _posted(gh) == []
    other = correspond.send("fake:room", "hi", audience="owner-only")
    assert (other.ok, other.error_kind) == (False, "refused")
    assert "GitHub" in other.error


def test_an_unknown_policy_refuses(fake):
    result = correspond.send("fake:room", "hi", audience="everyone-but-bob")
    assert (result.ok, result.error_kind) == (False, "refused")
    assert "owner-only" in result.error


def test_without_a_policy_nothing_changes():
    gh = ScriptedGh(WHOAMI, PROBE, POST)
    assert correspond.send(REF, "hello", registry={"github": GitHub(run=gh)}).ok


def test_a_dry_run_then_the_send_look_up_once_and_a_stale_answer_expires():
    gh = ScriptedGh(
        WHOAMI, PROBE, _repo_route(), *_collaborators(_user("example", 10)), POST
    )
    registry = {"github": GitHub(run=gh)}
    kwargs = dict(audience="owner-only", registry=registry)
    assert correspond.send(REF, "hello", dry_run=True, **kwargs).ok

    def lookups():
        return [
            p
            for p in gh.paths("GET")
            if p.endswith(("/app", "collaborators?per_page=100&page=1"))
        ]

    before = lookups()
    assert len(before) == 2
    assert correspond.send(REF, "hello", **kwargs).ok
    assert lookups() == before, "the second call reused the lookup"


def test_the_cached_audience_expires():
    gh = ScriptedGh(WHOAMI, _repo_route(), *_collaborators(_user("example", 10)))
    registry = {"github": GitHub(run=gh)}
    ref = correspond.ConversationRef.parse(REF)
    times = iter([0.0, 1.0, policies.CACHE_TTL_S + 2, policies.CACHE_TTL_S + 2])

    def lookups():
        return len([p for p in gh.paths("GET") if p.endswith("/app")])

    ask = lambda: policies.audience_for(
        ref, None, registry=registry, now=lambda: next(times)
    )  # noqa: E731
    ask()
    ask()
    assert lookups() == 1
    ask()
    assert lookups() == 2


def test_a_replayed_idempotency_key_does_not_skip_the_policy(tmp_path):
    gh = ScriptedGh(WHOAMI, PROBE, _repo_route("public"), POST)
    registry = {"github": GitHub(run=gh)}
    sends = {}
    first = correspond.send(
        REF, "hello", registry=registry, idempotency_key="k", sends=sends
    )
    assert first.ok
    again = correspond.send(
        REF,
        "hello",
        registry=registry,
        idempotency_key="k",
        sends=sends,
        audience="owner-only",
    )
    assert (again.ok, again.error_kind) == (False, "refused")


def test_a_collaborator_without_a_login_refuses_cleanly():
    gh = ScriptedGh(
        WHOAMI,
        PROBE,
        _repo_route(),
        *_collaborators(_user("example", 10), {"id": 5, "type": "User"}),
        POST,
    )
    result = _send(gh)
    assert (result.ok, result.error_kind) == (False, "refused")


def test_the_plan_names_the_policy_apart_from_the_check():
    gh = ScriptedGh(WHOAMI, PROBE, _repo_route("public"), POST)
    result = _send(gh, dry_run=True)
    assert result.plan["audience_policy"] == "owner-only: refused"


def test_a_lookup_that_failed_is_not_kept():
    gh = ScriptedGh(WHOAMI, ("GET", rf"repos/{REPO}", (404, {"message": "Not Found"})))
    _send(gh)
    assert policies._cache == {}


def test_the_command_line_takes_the_flag(monkeypatch, capsys):
    from correspond import registry
    from correspond.__main__ import main

    gh = ScriptedGh(WHOAMI, PROBE, _repo_route("public"), POST)
    monkeypatch.setattr(registry, "channels", lambda: {"github": GitHub(run=gh)})
    with pytest.raises(SystemExit) as done:
        main(["send", REF, "hello", "--audience", "owner-only"])
    assert done.value.code != 0 and "owner-only" in capsys.readouterr().out
    assert _posted(gh) == []


def test_owner_only_with_a_reader_who_has_no_login_refuses_instead_of_raising():
    from types import SimpleNamespace as NS

    from correspond.model import ConversationRef, Scope

    readers = [
        NS(handle="example", native_id="1", authority=None),
        NS(handle=None, native_id="2", authority=None),
        NS(handle="other", native_id="3", authority=None),
    ]
    found = NS(defaulted=False, scope=Scope.NAMED, classes=(), readers=readers)
    reason = policies.owner_only(
        ConversationRef(channel="github", id="example/app"), found
    )
    assert "other collaborators" in reason and "2" in reason


@pytest.mark.parametrize("key", [None, "k-crash"])
def test_a_policy_that_crashes_refuses_with_or_without_an_idempotency_key(
    fake, monkeypatch, key
):
    def crash(ref, found):
        raise AttributeError("bug")

    monkeypatch.setitem(policies.AUDIENCE_POLICIES, "owner-only", crash)
    result = correspond.send(
        "fake:room", "hi", audience="owner-only", idempotency_key=key, sends={}
    )
    assert (result.ok, result.error_kind) == (False, "refused")
    assert "AttributeError" in result.error


def test_a_pending_invitation_refuses_owner_only_and_names_the_invitee():
    gh = ScriptedGh(
        WHOAMI,
        PROBE,
        _repo_route(),
        *_collaborators(_user("example", 10), invited=[_user("ada", 3)]),
        POST,
    )
    result = _send(gh)
    assert (result.ok, result.error_kind) == (False, "refused")
    assert "invitation to ada is pending" in result.error and _posted(gh) == []


def test_invitations_that_cannot_be_listed_refuse_owner_only():
    gh = ScriptedGh(
        WHOAMI,
        PROBE,
        _repo_route(),
        _collaborators(_user("example", 10))[0],
        (
            "GET",
            rf"repos/{REPO}/invitations\?per_page=100&page=1",
            (403, {"message": "admin"}),
        ),
        POST,
    )
    result = _send(gh)
    assert (result.ok, result.error_kind) == (False, "refused")
    assert "invitations cannot be listed" in result.error


def test_the_policy_strings_match_the_adapter_that_produces_them():
    """policies.py cannot import the adapter, so a copy that drifted would let a repository through."""
    from correspond.channels import github

    assert policies._UNLISTED == github.UNLISTED_COLLABORATORS
    assert policies._UNLISTED_INVITATIONS == github.UNLISTED_INVITATIONS
    assert policies._PENDING == github.PENDING_INVITATION


# --- not-public: shared conversations yes, the world no --------------------------------


def _send_not_public(gh, ref=REF):
    return correspond.send(
        ref, "hello", audience="not-public", registry={"github": GitHub(run=gh)}
    )


def test_not_public_refuses_a_public_repository_and_posts_nothing():
    gh = ScriptedGh(WHOAMI, _repo_route("public"), POST)
    result = _send_not_public(gh)
    assert (result.ok, result.error_kind) == (False, "refused")
    assert "not-public" in result.error and "public" in result.error
    assert _posted(gh) == []


def test_not_public_refuses_a_failed_lookup():
    for reply in ((404, {"message": "Not Found"}), RATE_LIMITED):
        gh = ScriptedGh(WHOAMI, ("GET", rf"repos/{REPO}", reply), POST)
        result = _send_not_public(gh)
        assert (result.ok, result.error_kind) == (False, "refused"), reply
        assert _posted(gh) == []


def test_not_public_allows_a_private_repository_with_collaborators():
    gh = ScriptedGh(
        WHOAMI,
        _repo_route(),
        *_collaborators(_user("example", 10), _user("ada", 3)),
        PROBE,
        POST,
    )
    assert _send_not_public(gh).ok
    assert _posted(gh) == [f"repos/{REPO}/issues/12/comments"]


def test_not_public_allows_an_organisations_private_repository():
    ref = "github:example-org/app#12"
    gh = ScriptedGh(
        WHOAMI,
        _org_repository(),
        ("GET", r"orgs/example-org", (200, {"login": "example-org"})),
        ("GET", r"repos/example-org/app/issues/12", (200, _issue())),
        (
            "POST",
            r"repos/example-org/app/issues/12/comments",
            (201, {"id": 99, "html_url": "https://example.org/c99"}),
        ),
    )
    assert _send_not_public(gh, ref).ok
    assert _posted(gh) == ["repos/example-org/app/issues/12/comments"]


def test_the_command_line_takes_not_public(monkeypatch, capsys):
    from correspond import registry
    from correspond.__main__ import main

    gh = ScriptedGh(WHOAMI, PROBE, _repo_route("public"), POST)
    monkeypatch.setattr(registry, "channels", lambda: {"github": GitHub(run=gh)})
    with pytest.raises(SystemExit) as done:
        main(["send", REF, "hello", "--audience", "not-public"])
    assert done.value.code != 0 and "not-public" in capsys.readouterr().out
    assert _posted(gh) == []


# --- a lookup that fails for a temporary reason is tried again, and the refusal says why ---

BAD_GATEWAY = (502, {"message": "Bad gateway"})


def _flaky(*replies):
    """A route reply that answers ``replies`` in turn, then keeps giving the last one."""
    left = list(replies)

    def reply(payload):
        return left.pop(0) if len(left) > 1 else left[0]

    return reply


def _lookups(gh):
    return len([p for p in gh.paths("GET") if p.endswith("/app")])


def _ask(gh, sleeps, **kwargs):
    return policies.audience_for(
        correspond.ConversationRef.parse(REF),
        None,
        registry={"github": GitHub(run=gh)},
        sleep=sleeps.append,
        **kwargs,
    )


def test_a_temporary_failure_is_tried_again_and_the_write_goes_through(monkeypatch):
    monkeypatch.setattr(policies, "LOOKUP_BACKOFF_S", 0.0)
    private = (200, _repository("private", owner="example", owner_id=10, admin=True))
    gh = ScriptedGh(
        WHOAMI,
        PROBE,
        ("GET", r"repos/example/app", _flaky(BAD_GATEWAY, private)),
        *_collaborators(_user("example", 10)),
        POST,
    )
    result = _send_not_public(gh)
    assert result.ok and len(_posted(gh)) == 1
    assert _lookups(gh) == 2


def test_the_wait_grows_and_the_tries_are_bounded():
    gh = ScriptedGh(WHOAMI, ("GET", r"repos/example/app", BAD_GATEWAY))
    sleeps = []
    found = _ask(gh, sleeps)
    assert found.defaulted and _lookups(gh) == policies.LOOKUP_ATTEMPTS == 3
    assert sleeps == [policies.LOOKUP_BACKOFF_S, 2 * policies.LOOKUP_BACKOFF_S]


def test_a_failure_that_stays_refuses_and_says_why(monkeypatch):
    monkeypatch.setattr(policies, "LOOKUP_BACKOFF_S", 0.0)
    gh = ScriptedGh(WHOAMI, ("GET", r"repos/example/app", BAD_GATEWAY), POST)
    for send in (_send, _send_not_public):
        result = send(gh)
        assert (result.ok, result.error_kind) == (False, "refused")
        assert "could not be looked up" in result.error
        assert "502" in result.error and "Bad gateway" in result.error
        assert "temporary failure, tried 3 time(s)" in result.error
        assert "trying again later may work" in result.error
    assert _posted(gh) == []


def test_a_failure_that_is_not_temporary_is_not_tried_again_and_says_why():
    gh = ScriptedGh(
        WHOAMI, ("GET", r"repos/example/app", (404, {"message": "Not Found"})), POST
    )
    sleeps = []
    found = _ask(gh, sleeps)
    assert found.defaulted and _lookups(gh) == 1 and sleeps == []
    result = _send_not_public(gh)
    assert (result.ok, result.error_kind) == (False, "refused")
    assert "404" in result.error and "temporary" not in result.error
    assert _posted(gh) == []


def test_a_long_rate_limit_is_not_waited_for_and_the_refusal_says_when():
    gh = ScriptedGh(WHOAMI, ("GET", r"repos/example/app", RATE_LIMITED), POST)
    sleeps = []
    found = _ask(gh, sleeps)
    assert found.defaulted and _lookups(gh) == 1 and sleeps == []
    assert any("trying again in about 60 s may work" in e for e in found.evidence)
    result = _send_not_public(gh)
    assert (result.ok, result.error_kind) == (False, "refused")
    assert "rate limit" in result.error and _posted(gh) == []


def test_a_short_rate_limit_is_waited_for():
    private = (200, _repository("private", owner="example", owner_id=10, admin=True))
    limited = (429, {"message": "Too many"}, {"Retry-After": "2"})
    gh = ScriptedGh(
        WHOAMI,
        ("GET", r"repos/example/app", _flaky(limited, private)),
        *_collaborators(_user("example", 10)),
    )
    sleeps = []
    found = _ask(gh, sleeps)
    assert not found.defaulted and sleeps == [2.0] and _lookups(gh) == 2


def test_a_failed_lookup_is_never_kept_so_the_next_write_asks_again(monkeypatch):
    monkeypatch.setattr(policies, "LOOKUP_BACKOFF_S", 0.0)
    private = (200, _repository("private", owner="example", owner_id=10, admin=True))
    gh = ScriptedGh(
        WHOAMI,
        PROBE,
        (
            "GET",
            r"repos/example/app",
            _flaky(BAD_GATEWAY, BAD_GATEWAY, BAD_GATEWAY, private),
        ),
        *_collaborators(_user("example", 10)),
        POST,
    )
    assert not _send_not_public(gh).ok and _posted(gh) == []
    assert _send_not_public(gh).ok and len(_posted(gh)) == 1


def test_one_try_is_the_old_behaviour():
    gh = ScriptedGh(WHOAMI, ("GET", r"repos/example/app", BAD_GATEWAY))
    sleeps = []
    assert _ask(gh, sleeps, attempts=1).defaulted
    assert _lookups(gh) == 1 and sleeps == []


def test_an_owner_only_refusal_of_a_public_repository_says_public():
    gh = ScriptedGh(WHOAMI, _repo_route("public"), POST)
    result = _send(gh)
    assert "the repository is public" in result.error
    assert "could not be looked up" not in result.error
