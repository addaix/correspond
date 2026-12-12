"""Named audience policies: a caller's promise about who may read what it writes, enforced at send time.

``send(..., audience="owner-only")`` (``--audience owner-only`` on the command line) lets a
write through only to a conversation nobody but its owner can read; ``audience="not-public"``
lets it through to any conversation whose readers are known not to be the world (a private
repository, shared or not, an organisation's), and refuses a public one. The policy is judged
from the conversation's :class:`~correspond.model.Audience`, computed when the write is
made (and reused for :data:`CACHE_TTL_S` seconds), so a repository that was shared or made
public after a list was written is caught, and a lookup that fails resolves to public,
which no policy lets through (fail closed).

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
    if found.defaulted or found.scope == Scope.PUBLIC:
        return "the repository is public or its audience could not be looked up"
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
        return "its audience could not be looked up, so it is taken as public"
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


def audience_for(
    ref: ConversationRef,
    draft: Any,
    *,
    registry: Mapping[str, Any] | None,
    now=time.monotonic,
):
    """The conversation's audience, reused for :data:`CACHE_TTL_S` seconds; one that could not be looked up is never kept."""
    from correspond.ops import audience as compute

    key = (ref.encoded, id(registry))
    hit = _cache.get(key)
    if hit is not None and now() - hit[0] < CACHE_TTL_S:
        return hit[1]
    found = compute(ref, draft, registry=registry)
    if not found.defaulted:
        _cache[key] = (now(), found)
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
