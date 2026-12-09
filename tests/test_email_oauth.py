"""Email over XOAUTH2: the login string, the cached access token, the IMAP and SMTP logins, the consent and ``correspond auth email``. Fake servers, a fake token endpoint, no network."""

import imaplib
import json
import smtplib
import sys
import threading
import urllib.request
from urllib.parse import parse_qs, urlsplit

import pytest

from correspond import registry
from correspond.__main__ import main
from correspond.auth import auth_main
from correspond.channels import _oauth
from correspond.channels._http import Response
from correspond.channels._oauth import (
    OAuthClient,
    TokenSource,
    consent,
    pkce_challenge,
    xoauth2_initial_response,
)
from correspond.channels.mail import Email
from correspond.errors import ChannelError

USER = "ada@example.org"
CLIENT = {
    "installed": {
        "client_id": "example-client-id",
        "client_secret": "example-client-secret",
        "token_uri": "https://oauth.example.org/token",
        "auth_uri": "https://oauth.example.org/auth",
    }
}


@pytest.fixture
def client_file(tmp_path):
    path = tmp_path / "client.json"
    path.write_text(json.dumps(CLIENT))
    return path


class FakeTokenEndpoint:
    """Answers the refresh and the code exchange; remembers every form it was sent."""

    def __init__(self, *, expires_in=3600, refresh_token="example-refresh-token", status=200):
        self.forms, self.expires_in, self.refresh_token, self.status = [], expires_in, refresh_token, status
        self.count = 0

    def __call__(self, method, url, *, headers=None, body=None, timeout=None):
        assert method == "POST" and url == CLIENT["installed"]["token_uri"]
        form = {k: v[0] for k, v in parse_qs(body.decode()).items()}
        self.forms.append(form)
        if self.status != 200:
            return Response(self.status, {}, b'{"error": "invalid_grant"}')
        self.count += 1
        answer = {"access_token": f"access-{self.count}", "expires_in": self.expires_in}
        if form["grant_type"] == "authorization_code" and self.refresh_token:
            answer["refresh_token"] = self.refresh_token
        return Response(200, {}, json.dumps(answer).encode())


# ----------------------------------------------------------------- the pieces


def test_the_login_string_and_the_pkce_vector():
    assert xoauth2_initial_response(USER, "tok") == f"user={USER}\x01auth=Bearer tok\x01\x01"
    # RFC 7636, appendix B
    assert pkce_challenge("dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk") == "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM"


def test_the_client_file_is_read_in_google_or_flat_form(tmp_path, client_file):
    client = OAuthClient.load(client_file)
    assert (client.client_id, client.token_uri) == ("example-client-id", CLIENT["installed"]["token_uri"])
    assert "example-client-secret" not in repr(client)
    flat = tmp_path / "flat.json"
    flat.write_text(json.dumps(CLIENT["installed"]))
    assert OAuthClient.load(flat) == client


@pytest.mark.parametrize(
    "content",
    ["not json", "[]", '{"installed": {"client_id": "x"}}', '{"client_id": "x", "token_uri": "http://oauth.example.org/t"}'],
)
def test_a_bad_client_file_is_refused(tmp_path, content):
    path = tmp_path / "c.json"
    path.write_text(content)
    with pytest.raises(ChannelError):
        OAuthClient.load(path)


def test_the_access_token_is_cached_until_it_nearly_expires(client_file):
    now = [1000.0]
    endpoint = FakeTokenEndpoint(expires_in=3600)
    source = TokenSource(OAuthClient.load(client_file), "r", http=endpoint, clock=lambda: now[0])
    assert source.access_token() == source.access_token() == "access-1"
    assert endpoint.count == 1
    assert endpoint.forms[0] == {
        "grant_type": "refresh_token",
        "refresh_token": "r",
        "client_id": "example-client-id",
        "client_secret": "example-client-secret",
    }
    now[0] += 3600 - _oauth.EXPIRY_MARGIN_S + 1
    assert source.access_token() == "access-2"


def test_a_refused_refresh_says_so_without_a_secret(client_file):
    source = TokenSource(OAuthClient.load(client_file), "secret-refresh", http=FakeTokenEndpoint(status=400))
    with pytest.raises(ChannelError) as raised:
        source.access_token()
    assert raised.value.kind == "auth" and "secret-refresh" not in str(raised.value)
    assert "secret-refresh" not in repr(source)


# ----------------------------------------------------------------- the logins


class FakeImap:
    def __init__(self, *a, **k):
        self.calls = []

    def login(self, user, password):
        self.calls.append(("login", user, password))

    def authenticate(self, mechanism, authobject):
        self.calls.append(("authenticate", mechanism, authobject(b""), authobject(b"error")))

    def logout(self):
        pass


class FakeSmtp:
    def __init__(self, *a, **k):
        self.calls = []

    def login(self, user, password):
        self.calls.append(("login", user, password))

    def auth(self, mechanism, authobject, **kw):
        self.calls.append(("auth", mechanism, authobject(), authobject("a provider error")))

    def starttls(self, **kw):
        pass


def _email_env(monkeypatch, client_file=None, *, mode=None):
    monkeypatch.setenv("CORRESPOND_EMAIL_IMAP_HOST", "imap.example.org")
    monkeypatch.setenv("CORRESPOND_EMAIL_SMTP_HOST", "smtp.example.org")
    monkeypatch.setenv("CORRESPOND_EMAIL_USER", USER)
    if mode:
        monkeypatch.setenv("CORRESPOND_EMAIL_AUTH", mode)
    if client_file:
        monkeypatch.setenv("CORRESPOND_EMAIL_OAUTH_CLIENT", str(client_file))
        monkeypatch.setenv("CORRESPOND_EMAIL_REFRESH_TOKEN", "r")


def test_imap_logs_in_with_xoauth2_and_never_with_a_password(monkeypatch, client_file):
    _email_env(monkeypatch, client_file, mode="xoauth2")
    made = []
    monkeypatch.setattr(imaplib, "IMAP4_SSL", lambda *a, **k: made.append(FakeImap()) or made[-1])
    Email(http=FakeTokenEndpoint())._connect_imap()
    assert made[0].calls == [("authenticate", "XOAUTH2", xoauth2_initial_response(USER, "access-1").encode(), b"")]


def test_smtp_logs_in_with_xoauth2_and_answers_a_provider_error_with_nothing(monkeypatch, client_file):
    _email_env(monkeypatch, client_file, mode="xoauth2")
    made = []
    monkeypatch.setattr(smtplib, "SMTP_SSL", lambda *a, **k: made.append(FakeSmtp()) or made[-1])
    Email(http=FakeTokenEndpoint())._connect_smtp()
    assert made[0].calls == [("auth", "XOAUTH2", xoauth2_initial_response(USER, "access-1"), "")]


def test_one_access_token_serves_imap_and_smtp(monkeypatch, client_file):
    _email_env(monkeypatch, client_file, mode="xoauth2")
    monkeypatch.setattr(imaplib, "IMAP4_SSL", lambda *a, **k: FakeImap())
    monkeypatch.setattr(smtplib, "SMTP_SSL", lambda *a, **k: FakeSmtp())
    endpoint, mail = FakeTokenEndpoint(), None
    mail = Email(http=endpoint)
    mail._connect_imap()
    mail._connect_smtp()
    assert endpoint.count == 1


def test_the_default_is_a_password_login_exactly_as_before(monkeypatch):
    _email_env(monkeypatch)
    monkeypatch.setenv("CORRESPOND_EMAIL_PASSWORD", "example-app-password")
    imap, smtp = [], []
    monkeypatch.setattr(imaplib, "IMAP4_SSL", lambda *a, **k: imap.append(FakeImap()) or imap[-1])
    monkeypatch.setattr(smtplib, "SMTP_SSL", lambda *a, **k: smtp.append(FakeSmtp()) or smtp[-1])
    endpoint = FakeTokenEndpoint()
    mail = Email(http=endpoint)
    mail._connect_imap()
    mail._connect_smtp()
    assert imap[0].calls == [("login", USER, "example-app-password")]
    assert smtp[0].calls == [("login", USER, "example-app-password")]
    assert endpoint.count == 0


def test_an_unknown_auth_mode_is_refused(monkeypatch):
    _email_env(monkeypatch, mode="kerberos")
    with pytest.raises(ChannelError, match="password or xoauth2"):
        Email()._connect_imap()


# ------------------------------------------------------------------ requirements


def _keys(report):
    return {row["key"] for row in report["settings"]}


def test_requirements_list_only_the_chosen_modes_settings(monkeypatch):
    password = registry.check_requirements("email")
    assert {"password", "auth"} <= _keys(password) and not {"oauth_client", "refresh_token"} & _keys(password)
    monkeypatch.setenv("CORRESPOND_EMAIL_AUTH", "xoauth2")
    oauth = registry.check_requirements("email")
    assert {"oauth_client", "refresh_token", "auth"} <= _keys(oauth) and "password" not in _keys(oauth)
    problems = " ".join(oauth["problems"])
    assert "OAuth client" in problems and "refresh token" in problems and "password" not in problems


# --------------------------------------------------------------------- consent


def _answer_with(code="the-code", **extra):
    seen = {}

    def callback(url, redirect_uri):
        query = {k: v[0] for k, v in parse_qs(urlsplit(url).query).items()}
        seen.update(query, redirect_uri=redirect_uri)
        return {"code": code, "state": query["state"], **extra}

    return callback, seen


def test_consent_uses_pkce_and_returns_the_refresh_token(client_file):
    callback, seen = _answer_with()
    endpoint = FakeTokenEndpoint()
    token = consent(OAuthClient.load(client_file), login_hint=USER, callback=callback, http=endpoint)
    assert token == "example-refresh-token"
    assert seen["code_challenge_method"] == "S256" and seen["access_type"] == "offline"
    assert seen["scope"] == _oauth.GMAIL_SCOPE and seen["login_hint"] == USER
    form = endpoint.forms[0]
    assert form["code"] == "the-code" and form["grant_type"] == "authorization_code"
    assert pkce_challenge(form["code_verifier"]) == seen["code_challenge"]  # the verifier matches the challenge sent


@pytest.mark.parametrize(
    "answer, pattern",
    [
        ({"code": "c", "state": "someone-else"}, "state"),
        ({"error": "access_denied"}, "refused the consent"),
        ({}, "state|code"),
    ],
)
def test_a_consent_redirect_that_does_not_belong_to_the_flow_is_refused(client_file, answer, pattern):
    with pytest.raises(ChannelError, match=pattern):
        consent(OAuthClient.load(client_file), callback=lambda u, r: answer, http=FakeTokenEndpoint())


def test_no_refresh_token_in_the_answer_is_explained(client_file):
    callback, _ = _answer_with()
    with pytest.raises(ChannelError, match="no refresh token"):
        consent(OAuthClient.load(client_file), callback=callback, http=FakeTokenEndpoint(refresh_token=""))


def test_the_real_loopback_listener_takes_one_redirect_on_127_0_0_1(client_file):
    """The default callback, with a fake 'browser' that follows the consent URL's redirect back to the listener."""
    errors = []

    def browser(url):
        query = {k: v[0] for k, v in parse_qs(urlsplit(url).query).items()}
        target = f"{query['redirect_uri']}?code=the-code&state={query['state']}"
        assert urlsplit(target).hostname == "127.0.0.1"

        def go():
            try:
                urllib.request.urlopen(target, timeout=10).read()
            except Exception as error:  # noqa: BLE001
                errors.append(error)

        threading.Thread(target=go).start()

    endpoint = FakeTokenEndpoint()
    token = consent(OAuthClient.load(client_file), open_url=browser, http=endpoint)
    assert token == "example-refresh-token" and not errors
    assert endpoint.forms[0]["redirect_uri"].startswith("http://127.0.0.1:")


# ------------------------------------------------------- correspond auth email


def test_auth_email_stores_the_token_privately_and_prints_only_its_length(client_file, tmp_path):
    callback, _ = _answer_with()
    lines = []
    status = auth_main(
        ["email", "--client", str(client_file), "--user", USER],
        callback=callback,
        http=FakeTokenEndpoint(),
        data_dir=tmp_path / "state",
        out=lines.append,
    )
    stored = tmp_path / "state" / "email-oauth" / "refresh_token"
    assert status == 0 and stored.read_text() == "example-refresh-token"
    if sys.platform != "win32":  # Windows has no POSIX permission bits
        assert oct(stored.stat().st_mode & 0o777) == "0o600"
    text = "\n".join(lines)
    assert "example-refresh-token" not in text and str(len("example-refresh-token")) in text


def test_auth_email_without_a_client_or_with_a_bad_argument_says_how():
    lines = []
    assert auth_main(["email"], out=lines.append) == 2 and "no OAuth client" in lines[0]
    assert auth_main(["email", "--wat"], out=lines.append) == 2
    assert auth_main(["sms"], out=lines.append) == 2


def test_auth_is_a_command_but_never_a_tool(capsys):
    from correspond import tools

    assert "auth" not in {t.__name__ for t in tools.TOOLS}
    with pytest.raises(SystemExit) as raised:
        main(["auth", "email", "--help"])
    assert raised.value.code == 0 and "usage: correspond auth email" in capsys.readouterr().out
