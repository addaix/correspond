# Listening: design note

*December 2026, branch `claude/listening-capabilities`.* What each channel can tell us and how, how to say "listen to this, and when that happens, notify me or start something", and what is left to do.

## In short

- **Most of it existed.** correspond already had `listen` on ten channels, Slack push (Events API) and Socket Mode, a Discord gateway window, webhook receivers for GitHub and Telegram, subscriptions, and rules that run a command on new messages.
- **Four things were missing** and are now built: a record of which channels push and which must be asked; a pace per subscription; rules that notify or emit an event; and one call, `watch`, that ties them together. Drive now listens, and email can wait on IMAP IDLE.
- **One scheduled job serves everything.** whenthen runs `correspond sync --due` every minute; correspond asks each source only when its own pace says so. No new daemon and no cron entry per source.

## How to use it

```bash
correspond listen-routes            # every channel: poll, held or push; built or only offered; what is in use
correspond listen-routes slack

# "listen to this, and when this happens, notify me"
correspond watch github:owner/repo --name reviews --match '*?author=github:ada' --notify ntfy: --every 10m
# "... run this" (the messages arrive as JSON on stdin)
correspond watch 'email:?folder=Invoices' --name invoices --command "python -m mytool.invoices" --every 1h
# "... start a scheduled job"
correspond watch gdrive:<folder id> --name shared-docs --emit docs.changed --every 5m
whenthen add read-docs --command "python -m mytool.docs" --on-event docs.changed --event-subject shared-docs

# once per machine: the job that serves every watch and subscription
whenthen intent-add --discovered watch-correspondences
whenthen add correspond-due --intent watch-correspondences --every 1m --timeout 30m --dry-run   # read it back, then without --dry-run
```

`--every` takes one number and a unit (`5m`, `6h`, `1d`), a minute at least. A subscription without one uses `sync_every` at the top of the config file, else `1h`. To raise the frequency of one source, run `watch` again with the same name and another `--every`, or `subscribe` again. In Python: `correspond.subscriptions.watch`, `sync(due=True)`, `correspond.listening.describe`.

## Per channel

"Held" is an outgoing connection the service speaks on: no public address, but news arrives only while it is open.

| Channel | Listen, before this work | What the service offers | What push or held needs | Gap, and what was done |
|---|---|---|---|---|
| `github` | poll; a webhook receiver for discussion comments | webhooks for most events [1]; a notifications inbox meant for polling, with `X-Poll-Interval` [2] | public HTTPS; an always-on receiver; failed deliveries are not redelivered [3] | Issues and pull requests are still polled when the webhook is on. Left: polling is enough at these paces |
| `email` | poll by UID | IMAP IDLE [4]; Gmail `watch` through Pub/Sub [5] | IDLE: an open connection, re-issued within 29 minutes. Gmail: a Cloud project and topic, `watch` renewed at least every 7 days; a pull subscription avoids the public address | **IDLE built** (`delivery = idle`). Gmail `watch` recorded as offered |
| `slack` | poll; push (Events API); held (Socket Mode) | the same [6][7] | Events API: public HTTPS, an answer within 3 s, three retries. Socket Mode: an app-level token, at most 10 connections | None for listening |
| `gdrive` | none (read only) | `changes.watch` [8] | public HTTPS with a valid certificate; at most 7 days, no automatic renewal; the notification does not say what changed | **Polling listen built**. Push recorded as offered |
| `discord` | poll; held (gateway window) | gateway; webhook events do not carry ordinary server messages [9] | the Message Content intent | None |
| `telegram` | poll (`getUpdates`); push (webhook) | the same, one or the other; updates kept 24 h at most [10] | public HTTPS, an always-on receiver | None |
| `signal` | held (WebSocket of the REST API) | the same | the REST API running and linked | None |
| `webinbox` | the page pushes to our collector; listen reads the store | (ours) | the collector running | None |
| `gforms` | poll | watches through Pub/Sub [11] | a Cloud project and topic; renewed weekly | Recorded as offered |
| `whatsapp-linked` | poll (`wacli sync --once`), or read the store a `wacli sync --follow` keeps current | an unofficial client; nothing official for a personal account | `--follow` running | None |
| `whatsapp-desktop` | poll (local store) | nothing | Full Disk Access | None |
| `ntfy` | none (send only) | JSON, SSE or WebSocket stream; `poll=1&since=` [12] | the topic | Recorded as offered. Would let a phone answer by publishing |
| `whatsapp` (exports), `macos`, `apprise`, `webhook` | none | nothing to listen to | | Not applicable |

The table in code is `correspond/listening.py` (`ROUTES`), and it is the only one: the adapters' `listen_modes` are read from it, and a test checks that they agree. A second Slack account only polls.

## Decisions

1. **whenthen owns when; correspond owns what is due.** The package meant by "Where When" is addaix/whenthen (`thorwhalen/whenwhere` checks itineraries). It has the clock, catch-up after sleep, run records, failure reports and events. correspond keeps only a pace per subscription and answers "is it time?" (`sync --due`). *Rejected:* one whenthen job per source. All of them would queue on correspond's one sync lock, and a pace belongs with the route it depends on.
2. **`watch` is a subscription plus a rule.** Both existed, so `watch` adds no second mechanism. If the conversation is already followed, that subscription is reused, so nothing is fetched twice. Messages from before the call never trigger it.
3. **A rule acts in one way**: `command`, `notify` or `emit`. Two actions on the same messages are two rules, so one failing never repeats the other. The seam is `actions=` on `subscriptions.sync`: a mapping from those names to `(rule, items) -> CommandResult`. Items stay pending until the action succeeds, so delivery is at least once and a notice can repeat after an unclear failure.
4. **A notice never quotes a message.** It carries the operator's own words and a count per channel, because a notification topic is often readable by anyone who knows its name. It goes through `ops.send`, so the outbound rulebook and the `before_send` check apply. Our own messages never raise a notice, so a watch cannot answer itself.
5. **An event carries references, not text**: ids, conversations, links and a count. The job reads the text from the local copy, where de-identification has applied. The event's id is made from its items, so whenthen drops a repeat. If no job listens, the items stay pending and the sync says so.
6. **Drive polls by comparing listings.** The cursor holds one fingerprint per file. A modification date alone misses files moved in or uploaded with their old date, and cannot show a removal. Push would need a public address and weekly renewal, and a listing would still follow.
7. **IDLE is a bounded window inside `listen`, not a daemon**, like Slack's Socket Mode and Discord's gateway. It serves `correspond listen` and `correspond-channel`. `sync` never waits on it, because it holds the lock the other subscriptions need. The window uses a second connection and drops it, since `imaplib` cannot read on after a timeout.
8. **Over MCP** the routes are readable, and `watch` and `set-rule` are never offered: both set something correspond later executes or sends. A sync over MCP still runs no action.

### How fast is it?

With the job at `--every 1m`, a polled source is acted on within its pace plus about a minute. For a source with a push receiver (`slack` with `events`, for example), set `--every 1m`: reading the receiver's store is local and costs no request, so news is acted on within one to two minutes. For seconds rather than minutes, see "What remains".

## What changed for existing users

- `Capabilities.listen_modes` now holds route names: Slack's `("poll", "push")` is `("poll", "events", "socket")`; GitHub adds `webhook`, email `idle`, Signal `websocket`, and the web inbox says `collector`.
- `gdrive` grades `listen` full. A folder already followed is read once more from its newest copy and then listened to; its messages gain `native.version`, so those that are read again are rewritten once, without queuing work.
- `sync` without `--due` does what it did. With `--due`, outbound drafts are read back at the default pace, not every minute.
- A rule may now send a notice, so a sync can send. Before, it never did.

## Tests, and what is untested

`tests/test_listening.py` covers all of this offline: fakes for the channels and Drive, a scripted IMAP server on localhost driven by the real `imaplib`, and the real whenthen in a temporary data root (skipped where whenthen is not installed).

Not tested against a live service:

- **IDLE** with Gmail or any real server, over TLS or with OAuth.
- **Drive** listening with a real service account. The fake returns whole listings; a real folder that stops being shared must answer with an error, not an empty list, or its files would be reported deleted.
- **A scheduled run**: whenthen's clock was not installed, so `--every 1m` was only shown as a dry run.
- **A real notice** through ntfy.

## What remains

| Item | Why it waits |
|---|---|
| The receivers wake the sync: after storing a delivery, `correspond-slack-events` and the others emit `correspond.received`, and a whenthen job runs `sync` at once | The way to act within seconds. Small, but it matters only once a receiver runs |
| Gmail `watch` with a Pub/Sub pull subscription | Needs a Cloud project, a topic, an OAuth client and a daily renewal job |
| Listening on `ntfy` | Would let a phone answer by publishing to a topic |
| Links in notices, opt-in for private topics | Decision 4 leaves them out for every topic |
| A failing rule is tried at every tick under `--due` | Harmless for a notice; a slow failing command may need its own pace |

No open branch, issue or pull request here overlapped with this work when it was done. Slack issues #207, #210 and #211 concern search, directories and audience, and Slack's code was not changed beyond `listen_modes`.

## Proposed for whenthen

Nothing here depends on these.

1. **`emit --require-listener`**: exit 1 when no job listens or none took the event. Today the exit status is 0 with a note, so correspond reads the JSON answer.
2. **More than one trigger per job** (`--every 1h --on-event correspond.received`): push with polling as the fallback would then be one job, not two.
3. **Docs**: its skill adds `update-correspondences` by hand. correspond now offers that entry and `watch-correspondences` through the `whenthen.intents` entry point, so `whenthen intent-add --discovered watch-correspondences` is enough.

## References

Read on 23 December 2026.

1. [GitHub: About webhooks](https://docs.github.com/en/webhooks/about-webhooks)
2. [GitHub: REST notifications](https://docs.github.com/en/rest/activity/notifications)
3. [GitHub: Handling failed deliveries](https://docs.github.com/en/webhooks/using-webhooks/handling-failed-webhook-deliveries)
4. [RFC 2177: IMAP4 IDLE](https://www.rfc-editor.org/rfc/rfc2177.html)
5. [Gmail API: Push notifications](https://developers.google.com/workspace/gmail/api/guides/push)
6. [Slack: Events API](https://docs.slack.dev/apis/events-api/)
7. [Slack: Socket Mode](https://docs.slack.dev/apis/events-api/using-socket-mode/)
8. [Drive API: Push notifications](https://developers.google.com/workspace/drive/api/guides/push)
9. [Discord: Webhook events](https://docs.discord.com/developers/events/webhook-events)
10. [Telegram Bot API: Getting updates](https://core.telegram.org/bots/api#getting-updates)
11. [Forms API: Push notifications](https://developers.google.com/workspace/forms/api/guides/push-notifications)
12. [ntfy: Subscribe via API](https://docs.ntfy.sh/subscribe/api/)
