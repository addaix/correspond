# correspond.channels.whatsapp_desktop

WhatsApp, read only, from the WhatsApp app on this Mac: its own local store, copied, never touched.

The official WhatsApp app for macOS keeps every chat it shows in a Core Data SQLite store
(`ChatStorage.sqlite`, with names in `ContactsV2.sqlite`) in its group container. This
channel copies those files (with their write-ahead logs) into a temporary folder and reads
the copy, so the live store is never opened, locked or written, and WhatsApp can keep
running. No protocol is spoken, no device is linked and nothing is sent: the data is what
the app already holds on this machine.

Reference: `whatsapp-desktop:<chat>`, where `<chat>` is a chat’s JID
(`<number>@s.whatsapp.net` for a person, `<id>@g.us` for a group) or its name as a slug:
lower case, every run of spaces and punctuation written `-` (a chat shown as “Book Club!”
is `whatsapp-desktop:book-club`); a part of the slug works when only one chat has it.
`whatsapp-desktop:*` is every chat.

Who sent a message: a group member is an `@lid` or phone JID; its name comes from the
address book (`ContactsV2.sqlite`, by LID or JID), else the profile name the member set
(`ZWAPROFILEPUSHNAME`, shown with a leading `~` as the app does), else the first name
the group row keeps, else the JID itself. (The group row’s `ZCONTACTNAME` is empty in
current stores, which is why a join on it alone finds no names.)

System rows (group events, security notices, call records: message types 6 and 10) are left
out unless the `system` setting is true. Media come as attachments whose `ref` is
`whatsapp-desktop-media:<path inside the app's media folder>` (never an absolute path, which
would name the home folder), read in place only when asked for, never copied.

Permission: macOS shows a window (”… would like to access data from other apps”) the first
time a program opens this folder. Only a person at a terminal is ever shown it: any other run
(a schedule, an agent, a server) needs Full Disk Access beforehand, and without it is refused
here before the folder is touched (`may_open()`).

Times: Core Data counts seconds from 2001-01-01 UTC (`APPLE_EPOCH`).

The schema was read from a current store; WhatsApp-Chat-Exporter
(MIT, on GitHub and PyPI as whatsapp-chat-exporter) reads the same iOS-family store and
is the reference for the message types.

```pycon
>>> WhatsAppDesktop(store="/nonexistent").parse_ref("120363000000000001@g.us").kind
'group'
>>> slug("Book Club!  2026")
'book-club-2026'
```

### Functions

| [`slug`](#correspond.channels.whatsapp_desktop.slug)(name)      | A chat name as a reference writes it: lower case, accents dropped, runs of anything but letters and digits as `-`.   |
|------------------------------------------------------------------|----------------------------------------------------------------------------------------------------------------------|
| [`snapshot`](#correspond.channels.whatsapp_desktop.snapshot)(store) | A connection to a private copy of the app's store (contacts attached as `c`).                                        |

### Classes

| [`WhatsAppDesktop`](#correspond.channels.whatsapp_desktop.WhatsAppDesktop)(\*[, store, open_store, ...])   | WhatsApp chats read from the Mac app's local store; nothing is sent.   |
|--------------------------------------------------------------------------------------------------|------------------------------------------------------------------------|

### *class* correspond.channels.whatsapp_desktop.WhatsAppDesktop(\*, store=None, open_store=<function snapshot>, system=None, name='whatsapp-desktop')

Bases: [`object`](https://docs.python.org/3/builtins/functions.html#object)

WhatsApp chats read from the Mac app’s local store; nothing is sent.

#### audience(ref, `*`, draft=None)

Who reads a chat: a person’s chat is named; a group’s members, as the store lists them.

* **Return type:**
  [`Audience`](correspond.model.html.md#correspond.model.Audience)

#### *property* capabilities *: [Capabilities](correspond.model.html.md#correspond.model.Capabilities)*

Read and poll what the app on this Mac holds; no writes.

#### *property* excluded *: [frozenset](https://docs.python.org/3/builtins/stdtypes.html#frozenset)[[str](https://docs.python.org/3/builtins/stdtypes.html#str)]*

JIDs and name slugs, from `exclude_chats`.

A list (the config file’s form) or a comma-separated string (the environment’s).
Anything else raises rather than read every chat.

* **Type:**
  The chats this channel (or account) never reads

#### list_conversations(`*`, limit=None)

Every person’s and group’s chat (the excluded ones left out), most recently active first, each with its last message a person wrote.

* **Return type:**
  [`list`](https://docs.python.org/3/builtins/stdtypes.html#list)[[`ConversationSummary`](correspond.model.html.md#correspond.model.ConversationSummary)]

#### parse_ref(id)

`*`, a chat’s JID, or a chat’s name as a slug (see [`slug()`](#correspond.channels.whatsapp_desktop.slug)).

* **Return type:**
  [`ConversationRef`](correspond.model.html.md#correspond.model.ConversationRef)

#### poll(ref, `*`, cursor=None, limit=None)

Messages stored since `cursor`, and recent ones that were edited or deleted since; a first poll reads back a day.

The cursor holds the store’s last row number seen and a short signature of every
message of the last `EDIT_WINDOW` (at most `EDIT_WATCH_MAX`), so a message
whose text, type or caption changed after it was polled comes again: as
`message.updated` with `edited_at` set, or, deleted for everyone (WhatsApp
rewrites the row as type `deleted`), as `message.deleted`. A bare row number,
the older cursor, is accepted; it reports no edits until the next poll has
recorded the signatures. A cursor that cannot be read is logged and the poll
reads back a day.

#### read(ref, `*`, since=None, limit=None)

The chat’s messages (every chat’s, for `*`), oldest first.

* **Return type:**
  [`list`](https://docs.python.org/3/builtins/stdtypes.html#list)[[`Message`](correspond.model.html.md#correspond.model.Message)]

#### resolve(ref)

`ref` with a chat’s name replaced by its JID, so a subscription survives the chat being renamed.

A name that matches no chat, or several, is refused now (`InvalidRef`) rather than at
every later sync. A JID or `*` is returned as it is; so is a name when the store
cannot be opened (the sync says why then).

* **Return type:**
  [`ConversationRef`](correspond.model.html.md#correspond.model.ConversationRef)

#### search(ref, query, `*`, since=None, limit=None)

Messages of `ref` (every chat for `*`) whose text holds every word of `query`, newest first.

* **Return type:**
  [`list`](https://docs.python.org/3/builtins/stdtypes.html#list)[[`Message`](correspond.model.html.md#correspond.model.Message)]

#### *property* store *: [Path](https://docs.python.org/3/library/pathlib.html#pathlib.Path)*

The app’s group container (the `store=` seam, else the `store` setting).

#### *property* system *: [bool](https://docs.python.org/3/builtins/functions.html#bool)*

Whether system rows (group events, notices) are read too.

### correspond.channels.whatsapp_desktop.slug(name)

A chat name as a reference writes it: lower case, accents dropped, runs of anything but letters and digits as `-`.

* **Return type:**
  [`str`](https://docs.python.org/3/builtins/stdtypes.html#str)

### correspond.channels.whatsapp_desktop.snapshot(store)

A connection to a private copy of the app’s store (contacts attached as `c`).

The live files are only read (`shutil.copyfile`): never opened by SQLite, so never
locked or written. A copy made while the app was writing is made again.

Outside a run the copy is removed on exit. Inside `correspond.ops.one_run()`
(`subscriptions.sync` opens one around its fetches), the copy is kept and reused
while the store’s files keep the size and modification time they had when it was
made; a store that changed is copied again and the older copy removed at once, so a
run holds one copy of a store at most; it is removed when the run ends (#159).

* **Return type:**
  [`Iterator`](https://docs.python.org/3/library/collections.abc.html#collections.abc.Iterator)[[`Connection`](https://docs.python.org/3/library/sqlite3.html#sqlite3.Connection)]
