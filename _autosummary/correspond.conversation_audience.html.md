# correspond.conversation_audience

How many people a conversation is between, read from the platform’s own ids.

Every platform that has direct messages already says so in its ids, so the answer needs
no lookup: Slack ids start with `D` for a direct message, WhatsApp ids end
`@s.whatsapp.net` for a person and `@g.us` for a group, a Telegram group id is
negative. Each function takes the id and returns `one`, `group` or `unknown`
(`correspond.model.CONVERSATION_AUDIENCES`); an id it cannot place is `unknown`,
never a guess. The adapters set the answer on the [`ConversationRef`](correspond.model.html.md#correspond.model.ConversationRef)
they build, and it travels in `to_dict` so `read`, `sync` and the processing rules
hand it on.

```pycon
>>> slack("D0123ABCD"), slack("C0123ABCD"), slack("general")
('one', 'group', 'group')
>>> whatsapp("15550000000@s.whatsapp.net"), whatsapp(WHATSAPP_GROUP_SUFFIXES[0]), whatsapp("x@newsletter")
('one', 'group', 'unknown')
>>> telegram("-100123"), telegram("42"), telegram("@some_channel")
('group', 'one', 'unknown')
```

### Module Attributes

| [`WHATSAPP_PERSON_SUFFIXES`](#correspond.conversation_audience.WHATSAPP_PERSON_SUFFIXES)   | a person's chat (`lid` is a person's privacy-preserving id).   |
|-----------------------------------------------------------------------------|----------------------------------------------------------------|

### Functions

| [`slack`](#correspond.conversation_audience.slack)(id)      | `D…` is a direct message; any other channel id or a channel name is a channel (a private channel or multi-person DM included).   |
|-----------------------------------------------------------------|----------------------------------------------------------------------------------------------------------------------------------|
| [`telegram`](#correspond.conversation_audience.telegram)(chat) | A negative chat id is a group, supergroup or channel; a positive one is a person; an `@name` could be either.                    |
| [`whatsapp`](#correspond.conversation_audience.whatsapp)(jid)  | A person's JID is `one`, a group's `group`; a broadcast list, a followed channel or a bare name is `unknown`.                    |

### correspond.conversation_audience.WHATSAPP_PERSON_SUFFIXES *= ('@s.whatsapp.net', '@lid')*

a person’s chat (`lid` is a person’s privacy-preserving id).

* **Type:**
  WhatsApp id suffixes

### correspond.conversation_audience.slack(id)

`D…` is a direct message; any other channel id or a channel name is a channel (a private channel or multi-person DM included).

* **Return type:**
  [`str`](https://docs.python.org/3/builtins/stdtypes.html#str)

### correspond.conversation_audience.telegram(chat)

A negative chat id is a group, supergroup or channel; a positive one is a person; an `@name` could be either.

* **Return type:**
  [`str`](https://docs.python.org/3/builtins/stdtypes.html#str)

### correspond.conversation_audience.whatsapp(jid)

A person’s JID is `one`, a group’s `group`; a broadcast list, a followed channel or a bare name is `unknown`.

* **Return type:**
  [`str`](https://docs.python.org/3/builtins/stdtypes.html#str)
