"""The webhook channel: signed JSON, http(s) only, redirects refused, URLs never echoed, timeouts honest.

Everything talks to a local ``http.server`` on 127.0.0.1; nothing leaves the machine.
"""

import hashlib
import hmac
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

import correspond
from correspond.channels import webhook as wh
from correspond.channels._http import Response
from correspond.channels.webhook import Webhook, alias_env, secret_env, sign
from correspond.errors import ChannelError, InvalidRef, MissingRequirement


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    import os

    for key in list(os.environ):
        if key.startswith("CORRESPOND_WEBHOOK"):
            monkeypatch.delenv(key)
    monkeypatch.setattr(wh._settings, "keychain_available", lambda: False)


def _server(handler_fn):
    seen = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            length = int(self.headers.get("Content-Length", 0))
            seen.append(
                (self.path, {k.lower(): v for k, v in self.headers.items()}, self.rfile.read(length))
            )
            handler_fn(self)

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, seen


def _ok(handler):
    handler.send_response(200)
    handler.send_header("Content-Length", "0")
    handler.end_headers()


@pytest.fixture
def receiver():
    server, seen = _server(_ok)
    yield f"http://127.0.0.1:{server.server_port}/hook/secret-path-token", seen
    server.shutdown()
    server.server_close()


def _send(text="job done", **kw):
    return correspond.send("webhook:ops", text, registry={"webhook": Webhook()}, **kw)


def test_a_reference_is_an_alias_never_a_url():
    assert Webhook().parse_ref("Job-Done").id == "job-done"
    for bad in ("", "https://example.org/x", "a b", "a_b", "x" * 65):
        with pytest.raises(InvalidRef):
            Webhook().parse_ref(bad)


def test_it_posts_json_and_signs_the_exact_body(monkeypatch, receiver):
    url, seen = receiver
    monkeypatch.setenv(alias_env("ops"), url)
    monkeypatch.setenv("CORRESPOND_WEBHOOK_SECRET", "s3cret")
    result = _send("héllo", title="T", priority="high")
    assert result.ok and not result.dry_run
    path, headers, body = seen[0]
    assert path == "/hook/secret-path-token"
    assert json.loads(body) == {"text": "héllo", "title": "T", "priority": "high"}
    expected = "sha256=" + hmac.new(b"s3cret", body, hashlib.sha256).hexdigest()
    assert headers["x-signature"] == expected == sign(body, "s3cret")
    assert headers["content-type"].startswith("application/json")
    assert "secret-path-token" not in json.dumps(result.to_dict())


def test_the_header_name_and_a_per_alias_secret_are_configurable(monkeypatch, receiver):
    url, seen = receiver
    monkeypatch.setenv(alias_env("ops"), url)
    monkeypatch.setenv("CORRESPOND_WEBHOOK_SECRET", "shared")
    monkeypatch.setenv(secret_env("ops"), "own")
    monkeypatch.setenv("CORRESPOND_WEBHOOK_SIGNATURE_HEADER", "X-Reelee-Signature")
    assert _send().ok
    _, headers, body = seen[0]
    assert headers["x-reelee-signature"] == sign(body, "own")
    assert "x-signature" not in headers


def test_without_a_secret_the_message_is_unsigned(monkeypatch, receiver):
    url, seen = receiver
    monkeypatch.setenv(alias_env("ops"), url)
    assert _send().ok and "x-signature" not in seen[0][1]


def test_a_bad_header_name_is_refused(monkeypatch, receiver):
    monkeypatch.setenv(alias_env("ops"), receiver[0])
    monkeypatch.setenv("CORRESPOND_WEBHOOK_SIGNATURE_HEADER", "Bad Header\r\nX: y")
    assert not _send().ok


def test_a_dry_run_contacts_nobody_and_shows_no_url(monkeypatch, receiver):
    url, seen = receiver
    monkeypatch.setenv(alias_env("ops"), url)
    monkeypatch.setenv("CORRESPOND_WEBHOOK_SECRET", "s3cret")
    planned = _send(dry_run=True)
    assert planned.ok and planned.dry_run and seen == []
    text = json.dumps(planned.to_dict())
    assert "secret-path-token" not in text and "s3cret" not in text
    assert planned.plan["host"] == "127.0.0.1" and planned.plan["signed"] is True


@pytest.mark.parametrize(
    "url",
    ["file:///etc/passwd", "ftp://example.org/x", "gopher://example.org/", "javascript:alert(1)", "//example.org/x", "http://" + "user" + ":" + "pw" + "@example.org/x", "https://"],
)
def test_other_schemes_and_embedded_credentials_are_refused_without_echoing_the_url(monkeypatch, url):
    monkeypatch.setenv(alias_env("ops"), url)
    for dry in (False, True):
        result = _send(dry_run=dry)
        assert not result.ok
        assert "example.org" not in str(result.error) and "passwd" not in str(result.error)
        assert "pw" not in str(result.error).split("password")[0]


def test_a_redirect_is_not_followed_and_is_not_delivered(monkeypatch, receiver):
    elsewhere, landed = receiver

    def redirect(handler):
        handler.send_response(307)
        handler.send_header("Location", elsewhere)
        handler.send_header("Content-Length", "0")
        handler.end_headers()

    server, seen = _server(redirect)
    try:
        monkeypatch.setenv(alias_env("ops"), f"http://127.0.0.1:{server.server_port}/start")
        result = _send()
        assert not result.ok and "redirect" in str(result.error)
        assert len(seen) == 1 and landed == []
    finally:
        server.shutdown()
        server.server_close()


def test_an_error_status_is_classified_and_keeps_the_url_out(monkeypatch):
    def refuse(handler):
        handler.send_response(503)
        handler.send_header("Retry-After", "7")
        handler.send_header("Content-Length", "0")
        handler.end_headers()

    server, _ = _server(refuse)
    try:
        monkeypatch.setenv(alias_env("ops"), f"http://127.0.0.1:{server.server_port}/token-in-path")
        with pytest.raises(ChannelError) as caught:
            Webhook().send(Webhook().parse_ref("ops"), correspond.Draft(text="x"))
        assert caught.value.retryable and "token-in-path" not in str(caught.value)
    finally:
        server.shutdown()
        server.server_close()


def test_a_slow_receiver_times_out_as_a_network_error(monkeypatch):
    def slow(handler):
        time.sleep(1.5)
        _ok(handler)

    server, _ = _server(slow)
    try:
        monkeypatch.setenv(alias_env("ops"), f"http://127.0.0.1:{server.server_port}/x")
        with pytest.raises(ChannelError) as caught:
            Webhook(timeout=0.2).send(Webhook().parse_ref("ops"), correspond.Draft(text="x"))
        assert caught.value.kind == "network" and caught.value.retryable
    finally:
        server.shutdown()
        server.server_close()


def test_the_timeout_setting_is_bounded(monkeypatch, receiver):
    monkeypatch.setenv(alias_env("ops"), receiver[0])
    monkeypatch.setenv("CORRESPOND_WEBHOOK_TIMEOUT", "0")
    assert not _send().ok


def test_an_alias_with_no_url_says_how_to_set_it():
    result = _send()
    assert not result.ok and alias_env("ops") in str(result.error)
    with pytest.raises(MissingRequirement):
        Webhook().send(Webhook().parse_ref("ops"), correspond.Draft(text="x"))


def test_a_scripted_transport_sees_no_redirect_following(monkeypatch):
    calls = []

    def http(method, url, **kw):
        calls.append(kw)
        return Response(204)

    monkeypatch.setenv(alias_env("ops"), "https://example.org/hook")
    Webhook(http=http).send(Webhook().parse_ref("ops"), correspond.Draft(text="x"))
    assert calls[0]["follow_redirects"] is False
