# correspond.rulebook

The outbound rulebook: declarative checks that every write verb, and the draft verb, run before a message is created or sent.

Two failures recur when an agent drafts for a person who skims before sending: \*\*template
residue\*\* (`[name]`, `{{date}}`, TODO, “XX €”) and **a deictic with nothing behind it**
(“please find attached”, “ci-joint” with no file). The rulebook catches both, as data:

- **Rules are data**, read from TOML: the shipped ones (`correspond/data/rulebook.toml`)
  plus the operator’s own file, which adds rules and replaces shipped ones by `id`. The
  operator’s file is `rulebook = "<path>"` at the top of the config, else
  `rulebook.toml` beside the config file. A file that does not load stops every write
  (`error_kind` `rulebook_unavailable`): a configured check that cannot run is never
  skipped.
- **A rule’s check is one of a closed set of types**: `regex`, `keywords` (whole words
  or phrases from a named list, one list per locale; `…` is up to four words, a trailing
  \`\` .\`\` makes the phrase end its clause, `{list}` is each word of another list), `attachments` (over the draft’s
  files and the record’s pinned ones), `staleness` (the record says the conversation
  moved) and `record` (over the draft record’s own fields). No `module:attr` predicate
  and no model call: a hidden plugin point and a judge in the send path are both later steps.
- **Every rule carries examples** that must fire and must pass; they run when the rulebook
  loads, so a rule that does not do what its examples say never loads.
- **One runner**, [`check()`](#correspond.rulebook.check), with three callers: the write verbs of [`correspond.ops`](correspond.ops.html.md#module-correspond.ops)
  (`send`, `edit`, `upload`) at send time, *before* the configured `before_send`
  check, so configuring another check never switches the rulebook off; the `draft` verb at
  draft time; and the `check` tool of [`correspond.tools`](correspond.tools.html.md#module-correspond.tools), which every surface reaches.
- **A rule’s severity may differ by channel** (`channel_severity = { github = "warn" }`):
  “TODO:” is drafting residue in an email and ordinary review text on GitHub. An
  operator’s entry merges with the shipped ones (`"inherit"` drops one), and an operator
  `severity` without `channel_severity` holds on every channel.
- **An HTML body is checked as its reader sees it**: a draft or message with `html` (or a
  read message whose body is HTML) is turned to text first and checked beside the plain
  part, its quoted earlier message (Gmail’s `gmail_quote`, a `type="cite"` blockquote,
  Outlook’s reply marker) dropped where a rule strips `quoted`, and Outlook’s conditional
  comments never read ([`html_text()`](#correspond.rulebook.html_text)).
- **A** `block` **finding stops the write** (`error_kind` `rulebook`, exit status 4;
  `conversation_moved`, exit status 3, when others wrote after the draft). It is lifted only
  by an override that names the rule with the rule’s own phrase, plus a reason; the verdict
  keeps both, and so does the plan (and so the sent log). A rule without an `override`
  phrase can never be lifted.

This module imports nothing from [`correspond.channels`](correspond.channels.html.md#module-correspond.channels) or [`correspond.ops`](correspond.ops.html.md#module-correspond.ops): a
draft is anything with `text` (and optionally `title`, `attachments` and `html`), or
a plain string.

# extraction candidate: liaise gate, bosun-fleet, openloops runbook

```pycon
>>> verdict = check("Hi [name], I have attached the report.", when="draft", rulebook=shipped())
>>> verdict.outcome, [f.rule for f in verdict.findings]
('block', ['placeholder.slot', 'attachment.mentioned-missing'])
>>> check("Hi Ada, I have attached the report.", when="send", rulebook=shipped(),
...       override={"attachment.mentioned-missing": "send without attachment"},
...       reason="the report goes by a shared link").outcome
'pass'
```

### Module Attributes

| [`SEVERITIES`](#correspond.rulebook.SEVERITIES)   | `block` stops it, `warn` and `note` are shown.                            |
|---------------------------------------------------------------|---------------------------------------------------------------------------|
| [`WHENS`](#correspond.rulebook.WHENS)        | when a draft is made, when a message is sent, or both.                    |
| [`CHECK_TYPES`](#correspond.rulebook.CHECK_TYPES)  | The closed set of check types.                                            |
| [`CONFIG_KEY`](#correspond.rulebook.CONFIG_KEY)   | The top-level key of the config file naming the operator's rulebook file. |

### Functions

| [`check`](#correspond.rulebook.check)(draft, \*, when[, record, channel, ...])   | Run every rule that applies `when` (`draft` or `send`) on `channel` against `draft` and its `record`.                                           |
|---------------------------------------------------------------------------------------------------|-------------------------------------------------------------------------------------------------------------------------------------------------|
| [`default_rulebook`](#correspond.rulebook.default_rulebook)(\*[, config])                   | The shipped rules plus the operator's file ([`operator_path()`](#correspond.rulebook.operator_path)), reloaded when that file changes. |
| [`html_text`](#correspond.rulebook.html_text)(html, \*[, quoted, signature, ...])    | The text of an HTML body as a reader sees it; with `quoted=False`, without the earlier messages a reply quotes.                                 |
| [`load`](#correspond.rulebook.load)(data, \*[, base, source])                   | A rulebook from a TOML file (its path) or an already parsed table, on top of `base`.                                                            |
| [`loads`](#correspond.rulebook.loads)(text, \*[, base, source])                  | A rulebook from TOML text, on top of `base` (see [`load()`](#correspond.rulebook.load)).                                      |
| [`operator_path`](#correspond.rulebook.operator_path)([config])                          | The operator's rulebook file: `rulebook = "<path>"` at the top of the config, else `rulebook.toml` beside it when it exists; else `None`.       |
| [`parse_overrides`](#correspond.rulebook.parse_overrides)(value)                           | `{rule id: phrase}` from a mapping, from `"<id>: <phrase>"` strings, or from one string of them joined by `;`.                                  |
| [`shipped`](#correspond.rulebook.shipped)()                                        | The rules correspond ships (`correspond/data/rulebook.toml`), loaded once.                                                                      |

### Classes

| [`Finding`](#correspond.rulebook.Finding)(rule, version, severity, message, ...)   | One rule that fired: its id and version, severity, message, the matches, and whether an override lifted it.        |
|---------------------------------------------------------------------------------------------------|--------------------------------------------------------------------------------------------------------------------|
| [`Rule`](#correspond.rulebook.Rule)(id, version, description, message, check)   | One rule: what it looks for (`check`), how sure it is (`severity`), when it runs, where, and how it is lifted.     |
| [`Rulebook`](#correspond.rulebook.Rulebook)([rules, keywords, sources])             | The rules a write runs, in order, with the keyword lists their `keywords` checks name.                             |
| [`Verdict`](#correspond.rulebook.Verdict)(when[, findings, overrides, ...])        | What the rulebook said about one draft: the findings, the overrides applied, and the overrides that did not apply. |

### Exceptions

| [`RulebookError`](#correspond.rulebook.RulebookError)       | A caller's mistake the rulebook refuses: an override without a reason or in the wrong form, a record it cannot read.                                                             |
|----------------------------------------------------------------------|----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------|
| [`RulebookUnavailable`](#correspond.rulebook.RulebookUnavailable) | A rulebook that does not load (a malformed rule, an example its rule gets wrong, an operator file or config that cannot be read): every write stops until the operator fixes it. |

### correspond.rulebook.CHECK_TYPES *= ('regex', 'keywords', 'attachments', 'staleness', 'record')*

The closed set of check types.

### correspond.rulebook.CONFIG_KEY *= 'rulebook'*

The top-level key of the config file naming the operator’s rulebook file.

### *class* correspond.rulebook.Finding(rule, version, severity, message, matches, override=None, overridden=False, moved=False)

Bases: [`object`](https://docs.python.org/3/builtins/functions.html#object)

One rule that fired: its id and version, severity, message, the matches, and whether an override lifted it.

#### moved *: [bool](https://docs.python.org/3/builtins/functions.html#bool)* *= False*

Others wrote after the draft (the check found newer messages), as opposed to a record stale for another reason.

#### to_dict()

JSON-ready.

* **Return type:**
  [`dict`](https://docs.python.org/3/builtins/stdtypes.html#dict)

### *class* correspond.rulebook.Rule(id, version, description, message, check, severity='block', when='both', scope=dict(), channel_severity=dict(), override=None, examples=dict(), source='shipped')

Bases: [`object`](https://docs.python.org/3/builtins/functions.html#object)

One rule: what it looks for (`check`), how sure it is (`severity`), when it runs, where, and how it is lifted.

#### applies(`*`, when, channel)

Whether the rule runs at `when` on `channel` (an unknown channel meets every scope).

`channel` may be several names for one channel (an account’s own name and the
built-in channel it is an account of): the scope is met when any of them is in it.

* **Return type:**
  [`bool`](https://docs.python.org/3/builtins/functions.html#bool)

#### channel_severity *: [Mapping](https://docs.python.org/3/library/collections.abc.html#collections.abc.Mapping)[[str](https://docs.python.org/3/builtins/stdtypes.html#str), [str](https://docs.python.org/3/builtins/stdtypes.html#str)]*

“ is ordinary review text; `off` skips it there).

* **Type:**
  `{channel: severity}`
* **Type:**
  the rule’s severity on those channels (`warn` on `github`, where “TODO

#### describe(match)

The rule’s message for one match: `{match}` and `{match!r}` filled in, nothing else.

* **Return type:**
  [`str`](https://docs.python.org/3/builtins/stdtypes.html#str)

#### matches(subject, rulebook)

What fires in `subject`, deduplicated, in order (empty: the rule passes).

* **Return type:**
  [`list`](https://docs.python.org/3/builtins/stdtypes.html#list)[[`str`](https://docs.python.org/3/builtins/stdtypes.html#str)]

#### severity_on(channel)

The rule’s severity on `channel` (one name or several for one channel): its `channel_severity` entry for the first name that has one, else `severity`.

* **Return type:**
  [`str`](https://docs.python.org/3/builtins/stdtypes.html#str)

#### to_dict()

The rule as data (without its compiled patterns).

* **Return type:**
  [`dict`](https://docs.python.org/3/builtins/stdtypes.html#dict)

### *class* correspond.rulebook.Rulebook(rules=(), keywords=dict(), sources=())

Bases: [`Sequence`](https://docs.python.org/3/library/collections.abc.html#collections.abc.Sequence)

The rules a write runs, in order, with the keyword lists their `keywords` checks name.

A sequence of [`Rule`](#correspond.rulebook.Rule): `rulebook=` takes one, or a plain list of rules (which
then read the shipped keyword lists).

#### get(rule_id)

The rule with this id, or `None`.

* **Return type:**
  [`Rule`](#correspond.rulebook.Rule) | [`None`](https://docs.python.org/3/builtins/constants.html#None)

#### verify(`*`, only=None)

Run every rule’s examples (or those of the rules `only` names); raise [`RulebookUnavailable`](#correspond.rulebook.RulebookUnavailable) for the first one its rule gets wrong.

* **Return type:**
  [`None`](https://docs.python.org/3/builtins/constants.html#None)

### *exception* correspond.rulebook.RulebookError

Bases: [`CorrespondError`](correspond.errors.html.md#correspond.errors.CorrespondError), [`ValueError`](https://docs.python.org/3/builtins/exceptions.html#ValueError)

A caller’s mistake the rulebook refuses: an override without a reason or in the wrong form, a record it cannot read.

### *exception* correspond.rulebook.RulebookUnavailable

Bases: [`RulebookError`](#correspond.rulebook.RulebookError)

A rulebook that does not load (a malformed rule, an example its rule gets wrong, an operator file or config that cannot be read): every write stops until the operator fixes it.

### correspond.rulebook.SEVERITIES *= ('block', 'warn', 'note')*

`block` stops it, `warn` and `note` are shown.

* **Type:**
  How sure a finding is that the message must not go

### *class* correspond.rulebook.Verdict(when, findings=(), overrides=(), unapplied=(), rules=dict())

Bases: [`object`](https://docs.python.org/3/builtins/functions.html#object)

What the rulebook said about one draft: the findings, the overrides applied, and the overrides that did not apply.

#### *property* blocked *: [bool](https://docs.python.org/3/builtins/functions.html#bool)*

Whether the write must not go ahead.

#### *property* blocking *: [tuple](https://docs.python.org/3/builtins/stdtypes.html#tuple)[[Finding](#correspond.rulebook.Finding), ...]*

The `block` findings no override lifted.

#### *property* error_kind *: [str](https://docs.python.org/3/builtins/stdtypes.html#str) | [None](https://docs.python.org/3/builtins/constants.html#None)*

`conversation_moved` (exit status 3, as `send --seen-through`) when others wrote since the draft, else `rulebook` (exit status 4); `None` when it is not blocked.

* **Type:**
  Why a blocked write stops, as an `error_kind`

#### line()

One line for a plan: the outcome, each standing finding with its first match, and the overrides.

* **Return type:**
  [`str`](https://docs.python.org/3/builtins/stdtypes.html#str)

#### *property* outcome *: [str](https://docs.python.org/3/builtins/stdtypes.html#str)*

the most severe finding still standing.

* **Type:**
  `block`, `warn`, `note` or `pass`

#### reason()

Why the write stops, for a result’s `error`: each blocking finding’s message, and how to lift it.

* **Return type:**
  [`str`](https://docs.python.org/3/builtins/stdtypes.html#str)

#### to_dict()

JSON-ready: the outcome, the findings, the overrides, and the rule versions that ran.

* **Return type:**
  [`dict`](https://docs.python.org/3/builtins/stdtypes.html#dict)

### correspond.rulebook.WHENS *= ('draft', 'send', 'both')*

when a draft is made, when a message is sent, or both.

* **Type:**
  When a rule runs

### correspond.rulebook.check(draft, `*`, when, record=None, channel=None, rulebook=None, override=None, reason=None, now=None)

Run every rule that applies `when` (`draft` or `send`) on `channel` against `draft` and its `record`.

`draft` is a [`Draft`](correspond.model.html.md#correspond.model.Draft), anything with `text` (and `title`,
`attachments`), a mapping with those keys, or a plain string. `record` is the draft’s
outbound record, when there is one (pinned attachments, `send_by`, `preconditions`,
`newer_messages`): the rules over it pass when it is `None`.

`override` lifts `block` findings: `{rule id: phrase}` (or `"<id>: <phrase>"`
strings), where the phrase is the rule’s own `override`. It needs a `reason`, which
the verdict keeps and the log records; an override that names a rule that cannot be
lifted, or with the wrong phrase, lifts nothing and is listed in `unapplied`.
`channel` is the channel’s name, or several names for it (an account and the built-in
channel it is an account of), which a rule’s `scope` is matched against.

Raises [`RulebookError`](#correspond.rulebook.RulebookError) for a caller’s mistake (an override without a reason, a
reason over `MAX_REASON_CHARS`, a record the rules cannot read), and
[`RulebookUnavailable`](#correspond.rulebook.RulebookUnavailable) when the operator’s rulebook does not load.

* **Return type:**
  [`Verdict`](#correspond.rulebook.Verdict)

### correspond.rulebook.default_rulebook(`*`, config=None)

The shipped rules plus the operator’s file ([`operator_path()`](#correspond.rulebook.operator_path)), reloaded when that file changes.

Raises [`RulebookUnavailable`](#correspond.rulebook.RulebookUnavailable) when the operator’s file does not load, which stops the write.

* **Return type:**
  [`Rulebook`](#correspond.rulebook.Rulebook)

### correspond.rulebook.html_text(html, `*`, quoted=True, signature=True, code=True, links=None)

The text of an HTML body as a reader sees it; with `quoted=False`, without the earlier messages a reply quotes.

Comments (Outlook’s `<!--[if mso]>` blocks among them), `<style>` and `<script>`
are dropped; a block element or a table cell starts a line. Without `quoted`, an
element of class `gmail_quote`, `yahoo_quoted` or `moz-cite-prefix`, a
`<blockquote type="cite">` or one drawn with a left border, and everything after
Outlook’s `divRplyFwdMsg` or `appendonsend` marker or its reply header (a `div`
with a solid top border whose first text is “From:”) are dropped (a bare
`<blockquote>` is the sender’s own indented text, and is read). Without
`signature`, a `gmail_signature` or `moz-signature` element; without `code`,
`<pre>` and `<code>`. `links`, when given, receives the `href` of each link that
is read, and the `src` of an image uploaded with the message (`/user-attachments/`);
no other image counts as attached: in mail it is a logo or a tracking pixel far more
often than the file the text mentions.

```pycon
>>> html_text('<p>Dear [Name],</p><!--[if mso]><p>x</p><![endif]--><div class="gmail_quote">On Mon, a wrote:<blockquote>TODO: old</blockquote></div>', quoted=False)
'Dear [Name],'
```

* **Return type:**
  [`str`](https://docs.python.org/3/builtins/stdtypes.html#str)

### correspond.rulebook.load(data, `*`, base=None, source=None)

A rulebook from a TOML file (its path) or an already parsed table, on top of `base`.

A rule whose `id` is in `base` replaces it in place; an entry with an `id` already
loaded and no `check` changes only that rule’s `severity` (`"off"` switches it
off), `when`, `scope` or `override`. A new rule is added at the end. Keyword lists
add their words to `base`’s, and `remove = [...]` in a list takes words out. Every
rule’s examples run before it is returned. [`loads()`](#correspond.rulebook.loads) takes the TOML text.

* **Return type:**
  [`Rulebook`](#correspond.rulebook.Rulebook)

### correspond.rulebook.loads(text, `*`, base=None, source='<text>')

A rulebook from TOML text, on top of `base` (see [`load()`](#correspond.rulebook.load)).

* **Return type:**
  [`Rulebook`](#correspond.rulebook.Rulebook)

### correspond.rulebook.operator_path(config=None)

The operator’s rulebook file: `rulebook = "<path>"` at the top of the config, else `rulebook.toml` beside it when it exists; else `None`.

A path the config names must exist: naming a file that is not there is a mistake that
stops every write, not a silent fallback to the shipped rules.

* **Return type:**
  [`Path`](https://docs.python.org/3/library/pathlib.html#pathlib.Path) | [`None`](https://docs.python.org/3/builtins/constants.html#None)

### correspond.rulebook.parse_overrides(value)

`{rule id: phrase}` from a mapping, from `"<id>: <phrase>"` strings, or from one string of them joined by `;`.

```pycon
>>> parse_overrides("placeholder.marker: send with the marker as written; draft.expired: send after the deadline")
{'placeholder.marker': 'send with the marker as written', 'draft.expired': 'send after the deadline'}
```

* **Return type:**
  [`dict`](https://docs.python.org/3/builtins/stdtypes.html#dict)[[`str`](https://docs.python.org/3/builtins/stdtypes.html#str), [`str`](https://docs.python.org/3/builtins/stdtypes.html#str)]

### correspond.rulebook.shipped()

The rules correspond ships (`correspond/data/rulebook.toml`), loaded once.

* **Return type:**
  [`Rulebook`](#correspond.rulebook.Rulebook)
