# For AI agents

`correspond` ships artifacts for coding agents alongside its code. This page lists
them, says where each lives in the repository, and points at the
machine-readable copies of this documentation.

## Skills

Skills are folders holding a `SKILL.md` (the [Agent Skills](https://agentskills.io) format): a description that tells an agent when to use it and a body with the procedure. Install one into your agent with `gh skill` (any host: `--agent claude-code`, `copilot`, `cursor`, `codex`, `gemini`), or use the copy bundled in the wheel.

### `correspond`

Read and send messages on every channel the operator has registered, through one CLI, correspond - GitHub issues, pull requests, discussions and notifications; email (any folder, Gmail labels); Slack channels, threads and whole workspaces; WhatsApp (phone exports, the desktop app, a linked device); Signal; Telegram; Discord; ntfy and macOS notifications; a web feedback inbox; shared Drive folders. A channel may be read-only or read-write, and `correspond channels` and `correspond capabilities <channel>` say which. Never write an ad hoc reader, scraper or database query for a messaging app; if no channel fits, add one to correspond. Use whenever asked what someone said or wrote on Slack, WhatsApp, email, Discord or Signal, for the messages in a group, channel, chat or inbox, “get the last week/two weeks of …”, “what’s new on …”, “check the inbox”, to post, reply, react or notify, to import a WhatsApp export, to strip quoted email replies, or to check who sent a message. Every write is dry-run first.

```bash
gh skill install addaix/correspond correspond --agent claude-code
```

Source: [`correspond/data/skills/correspond`](https://github.com/addaix/correspond/tree/HEAD/correspond/data/skills/correspond) (bundled with the pip package).

### `correspond-subscriptions`

Keep local copies of the channels and conversations the operator follows up to date with correspond, search them, and process what is new - subscribe to a GitHub repository, a Slack channel or a whole workspace (a second workspace as an account), an email folder or Gmail’s Primary tab, Discord channels, WhatsApp as a linked device (through wacli), or any correspond reference; update one source or all of them (correspond sync); search the local copies; set per-context processing rules whose new messages an agent turns into ADRs, protocols or notes; take and settle the pending work items. Triggers on “update correspondences”, “update all sources”, “update ”, “refresh our copy of”, “sync the channels”, “subscribe to”, “follow this channel”, “stop following”, “what’s in our copy of”, “search the archived messages”, “process the new messages”, “what is pending from the channels”, “set up a rule for”. Automatic updates are registered with the scheduling package, never built here.

```bash
gh skill install addaix/correspond correspond-subscriptions --agent claude-code
```

Source: [`correspond/data/skills/correspond-subscriptions`](https://github.com/addaix/correspond/tree/HEAD/correspond/data/skills/correspond-subscriptions) (bundled with the pip package).

The bundled skills are also on disk after `pip install correspond`, under the package’s `data/skills/` directory; link them into an agent without network access with `skill link-skills <that directory>`.

## Instruction files

Files agents read before working in this repository.

- [`.claude/CLAUDE.md`](https://github.com/addaix/correspond/tree/HEAD/.claude/CLAUDE.md): read by Claude Code

## Machine-readable documentation

This site publishes the same documentation in forms that fit an agent’s context window:

- [`llms.txt`](https://addaix.github.io/correspond/llms.txt): an index of every page with a one-line description ([llms.txt](https://llmstxt.org) format)
- [`correspond.md`](https://addaix.github.io/correspond/correspond.md): the whole documentation as one Markdown file
- `<page>.html.md`: a rendered Markdown twin of every page, advertised from each page’s `<head>` with `<link rel="alternate" type="text/markdown">`
- [`objects.inv`](https://addaix.github.io/correspond/objects.inv): the Sphinx inventory: a symbol-to-URL index (`sphobjinv convert plain objects.inv -`)
