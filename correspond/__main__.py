# PYTHON_ARGCOMPLETE_OK
"""``correspond`` on the command line: ``cw`` over :data:`correspond.tools.TOOLS`, plus the operator's own commands.

``auth`` (a consent in the browser) and :data:`correspond.tools.OPERATOR_TOOLS` (``release``:
send a held write the operator approved; ``rewrite-copies``: de-identify what an older version
left in the copies) are on the command line only, never in a tool list.

``--json`` anywhere prints the tool's result as JSON instead of text. ``-`` as the text of
``send`` or ``edit`` reads it from stdin. A result with ``ok: false`` exits with status 1 (2 when it needs the operator, 3 when a send's
conversation moved since ``--seen-through``, 4 when the outbound rulebook blocks the draft).
"""

import dataclasses
import json
import sys

import cw

from correspond import tools
from correspond.auth import AUTH_COMMANDS, auth_main
from correspond.render import exit_status, render

_REF = {
    "help": "a conversation reference, <channel>:<id> (e.g. github:octocat/hello-world#1)"
}
_DRY_RUN = {
    "help": "show the plan, who can read it and the before_send verdict; contact nothing but the audience lookup, and change nothing"
}
_REQUIRE_CHECK = {
    "help": "stop the write (before_send_unavailable) unless the config names a real before_send check; for unattended callers ($CORRESPOND_REQUIRE_CHECK=1 does the same)"
}
_CC = {"help": "comma-separated addresses to copy (email)"}
_BCC = {
    "help": "comma-separated addresses to copy blind (email): they count in the audience"
}
#: Per-parameter help for the command line (the tools' docstrings are the command help).
HELP = {
    "requirements": {
        "channel": {"help": "a channel name, e.g. telegram"},
        "probe": {
            "help": "also ask the platform about the credentials set (Slack: whether the token's user is a guest); contacts the platform"
        },
    },
    "capabilities": {"channel": {"help": "a channel name, e.g. github"}},
    "listen-routes": {
        "channel": {"help": "a channel name (default: every built-in channel)"}
    },
    "watch": {
        "ref": _REF,
        "name": {
            "help": "names the subscription and the rule (default: from the reference)"
        },
        "match": {"help": "which messages, e.g. '*?author=github:ada' (default: all)"},
        "notify": {"help": "where a notice goes, e.g. ntfy:"},
        "command": {"help": "a shell command given the messages as JSON on stdin"},
        "emit": {"help": "the event type whenthen jobs listen for, e.g. partner.wrote"},
        "every": {"help": "how often to ask: 5m, 6h, 1d"},
        "own": {"help": "let your own messages set it off too"},
        "at_most": {"help": "how often to act: a burst is one action (default 5m)"},
        "tell": {
            "help": "who is told each time a command ran or an event was emitted, e.g. macos:, or none"
        },
        "instructions": {"help": "the words of the notice"},
    },
    "interrupt": {
        "name": {"help": "a short name: family, lease"},
        "said": {"help": "what the operator said, word for word"},
        "who": {"help": "addresses, handles or names, comma-separated"},
        "group": {"help": "a group of the config's [groups]"},
        "about": {"help": "a subject in plain words, judged by a model"},
        "where": {"help": "a channel: email, slack, whatsapp"},
        "lasting": {"help": "how long: 3 days, 12h, 2 weeks"},
        "until": {"help": "a date (to the end of that day) or a time"},
        "replace": {"help": "put it in the place of the rule of the same name"},
        "dry_run": {"help": "say what the rule would be, and keep nothing"},
    },
    "ref": {"ref": _REF},
    "read": {
        "ref": _REF,
        "since": {
            "help": "only messages sent or edited at or after this ISO 8601 time, or this age ago (30min, 12h, 14d, 2w)"
        },
        "limit": {"help": "keep the most recent N messages"},
    },
    "conversations": {
        "channel": {"help": "a channel or account name, e.g. whatsapp-desktop"},
        "limit": {"help": "at most N conversations (default 30)"},
        "unread": {"help": "only conversations with unread messages"},
    },
    "unanswered": {
        "channel": {"help": "a channel or account name, e.g. whatsapp-desktop"},
        "since": {
            "help": "only conversations active since this ISO 8601 time or age (default 14d)"
        },
        "limit": {"help": "at most N conversations (default 20)"},
        "groups": {"help": "include group conversations"},
    },
    "search-channel": {
        "ref": {
            "help": "where to search: one conversation, or <channel>:* for all of them"
        },
        "query": {"help": "the words every message found must hold"},
        "since": {"help": "only messages at or after this ISO 8601 time or age (30d)"},
        "limit": {"help": "at most N messages (default 20)"},
    },
    "save-attachments": {
        "ref": _REF,
        "out": {"help": "the folder to write the files into (made if missing)"},
        "since": {
            "help": "only messages at or after this ISO 8601 time, or this age ago (30min, 12h, 14d, 2w)"
        },
        "until": {"help": "only messages before this ISO 8601 time"},
        "author": {
            "help": "only this author's: me, or part of a name, handle or id (case ignored)"
        },
        "media_type": {
            "help": "only attachments whose type starts with this, e.g. video/ or image/"
        },
        "limit": {"help": "read only the most recent N messages"},
        "overwrite": {"help": "replace a file already there that holds other bytes"},
        "dry_run": {"help": "list what would be saved; write nothing"},
    },
    "read-file": {
        "file": {
            "help": "the file's link, the link of the message that carries it, its id, or words of its name"
        },
        "which": {"help": "the same as FILE, for a caller that gives options only"},
        "channel": {"help": "the channel or account that has it (default slack)"},
        "conversation": {"help": "only files shared there, e.g. general"},
        "author": {"help": "only files this person shared: words of their name"},
        "kind": {"help": "word, pdf, powerpoint, excel or text"},
    },
    "import-export": {
        "path": {"help": "the export: the .zip from Export chat, or its _chat.txt"},
        "ref": {
            "help": "the chat's archive, whatsapp:<chat> (a name you choose, e.g. whatsapp:ada-lovelace)"
        },
        "date-order": {
            "help": "dmy or mdy, when the export's dates are ambiguous (default: decided from the export)"
        },
        "tz": {
            "help": "the IANA time zone of the phone that exported it, e.g. Europe/London (default: this machine's)"
        },
    },
    "listen": {
        "ref": _REF,
        "limit": {"help": "at most N events"},
        "peek": {"help": "show new events without moving the cursor"},
        "data_dir": {"help": "where cursors are kept (default: the data root)"},
    },
    "audience": {
        "ref": _REF,
        "cc": _CC,
        "bcc": _BCC,
        "notify": {"help": "the send's notify list (on email those addresses go in Cc)"},
    },
    "send": {
        "ref": _REF,
        "text": {"help": "the message, or - to read it from stdin"},
        "title": {"help": "a title; on github:owner/repo it opens an issue"},
        "reply_to": {"help": "the id of the message this answers"},
        "priority": {"help": "low, normal, high or urgent (channels with priorities)"},
        "cc": _CC,
        "bcc": _BCC,
        "native": {
            "help": 'channel-specific fields as a JSON object, e.g. \'{"labels": ["question"], "assignees": ["octocat"]}\' when opening a GitHub issue (see capabilities: draft_fields)'
        },
        "notify": {
            "help": "comma-separated handles (GitHub, Telegram) or addresses (email) the channel must notify: a missing mention is added, an address goes in Cc"
        },
        "dry_run": _DRY_RUN,
        "require_check": _REQUIRE_CHECK,
        "seen_through": {
            "help": "the time you last read the conversation (ISO 8601); if anyone else wrote since, nothing is sent and the exit status is 3 (the newer messages are in the plan)"
        },
        "approval": {
            "help": "a reference kept with the record of this send, e.g. who approved it"
        },
        "rests_on": {
            "help": "a reference kept with the record of this send, e.g. the message it answers"
        },
        "audience": {
            "help": "refuse the send unless the conversation's readers satisfy this policy; owner-only: a private GitHub repository with no collaborator but its owner; not-public: any conversation that is not public (both looked up now, refused when the lookup fails)"
        },
    },
    "sent": {
        "ref": {"help": "only this conversation (default: all)"},
        "since": {"help": "only sends at or after this time"},
    },
    "replies": {
        "ref": {"help": "the conversation the message was sent to"},
        "to": {
            "help": "the sent message's id, or the rests_on kept with it (default: the newest send there)"
        },
        "code": {
            "help": "a short token the sent text carried (ADA-12): replies that quote it are found as 'code', to confirm"
        },
        "since": {"help": "read from this time instead of the send's"},
    },
    "edit": {
        "ref": _REF,
        "message_id": {"help": "the message id, as read shows it"},
        "text": {"help": "the new text, or - to read it from stdin"},
        "dry_run": _DRY_RUN,
        "require_check": _REQUIRE_CHECK,
    },
    "react": {
        "ref": _REF,
        "message_id": {"help": "the message id, as read shows it"},
        "reaction": {"help": "the reaction, e.g. +1 or eyes (see capabilities)"},
        "dry_run": _DRY_RUN,
        "require_check": _REQUIRE_CHECK,
    },
    "label": {
        "ref": _REF,
        "labels": {
            "help": "comma-separated labels to add (a label name may not itself contain a comma)"
        },
        "dry_run": _DRY_RUN,
        "require_check": _REQUIRE_CHECK,
    },
    "unlabel": {
        "ref": _REF,
        "labels": {
            "help": "comma-separated labels to remove (a label name may not itself contain a comma)"
        },
        "dry_run": _DRY_RUN,
        "require_check": _REQUIRE_CHECK,
    },
    "close": {
        "ref": _REF,
        "reason": {
            "help": "why, in the channel's vocabulary (GitHub issues: completed, not_planned or duplicate)"
        },
        "dry_run": _DRY_RUN,
        "require_check": _REQUIRE_CHECK,
    },
    "reopen": {
        "ref": _REF,
        "dry_run": _DRY_RUN,
        "require_check": _REQUIRE_CHECK,
    },
    "upload": {"ref": _REF, "dry_run": _DRY_RUN, "require_check": _REQUIRE_CHECK},
    "check": {
        "ref": _REF,
        "text": {"help": "the draft's text, or - to read it from stdin"},
        "html": {"help": "the text is an HTML body: check what its reader sees"},
        "attached": {
            "help": "comma-separated names of files already attached where this machine cannot read them (a mailbox draft's)"
        },
    },
    "webhook-info": {"channel": {"help": "a channel name, e.g. telegram"}},
    "set-webhook": {
        "channel": {"help": "a channel name, e.g. telegram"},
        "url": {"help": "the HTTPS address of your own webhook receiver"},
        "dry_run": _DRY_RUN,
        "require_check": _REQUIRE_CHECK,
    },
    "delete-webhook": {
        "channel": {"help": "a channel name, e.g. telegram"},
        "drop_pending_updates": {"help": "discard the updates Telegram is holding"},
        "dry_run": _DRY_RUN,
        "require_check": _REQUIRE_CHECK,
    },
    "authored": {
        "text": {"help": "one email body as plain text, or - to read it from stdin"}
    },
    "release": {
        "key": {
            "help": "the held write's key, <draft id>:<32 hex characters>, as the approval surface received it"
        }
    },
    "authored-thread": {
        "path": {"help": "a JSON file: bodies, message objects, or {messages: [...]}"},
        "author": {"help": "keep only senders containing this text"},
    },
}


def _egress(as_json):
    def egress(result, *, out, err):
        if as_json:
            print(json.dumps(result, indent=2, ensure_ascii=False, default=str), file=out)
            return exit_status(result) if isinstance(result, dict) else 0
        stdout, stderr, code = render(result)
        if stderr:
            print(stderr, file=err)
        if stdout:
            print(stdout, file=out)
        return code

    return egress


def main(argv=None):
    """Run one ``correspond`` command."""
    for stream in (
        sys.stdout,
        sys.stderr,
    ):  # a cp1252 pipe must not crash on a message's characters
        getattr(stream, "reconfigure", lambda **_: None)(errors="backslashreplace")
    argv = list(sys.argv[1:] if argv is None else argv)
    if (
        argv[:1] and argv[0] in AUTH_COMMANDS
    ):  # an operator's consent flow (opens a browser): never a tool
        raise SystemExit(auth_main(argv[1:]))
    as_json = "--json" in argv
    commands = {
        tool.__name__.replace("_", "-"): tool
        for tool in [*tools.TOOLS, *tools.OPERATOR_TOOLS]
    }
    config = {
        command: {param: dict(spec) for param, spec in params.items()}
        for command, params in HELP.items()
    }
    for command in ("send", "edit", "authored", "check"):
        config[command]["text"]["codec"] = lambda text: (
            sys.stdin.read() if text == "-" else text
        )
    raise SystemExit(
        cw.dispatch(
            commands,
            [a for a in argv if a != "--json"],
            prog="correspond",
            convention=dataclasses.replace(cw.MODERN, default_in_help=False),
            egress=_egress(as_json),
            config=config,
        )
    )


if __name__ == "__main__":
    main()
