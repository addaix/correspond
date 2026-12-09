"""``correspond auth email``: the one-time OAuth consent for an email account that logs in with XOAUTH2.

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
from correspond.errors import CorrespondError
from correspond.registry import value

__all__ = ["OPERATOR_COMMANDS", "auth_main", "store_secret", "usage"]

#: Commands the CLI has that are no tools (they open a browser or prompt): no agent surface offers them.
OPERATOR_COMMANDS = frozenset({"auth"})

#: The private file the refresh token falls back to, under the data root.
TOKEN_FILE = "email-oauth/refresh_token"


def usage() -> str:
    return (
        "usage: correspond auth email [--client CLIENT.json] [--user ADDRESS]\n"
        "Opens your browser for a one-time consent (loopback redirect, PKCE) and stores the\n"
        "refresh token; then set auth = xoauth2 under [email]. Prints only the token's length."
    )


def store_secret(
    service: str,
    secret: str,
    *,
    run: Callable[..., Any] = subprocess.run,
    data_dir: str | os.PathLike | None = None,
) -> str:
    """Keep ``secret``: in the Keychain when it takes it (and reads it back), else a 0600 file. Where, as words."""
    if _settings.keychain_set(service, secret, run=run) and (
        _settings.keychain_get(service, run=run) == secret
    ):
        return f"the Keychain item {service}"
    path = _settings.data_dir(data_dir) / TOKEN_FILE
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    path.parent.chmod(0o700)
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
    return f'{path} (load it with: export CORRESPOND_EMAIL_REFRESH_TOKEN="$(cat {path})")'


def auth_main(
    argv: list[str],
    *,
    callback: Callable[[str, str], Mapping[str, str]] | None = None,
    http: Callable[..., Any] = urllib_http,
    run: Callable[..., Any] = subprocess.run,
    data_dir: str | os.PathLike | None = None,
    out: Callable[[str], Any] = print,
) -> int:
    """Run ``auth email``; the exit status (0 stored, 2 usage or a refusal)."""
    args = list(argv)
    if args[:1] != ["email"] or any(a in ("-h", "--help") for a in args):
        out(usage())
        return 0 if args and args[-1] in ("-h", "--help") else 2
    options: dict[str, str] = {}
    rest = args[1:]
    while rest:
        flag = rest.pop(0)
        if flag not in ("--client", "--user") or not rest:
            out(usage())
            return 2
        options[flag[2:]] = rest.pop(0)
    try:
        client_path = options.get("client") or value(
            "email", "oauth_client", run=run, keychain=False
        )
        if not client_path:
            out(
                "no OAuth client: pass --client CLIENT.json or set oauth_client under [email]"
            )
            return 2
        user = (
            options.get("user") or value("email", "user", run=run, keychain=False) or ""
        )
        client = _oauth.OAuthClient.load(client_path)
        token = _oauth.consent(client, login_hint=user, callback=callback, http=http)
        where = store_secret(
            _settings.keychain_service("email", "refresh_token"),
            token,
            run=run,
            data_dir=data_dir,
        )
    except CorrespondError as error:
        out(f"auth failed: {error}")
        return 2
    out(f"stored a refresh token ({len(token)} characters) in {where}")
    out(
        'now set auth = "xoauth2" under [email] (and oauth_client, the client file\'s path)'
    )
    return 0
