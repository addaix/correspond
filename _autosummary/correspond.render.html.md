# correspond.render

Turning a tool’s result into terminal output: `(stdout, stderr, exit code)`.

Used by the CLI only. The rules, in order: a result with a `value` prints just the value
(one line per item, so it pipes); otherwise its `text`, else its `summary`. A result
with `ok: False` exits 1 and puts its summary on stderr. A failed result
that says `needs_operator` (retrying will not fix it) exits 2 instead, and a send stopped because the conversation moved exits 3.

```pycon
>>> render({"ok": True, "value": "github:octocat/hello-world#1", "summary": "…"})
('github:octocat/hello-world#1', '', 0)
>>> render({"ok": False, "summary": "ntfy does not support react"})
('', 'ntfy does not support react', 1)
```

### Functions

| [`exit_status`](#correspond.render.exit_status)(result)   | 0 when `ok`; when not, 3 if the conversation moved since the draft was written (`error_kind` `conversation_moved`), 4 if the outbound rulebook blocks the draft (`error_kind` `rulebook`: fix the text), 2 if the result says it `needs_operator` (a retry will not fix it), else 1.   |
|------------------------------------------------------------------------|----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------|
| [`render`](#correspond.render.render)(result)        | `(stdout, stderr, exit_code)` for one tool result.                                                                                                                                                                                                                                     |

### correspond.render.exit_status(result)

0 when `ok`; when not, 3 if the conversation moved since the draft was written (`error_kind` `conversation_moved`), 4 if the outbound rulebook blocks the draft (`error_kind` `rulebook`: fix the text), 2 if the result says it `needs_operator` (a retry will not fix it), else 1.

```pycon
>>> exit_status({"ok": False, "needs_operator": True}), exit_status({"ok": False}), exit_status({})
(2, 1, 0)
>>> exit_status({"ok": False, "error_kind": "conversation_moved"}), exit_status({"ok": False, "error_kind": "rulebook"})
(3, 4)
```

* **Return type:**
  [`int`](https://docs.python.org/3/builtins/functions.html#int)

### correspond.render.render(result)

`(stdout, stderr, exit_code)` for one tool result.

* **Return type:**
  [`tuple`](https://docs.python.org/3/builtins/stdtypes.html#tuple)[[`str`](https://docs.python.org/3/builtins/stdtypes.html#str), [`str`](https://docs.python.org/3/builtins/stdtypes.html#str), [`int`](https://docs.python.org/3/builtins/functions.html#int)]
