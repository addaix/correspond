"""What a refusal from a Google API means: its per-minute quota, or a permission that is missing.

Google answers 403 to both, so the status alone reads a passing throttle as a broken
sign-in. The reason is in the error body, in one of two shapes (``errors[].reason``, and
``status`` with ``details[].reason``); :func:`refusal` reads either and says it in words of
its own. Google's own message is never repeated: it can name the project or the request.
"""

from __future__ import annotations

import re
import time
from collections.abc import Iterator, Mapping
from typing import Any

from correspond.channels._http import retry_after_seconds
from correspond.errors import ChannelError, CorrespondError
from correspond.model import parse_time

__all__ = ["RATE_WAIT_S", "refusal"]

#: The quotas are counted per minute.
RATE_WAIT_S = 60.0
#: A day's quota is not back within a wait anybody would sit through.
DAILY_WAIT_S = 24 * 3600.0
_RATE = {
    "ratelimitexceeded",
    "userratelimitexceeded",
    "resourceexhausted",
    "quotaexceeded",
}
_DAILY = {"dailylimitexceeded"}
_FILE = {"downloadquotaexceeded"}  # one file, downloaded too often by everybody
_PER_DAY = "per day"  # in the message: a daily quota comes under the same reason as a quota per minute
_RETRY_AFTER_RE = re.compile(r"retry after (\d{4}-\d\d-\d\dT[\d:.]+Z)", re.I)
_SCOPE = {"insufficientpermissions", "accesstokenscopeinsufficient"}
_DISABLED = {"accessnotconfigured", "servicedisabled"}


def _reasons(error: Any) -> Iterator[str]:
    """The reasons an error body gives, lower case without underscores, so both spellings are one."""
    if not isinstance(error, Mapping):
        return
    rows = [error.get("status")]
    for key in ("errors", "details"):
        items = error.get(key)
        rows += (
            [i.get("reason") for i in items if isinstance(i, Mapping)]
            if isinstance(items, list)
            else []
        )
    yield from (r.replace("_", "").lower() for r in rows if isinstance(r, str))


def _asked_wait(message: str, headers: Mapping[str, str] | None) -> float | None:
    """The seconds Google asks to wait: in ``Retry-After``, or as a time in its message, or ``None``."""
    found = _RETRY_AFTER_RE.search(message)
    if found and retry_after_seconds(headers) is None:
        try:
            until = parse_time(found[1])
        except CorrespondError:
            until = None
        return max(0.0, until.timestamp() - time.time()) if until else None
    return retry_after_seconds(headers)


def refusal(
    error: Any, *, api: str, scope: str, headers: Mapping[str, str] | None = None
) -> ChannelError | None:
    """The error behind Google's ``error`` object, or ``None`` when it gives no reason known here.

    The wait is what Google asks for (a ``Retry-After`` in ``headers``, a time in its message),
    else the quota's own period; a day's quota is never less than a day.

    >>> slow = refusal({"errors": [{"reason": "userRateLimitExceeded"}]}, api="Gmail", scope="gmail.readonly")
    >>> slow.kind, slow.retryable, slow.retry_after
    ('rate_limited', True, 60.0)
    >>> refusal({"details": [{"reason": "ACCESS_TOKEN_SCOPE_INSUFFICIENT"}]}, api="Gmail", scope="gmail.readonly").kind
    'permission'
    >>> refusal({"status": "PERMISSION_DENIED"}, api="Gmail", scope="gmail.readonly") is None
    True
    """
    reasons = set(_reasons(error))
    message = str(error.get("message")) if isinstance(error, Mapping) else ""
    asked = _asked_wait(message, headers)
    daily = reasons & _RATE and _PER_DAY in message.lower()
    if reasons & _FILE:
        return ChannelError(
            f"{api} lets nobody download this file for now (its download quota is used up): try again tomorrow",
            kind="rate_limited",
            retryable=True,
            retry_after=max(asked or 0.0, DAILY_WAIT_S),
        )
    if daily or reasons & _DAILY:
        return ChannelError(
            f"{api}'s quota is used up: try again tomorrow",
            kind="rate_limited",
            retryable=True,
            retry_after=max(asked or 0.0, DAILY_WAIT_S),
        )
    if reasons & _RATE:
        wait = RATE_WAIT_S if asked is None else asked
        return ChannelError(
            f"{api} is rate-limiting this account: try again "
            + ("in a minute" if wait <= RATE_WAIT_S else f"in {wait / 60:.0f} minutes"),
            kind="rate_limited",
            retryable=True,
            retry_after=wait,
        )
    if reasons & _SCOPE:
        return ChannelError(
            f"the consent does not cover the {scope} scope: give it again, with every box ticked",
            kind="permission",
        )
    if reasons & _DISABLED:
        return ChannelError(
            f"the {api} API is not enabled in the Google Cloud project of these credentials",
            kind="permission",
        )
    return None
