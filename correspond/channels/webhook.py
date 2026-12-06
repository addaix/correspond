"""Webhook: POST a draft as JSON to an operator-configured URL, optionally HMAC-signed (send only).

References: ``webhook:<alias>``, an alias being 1-64 of ``a-z``, ``0-9`` and ``-`` (case is
folded). A reference never holds the URL, because a webhook URL is often a bearer secret
(a path token). The alias is resolved, in this order:

1. ``$CORRESPOND_WEBHOOK_URL_<ALIAS>`` (upper case, ``-`` as ``_``);
2. on macOS, the Keychain item ``correspond-webhook-url-<alias>``.

A dry run reads only the environment: a Keychain alias is looked up when sending, and the plan
says so. The URL must be ``http`` or ``https`` with a host and no embedded credentials; any
other scheme is refused, and a redirect is never followed (the answer is a 3xx, so the message
is reported undelivered, not re-posted somewhere else). A URL is kept out of every plan and
error message: they name the host at most.

The body is one JSON object, ``{"text": ..., "title": ..., "priority": ...}`` (a key whose
value is unset is left out), sent as UTF-8 with sorted keys and no extra whitespace. When a
secret is configured (``$CORRESPOND_WEBHOOK_SECRET_<ALIAS>``, else ``$CORRESPOND_WEBHOOK_SECRET``,
else the Keychain item) the exact body bytes are signed with HMAC-SHA256 and the header named
by ``signature_header`` (default ``X-Signature``) carries ``sha256=<hex>``, the form GitHub
and most receivers verify.

>>> Webhook().parse_ref("ops").kind
'alias'
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
from collections.abc import Callable
from typing import Any
from urllib.parse import urlsplit

from correspond import settings as _settings
from correspond.channels._http import DEFAULT_TIMEOUT_S, classify, urllib_http
from correspond.errors import ChannelError, InvalidRef, MissingRequirement
from correspond.model import (
    DURABILITY,
    WIDENING,
    Account,
    Audience,
    Capabilities,
    ConversationRef,
    Draft,
    Scope,
    SendResult,
    Support,
)
from correspond.registry import value

__all__ = ["Webhook", "alias_env", "secret_env", "sign"]

NAME = "webhook"
ALIAS_RE = re.compile(r"^[a-z0-9-]{1,64}$")
#: An HTTP header field name (RFC 9110 ``token``).
HEADER_NAME_RE = re.compile(r"^[A-Za-z0-9!#$%&'*+.^_`|~-]{1,64}$")
DEFAULT_SIGNATURE_HEADER = "X-Signature"
SCHEMES = ("http", "https")


def alias_env(alias: str) -> str:
    """The environment variable holding one alias's URL.

    >>> alias_env("job-done")
    'CORRESPOND_WEBHOOK_URL_JOB_DONE'
    """
    return "CORRESPOND_WEBHOOK_URL_" + alias.upper().replace("-", "_")


def secret_env(alias: str) -> str:
    """The environment variable holding one alias's own signing secret.

    >>> secret_env("job-done")
    'CORRESPOND_WEBHOOK_SECRET_JOB_DONE'
    """
    return "CORRESPOND_WEBHOOK_SECRET_" + alias.upper().replace("-", "_")


def _keychain_service(kind: str, alias: str) -> str:
    return f"correspond-{NAME}-{kind}-{alias}"


def sign(body: bytes, secret: str) -> str:
    """``sha256=<hex>``: the HMAC-SHA256 of ``body`` under ``secret``.

    >>> sign(b"hello", "k").startswith("sha256=")
    True
    """
    digest = hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()
    return f"sha256={digest}"


def _checked_url(alias: str, url: str) -> str:
    """``url`` when it is an http(s) URL with a host and no credentials; its text is never echoed."""
    try:
        parts = urlsplit(url)
        host = parts.hostname
    except ValueError:
        host = None
        parts = None
    if parts is None or parts.scheme.lower() not in SCHEMES or not host:
        raise ChannelError(
            f"the URL behind alias {alias!r} must be an http or https URL with a host",
            kind="validation",
        )
    if parts.username or parts.password:
        raise ChannelError(
            f"the URL behind alias {alias!r} must not hold a user name or password; "
            "put a credential in a header the receiver accepts, or in the path",
            kind="validation",
        )
    return url


class Webhook:
    """A JSON webhook behind an alias: send only."""

    name = NAME

    def __init__(
        self,
        *,
        http: Callable[..., Any] = urllib_http,
        timeout: float | None = None,
    ):
        self.http = http
        self.timeout = timeout

    @property
    def capabilities(self) -> Capabilities:
        """Send only, with a title and a priority carried in the JSON body."""
        return Capabilities(
            channel=NAME,
            send=Support.FULL,
            audience=Support.PARTIAL,
            initiate=Support.FULL,
            priority=Support.FULL,
            formats=("plain",),
            notes=(
                "send only: no read, listen, edit or sender identity",
                "webhook:<alias> posts JSON {text, title, priority} to the URL in CORRESPOND_WEBHOOK_URL_<ALIAS> (or the Keychain item correspond-webhook-url-<alias>); a reference never holds the URL",
                "http and https only; a redirect is never followed and counts as not delivered",
                "signed with HMAC-SHA256 (sha256=<hex> in the signature_header, default X-Signature) when a secret is set",
                "audience is public and incomplete: who reads depends on the receiver, which correspond does not ask",
                "a dry run reads only the environment",
            ),
        )

    def audience(self, ref: ConversationRef, *, draft: Draft | None = None) -> Audience:
        """Public and incomplete: a webhook reaches whatever its receiver does, and nothing here can tell what."""
        return Audience(
            ref=ref.encoded,
            scope=Scope.PUBLIC,
            complete=False,
            classes=(
                "whoever the receiver behind the alias delivers to",
                "whoever runs that receiver",
            ),
            external=None,
            retractable=False,
            durability=DURABILITY,
            widening=WIDENING,
            evidence=(
                f"alias {ref.id!r} names a webhook; the receiver was not asked",
                "a webhook can end in one log file or in a public channel, so this is treated as public",
            ),
        )

    def parse_ref(self, id: str) -> ConversationRef:
        """An alias: 1-64 of ``a-z``, ``0-9`` and ``-``, case folded; never a URL."""
        alias = (id or "").lower()
        if not ALIAS_RE.match(alias):
            raise InvalidRef(
                f"webhook references name an alias (1-64 letters, digits or '-'), never a URL, not {id!r}"
            )
        return ConversationRef(channel=NAME, id=alias, kind="alias")

    def _url(self, alias: str, *, dry_run: bool) -> tuple[str | None, str]:
        """``(url, source)``; in a dry run the Keychain is not read and the source says so."""
        url = os.environ.get(alias_env(alias), "").strip()
        if url:
            return _checked_url(alias, url), "env"
        if _settings.keychain_available():
            service = _keychain_service("url", alias)
            if dry_run:
                return None, f"looked up when sending, in the Keychain ({service})"
            url = (_settings.keychain_get(service) or "").strip()
            if url:
                return _checked_url(alias, url), "keychain"
        return None, "missing"

    def _secret(self, alias: str, *, dry_run: bool) -> str | None:
        own = os.environ.get(secret_env(alias), "").strip()
        if own:
            return own
        shared = value(NAME, "secret", keychain=False)
        if shared:
            return shared
        if not dry_run and _settings.keychain_available():
            return (
                _settings.keychain_get(_keychain_service("secret", alias)).strip()
                or value(NAME, "secret")
                or None
            )
        return None

    def _header_name(self) -> str:
        name = value(NAME, "signature_header") or DEFAULT_SIGNATURE_HEADER
        if not HEADER_NAME_RE.match(name):
            raise ChannelError(
                f"signature_header {name!r} is not an HTTP header name", kind="validation"
            )
        return name

    def _timeout(self) -> float:
        if self.timeout is not None:
            return self.timeout
        raw = value(NAME, "timeout")
        try:
            seconds = float(raw) if raw else DEFAULT_TIMEOUT_S
        except ValueError:
            seconds = 0
        if not 0 < seconds <= 300:
            raise ChannelError(
                "the webhook timeout must be a number of seconds, above 0 and at most 300",
                kind="validation",
            )
        return seconds

    def send(
        self, ref: ConversationRef, draft: Draft, *, dry_run: bool = False
    ) -> SendResult:
        """POST the draft as JSON to the alias's URL."""
        alias = ref.id
        url, source = self._url(alias, dry_run=dry_run)
        if url is None and (source == "missing" or not dry_run):
            raise MissingRequirement(
                NAME,
                f"alias {alias!r} names no webhook URL",
                fix=f"set {alias_env(alias)} to the URL, or store it in the Keychain as {_keychain_service('url', alias)}",
                kind="validation",
            )
        header = self._header_name()
        timeout = self._timeout()
        secret = self._secret(alias, dry_run=dry_run)
        payload = {
            key: val
            for key, val in (
                ("text", draft.text),
                ("title", draft.title),
                ("priority", draft.priority),
            )
            if val
        }
        body = json.dumps(
            payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False
        ).encode("utf-8")
        plan: dict[str, Any] = {
            "action": "post",
            "alias": alias,
            "source": source,
            "host": urlsplit(url).hostname if url else "(not resolved yet)",
            "scheme": urlsplit(url).scheme.lower() if url else None,
            "signed": bool(secret),
            "title": draft.title,
            "priority": draft.priority,
            "text": draft.text,
        }
        if secret:
            plan["signature_header"] = header
        if dry_run:
            return SendResult(
                ok=True, channel=NAME, conversation=ref.encoded, dry_run=True, plan=plan
            )
        headers = {"Content-Type": "application/json; charset=utf-8"}
        if secret:
            headers[header] = sign(body, secret)
        response = self.http(
            "POST",
            url,
            headers=headers,
            body=body,
            timeout=timeout,
            follow_redirects=False,
        )
        host = plan["host"]
        if 300 <= response.status < 400:
            raise ChannelError(
                f"{host} answered {response.status}, a redirect; a webhook is never followed to another address, so the message was not delivered",
                kind="validation",
            )
        if response.status >= 400:
            raise classify(
                response.status,
                f"{host} refused the message ({response.status})",
                response.headers,
            )
        return SendResult(
            ok=True,
            channel=NAME,
            conversation=ref.encoded,
            account=Account(channel=NAME, id=host, acts_as="service"),
            plan=plan,
        )
