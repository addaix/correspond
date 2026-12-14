# correspond.channels.wacli

WhatsApp, live and read only, as a linked device, through wacli: a separate program, linked to the phone as a device, that keeps the chats in its own local store.

correspond never speaks WhatsApp’s protocol and adds no dependency: it runs the `wacli`
command ([https://github.com/openclaw/wacli](https://github.com/openclaw/wacli), MIT, built on whatsmeow) through the `run=`
seam, always with `--read-only --json` except for the one-shot `sync` that brings
wacli’s store up to date. Nothing is ever sent, deleted, backfilled or downloaded.

The channel is `whatsapp-linked` (the platform and how it is reached, so another
program behind the same seam keeps every stored reference). References:
`whatsapp-linked:*` is every chat; `whatsapp-linked:<jid>` is one (`<number>@s.whatsapp.net`
for a person, `<id>@g.us` for a group).

A poll is cheap when nothing happened: after the sync, it reads wacli’s change journal
(`messages changes --since <checkpoint>`, local, no network), and fetches message
content only for chats the journal names. The cursor is wacli’s checkpoint.

Using an unofficial client is against WhatsApp’s terms of service (no reverse
engineering), read-only use included; the account can be disabled. The operator decides.

### Classes

| [`WhatsAppLinked`](#correspond.channels.wacli.WhatsAppLinked)(\*[, run, clock, name])   | WhatsApp chats read through the `wacli` command; nothing is sent.   |
|-------------------------------------------------------------------------------------------|---------------------------------------------------------------------|

### *class* correspond.channels.wacli.WhatsAppLinked(\*, run=<function run>, clock=<built-in function time>, name='whatsapp-linked')

Bases: [`object`](https://docs.python.org/3/builtins/functions.html#object)

WhatsApp chats read through the `wacli` command; nothing is sent.

#### audience(ref, `*`, draft=None)

Who reads a chat, from its kind alone: a person’s chat is named, a group’s a group.

* **Return type:**
  [`Audience`](correspond.model.html.md#correspond.model.Audience)

#### *property* capabilities *: [Capabilities](correspond.model.html.md#correspond.model.Capabilities)*

Read and poll what the linked device received; no writes.

#### parse_ref(id)

`*` for every chat, or a chat’s JID.

* **Return type:**
  [`ConversationRef`](correspond.model.html.md#correspond.model.ConversationRef)

#### poll(ref, `*`, cursor=None, limit=None)

New, changed and deleted messages since `cursor` (a wacli checkpoint); a first poll reads back a day.

#### read(ref, `*`, since=None, limit=None)

The chat’s messages (every chat’s, for `*`) in wacli’s store, oldest first.

* **Return type:**
  [`list`](https://docs.python.org/3/builtins/stdtypes.html#list)[[`Message`](correspond.model.html.md#correspond.model.Message)]
