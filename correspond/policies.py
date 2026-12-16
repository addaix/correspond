"""Named audience policies: a caller's promise about who may read what it writes, enforced at send time.

``send(..., audience="owner-only")`` (``--audience owner-only`` on the command line) lets a
write through only to a conversation nobody but its owner can read; ``audience="not-public"``
lets it through to any conversation whose readers are known not to be the world (a private
repository, shared or not, an organisation's), and refuses a public one. The policy is judged
from the conversation's :class:`~correspond.model.Audience`, computed when the write is
made (and reused for :data:`CACHE_TTL_S` seconds), so a repository that was shared or made
public after a list was written is caught, and a lookup that fails resolves to public,
which no policy lets through (fail closed). A failure the channel marks as temporary (a
network error, a server error, a short rate limit) is tried again, up to
:data:`LOOKUP_ATTEMPTS` times, before it counts as failed, and the refusal then says why
the lookup failed and that trying again later may work.

The promise is the caller's own and covers the writes that take ``audience`` (``send``), not
``edit`` or ``label``. A policy is a function ``(ref, audience) -> reason | None``: ``None`` allows the write, a
string refuses it. :data:`AUDIENCE_POLICIES` is the registry; add a name there to add a policy.

>>> sorted(AUDIENCE_POLICIES)
['not-public', 'owner-only']
"""

from __future__ import annotations

import time
from collections.abc import Callable, Mapping
from typing import Any

from correspond.errors import Refused
from correspond.model import ConversationRef, Scope

#: How long a looked-up audience is reused for a policy check (a dry run then the real send).
CACHE_TTL_S = 30.0

#: How many times a policy's audience lookup is tried when it fails for a temporary reason.
LOOKUP_ATTEMPTS = 3
#: Seconds waited before try ``n + 1`` when the channel names no wait: ``n`` times this.
LOOKUP_BACKOFF_S = 0.5
#: The longest wait, in seconds, a lookup makes before trying again; a longer one is not waited for.
LOOKUP_MAX_WAIT_S = 5.0

#: The last evidence line of every unknown audience (see ``Audience.unknown``).
_RESOLVES = "unknown resolves to public"


def _why_unknown(found: Any) -> str:
    """Why a defaulted audience could not be looked up, from its evidence, in brackets (empty when it gives none)."""
    reasons = [str(e) for e in found.evidence if e != _RESOLVES]
    return f" ({'; '.join(reasons)})" if reasons else ""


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
        return f"the repository's audience could not be looked up{_why_unknown(found)}"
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
        return f"its audience could not be looked up, so it is taken as public{_why_unknown(found)}"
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


def _retry_wait(error: Exception | None, tries: int) -> float | None:
    """Seconds to wait before trying a failed lookup again, or ``None`` when it should not be tried again.

    Tried again: an error the channel marked ``retryable`` whose wait (the channel's
    ``retry_after``, else ``tries`` times :data:`LOOKUP_BACKOFF_S`) is at most
    :data:`LOOKUP_MAX_WAIT_S`.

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
    wait = getattr(error, "retry_after", None)
    wait = LOOKUP_BACKOFF_S * tries if wait is None else max(0.0, float(wait))
    return wait if wait <= LOOKUP_MAX_WAIT_S else None


def _temporary(found: Any, error: Exception, tries: int) -> Any:
    """``found`` (unknown after a temporary failure), saying so in its evidence."""
    from correspond.model import Audience

    wait = getattr(error, "retry_after", None)
    when = f"in about {round(wait)} s" if wait else "later"
    return Audience.unknown(
        found.ref,
        *(e for e in found.evidence if e != _RESOLVES),
        f"a temporary failure, tried {tries} time(s): nothing was sent, and trying again {when} may work",
    )


def audience_for(
    ref: ConversationRef,
    draft: Any,
    *,
    registry: Mapping[str, Any] | None,
    now=time.monotonic,
    attempts: int = LOOKUP_ATTEMPTS,
    sleep: Callable[[float], None] = time.sleep,
):
    """The conversation's audience, reused for :data:`CACHE_TTL_S` seconds; one that could not be looked up is never kept.

    A lookup that fails for a temporary reason is tried again, at most ``attempts`` times
    in all (see :func:`_retry_wait`); when it still fails the audience stays unknown
    (public, defaulted) and its evidence says the failure was temporary.
    """
    from correspond.ops import audience_or_error as compute

    key = (ref.encoded, id(registry))
    hit = _cache.get(key)
    if hit is not None and now() - hit[0] < CACHE_TTL_S:
        return hit[1]
    tries = 0
    while True:
        tries += 1
        found, error = compute(ref, draft, registry=registry)
        wait = _retry_wait(error, tries) if found.defaulted else None
        if wait is None or tries >= attempts:
            break
        sleep(wait)
    if not found.defaulted:
        _cache[key] = (now(), found)
    elif error is not None and getattr(error, "retryable", False):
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
