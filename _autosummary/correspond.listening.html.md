# correspond.listening

How each channel can tell that something happened: by push, over a held connection, or only when asked.

A **route** is one way news of a channel reaches correspond. Its `kind` is one of
`LISTEN_KINDS`:

- `poll`: correspond asks, at the pace a scheduler sets; news waits for the next question;
- `held`: correspond opens an outgoing connection and the service speaks on it; no public
  address is needed, but news arrives only while the connection is open;
- `push`: the service calls an address of yours, so a receiver must be running there.

`status` is `built` (correspond implements it) or `offered` (the service has it,
correspond does not). `select` is the setting that turns a built route on; a channel’s
first route is the one used when nothing is set. [`ROUTES`](#correspond.listening.ROUTES) is the one table: the
adapters’ `Capabilities.listen_modes` are the names of its built routes, and the
`listen-routes` tool shows it with the route in use.

```pycon
>>> [r.name for r in ROUTES["slack"]], ROUTES["slack"][1].kind
(['poll', 'events', 'socket'], 'push')
>>> ROUTES["macos"]
()
```

### Module Attributes

| [`ROUTES`](#correspond.listening.ROUTES)   | the channel only sends, or only reads.   |
|-----------------------------------------------------------|------------------------------------------|

### Functions

| [`built`](#correspond.listening.built)(channel)                  | The names of the routes correspond implements for a built-in channel: its adapter's `listen_modes`.   |
|----------------------------------------------------------------------------------|-------------------------------------------------------------------------------------------------------|
| [`describe`](#correspond.listening.describe)(channel, \*[, config]) | A channel's routes as records, each with `in_use`: whether the settings select it.                    |

### Classes

| [`ListenRoute`](#correspond.listening.ListenRoute)(\*, name, kind[, status, select, ...])   | One way a channel's news arrives, and what it takes.   |
|-------------------------------------------------------------------------------------------------------|--------------------------------------------------------|

### *class* correspond.listening.ListenRoute(`*`, name, kind, status='built', select=None, needs='', renewal='', note='')

Bases: [`object`](https://docs.python.org/3/builtins/functions.html#object)

One way a channel’s news arrives, and what it takes.

#### needs *: [str](https://docs.python.org/3/builtins/stdtypes.html#str)* *= ''*

What it needs beyond the channel’s own credentials.

#### renewal *: [str](https://docs.python.org/3/builtins/stdtypes.html#str)* *= ''*

What must be renewed or kept running for it to go on.

#### select *: [tuple](https://docs.python.org/3/builtins/stdtypes.html#tuple)[[str](https://docs.python.org/3/builtins/stdtypes.html#str), [str](https://docs.python.org/3/builtins/stdtypes.html#str)] | [None](https://docs.python.org/3/builtins/constants.html#None)* *= None*

nothing to set.

* **Type:**
  `(setting key, value)` that selects a built route; `None`

### correspond.listening.ROUTES *: [dict](https://docs.python.org/3/builtins/stdtypes.html#dict)[[str](https://docs.python.org/3/builtins/stdtypes.html#str), [tuple](https://docs.python.org/3/builtins/stdtypes.html#tuple)[[ListenRoute](#correspond.listening.ListenRoute), ...]]* *= {'apprise': (), 'discord': (ListenRoute(name='poll', kind='poll', status='built', select=('listen_via', 'rest'), needs='', renewal='', note=''), ListenRoute(name='gateway', kind='held', status='built', select=('listen_via', 'gateway'), needs="the bot's Message Content intent", renewal='nothing: each listen resumes the session for a window of listen_wait_s quiet seconds', note="also sees edits and deletions; Discord's webhook events do not carry ordinary server messages")), 'email': (ListenRoute(name='poll', kind='poll', status='built', select=('delivery', 'poll'), needs='', renewal='', note=''), ListenRoute(name='idle', kind='held', status='built', select=('delivery', 'idle'), needs='a server that advertises IMAP IDLE (Gmail does)', renewal='nothing: each listen opens its own window of listen_wait_s seconds', note='a listen that finds nothing new waits for the server to announce mail; sync does not wait. correspond-channel asks its references in turn, so there a wait delays the others'), ListenRoute(name='gmail-watch', kind='push', status='offered', select=None, needs='Gmail only: a Google Cloud project with a Pub/Sub topic the service may publish to, and an OAuth client for the Gmail API; a pull subscription needs no public address', renewal='watch must be called again at least every 7 days (Google advises daily)', note='a notification carries a history id, not the message; Google says it may be delayed or dropped, so polling stays as the fallback')), 'gdrive': (ListenRoute(name='poll', kind='poll', status='built', select=None, needs='', renewal='', note='lists the folder and compares it with the last listing: one request per subfolder'), ListenRoute(name='changes-watch', kind='push', status='offered', select=None, needs='a public HTTPS address with a valid certificate', renewal='a channel lasts at most 7 days for changes (1 day for a file) and is not renewed by itself', note='a notification says that something changed, not what: a listing is still needed')), 'gforms': (ListenRoute(name='poll', kind='poll', status='built', select=None, needs='', renewal='', note=''), ListenRoute(name='watch', kind='push', status='offered', select=None, needs='a Google Cloud project with a Pub/Sub topic the service may publish to', renewal='a watch lasts a week and must be renewed', note='at most one notification every thirty seconds, without the response itself')), 'github': (ListenRoute(name='poll', kind='poll', status='built', select=('delivery', 'poll'), needs='', renewal='', note=''), ListenRoute(name='webhook', kind='push', status='built', select=('delivery', 'webhook'), needs='a public HTTPS address (your reverse proxy) in front of the receiver (correspond-github-webhook) and a webhook on the repository or organization', renewal='the receiver must keep running; GitHub does not redeliver a failed delivery', note='covers discussion comments only, which polling can miss; everything else is still polled')), 'gmail': (ListenRoute(name='poll', kind='poll', status='built', select=None, needs='', renewal='', note='asks for the mail received since the last look'), ListenRoute(name='gmail-watch', kind='push', status='offered', select=None, needs='a Google Cloud project with a Pub/Sub topic the service may publish to', renewal='watch must be called again at least every 7 days (Google advises daily)', note='a notification carries a history id, not the message; Google says it may be delayed or dropped, so polling stays as the fallback')), 'macos': (), 'ntfy': (ListenRoute(name='subscribe', kind='held', status='offered', select=None, needs='the topic (and a token where the server asks one)', renewal='the stream must stay open; poll=1&since=<id> asks once instead', note='correspond only sends to ntfy'),), 'signal': (ListenRoute(name='websocket', kind='held', status='built', select=None, needs='signal-cli-rest-api running and linked', renewal='the REST API must keep running', note='one consumer only'),), 'slack': (ListenRoute(name='poll', kind='poll', status='built', select=('delivery', 'poll'), needs='', renewal='', note=''), ListenRoute(name='events', kind='push', status='built', select=('delivery', 'events'), needs='a public HTTPS address (your reverse proxy) in front of the receiver (correspond-slack-events) and an app with event subscriptions', renewal='the receiver must keep running; Slack retries a failed delivery three times', note='also sees edits and deletions'), ListenRoute(name='socket', kind='held', status='built', select=('delivery', 'socket'), needs="an app-level token and Socket Mode on in the app's settings (no public address)", renewal='nothing: each listen opens a window of listen_wait_s quiet seconds', note="what arrives while no window is open reaches it only through Slack's retries, so listen often")), 'telegram': (ListenRoute(name='poll', kind='poll', status='built', select=('delivery', 'poll'), needs='', renewal='', note='getUpdates: Telegram keeps updates for 24 hours at most, so listen at least daily; one consumer only'), ListenRoute(name='webhook', kind='push', status='built', select=('delivery', 'webhook'), needs='a public HTTPS address (your reverse proxy) in front of the receiver (correspond-telegram-webhook), registered with set-webhook', renewal='the receiver must keep running', note='excludes getUpdates while it is set')), 'webhook': (), 'webinbox': (ListenRoute(name='collector', kind='push', status='built', select=None, needs='the ASGI collector, reachable from the page; listen reads what it stored', renewal='the collector must keep running', note=''),), 'whatsapp': (), 'whatsapp-desktop': (ListenRoute(name='poll', kind='poll', status='built', select=None, needs='', renewal='', note="reads the Mac app's local store; no network"),), 'whatsapp-linked': (ListenRoute(name='poll', kind='poll', status='built', select=('sync', 'true'), needs='', renewal='', note='each poll connects once (about 30 s), so keep its pace slow'), ListenRoute(name='follow', kind='held', status='built', select=('sync', 'false'), needs='a \`wacli sync --follow\` you keep running; a poll then only reads the local store', renewal='the phone must open WhatsApp at least every 14 days', note=''))}*

the channel only sends, or only reads.

* **Type:**
  Every built-in channel’s routes, the default one first; an empty tuple

### correspond.listening.built(channel)

The names of the routes correspond implements for a built-in channel: its adapter’s `listen_modes`.

```pycon
>>> built("email"), built("ntfy")
(('poll', 'idle'), ())
```

* **Return type:**
  [`tuple`](https://docs.python.org/3/builtins/stdtypes.html#tuple)[[`str`](https://docs.python.org/3/builtins/stdtypes.html#str), [`...`](https://docs.python.org/3/builtins/constants.html#Ellipsis)]

### correspond.listening.describe(channel, `*`, config=None)

A channel’s routes as records, each with `in_use`: whether the settings select it. Contacts nothing.

An account has its channel’s first route only (an account polls). A channel registered
from outside correspond is described by its own `listen_modes`, whose kind is known
only when it says `poll`.

* **Return type:**
  [`list`](https://docs.python.org/3/builtins/stdtypes.html#list)[[`dict`](https://docs.python.org/3/builtins/stdtypes.html#dict)]
