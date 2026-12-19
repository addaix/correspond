Seams: (1) adapters `registry=` = lazily built `xdol.Registry` of stdlib adapters · (2) platform transport `run=` / `http=` / `imap=` + `smtp=` = subprocess / urllib / imaplib + smtplib · (3) state `cursors=` / `store=` / `blobs=` = dol files under the data root · (4) last routing rule `classifier=` = none (the rule chain decides) · (5) outbound check `before_send=` = the config's `module:attr`, else `correspond.outbound:notice` (the audience in the plan) · (6) stored text `deidentify=` = the config's `module:attr`, else none · (7) outbound rules `rulebook=` = the shipped `correspond/data/rulebook.toml` plus the operator's `rulebook.toml`.
Surfaces planned for v0.1: CLI (`cw` over `correspond.tools`), shipped `correspond` skill, MCP over stdio (`py2mcp` string refs, `[mcp]` extra). Built since: Claude Code channel server (`correspond.channel`, `correspond-channel`, issue #6); subscriptions + `sync` + processing rules (`correspond.subscriptions`, the `correspond-subscriptions` skill; the scheduler contract `python -m correspond sync [<name>]`, exit 0/1/2, agreed with the scheduling package); outbound drafts read back from the mailbox (`correspond.drafts.reconcile`, the `drafts-sync` tool, run by the whole `sync`; the adapter method `read_drafts` on email, read-only; issue #177). Asked, not built: remote MCP / HTTP.
Rationale and the provisional defaults: the "v0.1 architecture: seams and surfaces" Discussion.

# correspond — dev map

## Seam table (decided before the first commit)

| # | Seam | v0.1 default (no new dependency) | Replacement you can point at |
|---|---|---|---|
| 1 | which adapters exist: `registry=` on the facade functions | `xdol.Registry`, built lazily from the built-in channel table; an entry registers only when its optional modules import; plus one entry per account the config declares (`[accounts.<name>] channel = "slack"`: the adapter built with `name=`, its settings from that table, secrets `CORRESPOND_<NAME>_<KEY>` / `correspond-<name>-<key>`) | `correspond.testing.FakeChannel` (tests, and liaise's offline suite); Signal (built: `correspond.channels.signal`, WebSocket seam `ws=`); Slack reading over its Web API |
| 2 | how an adapter reaches its platform: `run=` (gh, macOS notifiers; also how `subscriptions.sync` starts a processing rule's command), `http=` (ntfy, Telegram), `imap=` / `smtp=` (email), `drive=` (Google Drive: a PyDrive2 `GoogleDrive`), `backend=` (Discord: a discorddol backend), `socket=` (Slack Socket Mode: one listening window) | `subprocess.run`, `urllib.request`, `imaplib` / `smtplib`, a drive built from the service-account key (read-only scope), discorddol's `DiscordRest` with the bot token | the scripted fakes in the tests; `imap-tools` behind `imap=` / `smtp=` (the GitHub adapter parses `gh api` output, so a GitHub App through `githubkit` is a second GitHub adapter added at seam 1, not a `run=` swap) |
| 3 | where state lives: `cursors=` (listen), `store=` / `blobs=` (web inbox, Telegram log, WhatsApp archive), `updates=` (Telegram webhook receiver), `stores=` (subscriptions: a mall of `subscriptions`, `rules`, `copies`, `state`, `queue`; issue #124), `store=` on `correspond.drafts` (the outbound records, `drafts/`; issue #176) | `dol` files under `~/.local/share/correspond/<kind>/` (`CORRESPOND_DATA_DIR` overrides the root) | a `dict` (tests); `s3dol` for a server's web inbox |
| 4 | the last routing rule: `classifier=` on `route` | none: bindings → thread continuity → metadata decide, otherwise the message is unrouted | liaise's "is this message about subject X?" classifier |
| 5 | the check every write runs before it leaves: `before_send=` on `send` / `edit` / `react` / `upload` / `label` / `unlabel` / `close` / `reopen`, called as `(ref, draft, audience, *, operation, dry_run, message_id)` (added by liaise discussion 32, slice C3) | the config's top-level `before_send = "module:attr"`, imported lazily; unset → `correspond.outbound:notice` (lets it go, the audience in the plan); unloadable → every write stops (`before_send_unavailable`); `require_check=` / `--require-check` / `$CORRESPOND_REQUIRE_CHECK` turn `notice` into a stop too (issue #117) | `liaise.vet:before_send` (liaise slice L4) |
| 6 | what a stored message may hold: `deidentify=` on `subscriptions.sync` / `search` / `drafts.reconcile` (an adopted draft's subject, recipients and file names): `(texts: list[str], *, learn: bool = True) -> list[str]`, same text same surrogates, raises rather than return part (the config loader binds `project=`; a `version` attribute names a new one) | the config's top-level `deidentify = "module:attr"` (with `deidentify_project`), loaded lazily; unset = none; unloadable = sync refuses to run | `nyms.text:pseudonymise_texts` (addaix/nyms) |
| 7 | what a draft may not contain: `rulebook=` on `send` / `edit` / `upload` (and the `draft` verb, #176): a `correspond.rulebook.Rulebook` or a list of `Rule`, run by `rulebook.check(draft, *, when, record=None)` before seam 5; `override=` + `reason=` lift a finding (issue #175) | the shipped rules (`correspond/data/rulebook.toml`: placeholders, attachments mentioned or pinned, deixis, the record's dates and preconditions) plus the operator's file (`rulebook = "<path>"` at the top of the config, else `rulebook.toml` beside it); unloadable = every write stops (`rulebook`) | a fixed list (tests); another machine's gate passing its own file; `[]` checks nothing |

```
Surfaces for v0.1: CLI + shipped skill + MCP stdio (write tools only with --allow-send, dry-run unless the call says otherwise; `--channels` serves a subset, one server per audience); since then the Claude Code channel server (correspond-channel: same tools, sender allowlist, grade-gated permission relay) the Telegram webhook receiver (correspond-telegram-webhook) and the Slack Events API receiver (correspond-slack-events); remote MCP/HTTP asked, not built
NOT seams: per-channel ref grammar, authenticity-grade and error-kind vocabularies, the operation names (audience joined them by design: liaise discussion 32), the built-in channel table format, config file format and env var names, data-root layout, web inbox payload and identity-token format, rate and size defaults (config values), CLI rendering, dry-run plan format
```

One-command test (the definition of v0.1, fully offline):

```bash
python -m correspond.testing send fake:example/demo "hello" --dry-run \
  && python -m correspond.testing read fake:example/demo \
  && python -m correspond.testing ref fake:example/demo \
  && ! python -m correspond.testing react fake:example/demo m1 eyes   # NotSupported: react
```

## Rules for working in this repo

- **No real addresses, tokens, topics, chat ids or personal data, anywhere**: code, tests, fixtures, docs, issues, commit messages, PR text. Fictional placeholders only (`example.org` addresses, `example/demo` repositories, `example-topic`). `tests/test_no_personal_data.py` enforces the mechanical part; the rest is on you.
- **Send nothing real** while developing or testing: sends go to `correspond.testing.FakeChannel`, to a scripted transport, or through `--dry-run`. Reads of public GitHub content are fine.
- `correspond/tools.py` is the SSOT. Every surface (CLI, MCP, skill) is generated from or written against that one list. Never author a second list of operations.
- Dependency-injection parameters (`registry=`, `run=`, `http=`, `imap=`, `smtp=`, `cursors=`, `store=`, `blobs=`, `classifier=`) live in the core modules. `tools.py` takes flat, serialisable arguments only.
- Importing `correspond` must not import `cw`, `py2mcp`, `fastmcp`, `mcp` or any ASGI server (a test checks this).
- correspond knows no people. Identity stops at what the platform attests (`ChannelIdentity` + `Authenticity`); linking a handle to a person is acquaint's job.
- Listeners bind to localhost by default; anything internet-facing verifies signatures and is opt-in.
- State (cursors, web inbox reports, the Telegram log) lives under the data root, never in this repository.
