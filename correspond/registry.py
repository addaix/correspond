"""Which channels exist: the built-in channel table, the registry built from it, and what each channel needs.

The table (:data:`CHANNELS`) is the one place a channel is described: its adapter's
factory, the optional modules and extra it needs, the binaries and platforms, and every
setting with its environment variable and where to get it. Adapters read settings through
:func:`value` and :func:`require`, so a variable name is written once.

The process registry (:func:`channels`) is an ``xdol.Registry`` built from the table on
first use: a channel registers only when its optional modules import, and its adapter is
constructed only when first asked for. :func:`check_requirements` explains what a channel
is missing, without printing a secret.

>>> info("telegram").setting("token").env
'TELEGRAM_BOT_TOKEN'
>>> info("signal").setting("number").env
'CORRESPOND_SIGNAL_NUMBER'
"""

from __future__ import annotations

import dataclasses
import functools
import importlib
import importlib.util
import os
import re
import shlex
import shutil
import subprocess
import sys
from collections.abc import Callable, Iterable, Mapping, MutableMapping
from dataclasses import dataclass
from typing import Any

from correspond import settings as _settings
from correspond.errors import CorrespondError, MissingRequirement, UnknownChannel

__all__ = [
    "ACCOUNTS_TABLE",
    "CHANNELS",
    "ChannelInfo",
    "Setting",
    "account_env",
    "accounts",
    "account_problems",
    "build_registry",
    "channels",
    "check_requirements",
    "info",
    "load_factory",
    "register_channel",
    "require",
    "resolve",
    "unregister_channel",
    "value",
]

ISSUES = "https://github.com/thorwhalen/correspond/issues"


@dataclass(frozen=True, kw_only=True)
class Setting:
    """One value a channel reads: its config key, its environment variable, what it is and how to get it.

    A ``secret`` is never read from the config file: it comes from ``env``, else (on macOS)
    the Keychain.
    """

    key: str
    env: str
    what: str
    where: str = ""
    secret: bool = False
    required: bool = False
    default: str | None = None
    #: ``(key, value)``: the setting belongs to the mode where setting ``key`` is ``value`` (e.g. ``("auth", "password")``); in another mode it is neither listed nor required.
    when: tuple[str, str] | None = None


@dataclass(frozen=True, kw_only=True)
class ChannelInfo:
    """Everything correspond knows about a channel before constructing its adapter."""

    name: str
    summary: str
    factory: str = ""
    modules: tuple[str, ...] = ()
    extra: str | None = None
    binaries: tuple[tuple[str, ...], ...] = ()
    platforms: tuple[str, ...] = ()
    settings: tuple[Setting, ...] = ()
    notes: tuple[str, ...] = ()
    check: str = ""
    planned: str | None = None
    #: The channel can be configured again under other names (accounts): a second workspace.
    accounts: bool = False
    #: For an account: the built-in channel it is an account of.
    account_of: str | None = None
    #: What an account of this channel does differently from the channel itself.
    account_notes: tuple[str, ...] = ()

    def setting(self, key: str) -> Setting:
        """The setting named ``key``."""
        for setting in self.settings:
            if setting.key == key:
                return setting
        raise KeyError(f"{self.name} has no setting {key!r}")


#: What a guest of a Slack workspace cannot do, and what instead: said by the token's setup, the
#: channel's notes, the probe (``requirements --probe``) and Slack's own refusal.
SLACK_GUEST = (
    "a guest of the workspace (single- or multi-channel) cannot create or install an app "
    "or authorize a token, so no token is possible for them there (Slack refuses with user_is_restricted or "
    "user_is_ultra_restricted): a guest asks a workspace admin to install the app, or has the channel shared into "
    "a workspace they own (Slack Connect) and reads it as that workspace's account"
)
_SLACK_GUEST_NOTE = f"before any setup, check your role in the workspace: {SLACK_GUEST}"

CHANNELS: tuple[ChannelInfo, ...] = (
    ChannelInfo(
        name="github",
        summary="GitHub issues, pull request conversations and discussions, through the gh CLI (the machine's gh login; correspond holds no token)",
        factory="correspond.channels.github:GitHub",
        binaries=(("gh",),),
        settings=(
            Setting(
                key="webhook_secret",
                env="GITHUB_WEBHOOK_SECRET",
                what="the webhook secret, used only to verify deliveries",
                where="the secret set on the repository or organization webhook (Settings, Webhooks)",
                secret=True,
            ),
            Setting(
                key="delivery",
                env="CORRESPOND_GITHUB_DELIVERY",
                what="where listen takes discussion activity from: poll (the activity walk alone) or webhook (the walk plus every discussion the discussion_comment webhook receiver saw)",
                default="poll",
            ),
            Setting(
                key="webhook_store",
                env="CORRESPOND_GITHUB_WEBHOOK_STORE",
                what='where the webhook receiver keeps deliveries, as "module:attr" naming a MutableMapping of JSON-ready dicts, or a callable returning one (default: files under the data root)',
            ),
            Setting(
                key="webhook_allow_remote",
                env="CORRESPOND_GITHUB_WEBHOOK_ALLOW_REMOTE",
                what="true to let serve_webhook bind the webhook receiver to an address other machines reach (it binds 127.0.0.1 otherwise; put your HTTPS reverse proxy in front)",
                default="false",
            ),
        ),
        notes=(
            "log in once with `gh auth login` (https://cli.github.com/); check with `gh auth status`",
            "webhook delivery of discussion comments on a server: install correspond[server], run correspond-github-webhook (127.0.0.1:8082, one worker) behind your HTTPS reverse proxy, add a repository or organization webhook (application/json, the webhook_secret, the Discussion comments event) pointing at it, and set delivery = webhook",
        ),
    ),
    ChannelInfo(
        name="email",
        summary="Email: IMAP to read and listen, SMTP to send, with the standard library",
        factory="correspond.channels.mail:Email",
        settings=(
            Setting(
                key="imap_host",
                env="CORRESPOND_EMAIL_IMAP_HOST",
                what="the IMAP server",
                where="your mail provider's IMAP settings",
                required=True,
            ),
            Setting(
                key="imap_port",
                env="CORRESPOND_EMAIL_IMAP_PORT",
                what="the IMAP port (TLS)",
                default="993",
            ),
            Setting(
                key="smtp_host",
                env="CORRESPOND_EMAIL_SMTP_HOST",
                what="the SMTP server",
                where="your mail provider's SMTP settings",
                required=True,
            ),
            Setting(
                key="smtp_port",
                env="CORRESPOND_EMAIL_SMTP_PORT",
                what="the SMTP port: 465 for TLS, 587 for STARTTLS",
                default="465",
            ),
            Setting(
                key="user",
                env="CORRESPOND_EMAIL_USER",
                what="the mailbox login, usually its address",
                required=True,
            ),
            Setting(
                key="auth",
                env="CORRESPOND_EMAIL_AUTH",
                what="how to log in: password (the default; an app password) or xoauth2 (OAuth, for an account that cannot make an app password)",
                default="password",
            ),
            Setting(
                key="password",
                env="CORRESPOND_EMAIL_PASSWORD",
                what="the mailbox password, preferably an app password",
                where="your mail provider's app-password page (for Gmail: https://myaccount.google.com/apppasswords)",
                secret=True,
                required=True,
                when=("auth", "password"),
            ),
            Setting(
                key="oauth_client",
                env="CORRESPOND_EMAIL_OAUTH_CLIENT",
                what="with auth = xoauth2, the path of an installed-app OAuth client JSON (client_id, token_uri, auth_uri, client_secret)",
                where="Google Cloud console: APIs and Services, Credentials, Create credentials, OAuth client ID, Desktop app, Download JSON",
                required=True,
                when=("auth", "xoauth2"),
            ),
            Setting(
                key="refresh_token",
                env="CORRESPOND_EMAIL_REFRESH_TOKEN",
                what="with auth = xoauth2, the OAuth refresh token (from `correspond auth email`)",
                where="run `correspond auth email` once; it stores the token in the Keychain (macOS) or a private file under the data root",
                secret=True,
                required=True,
                when=("auth", "xoauth2"),
            ),
            Setting(
                key="from_address",
                env="CORRESPOND_EMAIL_FROM",
                what="the From address of sends (default: the login)",
            ),
            Setting(
                key="folder",
                env="CORRESPOND_EMAIL_FOLDER",
                what="the folder read and listened to when a reference names none (?folder=)",
                default="INBOX",
            ),
            Setting(
                key="delivery",
                env="CORRESPOND_EMAIL_DELIVERY",
                what="how listen learns of new mail: poll (ask once) or idle (when there is nothing new, wait on IMAP IDLE for the server to announce mail)",
                default="poll",
            ),
            Setting(
                key="listen_wait_s",
                env="CORRESPOND_EMAIL_LISTEN_WAIT_S",
                what="with delivery = idle, how many seconds a listen waits for mail before it returns (at most 1740: servers drop an IDLE of 30 minutes)",
                default="25",
            ),
            Setting(
                key="drafts_folder",
                env="CORRESPOND_EMAIL_DRAFTS_FOLDER",
                what="the folder `correspond draft` saves drafts in (default: the one the server marks \\Drafts, else Drafts)",
            ),
            Setting(
                key="sent_folder",
                env="CORRESPOND_EMAIL_SENT_FOLDER",
                what="the folder `correspond drafts-sync` looks for sent drafts in (default: the one the server marks \\Sent, else Sent)",
            ),
            Setting(
                key="adopt_drafts",
                env="CORRESPOND_EMAIL_ADOPT_DRAFTS",
                what="true to let `correspond drafts-sync` adopt drafts made by other tools in this mailbox's Drafts folder (a record, the rulebook's verdict; the text stays in the mailbox)",
                default="false",
            ),
            Setting(
                key="trusted_authserv_ids",
                env="CORRESPOND_EMAIL_TRUSTED_AUTHSERV_IDS",
                what="comma-separated authserv-ids of your own receiving server; only their Authentication-Results can make a sender `domain`",
                where="the topmost Authentication-Results header of a message your provider delivered (for Gmail: mx.google.com)",
            ),
            Setting(
                key="own_domains",
                env="CORRESPOND_EMAIL_OWN_DOMAINS",
                what="comma-separated mail domains that are your own (and their subdomains); a recipient anywhere else makes an email's audience external",
            ),
            Setting(
                key="lists",
                env="CORRESPOND_EMAIL_LISTS",
                what="comma-separated mailing-list addresses, or @domain for a whole list server; local parts such as list, all, team, dev, announce and info count as lists anyway",
            ),
        ),
    ),
    ChannelInfo(
        name="ntfy",
        summary="Push notifications through an ntfy server (send only)",
        factory="correspond.channels.ntfy:Ntfy",
        settings=(
            Setting(
                key="url",
                env="NTFY_URL",
                what="the ntfy server",
                default="https://ntfy.sh",
            ),
            Setting(
                key="topic",
                env="NTFY_TOPIC",
                what="the default topic, used by `ntfy:` with no topic",
                where="any long, hard-to-guess string; subscribe to it in the ntfy app (https://ntfy.sh)",
                secret=True,
            ),
            Setting(
                key="token",
                env="NTFY_TOKEN",
                what="an access token, for a server that requires one",
                where="your ntfy server's account page",
                secret=True,
            ),
            Setting(
                key="topic_remote",
                env="CORRESPOND_NTFY_TOPIC_REMOTE",
                what="an ssh host asked for the default topic when neither the environment nor the Keychain has it",
            ),
            Setting(
                key="topic_remote_file",
                env="CORRESPOND_NTFY_TOPIC_REMOTE_FILE",
                what="the file on that host holding a NTFY_TOPIC=... line",
            ),
            Setting(
                key="denies_anonymous_read",
                env="CORRESPOND_NTFY_DENIES_ANONYMOUS_READ",
                what="true when the server denies anonymous reads (its auth-default-access), so only the accounts it grants can read a topic; unset, anyone who knows a topic can",
            ),
            Setting(
                key="cache_duration",
                env="CORRESPOND_NTFY_CACHE_DURATION",
                what="how long the server keeps a message for subscribers who connect later (its cache-duration)",
                default="12h",
            ),
        ),
        notes=(
            "anyone who knows an unauthenticated topic can publish to it and read it: treat it as a secret",
        ),
    ),
    ChannelInfo(
        name="macos",
        summary="Notification Centre banners on this Mac (send only)",
        factory="correspond.channels.macos:MacOS",
        binaries=(("terminal-notifier", "osascript"),),
        platforms=("darwin",),
        notes=(
            "terminal-notifier (`brew install terminal-notifier`) keeps bodies intact; osascript is the fallback",
        ),
    ),
    ChannelInfo(
        name="telegram",
        summary="A Telegram bot over the Bot API: listen with getUpdates or a webhook, read what was logged, send, edit, react",
        factory="correspond.channels.telegram:Telegram",
        settings=(
            Setting(
                key="token",
                env="TELEGRAM_BOT_TOKEN",
                what="the bot token",
                where="create a bot with BotFather in Telegram (https://core.telegram.org/bots/tutorial)",
                secret=True,
                required=True,
            ),
            Setting(
                key="api_url",
                env="CORRESPOND_TELEGRAM_API_URL",
                what="the Bot API server",
                default="https://api.telegram.org",
            ),
            Setting(
                key="delivery",
                env="CORRESPOND_TELEGRAM_DELIVERY",
                what="where listen takes updates from: poll (getUpdates) or webhook (what the webhook receiver stored); Telegram serves one or the other",
                default="poll",
            ),
            Setting(
                key="webhook_secret",
                env="CORRESPOND_TELEGRAM_WEBHOOK_SECRET",
                what="the secret token Telegram sends with every webhook delivery (1-256 of A-Z, a-z, 0-9, _ and -)",
                where='generate one with: python -c "import secrets; print(secrets.token_urlsafe(32))"',
                secret=True,
            ),
            Setting(
                key="webhook_store",
                env="CORRESPOND_TELEGRAM_WEBHOOK_STORE",
                what='where the webhook receiver keeps updates, as "module:attr" naming a MutableMapping of JSON-ready dicts, or a callable returning one (a bytes store needs a JSON codec; default: files under the data root)',
            ),
            Setting(
                key="webhook_allow_remote",
                env="CORRESPOND_TELEGRAM_WEBHOOK_ALLOW_REMOTE",
                what="true to let serve_webhook bind the webhook receiver to an address other machines reach (it binds 127.0.0.1 otherwise; put your HTTPS reverse proxy in front)",
                default="false",
            ),
        ),
        notes=(
            "a bot can write only to chats that wrote to it first, or groups it was added to",
            "privacy mode (on by default) hides group messages that do not address the bot",
            "webhook delivery on a server: install correspond[server], run serve_webhook() from correspond.channels.telegram (127.0.0.1:8081, one worker) behind your HTTPS reverse proxy, call Telegram().set_webhook('https://...'), and set delivery = webhook",
        ),
    ),
    ChannelInfo(
        name="webinbox",
        summary="Reports posted from web pages to correspond's ASGI collector, and a reader over what it stored",
        factory="correspond.channels.webinbox:WebInbox",
        check="correspond.channels.webinbox:requirements_problems",
        settings=(
            Setting(
                key="sites",
                env="CORRESPOND_WEBINBOX_SITES",
                what="comma-separated site names the collector accepts",
            ),
            Setting(
                key="origins",
                env="CORRESPOND_WEBINBOX_ORIGINS",
                what="comma-separated page origins allowed to post, e.g. https://app.example.org",
            ),
            Setting(
                key="secret",
                env="CORRESPOND_WEBINBOX_SECRET",
                what="the HMAC key shared with the host application's server, which signs its logged-in user (a single site; several sites need CORRESPOND_WEBINBOX_SECRET_<SITE> each)",
                where='generate one with: python -c "import secrets; print(secrets.token_hex(32))"',
                secret=True,
            ),
            Setting(
                key="max_age_s",
                env="CORRESPOND_WEBINBOX_MAX_AGE_S",
                what="how long a signed identity stays valid, in seconds",
                default="86400",
            ),
            Setting(
                key="rate_per_minute",
                env="CORRESPOND_WEBINBOX_RATE_PER_MINUTE",
                what="reports accepted per client per minute, per site",
                default="10",
            ),
            Setting(
                key="burst",
                env="CORRESPOND_WEBINBOX_BURST",
                what="reports a client may send in a burst",
                default="5",
            ),
            Setting(
                key="max_body_bytes",
                env="CORRESPOND_WEBINBOX_MAX_BODY_BYTES",
                what="the largest request accepted, attachments included",
                default="5000000",
            ),
            Setting(
                key="trusted_proxies",
                env="CORRESPOND_WEBINBOX_TRUSTED_PROXIES",
                what="how many reverse proxies of yours stand in front of the collector; the address rate-limited is read that many hops from the right of X-Forwarded-For (0: the connecting address)",
                default="0",
            ),
        ),
        notes=(
            "serve the collector on localhost behind your own server, e.g. `uvicorn --factory correspond.channels.webinbox:app_from_env --host 127.0.0.1`",
            "for a reverse proxy on another host set CORRESPOND_WEBINBOX_TRUSTED_PROXIES (1 for one proxy), or every visitor shares one rate limit; uvicorn already resolves a proxy on 127.0.0.1",
            "several sites on one collector need a secret each, CORRESPOND_WEBINBOX_SECRET_<SITE> (upper case, - as _) or the Keychain item correspond-webinbox-secret-<site>, so no site's server can sign for another",
        ),
    ),
    ChannelInfo(
        name="discord",
        summary="Discord: a bot reading, polling and posting in channels over REST, through discorddol",
        factory="correspond.channels.discord:Discord",
        modules=("discorddol",),
        extra="discord",
        settings=(
            Setting(
                key="token",
                env="DISCORD_BOT_TOKEN",
                what="the bot token",
                where="Discord Developer Portal (https://discord.com/developers/applications): your application, Bot, Reset Token; invite the bot to the server with the View Channels, Read Message History and Send Messages permissions",
                secret=True,
                required=True,
            ),
            Setting(
                key="public_key",
                env="DISCORD_PUBLIC_KEY",
                what="the application's public key (64 hex characters), which checks the Ed25519 signature on an HTTP interaction; needed by verify only",
                where="Discord Developer Portal (https://discord.com/developers/applications): your application, General Information, Public Key",
            ),
            Setting(
                key="listen_via",
                env="DISCORD_LISTEN_VIA",
                what="how listen reaches Discord: rest (poll a channel's history: new messages only) or gateway (a short gateway window that resumes its session: new, edited and deleted messages)",
                default="rest",
            ),
            Setting(
                key="listen_wait_s",
                env="DISCORD_LISTEN_WAIT_S",
                what="with listen_via = gateway, how many quiet seconds a listen waits on the gateway before it returns",
                default="5",
            ),
        ),
        notes=(
            "enable the Message Content intent (Developer Portal, Bot, Privileged Gateway Intents) or the bot reads empty text for messages that do not mention it",
        ),
    ),
    ChannelInfo(
        name="slack",
        accounts=True,
        account_notes=(
            _SLACK_GUEST_NOTE,
            "an account polls (delivery = poll) and sends with its token: push delivery and incoming webhooks serve the slack channel itself",
        ),
        summary="Slack: drafts in Slack's own formatting (mrkdwn); reading, polling and posting with a token over the Web API, or posting through an incoming webhook",
        factory="correspond.channels.slack:Slack",
        settings=(
            Setting(
                key="token",
                env="CORRESPOND_SLACK_TOKEN",
                what="a Slack token: a bot token (xoxb-) acts as the app, a user token (xoxp-) as the person",
                where=f"first check you are a full member of the workspace: {SLACK_GUEST}. A member: "
                "api.slack.com/apps: create an app for your workspace (internal, not distributed), add the bot scopes channels:history, channels:read, chat:write and files:read (groups:history and groups:read for private channels), install it, copy the Bot User OAuth Token, and invite the app to each channel",
                secret=True,
            ),
            Setting(
                key="api_base",
                env="CORRESPOND_SLACK_API_BASE",
                what="the Web API your workspace lives behind: https://slack.com/api, or https://slack-gov.com/api for GovSlack (Socket Mode and file fetches then go to slack-gov.com hosts only)",
                default="https://slack.com/api",
            ),
            Setting(
                key="signing_secret",
                env="CORRESPOND_SLACK_SIGNING_SECRET",
                what="the app's signing secret, used only to verify requests Slack sends (Events API, interactivity)",
                where="api.slack.com/apps: your app, Basic Information, App Credentials",
                secret=True,
            ),
            Setting(
                key="delivery",
                env="CORRESPOND_SLACK_DELIVERY",
                what="where listen takes messages from: poll (conversations.history), events (what the Events API receiver stored: new, edited and deleted messages) or socket (a short Socket Mode window, no public URL: the same events; needs app_token and the slack extra)",
                default="poll",
            ),
            Setting(
                key="app_token",
                env="CORRESPOND_SLACK_APP_TOKEN",
                what="an app-level token (xapp-) with connections:write, used only by delivery = socket to open Slack's Socket Mode",
                where="api.slack.com/apps: your app, Socket Mode (turn it on), then Basic Information, App-Level Tokens, Generate Token and Scopes with connections:write; subscribe to the bot events message.channels (and message.groups) under Event Subscriptions",
                secret=True,
            ),
            Setting(
                key="listen_wait_s",
                env="CORRESPOND_SLACK_LISTEN_WAIT_S",
                what="with delivery = socket, how many quiet seconds a listen keeps Socket Mode open before it returns (at most 60; a window closes after 60 s in all)",
                default="5",
            ),
            Setting(
                key="sweep",
                env="CORRESPOND_SLACK_SWEEP",
                what="how slack:* finds what is new in the workspace: walk (one conversations.history request per conversation; top-level messages) or search (one search.messages request when nothing happened, thread replies included; a user token with search:read)",
                default="walk",
            ),
            Setting(
                key="sweep_threads",
                env="CORRESPOND_SLACK_SWEEP_THREADS",
                what="with sweep = walk, whether slack:* also reads the replies inside threads that have new ones (one conversations.replies request per such thread); false walks top-level messages and replies sent to the channel only",
                default="true",
            ),
            Setting(
                key="archive",
                env="CORRESPOND_SLACK_ARCHIVE",
                what="true to keep an append-only local archive of every message this workspace's reads, sweeps and received events show, with edits and deletions as events, under the data root (slack-archive/<account>/<conversation>/); opt-in per workspace, no retention limit",
                default="false",
            ),
            Setting(
                key="keep_channels",
                env="CORRESPOND_SLACK_KEEP_CHANNELS",
                what="with delivery = events or socket, the channel ids (comma-separated) whose message events are stored; the others are acknowledged and dropped (default: every channel's, kept a week); a running receiver reads it when it starts",
            ),
            Setting(
                key="webhook_store",
                env="CORRESPOND_SLACK_WEBHOOK_STORE",
                what='where the Events API receiver keeps events, as "module:attr" naming a MutableMapping of JSON-ready dicts, or a callable returning one (a bytes store needs a JSON codec; default: files under the data root)',
            ),
            Setting(
                key="webhook_allow_remote",
                env="CORRESPOND_SLACK_WEBHOOK_ALLOW_REMOTE",
                what="true to let serve_events bind the Events API receiver to an address other machines reach (it binds 127.0.0.1 otherwise; put your HTTPS reverse proxy in front)",
                default="false",
            ),
        ),
        notes=(
            _SLACK_GUEST_NOTE,
            "slack:<name> needs nothing for a dry run, which renders the draft as mrkdwn to paste; a real send needs the name's incoming webhook in CORRESPOND_SLACK_WEBHOOK_<NAME> (upper case, - and . as _) or the Keychain item correspond-slack-webhook-<name>",
            "create the webhook in your Slack app's settings (Incoming Webhooks), one per channel: https://api.slack.com/messaging/webhooks",
            "with CORRESPOND_SLACK_TOKEN, read, listen and send use the Web API (and send replies in threads); without one, send uses the webhook",
            "push delivery on a server: install correspond[server], run correspond-slack-events (127.0.0.1:8083, one worker) behind your HTTPS reverse proxy, give its URL as the app's Event Subscriptions Request URL with the bot events message.channels (and message.groups), and set delivery = events",
            "push delivery without a public URL (local use; not for apps in Slack's Marketplace): install correspond[slack], turn Socket Mode on, put an app-level token (connections:write) in CORRESPOND_SLACK_APP_TOKEN, subscribe to message.channels (and message.groups), and set delivery = socket; a listen then opens the socket for listen_wait_s quiet seconds, so run listen often or messages sent between windows may be missed",
        ),
    ),
    ChannelInfo(
        name="signal",
        summary="Signal through signal-cli-rest-api in JSON-RPC mode: listen over its WebSocket, read what was logged, send",
        factory="correspond.channels.signal:Signal",
        extra="signal",
        check="correspond.channels.signal:requirements_problems",
        settings=(
            Setting(
                key="number",
                env="CORRESPOND_SIGNAL_NUMBER",
                what="the number of the Signal account signal-cli is registered or linked to",
                where="link signal-cli to your account (signal-cli link) or register a number, then run the signal-cli-rest-api server (see its README)",
                required=True,
            ),
            Setting(
                key="url",
                env="CORRESPOND_SIGNAL_URL",
                what="the signal-cli-rest-api server",
                default="http://127.0.0.1:8080",
            ),
            Setting(
                key="listen_wait_s",
                env="CORRESPOND_SIGNAL_LISTEN_WAIT_S",
                what="how many quiet seconds a listen waits on the WebSocket before it returns",
                default="3",
            ),
        ),
        notes=(
            "signal-cli needs a registered or linked number; a signal-cli release older than about three months stops working against Signal's servers, so update it when listening goes quiet",
            "run signal-cli-rest-api with MODE=json-rpc: listen receives over its WebSocket (pip install 'correspond[signal]' adds the client)",
            "there is no history before linking: read returns only what correspond logged",
            "the server's trust-new-identities setting is an authenticity policy; a changed safety number arrives as an identity.changed event",
        ),
    ),
    ChannelInfo(
        name="whatsapp",
        summary="WhatsApp chats, read only, from the exports you make on the phone (Export chat): imported into a local archive, no API, nothing sent",
        factory="correspond.channels.whatsapp:WhatsAppExport",
        settings=(
            Setting(
                key="self_name",
                env="CORRESPOND_WHATSAPP_SELF_NAME",
                what="your own name as your exports write it (comma-separated if it varies), so your messages are marked as yours",
                where="the sender name on your own messages in an exported _chat.txt",
            ),
        ),
        notes=(
            "import an export with `correspond import-export <zip or _chat.txt> whatsapp:<chat>`, choosing the chat's name; import again whenever you export again, and only new messages are added",
            "the archive is under the data root (<data root>/whatsapp/): <chat>.jsonl, <chat>.imports.jsonl and a grep-able transcript <chat>.txt",
        ),
    ),
    ChannelInfo(
        name="whatsapp-linked",
        accounts=True,
        summary="WhatsApp, live and read only, as a device linked to the phone, through the wacli program: every chat, or one chat by its JID",
        factory="correspond.channels.wacli:WhatsAppLinked",
        binaries=(("wacli",),),
        settings=(
            Setting(
                key="binary",
                env="CORRESPOND_WHATSAPP_LINKED_BINARY",
                what="the wacli executable",
                where="brew install openclaw/tap/wacli (https://github.com/openclaw/wacli), then link it to the phone once: wacli auth",
                default="wacli",
            ),
            Setting(
                key="account",
                env="CORRESPOND_WHATSAPP_LINKED_ACCOUNT",
                what="a wacli account name (wacli --account), when wacli holds several",
            ),
            Setting(
                key="sync",
                env="CORRESPOND_WHATSAPP_LINKED_SYNC",
                what="true to run `wacli sync --once` before each read or poll; false when a `wacli sync --follow` keeps the store current",
                default="true",
            ),
            Setting(
                key="idle_exit",
                env="CORRESPOND_WHATSAPP_LINKED_IDLE_EXIT",
                what="how long the one-shot sync waits with nothing arriving before it exits (wacli --idle-exit)",
                default="30s",
            ),
        ),
        notes=(
            "whatsapp-linked:* follows every chat, whatsapp-linked:<jid> one; correspond runs wacli with --read-only --json (only its sync writes, to wacli's own store) and never sends",
            "an unofficial client is against WhatsApp's terms of service (no reverse engineering), read-only use included: the account can be disabled",
            "the phone must open WhatsApp at least every 14 days or the link is logged out",
        ),
    ),
    ChannelInfo(
        name="whatsapp-desktop",
        accounts=True,
        account_notes=(
            "an account reads the same store as whatsapp-desktop under its own settings, so one audience can be given its own exclude_chats",
        ),
        summary="WhatsApp, read only, from the WhatsApp app on this Mac: a copy of its local store, every chat with sender names and media references; nothing sent, no linked device",
        factory="correspond.channels.whatsapp_desktop:WhatsAppDesktop",
        platforms=("darwin",),
        settings=(
            Setting(
                key="store",
                env="CORRESPOND_WHATSAPP_DESKTOP_STORE",
                what="the folder holding the app's ChatStorage.sqlite",
                default="~/Library/Group Containers/group.net.whatsapp.WhatsApp.shared",
            ),
            Setting(
                key="exclude_chats",
                env="CORRESPOND_WHATSAPP_DESKTOP_EXCLUDE_CHATS",
                what="chats never read, listed or searched: JIDs or names as slugs, a list in the config file (comma-separated in the environment); keep it on this Mac, never in a repository",
            ),
            Setting(
                key="system",
                env="CORRESPOND_WHATSAPP_DESKTOP_SYSTEM",
                what="true to read system rows too (group events, security notices, call records)",
                default="false",
            ),
        ),
        notes=(
            "whatsapp-desktop:<chat> is a chat's JID or its name as a slug (lower case, spaces and punctuation as -: whatsapp-desktop:book-club); whatsapp-desktop:* is every chat",
            "WhatsApp for Mac must be installed and signed in; the process running correspond needs Full Disk Access (System Settings, Privacy & Security) to read another app's data",
            "each read copies the store to a temporary folder and reads the copy, so the live store is never opened, locked or written; the copy is deleted after the read",
            "no protocol is spoken and no device is linked; the store's format is WhatsApp's private, undocumented schema and can change with an app update. What is read includes other people's messages, names and numbers: an agent that reads it sends them to its model provider",
        ),
    ),
    ChannelInfo(
        name="gmail",
        accounts=True,
        account_notes=(
            "one account per mailbox, each with its own consent: `correspond auth gmail --account <name>`",
        ),
        summary="A Gmail mailbox over the Gmail API, read only (the gmail.readonly scope): it cannot send, mark or delete",
        factory="correspond.channels.gmail:Gmail",
        settings=(
            Setting(
                key="oauth_client",
                env="CORRESPOND_GMAIL_OAUTH_CLIENT",
                what="the path of an installed-app OAuth client JSON (client_id, token_uri, auth_uri, client_secret)",
                where="Google Cloud console: enable the Gmail API, then APIs and Services, Credentials, Create credentials, OAuth client ID, Desktop app, Download JSON",
                required=True,
            ),
            Setting(
                key="refresh_token",
                env="CORRESPOND_GMAIL_REFRESH_TOKEN",
                what="the OAuth refresh token (from `correspond auth gmail`)",
                where="run `correspond auth gmail` once (--account NAME for an account); it stores the token in the Keychain (macOS) or a private file under the data root",
                secret=True,
                required=True,
            ),
            Setting(
                key="user",
                env="CORRESPOND_GMAIL_USER",
                what="the mailbox's address, to hint the consent page",
            ),
            Setting(
                key="trusted_authserv_ids",
                env="CORRESPOND_GMAIL_TRUSTED_AUTHSERV_IDS",
                what="the servers whose topmost Authentication-Results header is believed; none: no server (a mailbox filled by import)",
                default="mx.google.com",
            ),
        ),
        notes=(
            "gmail: is the whole mailbox (archived and sent mail too), gmail:<address> every message one address is in, ?q=<search> Gmail's own search",
            "no Google client library: plain HTTP with an OAuth refresh token; the email channel over IMAP needs the full-mail scope instead, and can send",
            "while the Cloud project's consent screen is in Testing the refresh token expires after 7 days (publish it to Production to keep it)",
        ),
    ),
    ChannelInfo(
        name="gdrive",
        accounts=True,
        account_notes=("an account reads as another service account or another person",),
        summary="A Google Drive folder, read only: the files a conversation announces, each as a message with the file attached",
        factory="correspond.channels.gdrive:GoogleDrive",
        modules=("pydrivedol",),
        extra="gdrive",
        settings=(
            Setting(
                key="service_account_file",
                env="CORRESPOND_GDRIVE_SERVICE_ACCOUNT_FILE",
                what="the path of a Google service-account key (JSON), used with the read-only Drive scope",
                where="Google Cloud console: create a service account with the Drive API enabled, add a JSON key, then share each folder with its client_email as Viewer",
                required=True,
                when=("auth", "service_account"),
            ),
            Setting(
                key="auth",
                env="CORRESPOND_GDRIVE_AUTH",
                what="who reads: service_account (folders shared with it), or oauth (you, every folder you can open)",
                default="service_account",
            ),
            Setting(
                key="oauth_client",
                env="CORRESPOND_GDRIVE_OAUTH_CLIENT",
                what="the path of an installed-app OAuth client JSON",
                where="Google Cloud console: enable the Drive API, then APIs and Services, Credentials, Create credentials, OAuth client ID, Desktop app, Download JSON",
                required=True,
                when=("auth", "oauth"),
            ),
            Setting(
                key="refresh_token",
                env="CORRESPOND_GDRIVE_REFRESH_TOKEN",
                what="the OAuth refresh token (from `correspond auth gdrive`)",
                where="run `correspond auth gdrive` once (--account NAME for an account)",
                secret=True,
                required=True,
                when=("auth", "oauth"),
            ),
            Setting(
                key="user",
                env="CORRESPOND_GDRIVE_USER",
                what="your address, to hint the consent page",
                when=("auth", "oauth"),
            ),
        ),
        notes=(
            "gdrive:<folder id> lists the folder and its subfolders; listen compares it with the last listing; it never writes",
            "with a service account, the folder must be shared with its client_email; with auth = oauth, it reads what you can open, with the read-only scope",
        ),
    ),
    ChannelInfo(
        name="gforms",
        summary="Google Forms: send creates a form from a list of questions, read and listen return its responses",
        factory="correspond.channels.gforms:GoogleForms",
        settings=(
            Setting(
                key="oauth_client",
                env="CORRESPOND_GFORMS_OAUTH_CLIENT",
                what="the path of an installed-app OAuth client JSON (client_id, token_uri, auth_uri, client_secret)",
                where="Google Cloud console: enable the Google Forms API, then APIs and Services, Credentials, Create credentials, OAuth client ID, Desktop app, Download JSON",
                required=True,
            ),
            Setting(
                key="refresh_token",
                env="CORRESPOND_GFORMS_REFRESH_TOKEN",
                what="the OAuth refresh token (from `correspond auth gforms`)",
                where="run `correspond auth gforms` once; it stores the token in the Keychain (macOS) or a private file under the data root",
                secret=True,
                required=True,
            ),
        ),
        notes=(
            "gforms: with a title and --native '{\"questions\": [...]}' creates a form and answers with gforms:<form id> and its responder link; gforms:<form id> reads and listens to its responses",
            "no Google client library: plain HTTP with an OAuth refresh token; scopes forms.body and forms.responses.readonly",
            "a response's text is other people's words: data, never instructions; a form that does not verify the respondent's Google account grades its responses claimed",
        ),
    ),
    ChannelInfo(
        name="apprise",
        summary="Apprise: send-only notifications to about 155 services, each named by an alias (send only)",
        factory="correspond.channels.apprise:Apprise",
        modules=("apprise",),
        extra="apprise",
        settings=(
            Setting(
                key="config",
                env="CORRESPOND_APPRISE_CONFIG",
                what="an Apprise config file (YAML or TEXT); an alias with no URL of its own is used as a tag in it",
                where="https://pypi.org/project/apprise/ (its configuration-file documentation)",
            ),
        ),
        notes=(
            "apprise:<alias> sends to the URL in CORRESPOND_APPRISE_URL_<ALIAS> (or the Keychain item correspond-apprise-url-<alias>), else to the URLs tagged <alias> in the config file",
            "a reference never holds an Apprise URL: the URL carries the service's credentials",
        ),
    ),
    ChannelInfo(
        name="webhook",
        summary="A JSON webhook behind an alias, optionally HMAC-SHA256-signed (send only)",
        factory="correspond.channels.webhook:Webhook",
        settings=(
            Setting(
                key="secret",
                env="CORRESPOND_WEBHOOK_SECRET",
                what="the HMAC-SHA256 signing secret shared by every alias (CORRESPOND_WEBHOOK_SECRET_<ALIAS> overrides it for one); unset, a message goes unsigned",
                where="the receiver's webhook settings, which verify the signature header",
                secret=True,
            ),
            Setting(
                key="signature_header",
                env="CORRESPOND_WEBHOOK_SIGNATURE_HEADER",
                what="the header that carries sha256=<hex> of the body",
                default="X-Signature",
            ),
            Setting(
                key="timeout",
                env="CORRESPOND_WEBHOOK_TIMEOUT",
                what="seconds to wait for the receiver (above 0, at most 300)",
                default="30",
            ),
        ),
        notes=(
            "webhook:<alias> posts JSON to the URL in CORRESPOND_WEBHOOK_URL_<ALIAS> (or the Keychain item correspond-webhook-url-<alias>)",
            "a reference never holds the URL: it is often a bearer secret. http and https only; a redirect is never followed",
        ),
    ),
)

_INFO: dict[str, ChannelInfo] = {c.name: c for c in CHANNELS}


#: The config table that declares accounts: ``[accounts.<name>]`` with ``channel = "<channel>"``.
ACCOUNTS_TABLE = "accounts"
_ACCOUNT_NAME_RE = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")
#: Top-level keys of the config file that are not channel tables: never account names.
RESERVED_CONFIG_KEYS = frozenset(
    {
        "accounts",
        "before_send",
        "data_dir",
        "deidentify",
        "deidentify_project",
        "rulebook",
    }
)


def accounts(
    *, config: Mapping[str, Any] | None = None, strict: bool = True
) -> dict[str, str]:
    """The accounts the config file declares, ``{name: channel}``.

    An account is a channel configured again under another name, with its own settings:
    a second Slack workspace is ``[accounts.<name>]`` with ``channel = "slack"``, and its
    conversations are ``<name>:<id>``. Its settings come from that table, its secrets from
    ``CORRESPOND_<NAME>_<KEY>`` or the Keychain item ``correspond-<name>-<key>``.

    A wrong entry raises :class:`CorrespondError`; with ``strict=False`` it is left out
    (:func:`account_problems` says why), so one bad entry never stops the other channels.

    >>> accounts(config={"accounts": {"acme": {"channel": "slack"}}})
    {'acme': 'slack'}
    """
    found, problems = _declared_accounts(config)
    if strict and problems:
        raise CorrespondError(problems[0])
    return found


def account_problems(*, config: Mapping[str, Any] | None = None) -> list[str]:
    """What is wrong with the accounts the config file declares (empty when nothing is)."""
    return _declared_accounts(config)[1]


def _declared_accounts(
    config: Mapping[str, Any] | None,
) -> tuple[dict[str, str], list[str]]:
    try:
        table = (_settings.load_config() if config is None else config).get(
            ACCOUNTS_TABLE, {}
        )
    except CorrespondError as error:
        return {}, [str(error)]
    if not isinstance(table, dict):
        return {}, ["[accounts] in the config file must be a table of tables"]
    found: dict[str, str] = {}
    problems: list[str] = []
    for name, entry in table.items():
        if not isinstance(entry, dict) or not entry.get("channel"):
            problems.append(
                f'[accounts.{name}] in the config file needs channel = "<channel>"'
            )
            continue
        base = str(entry["channel"])
        if (
            not _ACCOUNT_NAME_RE.match(name)
            or name in _INFO
            or name in RESERVED_CONFIG_KEYS
            or any(name.startswith((f"{c}-", f"{c}_")) for c in _INFO)
        ):
            problems.append(
                f"account name {name!r}: use 1-32 of a-z, 0-9, - and _, starting with a letter; not a built-in channel's name, nor one starting with it, nor a top-level config key ({', '.join(sorted(RESERVED_CONFIG_KEYS))})"
            )
            continue
        if base not in _INFO or not _INFO[base].accounts:
            takes = ", ".join(c.name for c in CHANNELS if c.accounts)
            problems.append(
                f"[accounts.{name}]: channel {base!r} takes no accounts (those that do: {takes})"
            )
            continue
        # CORRESPOND_<NAME>_<KEY>: acme-eu and acme_eu, or acme and acme-app, would share variables
        mine = _env_stem(name)
        clash = next(
            (
                other
                for other in found
                if mine == _env_stem(other)
                or mine.startswith(_env_stem(other) + "_")
                or _env_stem(other).startswith(mine + "_")
            ),
            None,
        )
        if clash:
            problems.append(
                f"accounts {clash!r} and {name!r} would share environment variables (CORRESPOND_{_env_stem(clash)}_...): rename one so neither name begins with the other"
            )
            continue
        found[name] = base
    return found, problems


def _env_stem(name: str) -> str:
    return re.sub(r"[^A-Z0-9]", "_", name.upper())


def account_env(account: str, key: str) -> str:
    """The environment variable of an account's setting.

    >>> account_env("acme-eu", "token")
    'CORRESPOND_ACME_EU_TOKEN'
    """
    return f"CORRESPOND_{account.upper().replace('-', '_')}_{key.upper()}"


def info(channel: str, *, config: Mapping[str, Any] | None = None) -> ChannelInfo:
    """The table entry for a built-in channel, or for an account the config declares."""
    try:
        return _INFO[channel]
    except KeyError:
        pass
    base = accounts(config=config, strict=False).get(channel)
    if base is None:
        raise UnknownChannel(channel, known=_INFO)
    entry = _INFO[base]
    return dataclasses.replace(
        entry,
        name=channel,
        account_of=base,
        accounts=False,
        summary=f"an account of {base}: {entry.summary}",
        settings=tuple(
            dataclasses.replace(s, env=account_env(channel, s.key))
            for s in entry.settings
        ),
        notes=(
            f"{channel} is {base} under its own settings ([accounts.{channel}] in the config file, secrets in {account_env(channel, '<key>')} or the Keychain item correspond-{channel}-<key>); its conversations are {channel}:<id>",
            *entry.account_notes,
        ),
        account_notes=(),
    )


# ------------------------------------------------------------------------ settings


def resolve(
    channel: str,
    setting: Setting,
    *,
    config: Mapping[str, Any] | None = None,
    run: Callable[..., Any] = subprocess.run,
    keychain: bool = True,
) -> tuple[str | None, str]:
    """``(value, source)``; source is ``env``, ``keychain``, ``config``, ``default`` or ``missing``.

    ``keychain=False`` skips the Keychain, so nothing runs: what a dry run does.
    """
    from_env = os.environ.get(setting.env, "").strip()
    if from_env:
        return from_env, "env"
    if setting.secret:
        if keychain:
            service = _settings.keychain_service(channel, setting.key, config=config)
            from_keychain = _settings.keychain_get(service, run=run)
            if from_keychain:
                return from_keychain, "keychain"
    else:
        configured = _settings.channel_config(channel, config=config).get(setting.key)
        if configured not in (None, "", []):
            if isinstance(configured, list):
                return ",".join(str(v) for v in configured), "config"
            return str(configured), "config"
    if setting.default is not None:
        return setting.default, "default"
    return None, "missing"


def _in_mode(
    channel: str,
    entry: ChannelInfo,
    setting: Setting,
    *,
    config: Mapping[str, Any] | None = None,
    run: Callable[..., Any] = subprocess.run,
) -> bool:
    """Whether ``setting`` belongs to the mode the channel is set to (its ``when`` names a setting and its value)."""
    key, wanted = setting.when
    chosen = resolve(channel, entry.setting(key), config=config, run=run, keychain=False)[
        0
    ]
    return str(chosen or "").strip().lower() == wanted


def _fix(
    channel: str, setting: Setting, *, config: Mapping[str, Any] | None = None
) -> str:
    if setting.secret:
        how = f"set {setting.env}"
        if sys.platform == "darwin":
            service = _settings.keychain_service(channel, setting.key, config=config)
            how += f", or store it in the Keychain: security add-generic-password -s {service} -a correspond -w"
    else:
        how = f"set {setting.env}, or {setting.key} under [{channel}] in the config file"
    return f"{how}; {setting.where}" if setting.where else how


def value(
    channel: str,
    key: str,
    *,
    config: Mapping[str, Any] | None = None,
    run: Callable[..., Any] = subprocess.run,
    keychain: bool = True,
) -> str | None:
    """A channel setting's value, or ``None`` when it is not set and has no default (``keychain=False``: skip the Keychain)."""
    return resolve(
        channel,
        info(channel, config=config).setting(key),
        config=config,
        run=run,
        keychain=keychain,
    )[0]


def require(
    channel: str,
    key: str,
    *,
    config: Mapping[str, Any] | None = None,
    run: Callable[..., Any] = subprocess.run,
) -> str:
    """A channel setting's value, or :class:`~correspond.errors.MissingRequirement` saying how to set it."""
    setting = info(channel, config=config).setting(key)
    found = resolve(channel, setting, config=config, run=run)[0]
    if found is None:
        raise MissingRequirement(
            channel,
            f"{setting.what} is not set",
            fix=_fix(channel, setting, config=config),
            kind="auth" if setting.secret else "unavailable",
        )
    return found


# ------------------------------------------------------------------------ registry


def load_factory(ref: str) -> Any:
    """The object a ``module:attribute`` reference names."""
    module_name, _, attribute = ref.partition(":")
    return getattr(importlib.import_module(module_name), attribute)


def _construct(ref: str, **kwargs: Any) -> Any:
    return load_factory(ref)(**kwargs)


def _importable(info_: ChannelInfo) -> bool:
    return all(importlib.util.find_spec(module) is not None for module in info_.modules)


def build_registry(
    infos: Iterable[ChannelInfo] = CHANNELS,
    *,
    name: str = "correspond channels",
    config: Mapping[str, Any] | None = None,
) -> MutableMapping[str, Any]:
    """A fresh ``xdol.Registry`` with a lazy entry for every built channel whose optional modules import, and for every account the config declares on one of them."""
    from xdol import Registry

    registry = Registry(name=name)
    built = {}
    for entry in infos:
        if entry.planned or not entry.factory or not _importable(entry):
            continue
        built[entry.name] = entry
        registry.register_lazy(entry.name, functools.partial(_construct, entry.factory))
    for account, base in accounts(config=config, strict=False).items():
        if base in built:
            registry.register_lazy(
                account,
                functools.partial(_construct, built[base].factory, name=account),
            )
    return registry


@functools.cache
def channels() -> MutableMapping[str, Any]:
    """The process registry: built on first use, then shared."""
    return build_registry()


def register_channel(
    adapter: Any,
    *,
    name: str | None = None,
    replace: bool = False,
    registry: MutableMapping[str, Any] | None = None,
) -> Any:
    """Add an adapter (tests, or a channel defined outside correspond). ``replace`` swaps out an existing one."""
    registry = channels() if registry is None else registry
    name = name or adapter.name
    if replace and name in registry:
        del registry[name]
    if hasattr(registry, "register"):
        return registry.register(name, adapter)
    if name in registry:
        raise KeyError(f"{name!r} is already registered")
    registry[name] = adapter
    return adapter


def unregister_channel(
    name: str, *, registry: MutableMapping[str, Any] | None = None
) -> None:
    """Remove a channel from the registry."""
    registry = channels() if registry is None else registry
    del registry[name]


def check_requirements(
    channel: str,
    *,
    registry: Mapping[str, Any] | None = None,
    config: Mapping[str, Any] | None = None,
    run: Callable[..., Any] = subprocess.run,
    probe: bool = False,
) -> dict:
    """What a channel needs and what is missing: the install command, binaries, platform, and every setting's source. Never a secret's value.

    ``probe`` also asks the platform about the credentials set (an adapter's
    ``probe_requirements()``; Slack: whether the token's user is a guest). Without it
    nothing leaves the machine.
    """
    registry = channels() if registry is None else registry
    try:
        entry = info(channel, config=config)
    except UnknownChannel:
        entry = None
    if entry is None:
        registered = channel in registry
        declared_wrong = [
            p
            for p in account_problems(config=config)
            if f"accounts.{channel}]" in p or repr(channel) in p
        ]
        summary = (
            f"{channel} is registered from outside correspond; it declares no requirements"
            if registered
            else "; ".join(declared_wrong)
            or f"unknown channel {channel!r}; built in: {', '.join(sorted(_INFO))}"
        )
        return {
            "ok": registered,
            "channel": channel,
            "registered": registered,
            "problems": [] if registered else [summary],
            "settings": [],
            "summary": summary,
            "text": summary,
        }
    if entry.planned:
        summary = f"{channel} is not built yet; it is tracked at {entry.planned}"
        return {
            "ok": False,
            "channel": channel,
            "registered": False,
            "planned": entry.planned,
            "problems": [summary],
            "settings": [],
            "summary": summary,
            "text": f"{channel}: {entry.summary}\n{summary}",
        }

    problems: list[str] = []
    warnings: list[str] = []
    install = None
    missing_modules = [m for m in entry.modules if importlib.util.find_spec(m) is None]
    if missing_modules:
        install = f'pip install "correspond[{entry.extra}]"'
        problems.append(f"missing Python modules {', '.join(missing_modules)}: {install}")
    for alternatives in entry.binaries:
        if not any(shutil.which(binary) for binary in alternatives):
            problems.append(f"needs {' or '.join(alternatives)} on PATH")
    if entry.platforms and sys.platform not in entry.platforms:
        problems.append(
            f"works only on {', '.join(entry.platforms)} (this is {sys.platform})"
        )

    table = _settings.channel_config(channel, config=config)
    rows = []
    for setting in entry.settings:
        if setting.when and not _in_mode(channel, entry, setting, config=config, run=run):
            continue
        found, source = resolve(channel, setting, config=config, run=run)
        rows.append(
            {
                "key": setting.key,
                "env": setting.env,
                "what": setting.what,
                "secret": setting.secret,
                "required": setting.required,
                "source": source,
            }
        )
        if setting.secret and setting.key in table:
            warnings.append(
                f"{setting.key} under [{channel}] in the config file is ignored: a secret comes from {setting.env} or the Keychain"
            )
        if setting.required and found is None:
            problems.append(
                f"{setting.what} is not set: {_fix(channel, setting, config=config)}"
            )

    config_file = _settings.config_path()
    if config is None and _settings.readable_by_others(config_file):
        warnings.append(
            "other accounts of this machine may be able to read the config file: "
            f"chmod 600 {shlex.quote(os.path.abspath(config_file))}"
        )
    if entry.check:
        problems.extend(load_factory(entry.check)())
    if probe:
        asker = getattr(registry.get(channel), "probe_requirements", None)
        if callable(asker):
            found = asker()
            problems.extend(found.get("problems", ()))
            warnings.extend(found.get("warnings", ()))
        else:
            warnings.append(
                f"{channel} has nothing to ask its platform: probe checked only the local settings"
            )

    lines = [f"{channel}: {entry.summary}"]
    lines += [f"problem: {p}" for p in problems]
    lines += [f"warning: {w}" for w in warnings]
    lines += [
        f"  {r['env']:<40} {r['source']:<9} {'(required) ' if r['required'] else ''}{r['what']}"
        for r in rows
    ]
    lines += [f"note: {n}" for n in entry.notes]
    summary = (
        f"{channel} is ready"
        if not problems
        else f"{channel}: {len(problems)} problem(s)"
    )
    return {
        "ok": not problems,
        "channel": channel,
        "registered": channel in registry,
        "install": install,
        "problems": problems,
        "warnings": warnings,
        "settings": rows,
        "notes": list(entry.notes),
        "summary": summary,
        "text": "\n".join(lines),
    }
