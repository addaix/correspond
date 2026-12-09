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


@pytest.mark.parametrize("name", ["Bad Header\r\nX: y", "Content-Type", "host"])
def test_a_bad_or_reserved_header_name_is_refused_before_anything_is_sent(monkeypatch, receiver, name):
    url, seen = receiver
    monkeypatch.setenv(alias_env("ops"), url)
    monkeypatch.setenv("CORRESPOND_WEBHOOK_SECRET", "s3cret")
    monkeypatch.setenv("CORRESPOND_WEBHOOK_SIGNATURE_HEADER", name)
    result = _send()
    assert not result.ok and result.error_kind == "validation" and "signature_header" in result.error
    assert seen == []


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
    ["file:///etc/passwd", "ftp://example.org/x", "gopher://example.org/", "javascript:alert(1)", "//example.org/x", "http://" + "user" + ":" + "pw" + "@example.org/x", "https://", "HTTPS://", "http://[::1", "http://127.0.0.1:notaport/x"],
)
def test_other_schemes_and_embedded_credentials_are_refused_without_echoing_the_url(monkeypatch, url):
    monkeypatch.setenv(alias_env("ops"), url)
    for dry in (False, True):
        result = _send(dry_run=dry)
        assert not result.ok
        assert "example.org" not in str(result.error) and "passwd" not in str(result.error)
        assert "pw:" not in str(result.error) and "user:" not in str(result.error)


@pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
def test_a_redirect_is_not_followed_and_is_unconfirmed(monkeypatch, receiver, status):
    """301-303 are followed by urllib's default handler (as a GET), 307 and 308 are not: all five must stop here."""
    elsewhere, landed = receiver

    def redirect(handler):
        handler.send_response(status)
        handler.send_header("Location", elsewhere)
        handler.send_header("Content-Length", "0")
        handler.end_headers()

    server, seen = _server(redirect)
    try:
        monkeypatch.setenv(alias_env("ops"), f"http://127.0.0.1:{server.server_port}/start")
        result = _send()
        assert not result.ok and "redirect" in str(result.error)
        assert result.error_kind == "unconfirmed"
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


@pytest.mark.parametrize("seconds", ["0", "-1", "301", "soon"])
def test_the_timeout_setting_is_bounded(monkeypatch, receiver, seconds):
    url, seen = receiver
    monkeypatch.setenv(alias_env("ops"), url)
    monkeypatch.setenv("CORRESPOND_WEBHOOK_TIMEOUT", seconds)
    result = _send()
    assert not result.ok and result.error_kind == "validation" and "timeout" in result.error
    assert seen == []


@pytest.mark.parametrize("seconds", [0, -1, 301])
def test_the_constructor_timeout_is_bounded_too(seconds):
    with pytest.raises(ChannelError):
        Webhook(timeout=seconds)


def test_text_that_cannot_be_utf8_encoded_still_goes_out_signed_over_what_was_sent(monkeypatch, receiver):
    url, seen = receiver
    monkeypatch.setenv(alias_env("ops"), url)
    monkeypatch.setenv("CORRESPOND_WEBHOOK_SECRET", "k")
    assert _send("lone \ud800 and é").ok
    _, headers, body = seen[0]
    assert body.isascii() and headers["x-signature"] == sign(body, "k")
    assert json.loads(body)["text"] == "lone \ud800 and é"


def test_the_keychain_holds_the_url_and_the_secret(receiver):
    url, seen = receiver
    items = {"correspond-webhook-url-ops": url, "correspond-webhook-secret-ops": "from-keychain"}
    channel = Webhook(keychain=lambda service: items.get(service, ""), keychain_available=lambda: True)
    ref = channel.parse_ref("ops")
    planned = channel.send(ref, correspond.Draft(text="hi"), dry_run=True)
    assert planned.plan["source"] == "keychain"
    assert planned.plan["host"] == "127.0.0.1" and url not in str(planned.plan)
    assert planned.plan["signed"] == "looked up when sending, in the Keychain" and seen == []
    assert channel.send(ref, correspond.Draft(text="hi")).ok
    _, headers, body = seen[0]
    assert headers["x-signature"] == sign(body, "from-keychain")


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
    assert calls[0]["max_body"] == wh.MAX_RESPONSE_BYTES  # only the status is read


def test_an_empty_keychain_fails_the_dry_run_as_a_missing_url_does():
    channel = Webhook(keychain=lambda service: "", keychain_available=lambda: True)
    with pytest.raises(MissingRequirement, match="names no webhook URL"):
        channel.send(channel.parse_ref("ops"), correspond.Draft(text="hi"), dry_run=True)


def test_the_audience_evidence_names_the_host_a_check_can_weigh(monkeypatch, receiver):
    url, _ = receiver
    monkeypatch.setenv(alias_env("ops"), url + "/secret-path?q=1")
    seen = []

    def check(ref, draft, audience, **kwargs):
        seen.append(" ".join(audience.evidence))

    assert correspond.send("webhook:ops", "hi", dry_run=True, before_send=check).ok
    assert "127.0.0.1" in seen[0] and "secret-path" not in seen[0]


def test_a_malformed_keychain_url_fails_the_dry_run_without_echoing_it():
    channel = Webhook(
        keychain=lambda service: "ftp://user:" + "hunter2x" + "@example.org/hook?k=1", keychain_available=lambda: True
    )
    result = correspond.send("webhook:ops", "hi", dry_run=True, registry={"webhook": channel})
    assert not result.ok and "hunter2x" not in str(result.error) and "example.org" not in str(result.error)
