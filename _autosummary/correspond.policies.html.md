# correspond.policies

Named audience policies: a caller’s promise about who may read what it writes, enforced at send time.

`send(..., audience="owner-only")` (`--audience owner-only` on the command line) lets a
write through only to a conversation nobody but its owner can read; `audience="not-public"`
lets it through to any conversation whose readers are known not to be the world (a private
repository, shared or not, an organisation’s), and refuses a public one. The policy is judged
from the conversation’s [`Audience`](correspond.model.html.md#correspond.model.Audience), computed when the write is
made (and reused for [`CACHE_TTL_S`](#correspond.policies.CACHE_TTL_S) seconds), so a repository that was shared or made
public after a list was written is caught, and a lookup that fails resolves to public,
which no policy lets through (fail closed).

The promise is the caller’s own and covers the writes that take `audience` (`send`), not
`edit` or `label`. A policy is a function `(ref, audience) -> reason | None`: `None` allows the write, a
string refuses it. [`AUDIENCE_POLICIES`](#correspond.policies.AUDIENCE_POLICIES) is the registry; add a name there to add a policy.

```pycon
>>> sorted(AUDIENCE_POLICIES)
['not-public', 'owner-only']
```

### Module Attributes

| [`CACHE_TTL_S`](#correspond.policies.CACHE_TTL_S)       | How long a looked-up audience is reused for a policy check (a dry run then the real send).   |
|--------------------------------------------------------------------|----------------------------------------------------------------------------------------------|
| [`AUDIENCE_POLICIES`](#correspond.policies.AUDIENCE_POLICIES) | Policy name to its check.                                                                    |

### Functions

| [`audience_for`](#correspond.policies.audience_for)(ref, draft, \*, registry[, now])   | The conversation's audience, reused for [`CACHE_TTL_S`](#correspond.policies.CACHE_TTL_S) seconds; one that could not be looked up is never kept.        |
|--------------------------------------------------------------------------------------------------|---------------------------------------------------------------------------------------------------------------------------------------------------------------------|
| [`clear_cache`](#correspond.policies.clear_cache)()                                   | Forget every cached audience (tests, or a caller that just changed a repository).                                                                                   |
| [`enforce`](#correspond.policies.enforce)(name, ref, found)                       | Raise [`Refused`](correspond.errors.html.md#correspond.errors.Refused) unless `found` satisfies the policy `name` (an unknown name refuses, too). |
| [`not_public`](#correspond.policies.not_public)(ref, found)                          | Allow any audience that is known not to be public, on any channel.                                                                                                  |
| [`owner_only`](#correspond.policies.owner_only)(ref, found)                          | Allow only a private GitHub repository whose complete collaborator list is the owner alone.                                                                         |
| [`refusal`](#correspond.policies.refusal)(name, ref, draft, \*, registry)         | The [`Refused`](correspond.errors.html.md#correspond.errors.Refused) the policy `name` gives for `ref` now, or `None` when it allows the write.   |

### correspond.policies.AUDIENCE_POLICIES *: [Mapping](https://docs.python.org/3/library/collections.abc.html#collections.abc.Mapping)[[str](https://docs.python.org/3/builtins/stdtypes.html#str), [Callable](https://docs.python.org/3/library/collections.abc.html#collections.abc.Callable)[[[ConversationRef](correspond.model.html.md#correspond.model.ConversationRef), [Any](https://docs.python.org/3/library/typing.html#typing.Any)], [str](https://docs.python.org/3/builtins/stdtypes.html#str) | [None](https://docs.python.org/3/builtins/constants.html#None)]]* *= {'not-public': <function not_public>, 'owner-only': <function owner_only>}*

Policy name to its check.

### correspond.policies.CACHE_TTL_S *= 30.0*

How long a looked-up audience is reused for a policy check (a dry run then the real send).

### correspond.policies.audience_for(ref, draft, \*, registry, now=<built-in function monotonic>)

The conversation’s audience, reused for [`CACHE_TTL_S`](#correspond.policies.CACHE_TTL_S) seconds; one that could not be looked up is never kept.

### correspond.policies.clear_cache()

Forget every cached audience (tests, or a caller that just changed a repository).

* **Return type:**
  [`None`](https://docs.python.org/3/builtins/constants.html#None)

### correspond.policies.enforce(name, ref, found)

Raise [`Refused`](correspond.errors.html.md#correspond.errors.Refused) unless `found` satisfies the policy `name` (an unknown name refuses, too).

* **Return type:**
  [`None`](https://docs.python.org/3/builtins/constants.html#None)

### correspond.policies.not_public(ref, found)

Allow any audience that is known not to be public, on any channel.

For a caller that may write to shared conversations (an organisation’s repository, one
with collaborators) but not to the world: a reader there is someone the conversation’s
owner let in. Refused: a public audience, and one that could not be looked up, which
resolves to public (fail closed).

* **Return type:**
  [`str`](https://docs.python.org/3/builtins/stdtypes.html#str) | [`None`](https://docs.python.org/3/builtins/constants.html#None)

### correspond.policies.owner_only(ref, found)

Allow only a private GitHub repository whose complete collaborator list is the owner alone.

Not looked at: apps or webhooks that read the repository (no
audience reader can list them). Refused: a public or unknown (defaulted) audience, an organisation’s repository, a
repository whose collaborators or pending invitations the account cannot list (nobody can show it is
owner-only), one with any other collaborator or a pending invitation, and any channel but GitHub.

* **Return type:**
  [`str`](https://docs.python.org/3/builtins/stdtypes.html#str) | [`None`](https://docs.python.org/3/builtins/constants.html#None)

### correspond.policies.refusal(name, ref, draft, `*`, registry)

The [`Refused`](correspond.errors.html.md#correspond.errors.Refused) the policy `name` gives for `ref` now, or `None` when it allows the write.

* **Return type:**
  [`Refused`](correspond.errors.html.md#correspond.errors.Refused) | [`None`](https://docs.python.org/3/builtins/constants.html#None)
