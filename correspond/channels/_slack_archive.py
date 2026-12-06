"""An append-only local archive of the Slack messages a workspace's reads, sweeps and events showed.

One JSON record per fact, under ``<data root>/slack-archive/<account>/<conversation>/``:

- ``<ts>.created.json``: the message as first seen (a message read after an edit is archived
  as seen, with its edit marker, not as the original);
- ``<ts>.edited.<edit ts>.json``: an edit, with the message as Slack sent it;
- ``<ts>.deleted.json``: a deletion (what Slack says the message was, when it says).

A record is never replaced or removed: appending a fact already archived changes nothing, so
repeated reads and overlapping sweeps are harmless, and ``rg`` over the folder finds a
message by its time. The store is any ``MutableMapping[str, str]`` (``store=`` of
:class:`~correspond.channels.slack.Slack`); the default is files under the data root, as the
WhatsApp archive keeps its chats. Nothing here talks to Slack.

>>> a = SlackArchive({}, account="slack")
>>> a.append_message("C0123ABCD", {"ts": "1760000000.000100", "text": "hi"})
True
>>> a.append_message("C0123ABCD", {"ts": "1760000000.000100", "text": "hi"})
False
>>> [r["kind"] for r in a.records("C0123ABCD")]
['created']
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, MutableMapping
from typing import Any

__all__ = ["ARCHIVE_KIND", "SlackArchive"]

#: The data-root folder the archive lives in.
ARCHIVE_KIND = "slack-archive"
_TS_RE = re.compile(r"^[0-9]{1,12}\.[0-9]{1,9}$")
_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,40}$")


def _sort_key(record: Mapping[str, Any]) -> tuple[float, float]:
    return float(record["ts"]), float(record.get("at") or record["ts"])


class SlackArchive:
    """Append-only records of messages, edits and deletions, per conversation."""

    def __init__(self, store: MutableMapping[str, str], *, account: str = "slack"):
        self.store = store
        self.account = account

    def _key(self, conversation: str, ts: str, kind: str, at: str | None = None) -> str:
        if not (_ID_RE.match(conversation) and _TS_RE.match(ts)):
            raise ValueError(
                f"not a Slack conversation id and ts: {conversation!r}, {ts!r}"
            )
        tail = f"{kind}.{at}" if at else kind
        return f"{self.account}/{conversation}/{ts}.{tail}.json"

    def _append(self, key: str, record: dict) -> bool:
        if key in self.store:
            return False
        self.store[key] = json.dumps(record, ensure_ascii=False, sort_keys=True)
        return True

    def append_message(self, conversation: str, data: Mapping[str, Any]) -> bool:
        """Archive a message as seen; also its edit when it carries one. True when anything was new."""
        ts = str(data.get("ts") or "")
        new = self._append(
            self._key(conversation, ts, "created"),
            {
                "kind": "created",
                "conversation": conversation,
                "ts": ts,
                "message": dict(data),
            },
        )
        edit = (
            (data.get("edited") or {}).get("ts")
            if isinstance(data.get("edited"), Mapping)
            else None
        )
        if edit and _TS_RE.match(str(edit)):
            new = self.append_edit(conversation, data, at=str(edit)) or new
        return new

    def append_edit(
        self, conversation: str, data: Mapping[str, Any], *, at: str | None = None
    ) -> bool:
        """Archive an edit (``at``: the edit's ts, else the message's own edit marker)."""
        ts = str(data.get("ts") or "")
        at = at or str((data.get("edited") or {}).get("ts") or "")
        if not _TS_RE.match(at):
            raise ValueError(f"an edit needs its own ts, got {at!r}")
        return self._append(
            self._key(conversation, ts, "edited", at),
            {
                "kind": "edited",
                "conversation": conversation,
                "ts": ts,
                "at": at,
                "message": dict(data),
            },
        )

    def append_delete(
        self, conversation: str, ts: str, *, previous: Mapping[str, Any] | None = None
    ) -> bool:
        """Archive a deletion, with what Slack said the message was before, when it said."""
        return self._append(
            self._key(conversation, ts, "deleted"),
            {
                "kind": "deleted",
                "conversation": conversation,
                "ts": ts,
                "previous": dict(previous or {}),
            },
        )

    def records(self, conversation: str) -> list[dict]:
        """Every record of one conversation, by message time (a message's own records after its creation)."""
        prefix = f"{self.account}/{conversation}/"
        found = [
            json.loads(self.store[k]) for k in list(self.store) if k.startswith(prefix)
        ]
        order = {"created": 0, "edited": 1, "deleted": 2}
        return sorted(
            found,
            key=lambda r: (r["ts"] and float(r["ts"]), order[r["kind"]], _sort_key(r)),
        )
