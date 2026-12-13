"""Turning a tool's result into terminal output: ``(stdout, stderr, exit code)``.

Used by the CLI only. The rules, in order: a result with a ``value`` prints just the value
(one line per item, so it pipes); otherwise its ``text``, else its ``summary``. A result
with ``ok: False`` exits 1 and puts its summary on stderr. A failed result
that says ``needs_operator`` (retrying will not fix it) exits 2 instead, and a send stopped because the conversation moved exits 3.

>>> render({"ok": True, "value": "github:octocat/hello-world#1", "summary": "…"})
('github:octocat/hello-world#1', '', 0)
>>> render({"ok": False, "summary": "ntfy does not support react"})
('', 'ntfy does not support react', 1)
"""

from __future__ import annotations

import json
from typing import Any

__all__ = ["exit_status", "render"]


def _scalar(value: Any) -> str:
    return value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)


def render(result: Any) -> tuple[str, str, int]:
    """``(stdout, stderr, exit_code)`` for one tool result."""
    if not isinstance(result, dict):
        return ("" if result is None else str(result), "", 0)
    ok = bool(result.get("ok", True))
    warnings = [
        f"warning: {w}" for w in result.get("warnings") or [] if isinstance(w, str)
    ]
    if ok and "value" in result:
        found = result["value"]
        out = (
            "\n".join(_scalar(v) for v in found)
            if isinstance(found, list)
            else _scalar(found)
        )
    elif ok:
        out = (
            result.get("text")
            or result.get("summary")
            or json.dumps(result, indent=2, ensure_ascii=False)
        )
    else:
        summary = str(result.get("summary") or "failed")
        text = str(result.get("text") or "").rstrip("\n")
        out = "" if text in ("", summary) else text.removeprefix(summary).lstrip("\n")
        warnings = [summary, *warnings]
    return (out.rstrip("\n"), "\n".join(warnings), exit_status(result))


#: The exit status of a write (or a ``check``) the outbound rulebook blocks: the draft must change.
RULEBOOK_EXIT = 4


def exit_status(result: dict) -> int:
    """0 when ``ok``; when not, 3 if the conversation moved since the draft was written (``error_kind`` ``conversation_moved``), 4 if the outbound rulebook blocks the draft (``error_kind`` ``rulebook``: fix the text), 2 if the result says it ``needs_operator`` (a retry will not fix it), else 1.

    >>> exit_status({"ok": False, "needs_operator": True}), exit_status({"ok": False}), exit_status({})
    (2, 1, 0)
    >>> exit_status({"ok": False, "error_kind": "conversation_moved"}), exit_status({"ok": False, "error_kind": "rulebook"})
    (3, 4)
    """
    if result.get("ok", True):
        return 0
    if result.get("error_kind") == "conversation_moved":
        return 3
    if result.get("error_kind") == "rulebook":
        return RULEBOOK_EXIT
    return 2 if result.get("needs_operator") else 1
