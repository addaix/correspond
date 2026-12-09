"""Google Forms (addaix/correspond#150): send creates a form, read and listen return its responses. A scripted HTTP transport, no network, no Google account."""

import json
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest

import correspond
from correspond import registry
from correspond.__main__ import main as cli  # noqa: F401  (the CLI imports the channel table)
from correspond.auth import auth_main
from correspond.channels._http import Response
from correspond.channels.gforms import SCOPES, GoogleForms
from correspond.errors import ChannelError, InvalidRef, NotSupported
from correspond.model import Draft, Grade

FORM = "1AbCdEfGhIjKlMnOpQrSt"
TOKEN = "an-access-token-xyz"


class ScriptedForms:
    """Answers the Forms API from a table of ``(method, path regex) -> (status, body) or a callable``; remembers every call."""

    def __init__(self, *routes):
        self.routes, self.calls = list(routes), []

    def __call__(self, method, url, *, headers=None, body=None, timeout=None, **_):
        parts = urlsplit(url)
        path = parts.path.removeprefix("/v1/")
        query = {k: v[0] for k, v in parse_qs(parts.query).items()}
        payload = json.loads(body) if body else None
        self.calls.append(
            {"method": method, "path": path, "query": query, "payload": payload, "headers": headers or {}}
        )
        for route_method, pattern, reply in self.routes:
            import re

            if route_method == method and re.fullmatch(pattern, path):
                status, answer = reply(payload, query) if callable(reply) else reply
                return Response(status, {}, json.dumps(answer).encode())
        raise AssertionError(f"unexpected call: {method} {path}")


def _channel(http):
    return GoogleForms(http=http, tokens=SimpleNamespace(access_token=lambda: TOKEN))


def _questions_draft(**native):
    return Draft(
        text="Tell us a bit.",
        title="Intro round",
        native={
            "questions": [
                "What do you do?",
                {"title": "Pick one", "choices": ["a", "b"], "other": True, "required": True},
                {"title": "Which days", "choices": ["Mon", "Tue"], "type": "checkbox"},
                {"title": "City", "short": True},
            ],
            **native,
        },
    )


CREATE = ("POST", "forms", (200, {"formId": FORM, "responderUri": f"https://docs.google.com/forms/d/e/{FORM}/viewform"}))
BATCH = ("POST", rf"forms/{FORM}:batchUpdate", (200, {"replies": []}))


def test_references():
    adapter = GoogleForms()
    assert adapter.parse_ref("").encoded == "gforms:" and adapter.parse_ref("").kind == "account"
    assert adapter.parse_ref(f"https://docs.google.com/forms/d/{FORM}/edit").id == FORM
    assert adapter.parse_ref(FORM).kind == "form"
    with pytest.raises(InvalidRef):
        adapter.parse_ref("not a form!")


def test_a_dry_run_shows_the_plan_and_calls_nothing():
    http = ScriptedForms()
    result = _channel(http).send(GoogleForms().parse_ref(""), _questions_draft(), dry_run=True)
    assert result.ok and result.dry_run and http.calls == []
    assert result.plan["questions"][1] == "Pick one (radio of 2)"


def test_send_creates_the_form_then_adds_its_description_and_questions():
    http = ScriptedForms(CREATE, BATCH)
    result = _channel(http).send(GoogleForms().parse_ref(""), _questions_draft())
    assert result.ok and result.conversation == f"gforms:{FORM}" and result.message_id == FORM
    assert result.url.endswith("/viewform") and result.plan["responder_link"] == result.url
    create, batch = http.calls
    assert create["payload"] == {"info": {"title": "Intro round", "documentTitle": "Intro round"}}
    assert create["headers"]["Authorization"] == f"Bearer {TOKEN}"
    requests = batch["payload"]["requests"]
    assert requests[0] == {"updateFormInfo": {"info": {"description": "Tell us a bit."}, "updateMask": "description"}}
    items = [r["createItem"] for r in requests[1:]]
    assert [i["location"]["index"] for i in items] == [0, 1, 2, 3]
    assert items[0]["item"]["questionItem"]["question"]["textQuestion"] == {"paragraph": True}
    choice = items[1]["item"]["questionItem"]["question"]
    assert choice["required"] is True
    assert choice["choiceQuestion"] == {"type": "RADIO", "options": [{"value": "a"}, {"value": "b"}, {"isOther": True}]}
    assert items[2]["item"]["questionItem"]["question"]["choiceQuestion"]["type"] == "CHECKBOX"
    assert items[3]["item"]["questionItem"]["question"]["textQuestion"] == {"paragraph": False}


def test_a_failure_after_the_form_exists_names_the_form_and_hides_the_token():
    http = ScriptedForms(CREATE, ("POST", rf"forms/{FORM}:batchUpdate", (500, {"error": TOKEN})))
    with pytest.raises(ChannelError) as raised:
        _channel(http).send(GoogleForms().parse_ref(""), _questions_draft())
    assert raised.value.kind == "unconfirmed" and f"gforms:{FORM}" in str(raised.value)
    assert TOKEN not in str(raised.value)


@pytest.mark.parametrize(
    "draft, match",
    [
        (Draft(text="x", native={"questions": ["q"]}), "title"),
        (Draft(text="x", title="t", native={"questions": "q"}), "list of questions"),
        (Draft(text="x", title="t", native={"questions": [{"title": "q", "choices": []}]}), "choices"),
        (Draft(text="x", title="t", native={"questions": [{"title": "q", "other": True}]}), "need choices"),
        (Draft(text="x", title="t", native={"questions": [{"title": "q", "choices": ["a"], "type": "dropdown", "other": True}]}), "dropdown"),
        (Draft(text="x", title="t", native={"questions": [{"title": "q", "colour": "red"}]}), "unknown keys"),
        (Draft(text="x", title="t", native={"questions": [{"title": "q", "choices": ["a", "a"]}]}), "different"),
        (Draft(text="x", title="t", native={"questions": [{"title": "two\nlines"}]}), "one-line"),
        (Draft(text="x", title="t", native={"questions": [{"title": "q", "required": "false"}]}), "true or false"),
        (Draft(text="x", title="t", native={"questions": [{"title": 7}]}), "title"),
        (Draft(text="x", title="t", native={"questions": [{"title": "q", "choices": ["a"], "short": True}]}), "short is for a text"),
    ],
)
def test_a_badly_formed_draft_is_a_validation_error_before_any_call(draft, match):
    http = ScriptedForms()
    with pytest.raises(ChannelError, match=match) as raised:
        _channel(http).send(GoogleForms().parse_ref(""), draft, dry_run=True)
    assert raised.value.kind == "validation" and http.calls == []


def test_an_existing_form_takes_no_messages():
    with pytest.raises(NotSupported):
        _channel(ScriptedForms()).send(GoogleForms().parse_ref(FORM), Draft(text="x", title="t"))


def _form(email_collection="DO_NOT_COLLECT"):
    return {
        "formId": FORM,
        "settings": {"emailCollectionType": email_collection},
        "items": [
            {"title": "What do you do?", "questionItem": {"question": {"questionId": "q1"}}},
            {"title": "Upload", "questionItem": {"question": {"questionId": "q2"}}},
        ],
    }


def _response(rid, created, submitted=None, email="ada@example.org"):
    return {
        "responseId": rid,
        "createTime": created,
        "lastSubmittedTime": submitted or created,
        "respondentEmail": email,
        "answers": {
            "q1": {"questionId": "q1", "textAnswers": {"answers": [{"value": "I write"}, {"value": "and read"}]}},
            "q2": {"questionId": "q2", "fileUploadAnswers": {"answers": [{"fileId": "f1", "fileName": "cv.pdf"}]}},
        },
    }


def test_read_returns_one_message_per_response_with_the_questions_text_and_a_claimed_grade():
    http = ScriptedForms(
        ("GET", f"forms/{FORM}", (200, _form())),
        ("GET", f"forms/{FORM}/responses", (200, {"responses": [_response("r2", "2026-12-09T10:05:00Z"), _response("r1", "2026-12-09T10:00:00Z")]})),
    )
    channel = _channel(http)
    messages = channel.read(channel.parse_ref(FORM))
    assert [m.id for m in messages] == ["r1", "r2"]
    first = messages[0]
    assert first.text == "What do you do?: I write; and read\nUpload: (file: cv.pdf)"
    assert first.native["answers"]["What do you do?"] == ["I write", "and read"]
    assert first.native["files"] == ["cv.pdf"] and first.author.handle == "ada@example.org"
    assert first.authenticity.grade is Grade.CLAIMED


def test_a_form_that_verifies_the_respondent_grades_its_responses_platform():
    http = ScriptedForms(
        ("GET", f"forms/{FORM}", (200, _form("VERIFIED"))),
        ("GET", f"forms/{FORM}/responses", (200, {"responses": [_response("r1", "2026-12-09T10:00:00Z")]})),
    )
    channel = _channel(http)
    assert channel.read(channel.parse_ref(FORM))[0].authenticity.grade is Grade.PLATFORM


def test_read_asks_google_for_since_and_follows_every_page():
    pages = {
        None: {"responses": [_response("r1", "2026-12-09T10:00:00Z")], "nextPageToken": "p2"},
        "p2": {"responses": [_response("r2", "2026-12-09T11:00:00Z")]},
    }
    http = ScriptedForms(
        ("GET", f"forms/{FORM}", (200, _form())),
        ("GET", f"forms/{FORM}/responses", lambda payload, query: (200, pages[query.get("pageToken")])),
    )
    channel = _channel(http)
    since = correspond.model.parse_time("2026-12-09T09:00:00Z")
    assert [m.id for m in channel.read(channel.parse_ref(FORM), since=since)] == ["r1", "r2"]
    first = http.calls[1]["query"]
    assert first["filter"] == "timestamp >= 2026-12-09T09:00:00Z"
    assert http.calls[2]["query"]["pageToken"] == "p2" and http.calls[2]["query"]["filter"] == first["filter"]


def _drain(events):
    got = []
    try:
        while True:
            got.append(next(events))
    except StopIteration as stop:
        return got, stop.value


def test_listen_delivers_new_responses_then_an_edited_one_as_an_update():
    seen = {"responses": [_response("r1", "2026-12-09T10:00:00Z")]}
    http = ScriptedForms(
        ("GET", f"forms/{FORM}", (200, _form())),
        ("GET", f"forms/{FORM}/responses", lambda payload, query: (200, seen)),
    )
    channel = _channel(http)
    ref = channel.parse_ref(FORM)
    events, cursor = _drain(channel.poll(ref))
    assert [(e.kind, e.message.id) for e in events] == [("message.created", "r1")]
    assert cursor == "2026-12-09T10:00:00Z"
    seen["responses"] = [_response("r1", "2026-12-09T10:00:00Z", "2026-12-09T12:00:00Z")]
    events, cursor = _drain(channel.poll(ref, cursor=cursor))
    assert [(e.kind, e.message.id) for e in events] == [("message.updated", "r1")]
    assert http.calls[-1]["query"]["filter"] == "timestamp >= 2026-12-09T10:00:00Z"
    assert cursor == "2026-12-09T12:00:00Z"
    seen["responses"] = []
    events, same = _drain(channel.poll(ref, cursor=cursor))
    assert events == [] and same is None  # quiet: the cursor stays


def test_api_errors_are_classified_and_never_echo_the_token_or_the_form():
    http = ScriptedForms(("GET", f"forms/{FORM}", (403, {"error": {"message": f"{TOKEN} private form text"}})))
    channel = _channel(http)
    with pytest.raises(ChannelError) as raised:
        channel.read(channel.parse_ref(FORM))
    assert raised.value.kind == "permission" and TOKEN not in str(raised.value) and "private" not in str(raised.value)


def test_the_channel_is_listed_with_its_settings_and_needs_no_extra():
    info = next(c for c in registry.CHANNELS if c.name == "gforms")
    assert info.extra is None and info.modules == ()
    assert {s.key for s in info.settings} == {"oauth_client", "refresh_token"}


def test_auth_gforms_asks_for_the_two_scopes_and_stores_the_token_under_its_own_name(tmp_path):
    from test_email_oauth import CLIENT, FakeTokenEndpoint, _answer_with  # the same fake consent as email's

    client = tmp_path / "client.json"
    client.write_text(json.dumps(CLIENT))
    callback, seen = _answer_with()
    lines = []
    status = auth_main(
        ["gforms", "--client", str(client)],
        callback=callback,
        http=FakeTokenEndpoint(),
        data_dir=tmp_path / "state",
        out=lines.append,
    )
    assert status == 0 and (tmp_path / "state" / "gforms-oauth" / "refresh_token").read_text() == "example-refresh-token"
    assert set(seen["scope"].split()) == set(SCOPES)
    assert "example-refresh-token" not in "\n".join(lines) and "[gforms]" in lines[-1]
    assert auth_main(["gforms", "--user", "x"], out=lines.append) == 2  # gforms takes no --user


def test_a_response_stamped_with_a_fraction_of_a_second_is_not_delivered_twice():
    fractional = _response("r1", "2026-12-09T10:00:00.500000Z")
    http = ScriptedForms(
        ("GET", f"forms/{FORM}", (200, _form())),
        ("GET", f"forms/{FORM}/responses", lambda payload, query: (200, {"responses": [fractional]})),
    )
    channel = _channel(http)
    ref = channel.parse_ref(FORM)
    events, cursor = _drain(channel.poll(ref))
    assert [e.message.id for e in events] == ["r1"] and cursor == "2026-12-09T10:00:00.500000Z"
    again, same = _drain(channel.poll(ref, cursor=cursor))  # the whole-second filter returns it again: the cursor drops it
    assert again == [] and same is None
    assert http.calls[-1]["query"]["filter"] == "timestamp >= 2026-12-09T10:00:00Z"


def test_an_untouched_response_is_not_an_edit_even_when_its_two_stamps_differ_by_a_hair():
    http = ScriptedForms(
        ("GET", f"forms/{FORM}", (200, _form())),
        ("GET", f"forms/{FORM}/responses", (200, {"responses": [_response("r1", "2026-12-09T10:00:00.100Z", "2026-12-09T10:00:00.900Z")]})),
    )
    channel = _channel(http)
    message = channel.read(channel.parse_ref(FORM))[0]
    assert message.edited_at is None and message.native["last_submitted_at"].startswith("2026-12-09T10:00:00.9")


def test_a_new_forms_audience_is_public_through_its_link_and_an_existing_forms_is_named():
    channel = GoogleForms()
    new = channel.audience(channel.parse_ref(""))
    assert new.scope.value == "public" and "forwarding" in new.widening and not new.defaulted
    assert channel.audience(channel.parse_ref(FORM)).scope.value == "named"
