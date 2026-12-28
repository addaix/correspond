"""``correspond auth <channel>``: the one-time OAuth consent of a channel that logs in with OAuth (email, gmail, gdrive, gforms).

An operator command, never a tool: it opens a browser, so no agent surface (MCP, the skill)
offers it. The mechanism is :mod:`correspond.channels._oauth`; this module only reads the
settings, runs it and stores the refresh token: in the macOS Keychain (the item
``correspond-email-refresh_token``), else in a private file under the data root that
``$CORRESPOND_EMAIL_REFRESH_TOKEN`` can be loaded from. The token is never printed, only
its length.

>>> usage().splitlines()[0]
'usage: correspond auth email [--client CLIENT.json] [--user ADDRESS]'
"""

from __future__ import annotations

import contextlib
import os
import tempfile
import subprocess
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from correspond import settings as _settings
from correspond.channels import _oauth
from correspond.channels._http import urllib_http
from correspond.channels.gdrive import READONLY_SCOPE as DRIVE_READONLY_SCOPE
from correspond.channels.gforms import SCOPES
from correspond.channels.gmail import READONLY_SCOPE as GMAIL_READONLY_SCOPE
from correspond.errors import CorrespondError
from correspond.registry import accounts, info, value
from correspond.stores import private_kind_dir

__all__ = ["AUTH_COMMANDS", "OPERATOR_COMMANDS", "auth_main", "store_secret", "usage"]

#: The commands :func:`auth_main` runs: they open a browser or prompt.
AUTH_COMMANDS = frozenset({"auth"})
#: Commands the CLI has that are no tools: no agent surface offers them. Besides
#: :data:`AUTH_COMMANDS`, those of :data:`correspond.tools.OPERATOR_TOOLS`: ``release`` (sends
#: a held write) and ``rewrite-copies`` (rewrites stored copies).
OPERATOR_COMMANDS = AUTH_COMMANDS | frozenset({"release", "rewrite-copies"})

#: The private file the refresh token falls back to, under the data root (``email``'s; a channel's is ``<channel>-oauth/refresh_token``).
TOKEN_FILE = "email-oauth/refresh_token"
#: What each channel's consent asks for: the scopes, whether the login is hinted with a user, and what to do after the token is stored.
CONSENT = {
    "email": (
        _oauth.GMAIL_SCOPE,
        True,
        'now set auth = "xoauth2" under [email] (and oauth_client, the client file\'s path)',
    ),
    "gforms": (
        " ".join(SCOPES),
        False,
        "now set oauth_client under [gforms] (the client file's path)",
    ),
    "gmail": (
        GMAIL_READONLY_SCOPE,
        True,
        "now set oauth_client (the client file's path) under the channel or account",
    ),
    "gdrive": (
        DRIVE_READONLY_SCOPE,
        True,
        'now set auth = "oauth" and oauth_client (the client file\'s path) under the channel or account',
    ),
}


#: The channels whose consent can be for an account.
ACCOUNT_CHANNELS = frozenset({"gmail", "gdrive"})


def usage() -> str:
    return (
        "usage: correspond auth email [--client CLIENT.json] [--user ADDRESS]\n"
        "       correspond auth gforms [--client CLIENT.json]\n"
        "       correspond auth gmail|gdrive [--account NAME] [--client CLIENT.json] [--user ADDRESS]\n"
        "Opens your browser for a one-time consent (loopback redirect, PKCE) and stores the\n"
        "refresh token; then set auth = xoauth2 under [email] (gforms: set oauth_client under [gforms]).\n"
        "gmail and gdrive ask for read-only access; --account is an [accounts.NAME] of the config, one per mailbox.\n"
        "Prints only the token's length."
    )


def store_secret(
    service: str,
    secret: str,
    *,
    run: Callable[..., Any] = subprocess.run,
    data_dir: str | os.PathLike | None = None,
    token_file: str = TOKEN_FILE,
    env: str = "CORRESPOND_EMAIL_REFRESH_TOKEN",
) -> str:
    """Keep ``secret``: in the Keychain when it takes it (and reads it back), else a 0600 file. Where, as words."""
    if _settings.keychain_set(service, secret, run=run) and (
        _settings.keychain_get(service, run=run) == secret
    ):
        return f"the Keychain item {service}"
    path = _settings.data_dir(data_dir) / token_file
    private_kind_dir(path.parent)
    path.parent.chmod(0o700)  # fails for another user's folder: no place for a secret
    fd, temporary = tempfile.mkstemp(
        dir=path.parent, prefix=f"{path.name}.", suffix=".tmp"
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(secret)
        os.replace(temporary, path)  # a crash mid-write never leaves an empty token file
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(temporary)
        raise
    os.chmod(path, 0o600)
    return f'{path} (load it with: export {env}="$(cat {path})")'


def auth_main(
    argv: list[str],
    *,
    callback: Callable[[str, str], Mapping[str, str]] | None = None,
    http: Callable[..., Any] = urllib_http,
    run: Callable[..., Any] = subprocess.run,
    data_dir: str | os.PathLike | None = None,
    out: Callable[[str], Any] = print,
) -> int:
    """Run ``auth <channel>`` for a channel of :data:`CONSENT`; the exit status (0 stored, 2 usage or a refusal)."""
    args = list(argv)
    channel = args[0] if args else ""
    if channel not in CONSENT or any(a in ("-h", "--help") for a in args):
        out(usage())
        return 0 if args and args[-1] in ("-h", "--help") else 2
    scope, hinted, after = CONSENT[channel]
    flags = ("--client", "--user") if hinted else ("--client",)
    if channel in ACCOUNT_CHANNELS:
        flags += ("--account",)
    options: dict[str, str] = {}
    rest = args[1:]
    while rest:
        flag = rest.pop(0)
        if flag not in flags or not rest:
            out(usage())
            return 2
        options[flag[2:]] = rest.pop(0)
    try:
        base, channel = channel, options.get("account") or channel
        if channel != base and accounts().get(channel) != base:
            out(
                f'no account {channel!r} of {base}: add [accounts.{channel}] with channel = "{base}" to the config first'
            )
            return 2
        client_path = options.get("client") or value(
            channel, "oauth_client", run=run, keychain=False
        )
        if not client_path:
            out(
                f"no OAuth client: pass --client CLIENT.json or set oauth_client under [{channel}]"
            )
            return 2
        user = (
            options.get("user") or value(channel, "user", run=run, keychain=False) or ""
            if hinted
            else ""
        )
        client = _oauth.OAuthClient.load(client_path)
        token = _oauth.consent(
            client, scope=scope, login_hint=user, callback=callback, http=http
        )
        where = store_secret(
            _settings.keychain_service(channel, "refresh_token"),
            token,
            run=run,
            data_dir=data_dir,
            token_file=f"{channel}-oauth/refresh_token",
            env=info(channel).setting("refresh_token").env,
        )
    except CorrespondError as error:
        out(f"auth failed: {error}")
        return 2
    out(f"stored a refresh token ({len(token)} characters) in {where}")
    out(after)
    return 0
