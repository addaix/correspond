"""OAuth for mail, standard library only: the XOAUTH2 login string, an access token refreshed from a refresh token, and the one-time consent.

Three small mechanisms, each with its own seam, none of which talks to a provider on import:

- :func:`xoauth2_initial_response`: the SASL XOAUTH2 string (Gmail and Microsoft 365 take it
  on IMAP and SMTP). ``imaplib`` wants it as bytes, ``smtplib`` as text.
- :class:`TokenSource`: one POST to the client's ``token_uri`` turns the refresh token into
  an access token, cached in memory until shortly before it expires. ``http=`` is the
  transport (default: urllib, as the other HTTP adapters) and ``clock=`` the time.
- :func:`consent`: the loopback authorisation of an installed app with PKCE (RFC 7636 and
  RFC 8252). ``callback=`` is the seam that sends the person to the consent URL and brings
  back the redirect's query; the default opens the browser and listens on 127.0.0.1 for one
  request. It returns the refresh token and never prints a secret.

The client file is the JSON Google gives an installed-app client (``{"installed": {...}}``)
or a flat object with the same keys.

>>> xoauth2_initial_response("ada@example.org", "tok") == "user=ada@example.org\\x01auth=Bearer tok\\x01\\x01"
True
>>> pkce_challenge("dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk")
'E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM'
"""

from __future__ import annotations

import base64
import hashlib
import json
import secrets
import threading
import time
import webbrowser
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlencode, urlsplit

from correspond.channels._http import urllib_http
from correspond.errors import ChannelError

__all__ = [
    "GMAIL_SCOPE",
    "OAuthClient",
    "TokenSource",
    "consent",
    "pkce_challenge",
    "xoauth2_initial_response",
]

#: The scope Gmail's IMAP and SMTP accept (a restricted scope: see the README).
GMAIL_SCOPE = "https://mail.google.com/"
#: An access token is refreshed this long before its stated end, so one is never used at the edge.
EXPIRY_MARGIN_S = 60.0
#: How long the consent waits for the person to come back from the browser.
CONSENT_TIMEOUT_S = 300.0


def xoauth2_initial_response(user: str, access_token: str) -> str:
    """The SASL XOAUTH2 initial response, before base64 (``imaplib`` and ``smtplib`` encode it themselves)."""
    return f"user={user}\x01auth=Bearer {access_token}\x01\x01"


def pkce_challenge(verifier: str) -> str:
    """The S256 code challenge of a PKCE verifier (RFC 7636)."""
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


@dataclass(frozen=True)
class OAuthClient:
    """An installed-app OAuth client: id, optional secret, and the provider's two endpoints."""

    client_id: str
    token_uri: str
    auth_uri: str = ""
    client_secret: str = field(default="", repr=False)

    @classmethod
    def load(cls, path: str | Path) -> OAuthClient:
        """Read the client JSON (Google's ``{"installed": {...}}`` or the flat keys). Never echoes the secret."""
        try:
            data = json.loads(Path(path).expanduser().read_text(encoding="utf-8"))
        except (OSError, ValueError) as error:
            raise ChannelError(
                f"the OAuth client file {path} cannot be read as JSON ({type(error).__name__})",
                kind="validation",
            ) from None
        if isinstance(data, Mapping):
            data = data.get("installed") or data.get("web") or data
        if not isinstance(data, Mapping):
            raise ChannelError(
                f"the OAuth client file {path} holds no client", kind="validation"
            )
        client_id, token_uri = data.get("client_id"), data.get("token_uri")
        if not (isinstance(client_id, str) and client_id and isinstance(token_uri, str)):
            raise ChannelError(
                f"the OAuth client file {path} needs client_id and token_uri",
                kind="validation",
            )
        for key in ("token_uri", "auth_uri"):
            uri = str(data.get(key) or "")
            if uri and not uri.startswith("https://"):
                raise ChannelError(
                    f"the OAuth client's {key} must be https (a refresh token is sent there)",
                    kind="validation",
                )
        return cls(
            client_id=client_id,
            token_uri=token_uri,
            auth_uri=str(data.get("auth_uri") or ""),
            client_secret=str(data.get("client_secret") or ""),
        )

    def token_request(self, **form: str) -> dict[str, str]:
        """The form of a token-endpoint request, with this client's id (and secret, when it has one)."""
        body = {**form, "client_id": self.client_id}
        if self.client_secret:
            body["client_secret"] = self.client_secret
        return body


def _post_form(http: Callable[..., Any], uri: str, form: Mapping[str, str]) -> dict:
    """One POST to a token endpoint; the JSON answer, or a ``ChannelError`` that holds no secret."""
    response = http(
        "POST",
        uri,
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        body=urlencode(form).encode("ascii"),
    )
    answer = response.json()
    if response.status != 200 or not isinstance(answer, Mapping):
        reason = answer.get("error") if isinstance(answer, Mapping) else None
        raise ChannelError(
            f"the OAuth token endpoint refused the request (HTTP {response.status}"
            + (f", {str(reason)[:60]}" if reason else "")
            + ")",
            kind="auth",
        )
    return dict(answer)


@dataclass
class TokenSource:
    """An access token from a refresh token: one POST, cached in memory until it nearly expires."""

    client: OAuthClient
    refresh_token: str = field(repr=False)
    http: Callable[..., Any] = urllib_http
    clock: Callable[[], float] = time.time
    _token: str = field(default="", repr=False, init=False)
    _until: float = field(default=0.0, init=False)

    def access_token(self) -> str:
        """The current access token, refreshed when it is missing or about to expire."""
        if not self._token or self.clock() >= self._until:
            answer = _post_form(
                self.http,
                self.client.token_uri,
                self.client.token_request(
                    grant_type="refresh_token", refresh_token=self.refresh_token
                ),
            )
            token = answer.get("access_token")
            if not isinstance(token, str) or not token:
                raise ChannelError(
                    "the OAuth token endpoint answered without an access token",
                    kind="auth",
                )
            lifetime = answer.get("expires_in")
            lifetime = float(lifetime) if isinstance(lifetime, (int, float)) else 300.0
            self._token, self._until = token, self.clock() + lifetime - EXPIRY_MARGIN_S
        return self._token


# ------------------------------------------------------------------------- consent


def consent_url(
    client: OAuthClient,
    *,
    scope: str,
    redirect_uri: str,
    state: str,
    verifier: str,
    login_hint: str = "",
) -> str:
    """The URL the person opens: authorisation code flow with PKCE, asking for a refresh token."""
    if not client.auth_uri:
        raise ChannelError("the OAuth client file has no auth_uri", kind="validation")
    query = {
        "client_id": client.client_id,
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "scope": scope,
        "state": state,
        "code_challenge": pkce_challenge(verifier),
        "code_challenge_method": "S256",
        "access_type": "offline",
        "prompt": "consent",
    }
    if login_hint:
        query["login_hint"] = login_hint
    return f"{client.auth_uri}?{urlencode(query)}"


def loopback_callback(
    url: str,
    redirect_uri: str,
    *,
    port: int,
    timeout: float = CONSENT_TIMEOUT_S,
    open_url: Callable[[str], Any] = webbrowser.open,
    server: HTTPServer | None = None,
) -> dict[str, str]:
    """Open ``url`` and wait for the one redirect to ``redirect_uri``; its query as a dict (the default ``callback``)."""
    got: dict[str, str] = {}

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            query = parse_qs(urlsplit(self.path).query)
            got.update({k: v[0] for k, v in query.items() if v})
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.end_headers()
            self.wfile.write(b"correspond: you can close this tab.")

        def log_message(self, *args):  # nothing printed: the query holds a code
            pass

    httpd = server or HTTPServer(("127.0.0.1", port), Handler)
    httpd.timeout = timeout
    httpd.RequestHandlerClass = Handler
    thread = threading.Thread(target=httpd.handle_request, daemon=True)
    thread.start()
    open_url(url)
    thread.join(timeout + 5)
    httpd.server_close()
    return got


def consent(
    client: OAuthClient,
    *,
    scope: str = GMAIL_SCOPE,
    login_hint: str = "",
    callback: Callable[[str, str], Mapping[str, str]] | None = None,
    http: Callable[..., Any] = urllib_http,
    port: int = 0,
    open_url: Callable[[str], Any] = webbrowser.open,
) -> str:
    """The loopback consent: send the person to the provider, redeem the code, return the refresh token.

    ``callback(url, redirect_uri)`` brings back the redirect's query (``code``, ``state``);
    the default opens the browser and listens on ``127.0.0.1``. The ``state`` is checked and
    the PKCE verifier sent with the code, so a code from another flow is useless.
    """
    state, verifier = secrets.token_urlsafe(24), secrets.token_urlsafe(48)
    if callback is None:
        server = HTTPServer(("127.0.0.1", port), BaseHTTPRequestHandler)
        redirect_uri = f"http://127.0.0.1:{server.server_port}/"
        url = consent_url(
            client,
            scope=scope,
            redirect_uri=redirect_uri,
            state=state,
            verifier=verifier,
            login_hint=login_hint,
        )
        answer = loopback_callback(
            url, redirect_uri, port=port, server=server, open_url=open_url
        )
    else:
        redirect_uri = "http://127.0.0.1:0/"
        url = consent_url(
            client,
            scope=scope,
            redirect_uri=redirect_uri,
            state=state,
            verifier=verifier,
            login_hint=login_hint,
        )
        answer = dict(callback(url, redirect_uri))
    if answer.get("error"):
        raise ChannelError(
            f"the provider refused the consent ({answer['error'][:60]})", kind="auth"
        )
    if not secrets.compare_digest(answer.get("state", ""), state):
        raise ChannelError(
            "the consent redirect did not carry this flow's state", kind="auth"
        )
    if not answer.get("code"):
        raise ChannelError(
            "the consent ended without a code (timed out or closed)", kind="auth"
        )
    reply = _post_form(
        http,
        client.token_uri,
        client.token_request(
            grant_type="authorization_code",
            code=answer["code"],
            redirect_uri=redirect_uri,
            code_verifier=verifier,
        ),
    )
    token = reply.get("refresh_token")
    if not isinstance(token, str) or not token:
        raise ChannelError(
            "the provider gave no refresh token (revoke the app's earlier grant and consent again)",
            kind="auth",
        )
    return token
