"""Alias references shared by the send-only channels that hide a URL behind a name (``webhook``, ``apprise``).

A reference names an alias, never the URL, because the URL is often a bearer secret. The URL
lives in ``$CORRESPOND_<CHANNEL>_URL_<ALIAS>`` or, on macOS, in the Keychain item
``correspond-<channel>-url-<alias>``. This module is the one place the alias spelling and that
two-step lookup are defined; each channel adds only what is its own (the checks on the URL, the
tags a channel reserves, where it looks next).

>>> parse_alias("webhook", "Job-Done")
'job-done'
>>> alias_env("webhook", "job-done")
'CORRESPOND_WEBHOOK_URL_JOB_DONE'
>>> keychain_service("webhook", "url", "job-done")
'correspond-webhook-url-job-done'
"""

from __future__ import annotations

import os
import re
from collections.abc import Callable, Collection
from dataclasses import dataclass

from correspond.errors import InvalidRef

__all__ = ["AliasLookup", "alias_env", "keychain_service", "lookup_url", "parse_alias"]

ALIAS_RE = re.compile(r"[a-z0-9-]{1,64}")


def parse_alias(channel: str, id: str, *, reserved: Collection[str] = ()) -> str:
    """``id`` as an alias: 1-64 of ``a-z``, ``0-9`` and ``-``, case folded, not one of ``reserved``.

    One spelling per alias, so each has exactly one environment variable and one Keychain item
    (``a-b`` and ``a_b`` would share ``..._A_B``).

    >>> parse_alias("apprise", "all", reserved={"all"})
    Traceback (most recent call last):
    ...
    correspond.errors.InvalidRef: 'all' is a match-everything tag of apprise, so it cannot be an alias
    """
    alias = (id or "").lower()
    if not ALIAS_RE.fullmatch(alias):
        raise InvalidRef(
            f"{channel} references name an alias (1-64 letters, digits or '-'), never a URL, not {id!r}"
        )
    if alias in reserved:
        raise InvalidRef(
            f"{alias!r} is a match-everything tag of {channel}, so it cannot be an alias"
        )
    return alias


def alias_env(channel: str, alias: str, *, kind: str = "url") -> str:
    """The environment variable holding one alias's ``kind`` (``url`` or ``secret``) for ``channel``."""
    return f"CORRESPOND_{channel.upper()}_{kind.upper()}_" + alias.upper().replace(
        "-", "_"
    )


def keychain_service(channel: str, kind: str, alias: str) -> str:
    """The macOS Keychain item holding one alias's ``kind`` for ``channel``."""
    return f"correspond-{channel}-{kind}-{alias}"


@dataclass(frozen=True)
class AliasLookup:
    """Where an alias's URL was found: ``source`` is ``env``, ``keychain``, ``missing``, or
    ``pending`` (a dry run that would look in the Keychain when sending, ``service`` names it)."""

    url: str | None
    source: str
    service: str = ""


def lookup_url(
    channel: str,
    alias: str,
    *,
    dry_run: bool,
    keychain_get: Callable[[str], str],
    has_keychain: Callable[[], bool],
    read_keychain_in_dry_run: bool = False,
) -> AliasLookup:
    """The alias's URL from the environment, else the Keychain. A dry run reads only the environment, unless ``read_keychain_in_dry_run`` (a channel whose plan must name the destination).

    The URL is returned as stored (stripped); checking it is the channel's own business.
    """
    url = os.environ.get(alias_env(channel, alias), "").strip()
    if url:
        return AliasLookup(url, "env")
    if not has_keychain():
        return AliasLookup(None, "missing")
    service = keychain_service(channel, "url", alias)
    if dry_run and not read_keychain_in_dry_run:
        return AliasLookup(None, "pending", service)
    url = (keychain_get(service) or "").strip()
    return AliasLookup(url, "keychain") if url else AliasLookup(None, "missing")
