"""Webhook: POST a draft as JSON to an operator-configured URL, optionally HMAC-signed (send only).

References: ``webhook:<alias>``, an alias being 1-64 of ``a-z``, ``0-9`` and ``-`` (case is
folded). A reference never holds the URL, because a webhook URL is often a bearer secret
(a path token). The alias is resolved, in this order:

1. ``$CORRESPOND_WEBHOOK_URL_<ALIAS>`` (upper case, ``-`` as ``_``);
2. on macOS, the Keychain item ``correspond-webhook-url-<alias>``.

A dry run reads the URL, from the environment or the Keychain, only to name its host in the plan
(an approver needs the destination); the signing secret is looked up when sending, and the plan
says so. The URL must be ``http`` or ``https`` with a host and no embedded credentials; any
other scheme is refused, and a redirect is never followed (the answer is a 3xx, so the message
is reported ``unconfirmed``: the receiver may have accepted it, and it is not re-posted somewhere else). A URL is kept out of every plan and
error message: they name the host at most.

The body is one JSON object, ``{"text": ..., "title": ..., "priority": ...}`` (a key whose
value is unset is left out), sent as ASCII JSON (non-ASCII text as ``\\uXXXX`` escapes) with sorted
keys and no extra whitespace. When a
secret is configured (``$CORRESPOND_WEBHOOK_SECRET_<ALIAS>``, else ``$CORRESPOND_WEBHOOK_SECRET``,
else the Keychain item ``correspond-webhook-secret-<alias>``, else the shared one) the exact body bytes are signed with HMAC-SHA256 and the header named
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
from correspond.channels import _alias
from correspond.channels._http import DEFAULT_TIMEOUT_S, classify, urllib_http
from correspond.errors import ChannelError, MissingRequirement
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
#: An HTTP header field name (RFC 9110 ``token``).
HEADER_NAME_RE = re.compile(r"[A-Za-z0-9!#$%&'*+.^_`|~-]{1,64}")
#: Headers the webhook sets itself: a signature header may not overwrite them.
RESERVED_HEADERS = frozenset(
    {
        "content-type",
        "content-length",
        "host",
        "user-agent",
        "transfer-encoding",
        "connection",
    }
)
DEFAULT_SIGNATURE_HEADER = "X-Signature"
SCHEMES = ("http", "https")
MAX_TIMEOUT_S = 300
#: How much of a receiver's answer is read: the status is all the channel needs.
MAX_RESPONSE_BYTES = 4096


def alias_env(alias: str) -> str:
    """The environment variable holding one alias's URL.

    >>> alias_env("job-done")
    'CORRESPOND_WEBHOOK_URL_JOB_DONE'
    """
    return _alias.alias_env(NAME, alias)


def secret_env(alias: str) -> str:
    """The environment variable holding one alias's own signing secret.

    >>> secret_env("job-done")
    'CORRESPOND_WEBHOOK_SECRET_JOB_DONE'
    """
    return _alias.alias_env(NAME, alias, kind="secret")


def _keychain_service(kind: str, alias: str) -> str:
    return _alias.keychain_service(NAME, kind, alias)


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
        parts.port  # noqa: B018 -- raises ValueError for a port that is not a number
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


def _bounded(seconds: float) -> float:
    """``seconds`` when it is above 0 and at most :data:`MAX_TIMEOUT_S`, else a validation error."""
    if not 0 < seconds <= MAX_TIMEOUT_S:
        raise ChannelError(
            f"the webhook timeout must be a number of seconds, above 0 and at most {MAX_TIMEOUT_S}",
            kind="validation",
        )
    return float(seconds)


class Webhook:
    """A JSON webhook behind an alias: send only."""

    name = NAME

    def __init__(
        self,
        *,
        http: Callable[..., Any] = urllib_http,
        timeout: float | None = None,
        keychain: Callable[[str], str] | None = None,
        keychain_available: Callable[[], bool] | None = None,
    ):
        self.http = http
        self.timeout = None if timeout is None else _bounded(timeout)
        # Resolved when used, so the settings module stays the one place a Keychain
        # lookup is made (and can be replaced).
        self._keychain = keychain
        self._keychain_available = keychain_available

    def _keychain_get(self, service: str) -> str:
        return ((self._keychain or _settings.keychain_get)(service) or "").strip()

    def _has_keychain(self) -> bool:
        return (self._keychain_available or _settings.keychain_available)()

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
                "http and https only; a redirect is never followed and the send is unconfirmed (the receiver may have accepted it)",
                "signed with HMAC-SHA256 (sha256=<hex> in the signature_header, default X-Signature) when a secret is set",
                "audience is public and incomplete: who reads depends on the receiver, which correspond does not ask",
                "a dry run reads the URL (environment or Keychain) to name its host in the plan and in the audience evidence, never the signing secret",
            ),
        )

    def audience(self, ref: ConversationRef, *, draft: Draft | None = None) -> Audience:
        """Public and incomplete: a webhook reaches whatever its receiver does, and nothing here can tell what."""
        try:  # the destination host, when the URL can be read: what a before_send check weighs
            url, _ = self._url(ref.id, dry_run=True)
        except ChannelError:
            url = None
        host = (urlsplit(url).hostname if url else None) or None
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
                f"alias {ref.id!r} names a webhook"
                + (f" that posts to {host}" if host else "")
                + "; the receiver was not asked",
                "a webhook can end in one log file or in a public channel, so this is treated as public",
            ),
        )

    def parse_ref(self, id: str) -> ConversationRef:
        """An alias: 1-64 of ``a-z``, ``0-9`` and ``-``, case folded; never a URL."""
        alias = _alias.parse_alias(NAME, id)
        return ConversationRef(channel=NAME, id=alias, kind="alias")

    def _url(self, alias: str, *, dry_run: bool) -> tuple[str | None, str]:
        """``(url, source)``; a dry run reads a Keychain URL too, so the plan names its host (the signing secret is not read)."""
        found = _alias.lookup_url(
            NAME,
            alias,
            dry_run=dry_run,
            keychain_get=self._keychain_get,
            has_keychain=self._has_keychain,
            read_keychain_in_dry_run=True,  # the plan names the host: the approver needs the destination
        )
        if found.url:
            return _checked_url(alias, found.url), found.source
        return None, "missing"

    def _secret(self, alias: str, *, dry_run: bool) -> tuple[str | None, bool]:
        """``(secret, may_be_in_keychain)``: the first of the alias's env, the shared env, the alias's Keychain item, the shared Keychain item.

        A dry run skips the Keychain, so the second part says a send might still sign.
        """
        for found in (
            os.environ.get(secret_env(alias), "").strip(),
            value(NAME, "secret", keychain=False),
        ):
            if found:
                return found, False
        if not self._has_keychain():
            return None, False
        if dry_run:
            return None, True
        return (
            self._keychain_get(_keychain_service("secret", alias))
            or self._keychain_get(_settings.keychain_service(NAME, "secret"))
            or None
        ), False

    def _header_name(self) -> str:
        name = value(NAME, "signature_header") or DEFAULT_SIGNATURE_HEADER
        if not HEADER_NAME_RE.fullmatch(name) or name.lower() in RESERVED_HEADERS:
            raise ChannelError(
                f"signature_header {name!r} is not usable: it must be an HTTP header name the webhook does not set itself",
                kind="validation",
            )
        return name

    def _timeout(self) -> float:
        if self.timeout is not None:
            return self.timeout
        raw = value(NAME, "timeout")
        try:
            return _bounded(float(raw) if raw else DEFAULT_TIMEOUT_S)
        except ValueError:
            return _bounded(0)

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
        secret, maybe_signed = self._secret(alias, dry_run=dry_run)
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
            payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True
        ).encode("ascii")
        plan: dict[str, Any] = {
            "action": "post",
            "alias": alias,
            "source": source,
            "host": urlsplit(url).hostname if url else "(not resolved yet)",
            "scheme": urlsplit(url).scheme.lower() if url else None,
            "signed": "looked up when sending, in the Keychain"
            if maybe_signed
            else bool(secret),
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
            max_body=MAX_RESPONSE_BYTES,
        )
        host = plan["host"]
        if 300 <= response.status < 400:
            raise ChannelError(
                f"{host} answered {response.status}, a redirect; a webhook is never followed to another address, so it may have been accepted: ask the receiver before sending again",
                kind="unconfirmed",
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
