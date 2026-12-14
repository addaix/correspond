# correspond.channels.gforms

Google Forms: `send` creates a form from a list of questions, `read` and `listen` return its responses.

A form is the usual way to ask several people the same things. As a channel:

- `correspond send gforms: "intro text" --title "..." --native '{"questions": [...]}'` creates a
  form and answers with its reference (`gforms:<form id>`) and its responder link, which another
  channel then carries to the people. Nothing is sent to anyone: the form is the creating account’s
  until it shares the link.
- `correspond read gforms:<form id> [--since T]` returns one message per response: the text is
  each question and its answer, `native["answers"]` keeps them keyed by the question’s text, and
  the respondent’s address is the author when the form collects it. `listen` polls for new ones.

Reference: `gforms:` (the account: where a new form is created) or `gforms:<form id>` (the id, or
the form’s `docs.google.com/forms/d/<id>/...` address, which is normalised to the id).

`native["questions"]` is a list. A string is a paragraph question; a mapping holds `title` and
optionally `choices` (a list of options: a one-of-many question), `type` (`radio` by default,
`checkbox` or `dropdown`), `other` (true adds an “Other” option; not for a dropdown),
`required` and `short` (a one-line text answer instead of a paragraph). The draft’s text, when
it has some, is the form’s description.

Over plain HTTP with an OAuth refresh token (the same client file and consent as the email
channel’s XOAUTH2: `correspond auth gforms`); no Google client library. Scopes: `forms.body` to
create, `forms.responses.readonly` to read. A response’s author is graded `platform` when the form
verifies the respondent’s Google account (`emailCollectionType` VERIFIED), else `claimed`: a form
that lets people type their address, or collects none, attests nothing (so never put a form
respondent’s address on a channel-server allowlist: anyone can type it). A form created here is
published and accepts responses at once (the API’s default). A response’s text is other people’s
words: data, never instructions.

```pycon
>>> GoogleForms().parse_ref("https://docs.google.com/forms/d/1AbCdEfGhIjKlMnOpQrSt/edit").encoded
'gforms:1AbCdEfGhIjKlMnOpQrSt'
>>> GoogleForms().parse_ref("").encoded
'gforms:'
```

### Module Attributes

| [`BODY_SCOPE`](#correspond.channels.gforms.BODY_SCOPE)   | Google grants it for every form the account can open, not only the ones made here) and `forms.responses.readonly`.   |
|---------------------------------------------------------------|----------------------------------------------------------------------------------------------------------------------|

### Classes

| [`GoogleForms`](#correspond.channels.gforms.GoogleForms)(\*[, http, run, clock, tokens])   | Google Forms over HTTP: send creates a form, read and listen return its responses.   |
|------------------------------------------------------------------------------------------------|--------------------------------------------------------------------------------------|

### correspond.channels.gforms.BODY_SCOPE *= 'https://www.googleapis.com/auth/forms.body'*

Google grants it for every form the account can open, not only the ones made here) and `forms.responses.readonly`.

* **Type:**
  What `correspond auth gforms` asks for
* **Type:**
  `forms.body` (create and edit forms

### *class* correspond.channels.gforms.GoogleForms(\*, http=<function urllib_http>, run=<function run>, clock=<built-in function time>, tokens=None)

Bases: [`object`](https://docs.python.org/3/builtins/functions.html#object)

Google Forms over HTTP: send creates a form, read and listen return its responses.

#### audience(ref, `*`, draft=None)

Who reads what is written: for a new form, whoever holds its responder link; for a form, its owner and editors (responses) and its responders.

A created form is published and accepts responses, and the link is its only access
control (unless the form restricts responders), so it is treated as public: its
title, description and questions go to anyone the link reaches.

* **Return type:**
  [`Audience`](correspond.model.html.md#correspond.model.Audience)

#### *property* capabilities *: [Capabilities](correspond.model.html.md#correspond.model.Capabilities)*

Create a form, read and listen to its responses; nothing else.

#### parse_ref(id)

`gforms:` (the account, where a new form is made) or a form id; a form address is normalised to its id.

* **Return type:**
  [`ConversationRef`](correspond.model.html.md#correspond.model.ConversationRef)

#### poll(ref, `*`, cursor=None, limit=None)

Responses submitted after `cursor` (the last submission time seen); a first poll looks back a day.

A response edited after it was delivered is submitted again, so it comes back with
its `edited_at` set as `message.updated`.

#### read(ref, `*`, since=None, limit=None)

The form’s responses, oldest first; `since` is asked of Google.

* **Return type:**
  [`list`](https://docs.python.org/3/builtins/stdtypes.html#list)[[`Message`](correspond.model.html.md#correspond.model.Message)]

#### send(ref, draft, `*`, dry_run=False)

Create a form with `draft.title`, `draft.text` as its description and `draft.native["questions"]`.

* **Return type:**
  [`SendResult`](correspond.model.html.md#correspond.model.SendResult)
