# correspond

A channel facade for AI agents: read, listen, write and identify the sender over GitHub, email, push notifications, Telegram and a web inbox, through one model and one set of verbs.

```bash
pip install correspond

correspond read github:octocat/hello-world#1        # an issue and its comments, through your gh login
correspond send ntfy: "backup finished" --dry-run    # the plan; nothing is contacted
correspond capabilities telegram                     # what a channel can do, graded
correspond requirements email                        # what it needs, and where to get it
```

Every channel gets the same shape. A **reference** names a conversation: `<channel>:<id>`. The same verbs (`read`, `listen`, `send`, `edit`, `react`) work wherever a channel allows them, and an operation a channel does not have is refused by name (`NotSupported`), never skipped quietly. Every message carries the identity the platform reports for its author and **how sure the channel is** of it (an authenticity grade).

correspond knows no people. Linking `github:someone` to a person is a people registry's job, for example [acquaint](https://github.com/thorwhalen/acquaint).

## Channels

| Channel | References | Operations | Built on |
|---|---|---|---|
| `github` | `github:owner/repo` (`?state=closed` or `?state=all` to read closed issues), `github:owner/repo#12`, `github:notifications` (the account's inbox, read only; `?all` includes threads already read) | read, listen (issues, comments, pull request review threads, discussions), send (opening an issue takes `native` labels, assignees, milestone; `native` category opens a discussion instead), edit, react, label, unlabel, close, reopen, verify (webhooks), audience | the `gh` CLI and its login; correspond holds no token |
| `email` | `email:` (the folder), `email:someone@example.org`; either takes `?folder=<name>` (a Gmail label is a folder) or a folder's role, `?folder=\Junk` for spam in any language (also `\Sent`, `\Drafts`, `\Trash`, `\Archive`, `\All`, `\Flagged`), and `email:` takes `?from=<address or domain>,...` (a domain as `@example.org`); on Gmail, `?gmail=<search>` adds Gmail's search syntax; quote such a reference in a shell: `'email:?folder=News'` | read, listen, send (with cc and bcc), upload (an attachment), audience | `imaplib`, `smtplib` |
| `ntfy` | `ntfy:` (the default topic), `ntfy:<topic>` | send (with `--native` `at`, `sequence_id`, `click`: scheduled delivery, replace by id, tap URL), audience; `Ntfy.cancel` asks for a delete (ntfy.sh still delivers a scheduled original: measured 2026-11-19) | `urllib` |
| `macos` | `macos:` | send, audience | `terminal-notifier` or `osascript` |
| `telegram` | `telegram:`, `telegram:<chat id>`, `telegram:@name`, `telegram:<chat id>/<topic id>` | listen (`getUpdates`, or a webhook on a server), read (what listening logged), send, edit, react, upload (a photo or a document), audience, verify (webhook deliveries) | the Bot API over `urllib` |
| `signal` | `signal:`, `signal:+<number>`, `signal:group.<id>` | listen (the REST API's WebSocket, plus safety-number changes as `identity.changed`), read (what listening and sending logged: no history before linking), send, reply, audience | `signal-cli-rest-api` over `urllib`; `websocket-client` to listen |
| `webinbox` | `webinbox:<site>` | read, listen, audience | the ASGI collector below, and `dol` stores |
| `apprise` | `apprise:<alias>` | send, audience | the `apprise` package, about 155 services (`pip install "correspond[apprise]"`) |
| `webhook` | `webhook:<alias>` | send, audience | `urllib`: a JSON POST, HMAC-SHA256-signed when a secret is set |
| `gmail` | `gmail:` (the whole mailbox), `gmail:someone@example.org` (every message it is in, both ways); either takes `?q=<Gmail search>`, `+` for a space | read, listen; it asks Google for read-only access, so it cannot send, mark or delete; several mailboxes are several accounts | an OAuth client and `correspond auth gmail` |
| `gdrive` | `gdrive:<folder id>` (or the folder's URL) | read (one message per file, the file attached, fetched on demand), listen (files added, changed, renamed, removed: the folder compared with its last listing), audience (the folder's sharing); nothing is ever written | pydrivedol, and a service-account key or your own consent (`auth = "oauth"`, `correspond auth gdrive`), read-only scope (`pip install "correspond[gdrive]"`) |
| `gforms` | `gforms:` (a new form), `gforms:<form id>` (or the form's address) | send (create a form: `--title`, `--native '{"questions": [...]}'`; answers with the form's id and responder link), read and listen (one message per response, the questions with their answers; `claimed` unless the form verifies the respondent), audience; no client library | an OAuth client file and `correspond auth gforms` (scopes `forms.body`, `forms.responses.readonly`) |
| `whatsapp-linked` | `whatsapp-linked:*` (every chat), `whatsapp-linked:<jid>` (one chat) | read, listen (what WhatsApp delivers to a linked device; a quiet poll reads wacli's local change journal), audience; read only, nothing is ever sent | the `wacli` program (MIT, on whatsmeow), installed and linked to the phone by the operator; correspond runs it with `--read-only --json`. An unofficial client is against WhatsApp's terms of service, read-only use included |
| `whatsapp` | `whatsapp:<chat>` (a name chosen at import) | read, audience (the senders seen), from chat exports imported with `correspond import-export <zip or _chat.txt> whatsapp:<chat>` into a local archive; overlapping exports add only what is new; read only | nothing (an export from the phone's *Export chat*) |
| `whatsapp-desktop` | `whatsapp-desktop:<jid>`, `whatsapp-desktop:<chat name as a slug>` (`whatsapp-desktop:book-club` for a chat shown as "Book Club!"), `whatsapp-desktop:*` (every chat) | read (every message the app holds, with sender names from the address book or profile names, and media as references to the files in place), listen (polling the store), audience (a group's members); read only, nothing is ever sent | the WhatsApp app for Mac, installed and signed in: correspond copies its local store to a temporary folder and reads the copy, so the live store is never opened. The process running correspond needs Full Disk Access; without it only a person at a terminal makes macOS ask, and any other run is refused before the folder is touched. Macs only. `listen` also reports a message edited within three days as `message.updated` (with `edited_at`, the time it was seen) and one deleted for everyone as `message.deleted` (a synced copy keeps its words), and `subscribe` by a chat's name stores its JID so a rename is followed (a message keeps the chat's current name as its parent, so a rule written against the slug still matches). No protocol, no linked device; the store's format is WhatsApp's private schema and can change with an app update. What is read includes other people's messages and names, which an agent reading them sends to its model provider. `correspond read whatsapp-desktop:book-club --since 14d` |
| `discord` | `discord:<channel id>` (a channel or a thread), or `discord:<server id>/#<channel name>` (looked up on the server) | read, listen (polling a channel over REST: new messages; or, with `DISCORD_LISTEN_VIA=gateway`, a resumed gateway window: new, edited and deleted messages), send (with replies; only user mentions ping), audience, verify (an HTTP interaction's Ed25519 signature, graded `crypto`) | discorddol and a bot token (`pip install "correspond[discord]"`); the Message Content intent, or the bot reads empty text; `DISCORD_PUBLIC_KEY` for verify |
| `slack` | `slack:<channel>` (a channel's name, `#` optional, or its id); `slack:<channel>/<thread ts>` for one thread; `slack:*` every conversation the token sees (channels, private channels, group and direct messages) | with a token: read, listen (polling, or pushed through the Events API receiver or Socket Mode), send (replies in threads), verify (signed requests); with only a webhook: send; with nothing: a dry run that renders the draft as Slack mrkdwn, ready to paste; audience | `urllib`; `websocket-client` for Socket Mode (extra `slack`); `CORRESPOND_SLACK_TOKEN` (an app installed in your workspace), or a webhook URL in `CORRESPOND_SLACK_WEBHOOK_<CHANNEL>` |

Every v0.1 adapter uses the Python standard library. Apprise, Google Drive and Discord are extras, and each registers only when its extra is installed. Signal (through `signal-cli-rest-api`; its WebSocket client is the `signal` extra) is built too.

**Apprise** reaches the long tail (Discord and Slack webhooks, Matrix, Pushover, Gotify, SMS gateways...) for sending only. A reference names an *alias*, never an Apprise URL, because the URL carries the service's credentials. An alias is 1-64 of `a-z`, `0-9` and `-` (case folded; `all` and `always` are Apprise's match-everything tags and are refused). `apprise:<alias>` sends to the one URL in `CORRESPOND_APPRISE_URL_<ALIAS>` (upper case, `-` as `_`), else the Keychain item `correspond-apprise-url-<alias>`, else every URL tagged exactly `<alias>` in the local Apprise config file named by `config` under `[apprise]` (or `$CORRESPOND_APPRISE_CONFIG`); URLs tagged `always` are not added, so a mistyped alias reaches nobody. Apprise's own logging, which prints URLs, is silenced while correspond calls it. A plan names the service (the URL's scheme), never the URL. A partial delivery is `unconfirmed`, never retried blindly. A draft's priority is not sent (Apprise services take one in their URL, if at all).

**Webhook** posts a draft as JSON (`{"text", "title", "priority"}`, unset keys left out) to an operator-configured URL. As with Apprise, a reference names an *alias* (`a-z`, `0-9`, `-`), never the URL, which is often a bearer secret: the URL comes from `CORRESPOND_WEBHOOK_URL_<ALIAS>` or the Keychain item `correspond-webhook-url-<alias>`. Only `http` and `https` URLs without embedded credentials are accepted, a redirect is never followed (the send is `unconfirmed`: the receiver may have accepted it), and a URL is kept out of plans and error messages (a dry run reads it, from the environment or the Keychain, to name only its host). With a secret (`CORRESPOND_WEBHOOK_SECRET_<ALIAS>`, else `CORRESPOND_WEBHOOK_SECRET`, else the Keychain) the exact body bytes are signed with HMAC-SHA256 and the header named by `signature_header` (default `X-Signature`) carries `sha256=<hex>`. `timeout` (seconds, default 30) is a setting too. The signature carries no timestamp, so a receiver that must refuse replays keeps what it has seen. Its audience is `public` and never `complete`: what the receiver does with the message is not asked.

**Drafts, from draft to sent.** `correspond draft <ref> "text" [--attach a.pdf] [--send-by DATE] [--expects-reply] [--precondition "…"] [--intent "…"]` runs the outbound rulebook at draft time and, on a pass, makes one outbound record for the message (a draft the rules block is not made, on any channel). On email the draft is saved in the mailbox's Drafts folder (IMAP `APPEND`, flagged `\Draft`, with a `Message-ID` correspond chose, which the send keeps); elsewhere correspond holds the text under its data root until the send. Files are pinned by their SHA-256. `correspond drafts [--state drafted|ready|sent|stale|abandoned|failed|held] [--expects-reply]` lists the records without their text, and names under `unreadable` a record file that cannot be read; `correspond draft-mark <id> [--shown "cv.pdf=<link>"] [--met "1=true"] [--abandon] [--retry] [--sent <Message-ID>]` records what was established; `correspond send-draft <id>` re-runs every send-time check against the record (a changed or missing file, a stale record, a passed `--send-by`, an unmet precondition stop it, and others writing since `--seen-through` make it stale) and sends it, once, however often it is retried. A send that may have gone out (the connection dropped mid-write) leaves the record `failed`: `send-draft` then only reads back, and finds it (`sent`) or says it cannot tell (or, when `drafts-sync` saw possible copies in Sent, names them); once the operator has checked it did not go out, `draft-mark <id> --retry` lets the next `send-draft` post it. On email the saved draft is removed from Drafts after the send (the plan's `platform_draft` says so, or says to check Drafts by hand). The sent record names the send's log entry and keeps no text, and lists the promises the message made (`promises: [{gist, complete_by, basis: "inferred"}]`: what the sender committed to in 25 words or fewer, never the text, with `Friday` or `tomorrow` resolved against the send time; a phrase that needs a guess, such as `next week`, leaves the date out; `correspond.promises`); `correspond replies <ref> --to draft:<id>` finds the answers, and `drafts --state sent --expects-reply` is what awaits one (acquaint's awaited replies read it; correspond knows no people). `correspond drafts-sync [<account>]` (also run by `python -m correspond sync`) reads each open email record back from the Drafts and Sent folders, read-only: its `Message-ID` in Sent (or exactly one message in Sent on its thread, to its To and Cc, after it was drafted, with its text) makes it `sent` and settles its log entry; gone from Drafts with nothing in Sent makes it `abandoned` (`discarded`), never `sent` (one marked `--retry` is still to go and stays open; for 30 days it is still looked for in Sent by its `Message-ID` alone); an unreadable folder or an ambiguous match is reported `unknown` and settles nothing, but once the draft has left Drafts, a message in Sent with its text, to one of its recipients at least, stops `send-draft` (`unconfirmed`) until the operator has looked: `draft-mark <id> --sent <Message-ID>` when it is its copy, `--retry` when none is (it dismisses only copies already named to them; the server's own storage time, INTERNALDATE, only widens what a person is asked to check, next to the sender's `Date`: neither decides alone, and a copy with no date at all is left to be checked by hand; and `draft-mark <id> --sent <Message-ID>` is how the operator settles it once they have: the record becomes `sent`, its log entry settled). A failed send found in neither folder, and a record nothing has settled for 30 days because Sent holds more than is compared, are left to a person too. A record only a person can settle is reported as `attention` by `sync` (shown, never failing the run; only a problem retrying cannot fix is `blocked`), and by `drafts-sync` as `needs_operator` with exit 0. With `adopt_drafts = true` under `[email]`, a draft another tool saved gets a record (`origin: adopted`: keyed hashes of whom, which thread and what text, its files' SHA-256s, the ids of the rules that fire, its subject and recipients through the configured de-identifier; the text stays in the mailbox), and one the rulebook blocks is reported on every run while it is in Drafts. Python: `correspond.drafts`.

**Held writes, kept for the operator's approval.** A real `send` that the `before_send` check holds (`needs_approval`) is not lost: it is kept as a draft record in state `held`, with everything needed to send it later exactly as it was (text, title, reply, priority, copies, native fields, `notify`, files pinned by hash, and the send's `audience`, `require_check`, `seen_through`, `rests_on`, `idempotency_key`, and the rulebook overrides its verdict used). The result still answers `needs_approval` with the check's reason, and its plan names the record (`held_draft`). No platform draft is made for it (nothing is saved in a mailbox), a dry run keeps nothing, and a write refused, stopped by the rulebook or a policy, or whose conversation moved is not kept. The same write held again with the same options is one record; with other options (a stricter audience, say) it is a record of its own. A text that already went to the conversation in the last 7 days is kept and shown like any other, its card and its result saying `Same text already sent here: <date> (<where>)`. A draft whose own `send-draft` is held becomes `held` in place. Only `send` is kept: an edit, a reaction, an upload or a close the check holds is not. With `held_command` set (see Configuration), the write is shown on the operator's approval surface with a fresh key; the operator's Approve runs `correspond release <key>`, which sends it once, without asking the `before_send` check again (its answer was the hold) while the rulebook, the `audience` policy and `seen_through` run again. The key is a secret between correspond and the approval surface: whoever holds it can send the write, so the record keeps only its hash, no listing or log shows it, and a write held without a `held_command` cannot be released this way. A record changed since it was shown (its text, its files, its options) is not released. What the key proves, and its limit: it keeps a held write from being released by anything that only sees listings or goes through a confined tool surface (the MCP tools, a session allowed only some commands); a process running as the operator that wraps the send or replaces the config can obtain it, as it could already send without the check. So the send log records `released with its key (<draft id>)`, not who released it. `release` is a command-line command only, never an MCP tool: it is the operator's act, not the agent's. An approval given through the check itself works too: `send-draft` on a held record asks the check again, and any send of the same text to the same conversation that goes out settles the held record as sent, so a later release posts nothing. Declining needs no call: a held write nobody releases expires after 7 days, ended when a write is next kept or a release is asked: one kept from a plain `send` becomes `abandoned`, its text dropped; a draft you made with `correspond draft`, held in place, goes back to `drafted` with its text, its key cleared. `correspond draft-mark <id> --abandon` ends one at once. When a send of it was cut short and never confirmed (the process stopped after the post, or another call holds its `idempotency_key`), the write stays `held` and a release only reads the conversation back: `unconfirmed` when that cannot tell. The operator looks there and settles it: `draft-mark <id> --sent <its id>` (`--sent true` when the id is not known) if it went, `draft-mark <id> --retry` if it did not. The first `--retry` says when the send was tried and changes nothing; the second withdraws the old card's key and gives no new one: the next `send-draft` asks the check again, and a new card is shown only if it holds the write. The card and the result of any write whose text such a send may already have posted say `The same text may already have been sent here`, with the time it was tried. A card shown before any other send of its text (a release, a draft, a plain `send`, one still under way) posts nothing when it is approved: its key is withdrawn, and the next `send-draft` shows a card that says so. Of two cards for one text approved at the same moment, one at most posts; when each sees the other, neither does, and both writes stay held. A send made with another tool, or by another machine, is not seen. `--sent` settles the other held writes of the same text too, except a draft with a copy of its own in the mailbox's Drafts, which stays held. `correspond drafts --state held` shows how long each has waited, and `held (expired)` for one past its time; listing never changes a record.

**What awaits a reply.** `correspond conversations <channel>` lists a channel's conversations as the channel itself does, most recently active first, each with its unread count and the last message a person wrote; `correspond unanswered <channel> [--since 7d] [--groups]` keeps those whose last message is not yours (a reaction, or an answer given elsewhere, is not seen, so it errs towards listing a conversation). `correspond search-channel <channel>:* "words"` asks the channel to search its own messages (every word, newest first), unlike `search`, which reads correspond's local copies. Python: `correspond.ops.conversations`, `unanswered`, `search`. Built for `whatsapp-desktop` so far (`capabilities` grades `conversations` and `search` per channel). `exclude_chats` (JIDs or name slugs) hides chats from every read, listing and search; declare an account (`[accounts.wa] channel = "whatsapp-desktop"`) to give one audience its own list.

**A gate profile for a remote assistant.** correspond ships `whatsapp-read`, a [hatchway](https://github.com/addaix/hatchway) profile (entry point `hatchway.profiles`) that serves the account `wa` read only: unanswered chats, the chat list, one chat, and search, each rule withholding its arguments from the gate's log. A connector built with `hatchway.mcp.mk_server("whatsapp-read", ...)` and a key confined to `hatchway gate --profile whatsapp-read` gives an assistant those four reads and nothing else. `tests/test_hatchway_profile.py` parses every rule with correspond's own command line.

**Replies to what you sent.** `correspond replies <ref> [--to <message id or rests_on>] [--code ADA-12] [--since T]` answers "who replied to what I sent": the messages by other people in the sent message's thread (`found_by: thread`), else those written after it that hold the code as a whole word (`found_by: code`, to confirm). Python: `correspond.replies(ref, to=..., code=...)`. GitHub issue comments carry no reply link, so there only the code finds them; a Slack channel's thread is read when the sent message has replies.

**GitHub notifications.** `correspond read github:notifications` (in Python, `correspond.read("github:notifications")`) lists the `gh` account's unread notification threads across every repository, every page of them. Each thread is one message in the conversation it is about (`github:owner/repo#7`, or the repository when the subject has no number), with `url` the subject's web page (`https://github.com/owner/repo/pull/7`, not the API's `.../pulls/7`) and `repository`, `title`, `type`, `reason` (`review_requested`, `mention`, `assign`, ...), `unread` and `updated_at` in `native`. Reading marks nothing read. `github:notifications?all` lists the threads already read too, which a watcher needs when another client (the phone, the web page) marks them read; subscribed (`correspond subscribe 'github:notifications?all'`), `sync` reads it from the newest thread already copied, so a quiet day costs one request. An empty inbox is an empty list; an inbox that could not be read (no login, a token without the `notifications` scope) raises `ChannelError`.

`correspond ref <reference>` prints a reference's canonical form (GitHub names lower-cased, for example), which is the form to store and compare.

**Accounts: a second Slack workspace.** A channel that takes accounts (Slack) can be configured again under another name, with its own settings and secrets, and used side by side with the first:

```toml
[accounts.acme]
channel = "slack"      # acme:<channel>, acme:* ... with its own token
```

Its token is `CORRESPOND_ACME_TOKEN` or the Keychain item `correspond-acme-token`; `correspond requirements acme` lists the rest. An account polls (push delivery and incoming webhooks serve the `slack` channel itself).

**Check your role first.** A guest of a Slack workspace (single- or multi-channel) cannot create or install an app or authorize a token there: Slack refuses with `user_is_restricted` or `user_is_ultra_restricted`, and correspond says so when it meets either. A guest asks a workspace admin to install the app, or has the channel shared into a workspace they own (Slack Connect) and reads it as that workspace's account. With a token set, `correspond requirements acme --probe` asks Slack who the token is (`auth.test`, then `users.info`) and warns when its user is a guest; without `--probe`, `requirements` contacts nothing.

**A whole Slack workspace.** `slack:*` (or `acme:*`) is every conversation the token sees. By default the workspace is walked: one `conversations.history` request per conversation, seeing top-level messages and replies also sent to the channel. With `sweep = "search"` under `[slack]` (or the account's table) and a user token with `search:read`, a poll is one `search.messages` request when nothing happened, and it includes replies inside threads; messages younger than ten minutes then wait for the next poll, because search indexes with a lag.

The walk also reads **the replies inside threads** that have new ones: one `conversations.replies` request per thread whose parent says its latest reply is after the cursor (paged, waiting a short rate limit out; a thread that is gone or unreadable is skipped). `sweep_threads = false` turns that off. **A local archive** is opt-in per workspace (`archive = true` under `[slack]` or the account's table, no retention limit): every message a read, a sweep or a received event shows is appended, never rewritten, under `<data root>/slack-archive/<account>/<conversation id>/` as one JSON file per fact (`<ts>.created.json`, `<ts>.edited.<edit ts>.json`, `<ts>.deleted.json`), so repeated reads add nothing, edits and deletions are events, and `rg` over the folder finds a message by its time. A message read after an edit is archived as seen (with its edit marker), not as the original: the original wording is kept only when the events listener saw it.

**Email without an app password (XOAUTH2).** For an account that cannot make an app password (a Workspace admin turned them off; Microsoft 365 has retired basic auth), set `auth = "xoauth2"` under `[email]` (default `password`: nothing changes), `oauth_client` to an installed-app OAuth client JSON, and run `correspond auth email` once: it opens your browser for the consent (a loopback redirect on 127.0.0.1 with PKCE, scope `https://mail.google.com/`), stores the refresh token in the Keychain item `correspond-email-refresh_token` (macOS) or a private file under the data root, and prints only the token's length. IMAP and SMTP then log in with SASL XOAUTH2, with an access token refreshed by one POST to the client's `token_uri` and kept in memory until it nearly expires. `correspond requirements email` lists the settings of the chosen mode only. On Gmail the scope is restricted, so a personal Cloud project shows the "unverified app" screen once, and while its consent screen is in Testing the refresh token expires after 7 days (publish it to Production to keep it). The consent is an operator command, not a tool: no MCP server or skill offers it.

**Several Gmail mailboxes, read only.** `email` over IMAP needs Google's full-mail access. `gmail` asks for read-only access instead, one consent per mailbox:

```toml
[accounts.home]
channel = "gmail"
oauth_client = "~/.config/correspond/client.json"
user = "ada@example.org"

[accounts.club]
channel = "gmail"
oauth_client = "~/.config/correspond/client.json"
user = "club@example.org"
```

```bash
correspond auth gmail --account home     # opens the browser once
correspond auth gmail --account club
correspond read 'home:?q=category:primary' --limit 20
```

A mailbox that forwards to another holds the same message in both, under one `Message-ID`.

## Authenticity

| Grade | Means |
|---|---|
| `platform` | the platform authenticated the account (GitHub, Telegram) |
| `crypto` | a signed delivery checked with its secret (a GitHub webhook's `X-Hub-Signature-256`) |
| `bound` | the host application signed an assertion about its logged-in user (the web inbox) |
| `domain` | email whose topmost `Authentication-Results`, added by a server you trust, records DMARC passing for the From domain |
| `claimed` | nothing verified: a typed name, an ordinary From header, an anonymous report |
| `forged` | verification was attempted and failed |

Grades are a vocabulary, not a ranking. A policy lists the grades it accepts for a permission (`{"platform", "bound", "crypto"}`, say), and comparing two grades with `<` raises. Each grade carries its evidence (`author_association` on GitHub, the authserv-id on email, the signing method on the web inbox).

## Capabilities

`correspond capabilities github` grades each operation `full`, `partial` or `none`, plus whether a write can start a conversation (`initiate`; a Telegram bot cannot), answer a specific message (`reply`), carry a `priority` or copy further recipients (`cc`), how far back `read` sees (`history_depth`), the limits (text length, reactions), the fields its messages carry in `native` (`native_fields`), the rate limits and notes. The adapters implement exactly the operations their capabilities grade, which a test checks for every channel.

```text
$ correspond react ntfy:example-topic m1 eyes
ntfy does not support react
```

## Who can read it

Every conversation reference says, without a call, whether it is `one`-to-one, a `group` or `unknown` (`audience` beside `kind` in a message's `conversation`): Slack ids starting `D`, WhatsApp person and group JIDs, a Telegram chat id's sign, a Signal person or group, a Discord channel's type (looked up once, only for a direct channel). A thread has its parent's. Email, GitHub and the other channels say `unknown`. A reader that treats a request in a direct message differently from one in a group reads this field; `correspond audience <ref>` below is the finer question of who can read it.

```text
$ correspond audience github:example/app#12
world-readable; emailed to watchers and participants; archived by others; edits keep a visible history; not retractable
scope: public
...
```

`correspond audience <reference>` says who can read a conversation, now and plausibly later, before anything is written to it. The first line is the answer in words; the rest is the record (`--json` prints it under `audience`, beside `hash` and `words`): a `scope` (`operator`, `named`, `group`, `org`, `public`), the `readers` known to read it with whether that list is `complete`, the reader `classes` that cannot be listed, whether `external` readers exist, what a send leaves behind (`durability`), how the readership can grow (`widening`), the `evidence` behind each value, and a `hash` that changes when the audience does (and only then, not with the time or the evidence).

**Unknown resolves to public.** A failed or forbidden lookup, a channel without an audience reader and a planned channel all answer `public` with `defaulted: true` and the reason in `evidence`. Nothing is cached: ask again right before sending. `correspond capabilities <channel>` grades how much each reader can tell.

| Channel | How the audience is computed |
|---|---|
| `github` (full) | The repository's visibility; its collaborators and pending invitations, when the `gh` account may list them (invitations need admin rights); the organisation's base permission, when the account may read it (otherwise the documented default, read). Never `complete`: installed apps, webhooks and an organisation's security managers read without being listable. |
| `email` (full) | Scope `named`: the address plus `--cc` and `--bcc`, never `complete` (any address may be an alias, a shared mailbox or an auto-forward). A recipient outside the config's `own_domains` makes it `external`. A list-shaped address (under `lists` in the config, or a local part such as `list`, `all`, `team`, `dev`, `announce`, `info`) adds a class for its unlistable members and `list_expansion`, and leaves `external` unknown when every address is internal. A Bcc address is a class of its own. Always `forwarding`, never retractable. |
| `telegram` (partial) | `getChat`. A private chat is `named`, its reader identified by account id. A chat with a public username is `public`. A group, or a channel without a username, is `group`, and members are never listed. A linked discussion group or channel is read too, and makes the audience public when it is. New members read the history unless the chat hides it; forwards widen it unless its content is protected. A chat `getChat` cannot read is public, defaulted. |
| `signal` (partial) | A person's conversation is `named`. A group's members come from the REST API (`complete` unless the group has an invite link, which makes it `public`). A lookup that fails is public, defaulted. |
| `ntfy` (partial) | `public`, with the classes "anyone who knows the topic name" and whoever runs the server, unless the config says `denies_anonymous_read`. The cache window is a class; its length is evidence. Nothing is asked of the server. |
| `macos`, `webinbox` (full) | `operator`, retractable. |
| `apprise` (partial) | `public`, never `complete`: the service behind an alias can be one phone or a public channel, and nothing is asked of it. |

## Writing: dry run first

- `--dry-run` on `send`, `edit` and `react` sends nothing and changes nothing. It checks the reference and the draft against the channel's capabilities and prints the plan, with secrets such as an ntfy topic masked. A dry run reads only the environment and the config file, plus the audience lookup (a `gh api` call for GitHub, `getChat` with the bot token for Telegram, the token and the webhook of a Slack direct message, whose audience depends on which of them posts): a value kept in the Keychain or on a remote host is otherwise looked up when sending, and the plan says so (the one exception is a webhook's URL, read to name its host).
- `--cc` and `--bcc` (comma-separated) copy further recipients on channels that grade `cc` (email); elsewhere they are refused by name. Bcc addresses go on the envelope only, never in a header, and they count in the audience.
- `--notify` (comma-separated, `notify=` in Python) names who must be notified, and the writer guarantees it: on GitHub (and Telegram, for a member of the chat with a public username) a mention (`@octocat`) the text lacks is added on a closing `cc` line; on email an address that is neither To nor Cc goes in Cc, and so counts in the audience. The plan shows what was added (`mentions_added`, `cc_added`). A channel that cannot guarantee it refuses the draft with `NotSupported("notify")` rather than sending without it.
- **Files.** `correspond upload <ref> <path>` sends one file; `correspond send <ref> "text" --attach a.pdf,b.csv` sends files with the text (email: each attached; Telegram: one, the text its caption). Paths are read only when they are regular files outside hidden folders (`--include-hidden` to allow one), and the plan names each file's real path. `--idempotency-key` keeps a retried upload from posting twice, and on Telegram `--native '{"as_document": true}'` sends an image as the file it is. An upload is recorded as a send is, so `correspond sent` lists it (`operation` `upload`), without the file's name.
- **`send`, `edit` and `upload` pass the outbound rulebook first** (`correspond.rulebook`): declarative rules, the shipped ones plus the operator's `rulebook.toml` beside the config (or `rulebook = "<path>"` at its top), that stop a draft with an unfilled slot (`[name]`, `{{date}}`, `<first name>`), a note to the sender (`[ASK: which day]`, `[paste the link here]`, a sentence labelled `[optional]`), a drafting marker (`TODO:`, lorem ipsum), a value left as its pattern (`XX €`, `DD/MM/YYYY`), or an attachment it mentions and lacks ("please find attached", "ci-joint", "en PJ"); `TBD` and "see below" at the very end only warn. The operator's file adds rules, replaces a shipped one by its `id`, or changes only its `severity` (`"off"`), `channel_severity` (`{ github = "warn" }`: "TODO:" and "YYYY-MM-DD" only warn on GitHub as shipped), `when`, `scope` or `override` with an entry holding just those keys; an HTML body is checked as its reader sees it, without the reply it quotes (a pasted screenshot, `<img src="cid:…">` whose part the message carries and that is larger than a pixel, counts as attached; a signature logo or a tracking pixel does not); `[keywords.attachment] en = [...]` adds words and `remove = [...]` takes them out. A `block` stops the write with `error_kind` `rulebook` (exit status 4; `check` exits 3 when the only block is `conversation.moved` because others wrote since, as `send --seen-through` does); the plan's `rulebook` line gives the verdict on the dry run too. A rulebook that does not load (the operator's file, or the config naming it) stops every write with `rulebook_unavailable` (exit status 2): the operator fixes it, a retry cannot. `--override "<rule id>: <the rule's phrase>" --reason "<why>"` lifts one finding, and the sent record keeps both; a rule with no phrase cannot be lifted. `correspond check <ref> "text" [--attach …] [--html] [--when draft]` runs the same rules without writing, for a message drafted or sent with another tool. Each rule carries examples that must fire and must pass, run whenever the rulebook loads.
- **Every write (`send`, `edit`, `react`, `upload`, `label`, `unlabel`, `close`, `reopen`) passes the `before_send` check** (after the rulebook, on the writes it covers) (an upload's check sees only the file name), on the dry run too. The plan shows `audience` (who can read it, in words), `audience_hash`, `before_send` (the verdict) and `before_send_check` (the `module:attr` of the check that ran, on real writes too, so a log of results shows which went out unchecked). With nothing configured the check lets the write go ahead, so the audience line is all it adds; a caller that must not write unchecked passes `--require-check` (or sets `CORRESPOND_REQUIRE_CHECK=1`), and then a write with no real check configured stops with `before_send_unavailable`. A check can stop the write: `refused` (not as written, not here) or `needs_approval` (wait for the operator), with any details it attached in `before_send_details`. A configured check that does not load stops every write (`before_send_unavailable`), and one that crashes stops that write (`before_send_failed`). Nothing is sent in any of these cases, and `--allow-send` on the MCP server does not skip the check.
- The check guards drafts, not the process running correspond: whoever sets its environment or edits the config file (`$CORRESPOND_CONFIG` can point at another file) chooses the check. Commands that write without correspond (`gh issue comment`, say) are covered by liaise's hook, not by this check.
- A write that fails is a result, not an exception: `ok: false`, an `error_kind` (`auth`, `permission`, `not_found`, `rate_limited`, `network`, `validation`, `unavailable`, `unconfirmed`, one of the four check kinds above, `rulebook` or `rulebook_unavailable` (the outbound rulebook), or `conversation_moved`), and whether a retry can help (`retryable`, `retry_after`).
- **`--idempotency-key KEY` (`idempotency_key=` in Python) keeps a message from going out twice.** A channel can post and then fail (the platform took the message, and its answer never came), so a retry would post it again. With a key, correspond remembers what the key did (under the data root, in `sends/`; a send without one leaves a mark there, without its text, until it is in the sent log; one that may have gone and is not logged keeps it): the same key after a send that went out posts nothing and returns that result. After a failure that may have posted (`network`, `unavailable`, a crash), it reads the conversation back for its own message with the same text and returns it if found. If it cannot confirm, it sends nothing and fails with `unconfirmed`: check the conversation, then send with a new key. A key reused for a different message is refused (`validation`). Nothing is added to the posted text. Of two processes sending with the same key at the same moment, one sends.
- `-` as the text reads it from stdin; `--json` prints the whole result.

## Saving attachments

```bash
correspond save-attachments whatsapp-desktop:book-club ./videos --since 1d --author me --media-type video/
```

writes the files that came with a conversation's messages into a folder, original bytes unchanged, each named by its message's time (this machine's zone) and author (`2026-09-11_123042_me_clip.mp4`). `--since` / `--until` bound the window, `--author` keeps one author's (`me`, or part of a name), `--media-type` keeps a kind (`video/`, `image/`), `--dry-run` lists what would be saved. A file already there with other bytes is left alone unless `--overwrite`; one the channel cannot fetch (a video the app never downloaded) is reported `missing`. It writes into a folder the caller names, so no MCP server exposes it. In Python: `correspond.attachments.save_attachments`.

## Reading a shared file

```bash
correspond read-file "budget 2027" --conversation general --kind excel
correspond read-file https://example.slack.com/files/U0EXAMPLE1/F0EXAMPLE1/plan.docx
```

prints the text of one file shared on Slack (Word, PDF, PowerPoint, Excel, HTML, plain text) as Markdown. Name it by its link, the link of the message that carries it, its id, or words of its name, narrowed with `--conversation`, `--author` and `--kind`. When several files fit, it lists them and reads none (the newest is read when they are versions: one name, one author, one place). A search covers the newest 1000 files, and says so when there are more. A link of another workspace than the account's is refused by name (`--channel acme` reads the account `acme`). A file is converted in a process of its own, stopped after 45 seconds or 1 GB of memory (on Windows, the time only). Files over 25 MB, scans (no text of their own) and the old binary formats (`.doc`, `.ppt`, `.xls`) are refused with the reason. It writes nothing, so the MCP server serves it. The token needs `files:read`; the converters are an extra: `pip install 'correspond[files]'`. In Python: `correspond.files.read_file`.

## Listening

```bash
correspond listen github:owner/repo    # issue, comment, review comment and discussion activity since the last listen
correspond listen email: --peek        # look without moving the cursor
```

Cursors live under the data root, one per reference. A cursor is stored only after the event before it was handed over, so delivery is at-least-once: deduplicate on `delivery_id`. The first listen looks back a day. Telegram listens account-wide (`telegram:`), because `getUpdates` confirms updates for every chat at once, and logs what it receives: the Bot API has no history. On a server, Telegram can push instead: install `correspond[server]` and run `correspond-telegram-webhook` behind your HTTPS reverse proxy. It binds `127.0.0.1` (another address only with `webhook_allow_remote`), and the receiver stores nothing that lacks the `webhook_secret`, in arrival order. Run `correspond set-webhook telegram https://... --dry-run`, then without `--dry-run` (one connection at a time), set `delivery = "webhook"`, and `listen telegram:` reads what the receiver stored; `correspond webhook-info telegram` says where updates go now. The receiver keeps updates under the data root, or in the store `webhook_store = "module:attr"` names (an `s3dol` store on a server, say). Telegram serves `getUpdates` or a webhook, never both: `correspond delete-webhook telegram` returns to polling. GitHub has no `since` filter for discussions, so a reply that does not move its discussion's activity can be missed by polling; a `discussion_comment` webhook closes that gap: run `correspond-github-webhook` the same way (`127.0.0.1:8082`), add a repository or organization webhook (content type `application/json`, the `webhook_secret`, the "Discussion comments" event) pointing at your proxy, and set `delivery = "webhook"` under `[github]`. The receiver verifies `X-Hub-Signature-256` and keeps only which discussion had a comment; listen still polls, and also reads those discussions whole. Slack can push too, through its Events API: run `correspond-slack-events` the same way (`127.0.0.1:8083`), give your proxy's URL as the app's Event Subscriptions Request URL (bot events `message.channels`, and `message.groups` for private channels), and set `delivery = "events"` under `[slack]`. The receiver checks every request's `X-Slack-Signature` with the `signing_secret` (five-minute window), answers Slack's `url_verification`, and keeps the `message` events; listen then reads them instead of polling, edits (`message.updated`) and deletions (`message.deleted`) included, each with the wording Slack says the message had before (`previous_text` and `previous_author` in the event's payload), so an audit keeps the original. Without a public URL, `delivery = "socket"` (the `slack` extra and an app-level `app_token`) opens Slack's Socket Mode for a short window on each listen and stores the same events. Either way every channel's message events are kept for a week; set `keep_channels` to a comma-separated list of channel ids to keep only those (a listen to any other channel is then refused). Writers on one machine (the receiver, and every process listening over Socket Mode) take turns through a lock file under the data root, so they may share one store; a `webhook_store` shared between machines still needs one writer. For a GovSlack workspace set `api_base = "https://slack-gov.com/api"` under `[slack]` (or `CORRESPOND_SLACK_API_BASE`): the Web API, Socket Mode and file fetches then go to `slack-gov.com` hosts only, and a `slack.com` URL in an answer is refused. Incoming webhooks on `hooks.slack-gov.com` work with either setting.

**Push or poll?** `correspond listen-routes [<channel>]` says how each channel's news can arrive: `poll` (correspond asks), `held` (an outgoing connection the service speaks on) or `push` (the service calls an address of yours); whether correspond implements it or only the service offers it; what it needs and what must be renewed; and which is in use. Email can wait instead of asking again: with `delivery = "idle"` under `[email]`, a listen that finds nothing new waits up to `listen_wait_s` seconds (default 25) on IMAP IDLE for the server to announce mail.

## Watching: when this happens, notify me or start something

```bash
correspond watch github:owner/repo --name reviews --match '*?author=github:ada' --notify ntfy: --every 10m
correspond watch 'email:?folder=Invoices' --name invoices --command "python -m mytool.invoices" --tell macos:
correspond watch gdrive:<folder id> --name shared-docs --emit docs.changed --every 5m --tell none
```

A watch is a subscription and a rule (below) in one call, from now on. `--notify` sends a short notice: your `--instructions` and a count per channel, never a message's text, author or reference. `--command` gets the messages as JSON on stdin. `--emit` hands an event to [whenthen](https://github.com/addaix/whenthen), which starts the jobs added with `--on-event`; it carries a count and times, with ids and links where the platform makes them, never text or an address (`emit_command = [...]` at the top of the config names another program taking the same arguments). `--every` is how often to ask (`5m`, `6h`, `1d`; default `sync_every` at the top of the config, else `1h`).

**What a message may set off** is only what you fixed beforehand, from the command line; no MCP server offers `watch` or `set-rule`.

- `--at-most` (default `5m`) is how often a watch may act: a burst is one action, and one that fails is tried again at that pace.
- `--tell macos:` (or `ntfy:`, any reference) sends a notice each time a command ran or an event was emitted. A watch with either needs it, or `tell = "macos:"` at the top of the config, or `--tell none`. `correspond rules` keeps the latest runs of every rule.
- A name is no proof of who wrote. A message whose sender check failed (`forged`) is never acted on, and a command or event (of a watch, or of a rule made with `set-rule`) takes proven senders only, unless the match names a grade (`*?grade=claimed`). The others are held: `correspond pending <rule>` shows them, and naming their grade releases them. An edited message still carries the name of whoever first wrote it, and a Drive file that of whoever changed it last.
- Your own messages set nothing off, unless `--own`: a command that answers in the conversation would otherwise start itself. A watch acts only on the conversation it was set on, and takes nothing from before it was set.

One scheduled job serves them all, each at its own pace: `whenthen intent-add --discovered watch-correspondences`, then `whenthen add correspond-due --intent watch-correspondences --every 1m --timeout 30m` (`correspond watch` prints the same job as one command). It runs `correspond sync --due`, which acts only on rules that have an `--at-most` (every watch does): a rule made with `set-rule` for a daily `sync` stays with that one. The reasons, and a table per channel, are in the [listening design note](https://github.com/addaix/correspond/discussions/219).

## Interrupt rules: tell me at once, for a while

An interrupt is a rule you can say in one sentence: who, about what, on which channel, and for how long. It sends a notice with priority to one address, and ends by itself.

```console
$ correspond interrupt family --said "tell me at once when family writes, for 3 days" --group family --lasting "3 days" --dry-run
family would interrupt you when anyone in family writes, until Sat 26 Dec 2026, 18:00
$ correspond interrupt lease --said "anything about the lease until new year" --about "the lease" --where email --until 2026-12-31
$ correspond interrupts            # those in force, when each last fired, and why one may stay silent
$ correspond interrupts --old      # those that expired, were cancelled or changed
$ correspond interrupt-cancel family
```

```toml
interrupt_to = "ntfy:"                    # the only place an interrupt is sent to
topic_judge = "mypackage.topics:judge"    # only for --about: judge(about, items) -> one number from 0 to 1 per item
# or a program, given {"about": ..., "items": [...]} on stdin: topic_judge = ["/path/to/judge", "--fast"]
[groups]
family = ["ada@example.org", "Grace Example"]
```

- All the conditions given must hold, and at least one is needed. A name matches the sender's display name, which anybody can choose on email: prefer an address. The notice says when a sender is not proven.
- The notice gives the rule's name and how many messages came, never a message or what you said.
- A subject is judged by the function or program you name, on the queued messages (de-identified when your copies are). `[interrupt_costs]` sets what a `needless_notice` and a `missed_message` cost (1 and 2 by default), from which the threshold follows. When the judge fails twice, the messages are told as not checked, so that no text can mute a rule.
- A rule fires when a sync sees the message, at most every 5 minutes, so schedule `correspond sync --due` every few minutes and give the subscription a short pace. `interrupts` says when nothing looks there often enough, and why a rule cannot fire.
- What was sent before the end still interrupts when it is seen after: a rule leaves once every source it follows was read past its end (a source that cannot be read is given 7 days). The sync that ends a rule says so.
- A name in use is refused without `--replace`, which says what it replaces. There can be 20 rules, 5 of them with a subject.
- Interrupt rules have their own store: they never touch your processing rules. Setting and cancelling are command-line acts, never exposed by `correspond-mcp`: a message's content can never create, change or extend a rule.

## Subscriptions: local copies kept up to date

```bash
correspond subscribe github:owner/repo --name repo --context project   # follow a conversation
correspond sync                       # update every local copy (or: correspond sync repo)
correspond search "release" --name repo
correspond thread team 1760000010.000100                   # a message and the rest of its thread, from the local copy
correspond window repo 2026-12-01T09:00:00Z --minutes 30  # what was sent around a time, from the local copy
correspond set-rule decisions "Record each decision as an ADR." --context project
correspond pending                    # work items the rules queued, for an agent
correspond done decisions             # settle them
```

A subscription follows a reference under a name and a context. `sync` brings each one's local copy up to date (one record per message, under the data root's `copies/`), from its own cursor on channels that listen and from the newest copied message on channels that only read (and on Signal and Telegram, whose listen hands each message to one consumer); it is idempotent, only reads the channels (a rule with `--notify` then sends its notice), and runs take turns on a lock. Processing rules (a context glob, a routing pattern, instructions in words, and optionally one action: a command that gets the items as JSON on stdin, `--notify` or `--emit`, with `--at-most` and `--tell` as in a watch) turn new and changed messages into work items. With `deidentify = "module:attr"` at the top of the config file (for example `"nyms.text:pseudonymise_texts"`, with `deidentify_project = "correspond"`), every new or changed message's text, title, author names, attachment names and, for a Drive file, path are de-identified before they are stored, and a message's second, HTML form (`native.html`) is left out (its words are the text when the plain form is blank, without links and images; a plain form that only says that the message needs an HTML reader is all that is kept; an email that has only an HTML form keeps it as its body, de-identified as text), so the copies, the queue and the rules' commands hold surrogates in those fields (not in the others: addresses, an email's recipients, ids and the file names made from conversation ids, links, and what else an adapter keeps in `native`); rules still match the original, a search de-identifies its query the same way, and switching it on or changing it rewrites what is already kept. A copy that an earlier version de-identified keeps the fields it was stored with until its message changes; `correspond rewrite-copies` says how many copies and work items still hold a message's HTML form or a Drive file's path as it came, and `--write` de-identifies those two (it cannot be undone); a body that is HTML, which versions up to 0.0.126 de-identified with its markup, is only counted. correspond has no scheduler: a scheduler runs `python -m correspond sync` (everything) or `sync --due` (only what its pace says is due), which exits 0 when every subscription synced, 1 when a retry can fix what failed, and 2 when the operator must act. The `correspond-subscriptions` skill has the whole procedure, the environment an unattended run needs included.

**How a channel reports a deletion, for every channel, plugins included:** a `message.deleted` event from `listen` (Slack, Discord), or a read message whose `native` sets `revoked` or `deleted` (WhatsApp desktop, wacli, WhatsApp exports). A fetched message whose `native` has `revoked` set means: the message with this id was deleted. `sync` marks its stored copy `native["deleted"]` (the words are kept) and queues nothing. `native` `deleted` means the same when a copy with that id is stored or comes in the same read. Otherwise it is a placeholder for a deletion that names no stored message, such as a WhatsApp export's "This message was deleted." row, whose id is its own: it is kept, shown by `search` and `thread` with `include_deleted`, and never queued for the rules. A message read again without its edit time keeps the `edited_at` its copy had, as long as its words are unchanged.

## Configuration

`correspond requirements <channel>` lists everything a channel reads: each setting's environment variable, what it is, where to get it, and where its value currently comes from (`env`, `keychain`, `config`, `default`, `missing`), never the value.

- **Secrets** (tokens, passwords, the ntfy topic) come from their environment variable or, on macOS, a Keychain item (`security add-generic-password -s correspond-telegram-token -a correspond -w`). They are never read from the config file.
- **Other settings** may also go in `~/.config/correspond/config.toml` (or `$CORRESPOND_CONFIG`), one table per channel:

  ```toml
  [email]
  imap_host = "imap.example.org"
  smtp_host = "smtp.example.org"
  trusted_authserv_ids = ["mx.example.org"]
  own_domains = ["example.org"]           # recipients elsewhere are external
  lists = ["@lists.example.org"]          # list addresses, or a whole list server

  [ntfy]
  topic_keychain_service = "my-ntfy-topic"
  denies_anonymous_read = true            # only if your server's auth-default-access denies reads
  cache_duration = "12h"
  ```

- **`before_send`**, at the top of the config file (before any table), names the check every write runs, as `"module:attr"`. The check is a callable `before_send(ref, draft, audience, *, operation, dry_run, message_id, **context)`. It returns to let the write go ahead, or raises `correspond.errors.Refused(reason, **details)` or `correspond.errors.NeedsApproval(reason, **details)`. Accept `**context`, so that later context keys do not break it. liaise supplies one:

  ```toml
  before_send = "liaise.vet:before_send"
  ```

  It is imported when a write first needs it, in correspond's own Python: when correspond is installed as a tool (`uv tool install correspond`), whatever the check imports goes in with it (`uv tool install correspond --with pyyaml`), or every write stops with `before_send_failed`. Leave it out and the default (`correspond.outbound:notice`) only shows the audience. A `before_send` key inside a table is refused rather than ignored. A Python caller can pass `before_send=` to the write functions instead; the command line and the MCP tools cannot.
- **`held_command`**, at the top of the config file, is an argv list (`held_command = ["/path/to/approvals-tool", "--card"]`) that shows a held write on the operator's approval surface (an approvals page, a phone notification). When a write is first kept, correspond runs it with one more argument, the release key `<draft id>:<32 hex characters>`, and the card on stdin. The key is a secret between correspond and the approval surface: whoever holds it can send the write. It is given to this command only, never stored (the record keeps its SHA-256 and an HMAC binding the write and its options to it) and never shown. The card: `Post to <ref>`, `Held: <reason>`, then `Title:`, `Reply to:`, `Priority:`, `With:` (native fields, `notify`, copies, attachments) and `Checks at release:` (audience policy, `seen_through`, overrides) when there are any, each value on one line, then the line `--- text (as it will be sent) ---` and the whole text. A text longer than 40000 characters is kept but not shown (`approval_error`). A check that sets `card_text` on its `NeedsApproval` has that text shown instead (secrets masked, say), with a line saying the original is what will be sent; the `Title:`, `Reply to:` and `With:` values are then not shown either. The check's reason (`Held:`) is shown as the check gave it, so a check must not quote what it masks. No shell, a 20 s timeout. Its first line of output is kept as the write's `approval` (read `in Approvals: <url>`) only when it is a clean `http`/`https` link (one line, at most 300 characters, no space or control character), and then only its scheme, host and path, plus its `#fragment` when that is plainly safe (at most 128 characters, only `A-Za-z0-9._~/-`, so a link to one card on a page keeps pointing at the card; the query is always dropped), provided they hold no run of 8 characters of the key; otherwise the write reads `queued for the operator's approval`. Its exit status is read: 0 means shown; 3 means the write's action is already settled on the approval surface (the write stays kept, is not shown again, and the result says `already settled on the approval surface; not shown again`); 4 means a card for this write already waits there with other text (the result says it waits but shows an earlier text); any other status is a failure. A failure is kept as `approval_error` (`the approval command failed (exit N)`, with one line of what it said unless that line holds part of the key), the key given to it is withdrawn (a release with it says the card was withdrawn and sends nothing), and the write stays kept. A held write with a key is shown once: held again, it is not shown again, unless another send of the same text went, or may have, since its card was shown; one whose showing failed, or that was held before `held_command` was set, is shown at its next hold. A value that is not a list of strings is reported, never run. The command the approval surface runs on Approve is `correspond release KEY`.
- **Requiring a check.** An unattended caller that promises every write was checked (a connector, a scheduled job) should not depend on a config line being present. `correspond send … --require-check`, `require_check=True` on the Python write functions, or `CORRESPOND_REQUIRE_CHECK=1` in the environment makes a write whose check would be the default `notice` (left out, or named explicitly) stop with `before_send_unavailable` instead of going ahead. Any value of the variable other than empty, `0`, `false`, `no` or `off` turns it on, and an argument cannot turn off what the environment turned on. The MCP tools do not offer the argument: set the variable in the server's environment. `notice` under another name (a partial, a bound `__call__`, a `functools.wraps` wrapper) counts as `notice`, and the plan names it `correspond.outbound:notice`; a function of your own that checks nothing still counts as a check, since whoever writes the config chooses it. A send replayed by its `idempotency_key` posts nothing and runs no check: the earlier result says which check it went out under. `correspond-channel --relay-to` refuses to start when the variable is on and no real check is configured, since every relayed prompt would be stopped.

- **State** (cursors, the Telegram log, web inbox reports, stored Slack events) lives under `~/.local/share/correspond/` (or `$CORRESPOND_DATA_DIR`), one folder per kind, never in a repository. The data root and each folder in it are the owner's only (mode `0o700`): a new one is created so, and one an older version created with a wider mode is tightened the first time it is used (a folder you do not own is left alone, with a warning; an existing folder other than the default one that you name as the data root keeps its own mode, whoever owns it, since it may hold more than correspond's state). `correspond requirements <channel>` says when other accounts of the machine may be able to read the config file.

## The web inbox

A web page posts feedback to a small ASGI collector; `webinbox:<site>` reads what it stored. The app binds nothing itself: run it on localhost behind your own server.

```bash
pip install uvicorn
export CORRESPOND_WEBINBOX_SITES=example-site CORRESPOND_WEBINBOX_ORIGINS=https://app.example.org
export CORRESPOND_WEBINBOX_SECRET=...   # shared with the host application's server
uvicorn --factory correspond.channels.webinbox:app_from_env --host 127.0.0.1 --port 8765
```

The rate limit applies per visitor address. uvicorn already reports the visitor for a proxy on the same host (its `--forwarded-allow-ips` default); for a proxy elsewhere, set `CORRESPOND_WEBINBOX_TRUSTED_PROXIES` to the number of proxies in front, or every visitor shares the proxy's limit. Forwarded addresses are believed only from a non-public connection, and IPv6 visitors are limited per /64. Several sites on one collector need a secret each, `CORRESPOND_WEBINBOX_SECRET_<SITE>` (the site name upper-cased, `-` as `_`) or a Keychain item `correspond-webinbox-secret-<site>`, so that no site's server can sign identities for another. The shared `CORRESPOND_WEBINBOX_SECRET` serves a single site only, and `correspond requirements webinbox` reports a configuration the collector would refuse.

`POST /example-site/reports` takes JSON with a required `text` and optional `name`, `email`, `page`, `context`, `attachments` (base64, stored by SHA-256, referenced rather than inlined) and `identity`. Without `identity` a report is `claimed`. The host application's server can sign its logged-in user, which makes the report `bound`:

```python
from correspond.channels.webinbox import sign_identity

identity = sign_identity(
    secret, "example-site", user_id, name=display_name
)  # put this in the page
```

Any server language can do the same: HMAC-SHA256, hex, over the lines `v1`, site, issued-at (Unix seconds), user id, name, email. An invalid or expired signature is refused (401) and nothing is stored. The collector also enforces the origin allowlist (with CORS preflight), a per-client rate limit, and size and media-type limits.

## Routing

```python
from correspond import metadata_rule, route

decision = route(
    message,
    bindings={
        "github:example/app?labels=partner:*": "subject:app"
    },  # 1. where it arrived
    threads={"github:example/app#12": "case:7"},  # 2. what it continues
    rules=[metadata_rule("queue:urgent", labels="priority:high")],  # 3. what it carries
    classifier=None,  # 4. optional, last
)
decision.target, decision.rule, decision.reason
```

The rules are yours; correspond runs them in that order and says which one decided. Nothing matched returns `None`: the message is unrouted. Check bindings when you load them: `check_binding(pattern)` lists what would make one never match, such as an unknown channel, or `?label=` where GitHub messages carry `labels`.

## Python

```python
import correspond

messages = correspond.read("github:octocat/hello-world#1")
messages[0].author.handle, messages[0].authenticity.grade

result = correspond.send(
    "email:someone@example.org", "It is fixed.", title="The export", dry_run=True
)
result.plan

for event in correspond.listen("webinbox:example-site"):
    ...

correspond.register_channel(
    MyChannel()
)  # anything with name, capabilities, parse_ref and the operations it has
```

`correspond.testing.FakeChannel` is an in-memory channel for tests, and `python -m correspond.testing` runs the CLI with it registered as `fake`.

## What the sender actually wrote

A reply body carries the whole conversation beneath it, so anything built from raw bodies (a summary, a profile, a search) mostly measures the people being quoted. `correspond.authored` keeps the sender's own words:

```python
from correspond.authored import authored, authored_thread

found = authored(body)
found.text, found.signature, found.quoted, found.forwarded

# Answers written inside the quote ("Responses below.") need the earlier messages:
for part in authored_thread([first_body, reply_body]):
    part.full_text  # top text + recovered inline answers
```

It recognises reply headers in English, French, German, Swedish, Spanish, Italian and Dutch clients (Gmail's `On … wrote:`, Outlook's `From: … Sent: …` block, `-----Original Message-----`), forwards, mobile footers, contact blocks after the sign-off, and legal disclaimers; the sign-off itself stays in the text. Other vocabularies go in through `markers=`. On the CLI: `correspond authored - < body.txt` and `correspond authored-thread thread.json --author someone@`.

## MCP

```bash
pip install "correspond[mcp]"
```

```json
{"mcpServers": {"correspond": {"command": "correspond-mcp"}}}
```

The server exposes the reading tools, including `subscriptions`, `search`, `pending` and `sync` (which over MCP never runs the rules' commands). The tools that change correspond's own state (`subscribe`, `unsubscribe`, `remove-rule`, `done`) come with `--allow-send`, and `set-rule` never: a rule's command is executed. The writes (`send`, `edit`, `react`, `upload`, and the rest) are exposed only when the operator starts it with `correspond-mcp --allow-send`, and over MCP a write that does not say `dry_run` is a dry run: a real send takes `dry_run: false` in the call (the CLI and Python keep their own default). The data root is the server's, never the model's.

**One server per audience.** `--channels a,b` serves only those channels, built-in names or accounts (a second Slack workspace declared as `[accounts.acme] channel = "slack"` is the channel `acme`). A tool must then name its conversation or channel, from a listed channel; any other is refused (`error_kind: permission`), and the tools that span every channel (`search`, `sync`, `subscriptions`, `pending`, ...) are not served. So a workspace that belongs to a client can be served only in that client's project folders, while every other session sees the team's own workspace:

```bash
claude mcp add --scope user team -- correspond-mcp --channels slack     # every project
claude mcp add --scope local acme -- correspond-mcp --channels acme     # run in the client's project folder
```

## Claude Code channel

`correspond-channel` (same `mcp` extra) is an MCP server that pushes new messages on the conversations you name into a running Claude Code session, as a [channel](https://code.claude.com/docs/en/channels-reference). Each new message from an allowlisted sender arrives as `<channel source="correspond" channel="github" conversation="github:example/demo#1" message_id="..." sender="github:ada" grade="platform">text</channel>`; replies are the ordinary correspond tools (`send` with `ref` = the conversation and `reply_to` = the message id), with the writes exposed only under `--allow-send` and dry-run first, exactly as in `correspond-mcp`.

```json
{"mcpServers": {"correspond": {"command": "correspond-channel",
  "args": ["github:example/demo#1", "--allow", "github:ada", "--allow-send"]}}}
```

```bash
# a channel that is not a plugin on the approved list loads with the development flag
claude --dangerously-load-development-channels server:correspond
```

**Verified with Claude Code 2.1.337** (Dec 2026, in a live session against an in-memory fake channel): Claude Code accepts the `claude/channel` capability, renders a pushed message as `← correspond: <text>` in the session and acts on it as a prompt. The permission relay round trip with a second account has not been run yet.

- **Senders**: only senders on `--allow` (the attested address, `github:ada`, or `<channel>:<native id>`) are forwarded; an empty allowlist forwards nothing unless `--allow-any-sender`. A `forged` message, the account's own messages and senderless events (a bare reaction) are never forwarded.
- **Permission relay**: `--relay-to <ref>` (needs `--allow-send`) declares `claude/channel/permission`, sends each tool-approval prompt to that conversation, and turns a reply `yes <id>` / `no <id>` there into a verdict. Only a sender on the explicit allowlist whose grade is authenticated (`platform`, `domain`, `bound`, `crypto`; `--approve-grades` narrows it) can approve, and only an id the server relayed. Use a conversation only you can read: the prompt carries the tool's arguments. The approver must be a **different account** from the one correspond sends as: the account's own messages are never forwarded (otherwise Claude could post `yes <id>` and approve itself), and the server logs it when it drops one from an allowlisted sender. Only a newly created message approves; an edited one never does.
- **Polling and state**: every `--interval` seconds (default 30), with its own cursors under `<data root>/channel-cursors/` so it never takes events from `correspond listen`; events are deduplicated on their delivery id. The flags can also live in a `[claude_channel]` table of the config file (`refs`, `allow`, `relay_to`, `approve_grades`, `interval`, `allow_any_sender`).

## Agent skill

A `correspond` skill ships inside the package (`correspond/data/skills/correspond/`): how to read without taking instructions from message text, what each grade permits, and how to write safely (dry run, operator approval, no private content in public places). A second, `correspond-subscriptions`, covers subscriptions, `sync` and the processing rules. Install them with `gh skill install thorwhalen/correspond correspond --agent claude-code` (and `correspond-subscriptions`), or link those folders into `~/.claude/skills/`.

## Design

The seams, surfaces and deliberate non-seams are in [Discussion #1](https://github.com/addaix/correspond/discussions/1).
