"""How each channel can tell that something happened: by push, over a held connection, or only when asked.

A **route** is one way news of a channel reaches correspond. Its ``kind`` is one of
:data:`LISTEN_KINDS`:

- ``poll``: correspond asks, at the pace a scheduler sets; news waits for the next question;
- ``held``: correspond opens an outgoing connection and the service speaks on it; no public
  address is needed, but news arrives only while the connection is open;
- ``push``: the service calls an address of yours, so a receiver must be running there.

``status`` is ``built`` (correspond implements it) or ``offered`` (the service has it,
correspond does not). ``select`` is the setting that turns a built route on; a channel's
first route is the one used when nothing is set. :data:`ROUTES` is the one table: the
adapters' ``Capabilities.listen_modes`` are the names of its built routes, and the
``listen-routes`` tool shows it with the route in use.

>>> [r.name for r in ROUTES["slack"]], ROUTES["slack"][1].kind
(['poll', 'events', 'socket'], 'push')
>>> ROUTES["macos"]
()
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import asdict, dataclass
from typing import Any

__all__ = ["LISTEN_KINDS", "ROUTES", "ListenRoute", "built", "describe"]

LISTEN_KINDS = ("poll", "held", "push")
STATUSES = ("built", "offered")


@dataclass(frozen=True, kw_only=True)
class ListenRoute:
    """One way a channel's news arrives, and what it takes."""

    name: str
    kind: str
    status: str = "built"
    #: ``(setting key, value)`` that selects a built route; ``None``: nothing to set.
    select: tuple[str, str] | None = None
    #: What it needs beyond the channel's own credentials.
    needs: str = ""
    #: What must be renewed or kept running for it to go on.
    renewal: str = ""
    note: str = ""

    def __post_init__(self):
        if self.kind not in LISTEN_KINDS:
            raise ValueError(
                f"a route's kind is one of {LISTEN_KINDS}, not {self.kind!r}"
            )
        if self.status not in STATUSES:
            raise ValueError(
                f"a route's status is one of {STATUSES}, not {self.status!r}"
            )


_RECEIVER = "a public HTTPS address (your reverse proxy) in front of the receiver"
_RUNNING = "the receiver must keep running"
_PUBSUB = "a Google Cloud project with a Pub/Sub topic the service may publish to"

#: Every built-in channel's routes, the default one first; an empty tuple: the channel only sends, or only reads.
ROUTES: dict[str, tuple[ListenRoute, ...]] = {
    "github": (
        ListenRoute(name="poll", kind="poll", select=("delivery", "poll")),
        ListenRoute(
            name="webhook",
            kind="push",
            select=("delivery", "webhook"),
            needs=f"{_RECEIVER} (correspond-github-webhook) and a webhook on the repository or organization",
            renewal=f"{_RUNNING}; GitHub does not redeliver a failed delivery",
            note="covers discussion comments only, which polling can miss; everything else is still polled",
        ),
    ),
    "email": (
        ListenRoute(name="poll", kind="poll", select=("delivery", "poll")),
        ListenRoute(
            name="idle",
            kind="held",
            select=("delivery", "idle"),
            needs="a server that advertises IMAP IDLE (Gmail does)",
            renewal="nothing: each listen opens its own window of listen_wait_s seconds",
            note="a listen that finds nothing new waits for the server to announce mail; sync does not wait. correspond-channel asks its references in turn, so there a wait delays the others",
        ),
        ListenRoute(
            name="gmail-watch",
            kind="push",
            status="offered",
            needs=f"Gmail only: {_PUBSUB}, and an OAuth client for the Gmail API; a pull subscription needs no public address",
            renewal="watch must be called again at least every 7 days (Google advises daily)",
            note="a notification carries a history id, not the message; Google says it may be delayed or dropped, so polling stays as the fallback",
        ),
    ),
    "ntfy": (
        ListenRoute(
            name="subscribe",
            kind="held",
            status="offered",
            needs="the topic (and a token where the server asks one)",
            renewal="the stream must stay open; poll=1&since=<id> asks once instead",
            note="correspond only sends to ntfy",
        ),
    ),
    "macos": (),
    "telegram": (
        ListenRoute(
            name="poll",
            kind="poll",
            select=("delivery", "poll"),
            note="getUpdates: Telegram keeps updates for 24 hours at most, so listen at least daily; one consumer only",
        ),
        ListenRoute(
            name="webhook",
            kind="push",
            select=("delivery", "webhook"),
            needs=f"{_RECEIVER} (correspond-telegram-webhook), registered with set-webhook",
            renewal=_RUNNING,
            note="excludes getUpdates while it is set",
        ),
    ),
    "webinbox": (
        ListenRoute(
            name="collector",
            kind="push",
            needs="the ASGI collector, reachable from the page; listen reads what it stored",
            renewal="the collector must keep running",
        ),
    ),
    "discord": (
        ListenRoute(name="poll", kind="poll", select=("listen_via", "rest")),
        ListenRoute(
            name="gateway",
            kind="held",
            select=("listen_via", "gateway"),
            needs="the bot's Message Content intent",
            renewal="nothing: each listen resumes the session for a window of listen_wait_s quiet seconds",
            note="also sees edits and deletions; Discord's webhook events do not carry ordinary server messages",
        ),
    ),
    "slack": (
        ListenRoute(name="poll", kind="poll", select=("delivery", "poll")),
        ListenRoute(
            name="events",
            kind="push",
            select=("delivery", "events"),
            needs=f"{_RECEIVER} (correspond-slack-events) and an app with event subscriptions",
            renewal=f"{_RUNNING}; Slack retries a failed delivery three times",
            note="also sees edits and deletions",
        ),
        ListenRoute(
            name="socket",
            kind="held",
            select=("delivery", "socket"),
            needs="an app-level token and Socket Mode on in the app's settings (no public address)",
            renewal="nothing: each listen opens a window of listen_wait_s quiet seconds",
            note="what arrives while no window is open reaches it only through Slack's retries, so listen often",
        ),
    ),
    "signal": (
        ListenRoute(
            name="websocket",
            kind="held",
            needs="signal-cli-rest-api running and linked",
            renewal="the REST API must keep running",
            note="one consumer only",
        ),
    ),
    "whatsapp": (),
    "whatsapp-linked": (
        ListenRoute(
            name="poll",
            kind="poll",
            select=("sync", "true"),
            note="each poll connects once (about 30 s), so keep its pace slow",
        ),
        ListenRoute(
            name="follow",
            kind="held",
            select=("sync", "false"),
            needs="a `wacli sync --follow` you keep running; a poll then only reads the local store",
            renewal="the phone must open WhatsApp at least every 14 days",
        ),
    ),
    "whatsapp-desktop": (
        ListenRoute(
            name="poll", kind="poll", note="reads the Mac app's local store; no network"
        ),
    ),
    "gmail": (
        ListenRoute(
            name="poll",
            kind="poll",
            note="asks for the mail received since the last look",
        ),
        ListenRoute(
            name="gmail-watch",
            kind="push",
            status="offered",
            needs=_PUBSUB,
            renewal="watch must be called again at least every 7 days (Google advises daily)",
            note="a notification carries a history id, not the message; Google says it may be delayed or dropped, so polling stays as the fallback",
        ),
    ),
    "gdrive": (
        ListenRoute(
            name="poll",
            kind="poll",
            note="lists the folder and compares it with the last listing: one request per subfolder",
        ),
        ListenRoute(
            name="changes-watch",
            kind="push",
            status="offered",
            needs="a public HTTPS address with a valid certificate",
            renewal="a channel lasts at most 7 days for changes (1 day for a file) and is not renewed by itself",
            note="a notification says that something changed, not what: a listing is still needed",
        ),
    ),
    "gforms": (
        ListenRoute(name="poll", kind="poll"),
        ListenRoute(
            name="watch",
            kind="push",
            status="offered",
            needs=_PUBSUB,
            renewal="a watch lasts a week and must be renewed",
            note="at most one notification every thirty seconds, without the response itself",
        ),
    ),
    "apprise": (),
    "webhook": (),
}


def built(channel: str) -> tuple[str, ...]:
    """The names of the routes correspond implements for a built-in channel: its adapter's ``listen_modes``.

    >>> built("email"), built("ntfy")
    (('poll', 'idle'), ())
    """
    return tuple(r.name for r in ROUTES[channel] if r.status == "built")


def _in_use(
    channel: str, routes: tuple[ListenRoute, ...], config: Mapping[str, Any] | None
) -> str | None:
    """The name of the built route the settings select (``None``: none is, or the value is unknown)."""
    from correspond.registry import value

    choices = [r for r in routes if r.status == "built"]
    for route in choices:
        if route.select is None:
            return route.name
        key, wanted = route.select
        chosen = str(value(channel, key, config=config, keychain=False) or "")
        chosen = chosen.strip().lower()
        if wanted in ("true", "false") and chosen:  # a switch, read as its adapter does
            chosen = "true" if chosen in ("1", "true", "yes", "on") else "false"
        if chosen == wanted:
            return route.name
    if choices and value(
        channel, choices[0].select[0], config=config, keychain=False
    ) in (
        None,
        "",
    ):
        return choices[0].name
    return None


def describe(channel: str, *, config: Mapping[str, Any] | None = None) -> list[dict]:
    """A channel's routes as records, each with ``in_use``: whether the settings select it. Contacts nothing.

    An account has its channel's first route only (an account polls). A channel registered
    from outside correspond is described by its own ``listen_modes``, whose kind is known
    only when it says ``poll``.
    """
    from correspond import ops
    from correspond.errors import UnknownChannel
    from correspond.registry import info

    try:
        entry = info(channel, config=config)
    except UnknownChannel:
        modes = ops.capabilities(channel).listen_modes
        return [
            {
                **asdict(ListenRoute(name=m, kind="poll")),
                "kind": m if m in LISTEN_KINDS else "unknown",
                "channel": channel,
                "in_use": len(modes) == 1,
            }
            for m in modes
        ]
    if entry.account_of:
        routes = ROUTES.get(entry.account_of, ())
        if entry.account_of == "slack":  # push delivery serves the channel itself
            routes = routes[:1]
    else:
        routes = ROUTES.get(channel, ())
    current = _in_use(channel, routes, config)
    return [
        {**asdict(r), "channel": channel, "in_use": r.name == current} for r in routes
    ]
