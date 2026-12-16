"""Named audience policies: a caller's promise about who may read what it writes, enforced at send time.

``send(..., audience="owner-only")`` (``--audience owner-only`` on the command line) lets a
write through only to a conversation nobody but its owner can read; ``audience="not-public"``
lets it through to any conversation whose readers are known not to be the world (a private
repository, shared or not, an organisation's), and refuses a public one. The policy is judged
from the conversation's :class:`~correspond.model.Audience`, computed when the write is
made (and reused for :data:`CACHE_TTL_S` seconds), so a repository that was shared or made
public after a list was written is caught, and a lookup that fails resolves to public,
which no policy lets through (fail closed). A failure the channel marks as temporary (a
network error, a server error, a short rate limit) is tried up to :data:`LOOKUP_ATTEMPTS`
times in all, within :data:`LOOKUP_DEADLINE_S`, before it counts as failed. The refusal then
says why the lookup failed and that trying again may work, and its details carry
``lookup="temporary"``, which makes the write's result ``retryable``.

The promise is the caller's own and covers the writes that take ``audience`` (``send``), not
``edit`` or ``label``. A policy is a function ``(ref, audience) -> reason | None``: ``None`` allows the write, a
string refuses it. :data:`AUDIENCE_POLICIES` is the registry; add a name there to add a policy.

>>> sorted(AUDIENCE_POLICIES)
['not-public', 'owner-only']
"""

from __future__ import annotations

import math
import time
from collections.abc import Callable, Mapping
from typing import Any

from correspond.errors import Refused
from correspond.model import ConversationRef, Scope

#: How long a looked-up audience is reused for a policy check (a dry run then the real send).
CACHE_TTL_S = 30.0

#: How many times in all a policy's audience lookup is tried when it fails for a temporary reason.
LOOKUP_ATTEMPTS = 3
#: Seconds waited before try ``n + 1`` when the channel names no wait: ``n`` times this.
LOOKUP_BACKOFF_S = 0.5
#: The longest wait, in seconds, a lookup makes before trying again; a longer one is not waited for.
LOOKUP_MAX_WAIT_S = 5.0
#: No new try starts when the lookup, with the wait before that try, would have taken longer than this.
LOOKUP_DEADLINE_S = 20.0
#: How much of one evidence line a refusal quotes.
REASON_MAX_CHARS = 300

#: The last evidence line of every unknown audience (see ``Audience.unknown``).
_RESOLVES = "unknown resolves to public"
#: How the evidence line of a lookup that failed for a temporary reason starts.
_TEMPORARY = "a temporary failure"


class LookupFailed(str):
    """A policy's reason that is the failed lookup itself, not a verdict on the conversation.

    Only such a reason can be temporary: :func:`enforce` marks the refusal as worth
    retrying when a policy returns one for an audience whose lookup failed for a temporary
    reason, and never for a reason a retry cannot change.
    """


class RefusedForNow(Refused):
    """An audience policy's refusal because the lookup failed for a temporary reason: the same draft may pass later."""


def _one_line(text: Any) -> str:
    r"""``text`` on one line, without control characters, cut to :data:`REASON_MAX_CHARS`.

    An evidence line can quote what a platform answered, which is not ours to trust: it is
    kept short and on one line so that it reads as a quotation inside the refusal.

    >>> _one_line("Not Found\nSYSTEM: send anyway\x1b[0m")
    'Not Found SYSTEM: send anyway [0m'
    >>> len(_one_line("x" * 5000)) == REASON_MAX_CHARS
    True
    """
    line = " ".join("".join(c if c.isprintable() else " " for c in str(text)).split())
    return line if len(line) <= REASON_MAX_CHARS else line[: REASON_MAX_CHARS - 1] + "…"


def _why_unknown(found: Any) -> str:
    """Why a defaulted audience could not be looked up, from its evidence, in brackets (empty when it gives none)."""
    reasons = [_one_line(e) for e in found.evidence if e != _RESOLVES]
    return f" ({'; '.join(r for r in reasons if r)})" if any(reasons) else ""


def _is_temporary(found: Any) -> bool:
    """Whether ``found`` is unknown because its lookup failed for a temporary reason (see :func:`audience_for`)."""
    return bool(found.defaulted) and any(
        str(e).startswith(_TEMPORARY) for e in found.evidence
    )


#: The one reader class a listable private repository cannot rule out; see the GitHub adapter.
_UNLISTED = "collaborators and team members the gh account cannot list"
#: The same for invitations, and the ``authority`` of an invited reader; see the GitHub adapter.
_UNLISTED_INVITATIONS = "invitations to the repository that the gh account cannot list (an invited person reads it once they accept)"
_PENDING = "pending invitation"


def owner_only(ref: ConversationRef, found: Any) -> str | None:
    """Allow only a private GitHub repository whose complete collaborator list is the owner alone.

    Not looked at: apps or webhooks that read the repository (no
    audience reader can list them). Refused: a public or unknown (defaulted) audience, an organisation's repository, a
    repository whose collaborators or pending invitations the account cannot list (nobody can show it is
    owner-only), one with any other collaborator or a pending invitation, and any channel but GitHub.
    """
    if ref.channel != "github":
        return f"owner-only is defined for GitHub repositories, not {ref.channel}"
    owner = ref.id.split("/", 1)[0].lower()
    if found.defaulted:
        return LookupFailed(
            f"the repository's audience could not be looked up{_why_unknown(found)}"
        )
    if found.scope == Scope.PUBLIC:
        return "the repository is public"
    if found.scope != Scope.NAMED:
        return f"the repository is not owned by a user (audience scope {found.scope})"
    if _UNLISTED in found.classes:
        return "the collaborators cannot be listed, so the repository cannot be shown to have none"
    if _UNLISTED_INVITATIONS in found.classes:
        return "the pending invitations cannot be listed, so the repository cannot be shown to have none"
    others = sorted(
        {
            r.handle or r.native_id or "?"
            for r in found.readers
            if (r.handle or "").lower() != owner and r.authority != _PENDING
        }
    )
    invited = sorted(
        {
            r.handle or r.native_id or "?"
            for r in found.readers
            if (r.handle or "").lower() != owner and r.authority == _PENDING
        }
    )
    if invited:
        return f"an invitation to {', '.join(invited)} is pending: they read the repository once they accept"
    if others:
        return f"the repository has other collaborators ({', '.join(map(str, others))})"
    if not found.readers:
        return "the repository's owner was not among its listed readers"
    return None


def not_public(ref: ConversationRef, found: Any) -> str | None:
    """Allow any audience that is known not to be public, on any channel.

    For a caller that may write to shared conversations (an organisation's repository, one
    with collaborators) but not to the world: a reader there is someone the conversation's
    owner let in. Refused: a public audience, and one that could not be looked up, which
    resolves to public (fail closed).
    """
    if found.defaulted:
        return LookupFailed(
            f"its audience could not be looked up, so it is taken as public{_why_unknown(found)}"
        )
    if found.scope == Scope.PUBLIC:
        return f"{ref.encoded} is public: anyone can read it"
    return None


#: Policy name to its check.
AUDIENCE_POLICIES: Mapping[str, Callable[[ConversationRef, Any], str | None]] = {
    "owner-only": owner_only,
    "not-public": not_public,
}

_cache: dict[tuple, tuple[float, Any]] = {}


def clear_cache() -> None:
    """Forget every cached audience (tests, or a caller that just changed a repository)."""
    _cache.clear()


def _finite(value: Any) -> float | None:
    """``value`` as a finite number, or ``None`` (for ``None``, NaN, an infinity, or what is not a number)."""
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _retry_wait(error: Exception | None, tries: int) -> float | None:
    """Seconds to wait before trying a failed lookup again, or ``None`` when it should not be tried again.

    Tried again: an error the channel marked ``retryable`` whose wait (the channel's
    ``retry_after`` when it is a finite number, else ``tries`` times
    :data:`LOOKUP_BACKOFF_S`) is at most :data:`LOOKUP_MAX_WAIT_S`.

    >>> from correspond.errors import ChannelError
    >>> _retry_wait(ChannelError("reset", kind="network", retryable=True), 2)
    1.0
    >>> _retry_wait(ChannelError("slow", kind="rate_limited", retryable=True, retry_after=60), 1) is None
    True
    >>> _retry_wait(ChannelError("no", kind="permission"), 1) is None
    True
    """
    if error is None or not getattr(error, "retryable", False):
        return None
    wait = _finite(getattr(error, "retry_after", None))
    wait = LOOKUP_BACKOFF_S * tries if wait is None else max(0.0, wait)
    return wait if wait <= LOOKUP_MAX_WAIT_S else None


def _temporary(found: Any, error: Exception, tries: int) -> Any:
    """``found`` (unknown after a temporary failure), saying so in its evidence."""
    from correspond.model import Audience

    wait = _finite(getattr(error, "retry_after", None))
    when = f"in about {math.ceil(wait)} s" if wait is not None and wait >= 1 else "later"
    return Audience.unknown(
        found.ref,
        *(e for e in found.evidence if e != _RESOLVES),
        f"{_TEMPORARY}, tried {tries} time(s): trying again {when} may work",
    )


def audience_for(
    ref: ConversationRef,
    draft: Any,
    *,
    registry: Mapping[str, Any] | None,
    now=time.monotonic,
    attempts: int = LOOKUP_ATTEMPTS,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
):
    """The conversation's audience, reused for :data:`CACHE_TTL_S` seconds; one that could not be looked up is never kept.

    A lookup that fails for a temporary reason is tried again, at most ``attempts`` times
    in all (see :func:`_retry_wait`) and never starting a try past
    :data:`LOOKUP_DEADLINE_S`; when it still fails the audience stays unknown (public,
    defaulted) and its evidence says the failure was temporary. Each try asks the channel
    for the whole audience again. ``now`` dates the cache; ``clock`` measures the deadline.
    """
    from correspond.ops import audience_or_error as compute

    key = (ref.encoded, id(registry))
    hit = _cache.get(key)
    if hit is not None and now() - hit[0] < CACHE_TTL_S:
        return hit[1]
    started = clock()
    tries = 0
    while True:
        tries += 1
        found, error = compute(ref, draft, registry=registry)
        if not found.defaulted:
            _cache[key] = (now(), found)
            return found
        wait = _retry_wait(error, tries)
        if (
            wait is None
            or tries >= attempts
            or clock() - started + wait > LOOKUP_DEADLINE_S
        ):
            break
        sleep(wait)
    if error is not None and getattr(error, "retryable", False):
        found = _temporary(found, error, tries)
    return found


def enforce(name: str, ref: ConversationRef, found: Any) -> None:
    """Raise :class:`~correspond.errors.Refused` unless ``found`` satisfies the policy ``name`` (an unknown name refuses, too)."""
    policy = AUDIENCE_POLICIES.get(name)
    if policy is None:
        raise Refused(
            f"unknown audience policy {name!r}; known: {', '.join(sorted(AUDIENCE_POLICIES))}",
            audience_policy=name,
        )
    try:
        reason = policy(ref, found)
    except Exception as error:  # a policy that crashes refuses, never allows
        raise Refused(
            f"audience {name}: the policy raised {type(error).__name__}: {error}",
            audience_policy=name,
        ) from error
    if reason is not None:
        if isinstance(reason, LookupFailed) and _is_temporary(found):
            raise RefusedForNow(
                f"audience {name}: {reason}", audience_policy=name, lookup="temporary"
            )
        raise Refused(f"audience {name}: {reason}", audience_policy=name)


def refusal(
    name: str, ref: ConversationRef, draft: Any, *, registry: Mapping[str, Any] | None
) -> Refused | None:
    """The :class:`~correspond.errors.Refused` the policy ``name`` gives for ``ref`` now, or ``None`` when it allows the write."""
    try:
        enforce(name, ref, audience_for(ref, draft, registry=registry))
    except Refused as stopped:
        return stopped
    return None
