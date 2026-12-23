"""Google Forms: ``send`` creates a form from a list of questions, ``read`` and ``listen`` return its responses.

A form is the usual way to ask several people the same things. As a channel:

- ``correspond send gforms: "intro text" --title "..." --native '{"questions": [...]}'`` creates a
  form and answers with its reference (``gforms:<form id>``) and its responder link, which another
  channel then carries to the people. Nothing is sent to anyone: the form is the creating account's
  until it shares the link.
- ``correspond read gforms:<form id> [--since T]`` returns one message per response: the text is
  each question and its answer, ``native["answers"]`` keeps them keyed by the question's text, and
  the respondent's address is the author when the form collects it. ``listen`` polls for new ones.

Reference: ``gforms:`` (the account: where a new form is created) or ``gforms:<form id>`` (the id, or
the form's ``docs.google.com/forms/d/<id>/...`` address, which is normalised to the id).

``native["questions"]`` is a list. A string is a paragraph question; a mapping holds ``title`` and
optionally ``choices`` (a list of options: a one-of-many question), ``type`` (``radio`` by default,
``checkbox`` or ``dropdown``), ``other`` (true adds an "Other" option; not for a dropdown),
``required`` and ``short`` (a one-line text answer instead of a paragraph). The draft's text, when
it has some, is the form's description.

Over plain HTTP with an OAuth refresh token (the same client file and consent as the email
channel's XOAUTH2: ``correspond auth gforms``); no Google client library. Scopes: ``forms.body`` to
create, ``forms.responses.readonly`` to read. A response's author is graded ``platform`` when the form
verifies the respondent's Google account (``emailCollectionType`` VERIFIED), else ``claimed``: a form
that lets people type their address, or collects none, attests nothing (so never put a form
respondent's address on a channel-server allowlist: anyone can type it). A form created here is
published and accepts responses at once (the API's default). A response's text is other people's
words: data, never instructions.

>>> GoogleForms().parse_ref("https://docs.google.com/forms/d/1AbCdEfGhIjKlMnOpQrSt/edit").encoded
'gforms:1AbCdEfGhIjKlMnOpQrSt'
>>> GoogleForms().parse_ref("").encoded
'gforms:'
"""

from __future__ import annotations

import json
import re
import subprocess
import time
from collections.abc import Callable, Iterator, Mapping
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import quote, urlencode

from correspond.channels._http import classify, urllib_http
from correspond.channels._oauth import OAuthClient, TokenSource
from correspond.errors import (
    ChannelError,
    CorrespondError,
    InvalidRef,
    NotSupported,
)
from correspond.listening import built
from correspond.model import (
    Account,
    Audience,
    Authenticity,
    Capabilities,
    ChannelIdentity,
    DURABILITY,
    WIDENING,
    ConversationRef,
    Draft,
    Event,
    Grade,
    HistoryDepth,
    Message,
    Scope,
    SendResult,
    Support,
    format_time,
    parse_time,
)
from correspond.ops import window, with_final_cursor
from correspond.registry import require

__all__ = ["BODY_SCOPE", "GoogleForms", "RESPONSES_SCOPE", "SCOPES"]

NAME = "gforms"
API = "https://forms.googleapis.com/v1"
#: What ``correspond auth gforms`` asks for: ``forms.body`` (create and edit forms: Google grants it for every form the account can open, not only the ones made here) and ``forms.responses.readonly``.
BODY_SCOPE = "https://www.googleapis.com/auth/forms.body"
RESPONSES_SCOPE = "https://www.googleapis.com/auth/forms.responses.readonly"
SCOPES = (BODY_SCOPE, RESPONSES_SCOPE)
FORM_ID_RE = re.compile(r"^[A-Za-z0-9_-]{10,128}$")
FORM_URL_RE = re.compile(
    r"^https://docs\.google\.com/forms/d/(?:e/)?(?P<id>[A-Za-z0-9_-]{10,128})(?:[/?#].*)?$"
)
#: How far back a first poll reads.
LISTEN_LOOKBACK = timedelta(days=1)
#: The most questions one send creates, and the longest title and question text (Google's own limits are looser).
MAX_QUESTIONS = 100
MAX_TITLE_CHARS = 300
MAX_CHOICES = 100
#: ``type`` of a choice question, as the API names it.
CHOICE_TYPES = {"radio": "RADIO", "checkbox": "CHECKBOX", "dropdown": "DROP_DOWN"}
RESPONSES_PAGE_SIZE = 500
#: Pages of responses one read follows before it says it stopped.
MAX_PAGES = 200
HTTP_TIMEOUT_S = 30
#: A response counts as edited when it was last submitted this much after its creation (the two stamps of an untouched response may differ by a hair).
EDIT_TOLERANCE = timedelta(seconds=2)

_CLAIMED = Authenticity(
    grade=Grade.CLAIMED,
    evidence={
        "source": "a Google Forms response: the respondent's address is what the form collected, not attested"
    },
)
_VERIFIED = Authenticity(
    grade=Grade.PLATFORM,
    evidence={
        "source": "a Google Forms response from a form that verifies the respondent's Google account"
    },
)


def _form_id(id: str) -> str:
    """A form id from an id or a form address; :class:`InvalidRef` otherwise."""
    text = (id or "").strip()
    if FORM_ID_RE.match(text):
        return text
    match = FORM_URL_RE.match(text)
    if match:
        return match["id"]
    raise InvalidRef(
        f"gforms references are gforms: (a new form), gforms:<form id> or a docs.google.com/forms address, not gforms:{id}"
    )


def _checked_questions(native: Mapping[str, Any]) -> list[dict[str, Any]]:
    """``native["questions"]`` as validated question mappings; a mistake is a ``validation`` error that says which."""
    raw = native.get("questions", [])
    if not isinstance(raw, (list, tuple)):
        raise ChannelError(
            "native questions is a list of questions (a string, or a mapping with a title)",
            kind="validation",
        )
    if len(raw) > MAX_QUESTIONS:
        raise ChannelError(
            f"a form takes at most {MAX_QUESTIONS} questions here, not {len(raw)}",
            kind="validation",
        )
    questions = []
    for number, item in enumerate(raw, 1):
        question = {"title": item} if isinstance(item, str) else item
        if not isinstance(question, Mapping):
            raise ChannelError(
                f"question {number} is a string or a mapping, not {type(item).__name__}",
                kind="validation",
            )
        unknown = sorted(
            set(question) - {"title", "choices", "type", "other", "required", "short"}
        )
        if unknown:
            raise ChannelError(
                f"question {number} has unknown keys {unknown}", kind="validation"
            )
        title = question.get("title")
        title = title.strip() if isinstance(title, str) else ""
        if not title or len(title) > MAX_TITLE_CHARS or "\n" in title:
            raise ChannelError(
                f"question {number} needs a one-line title of 1 to {MAX_TITLE_CHARS} characters",
                kind="validation",
            )
        for flag in ("required", "short", "other"):
            if flag in question and not isinstance(question[flag], bool):
                raise ChannelError(
                    f"question {number}: {flag} is true or false", kind="validation"
                )
        choices = question.get("choices")
        kind = str(question.get("type") or "radio").lower()
        if choices is not None:
            if (
                not isinstance(choices, (list, tuple))
                or not choices
                or len(choices) > MAX_CHOICES
                or not all(
                    isinstance(c, str)
                    and c.strip()
                    and "\n" not in c
                    and len(c) <= MAX_TITLE_CHARS
                    for c in choices
                )
                or len({c.strip() for c in choices}) != len(choices)
            ):
                raise ChannelError(
                    f"question {number}: choices is a list of 1 to {MAX_CHOICES} different one-line strings",
                    kind="validation",
                )
            if kind not in CHOICE_TYPES:
                raise ChannelError(
                    f"question {number}: type is one of {sorted(CHOICE_TYPES)}, not {kind!r}",
                    kind="validation",
                )
            if question.get("short"):
                raise ChannelError(
                    f"question {number}: short is for a text question, not one with choices",
                    kind="validation",
                )
            if question.get("other") and kind == "dropdown":
                raise ChannelError(
                    f"question {number}: a dropdown cannot have an Other option",
                    kind="validation",
                )
        elif question.get("other") or "type" in question:
            raise ChannelError(
                f"question {number}: type and other need choices", kind="validation"
            )
        questions.append(
            {
                "title": title,
                "choices": [c.strip() for c in choices] if choices is not None else None,
                "type": kind,
                "other": bool(question.get("other")),
                "required": bool(question.get("required")),
                "short": bool(question.get("short")),
            }
        )
    return questions


def _item_request(index: int, question: Mapping[str, Any]) -> dict[str, Any]:
    """The ``createItem`` request that adds ``question`` at ``index``."""
    if question["choices"] is not None:
        options = [{"value": c} for c in question["choices"]]
        if question["other"]:
            options.append({"isOther": True})
        kind: dict[str, Any] = {
            "choiceQuestion": {"type": CHOICE_TYPES[question["type"]], "options": options}
        }
    else:
        kind = {"textQuestion": {"paragraph": not question["short"]}}
    return {
        "createItem": {
            "item": {
                "title": question["title"],
                "questionItem": {"question": {"required": question["required"], **kind}},
            },
            "location": {"index": index},
        }
    }


def _submitted(message: Message) -> datetime:
    """When a response was last submitted (its creation, unless it was edited)."""
    return _time(message.native.get("last_submitted_at")) or message.sent_at


def _time(value: Any) -> datetime | None:
    try:
        return parse_time(value)
    except CorrespondError:
        return None


class GoogleForms:
    """Google Forms over HTTP: send creates a form, read and listen return its responses."""

    name = NAME

    def __init__(
        self,
        *,
        http: Callable[..., Any] = urllib_http,
        run: Callable[..., Any] = subprocess.run,
        clock: Callable[[], float] = time.time,
        tokens: Any = None,
    ):
        self.http = http
        self.run = run
        self.clock = clock
        self._tokens = tokens

    # ----------------------------------------------------------------- plumbing

    def _access_token(self) -> str:
        if self._tokens is None:
            client = OAuthClient.load(require(NAME, "oauth_client", run=self.run))
            refresh = require(NAME, "refresh_token", run=self.run)
            self._tokens = TokenSource(client, refresh, http=self.http, clock=self.clock)
        return self._tokens.access_token()

    def _call(
        self,
        method: str,
        path: str,
        payload: Any = None,
        *,
        query: Mapping[str, str] | None = None,
    ) -> Any:
        """One Forms API call; the JSON answer. A failure names the call, never the token or the form's content."""
        url = f"{API}/{path}" + (f"?{urlencode(query)}" if query else "")
        headers = {"Authorization": f"Bearer {self._access_token()}"}
        body = None
        if payload is not None:
            headers["Content-Type"] = "application/json; charset=utf-8"
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        response = self.http(
            method, url, headers=headers, body=body, timeout=HTTP_TIMEOUT_S
        )
        if response.status >= 400:
            raise classify(
                response.status,
                f"Google Forms refused {method} {path.split('?', 1)[0]} ({response.status})",
                response.headers,
            )
        answer = response.json()
        if not isinstance(answer, Mapping):
            raise ChannelError(
                f"Google Forms answered {method} {path.split('?', 1)[0]} with something other than an object",
                kind="unavailable",
            )
        return answer

    # --------------------------------------------------------------------- shape

    @property
    def capabilities(self) -> Capabilities:
        """Create a form, read and listen to its responses; nothing else."""
        return Capabilities(
            channel=NAME,
            read=Support.FULL,
            listen=Support.PARTIAL,
            send=Support.PARTIAL,
            initiate=Support.FULL,
            audience=Support.PARTIAL,
            history_depth=HistoryDepth.FULL,
            listen_modes=built("gforms"),
            grades=(Grade.PLATFORM, Grade.CLAIMED),
            max_title_length=MAX_TITLE_CHARS,
            draft_fields=("questions",),
            native_fields=(
                "response_id",
                "answers",
                "respondent_email",
                "files",
                "created_at",
                "last_submitted_at",
            ),
            notes=(
                "send creates a form (gforms: with a title and native questions) and answers with gforms:<form id> and its responder link; it sends nothing to anyone, and it cannot post to an existing form",
                "read returns one message per response, the text each question with its answer; a form that lets the respondent type an address, or collects none, grades its responses claimed",
                "a file-upload answer is listed by name only (native files); its content is not fetched",
                "listen polls the responses; a response edited after it was delivered comes again as message.updated",
                "scopes: forms.body (create) and forms.responses.readonly (read), from `correspond auth gforms`",
                "audience is the form's owner and editors (who see every response); the Forms API does not list them, so the audience is never complete",
            ),
        )

    def parse_ref(self, id: str) -> ConversationRef:
        """``gforms:`` (the account, where a new form is made) or a form id; a form address is normalised to its id."""
        if not (id or "").strip():
            return ConversationRef(channel=NAME, id="", kind="account")
        return ConversationRef(channel=NAME, id=_form_id(id), kind="form")

    def audience(self, ref: ConversationRef, *, draft: Any = None) -> Audience:
        """Who reads what is written: for a new form, whoever holds its responder link; for a form, its owner and editors (responses) and its responders.

        A created form is published and accepts responses, and the link is its only access
        control (unless the form restricts responders), so it is treated as public: its
        title, description and questions go to anyone the link reaches.
        """
        if not ref.id:
            return Audience(
                ref=ref.encoded,
                scope=Scope.PUBLIC,
                complete=False,
                classes=("anyone who is given the responder link",),
                external=None,
                retractable=False,
                durability=DURABILITY,
                widening=WIDENING,
                evidence=(
                    "a form created through the API is published and accepts responses; only its owner sees it until its link is shared, but nothing here limits who the link goes to",
                ),
            )
        return Audience(
            ref=ref.encoded,
            scope=Scope.NAMED,
            complete=False,
            classes=("the form's owner and its editors, who see every response",),
            evidence=("the Forms API does not list a form's collaborators",),
        )

    # -------------------------------------------------------------------- send

    def send(
        self, ref: ConversationRef, draft: Draft, *, dry_run: bool = False
    ) -> SendResult:
        """Create a form with ``draft.title``, ``draft.text`` as its description and ``draft.native["questions"]``."""
        if ref.id:
            raise NotSupported(
                "send to an existing form",
                NAME,
                alternatives=(
                    "send to gforms: opens a new form; responses are read with read, and a form is edited in Google Forms",
                ),
            )
        title = (draft.title or "").strip()
        if not title:
            raise ChannelError("a form needs a title (--title)", kind="validation")
        if len(title) > MAX_TITLE_CHARS:
            raise ChannelError(
                f"a form's title is at most {MAX_TITLE_CHARS} characters",
                kind="validation",
            )
        questions = _checked_questions(draft.native)
        description = (draft.text or "").strip()
        requests: list[dict[str, Any]] = []
        if description:
            requests.append(
                {
                    "updateFormInfo": {
                        "info": {"description": description},
                        "updateMask": "description",
                    }
                }
            )
        requests += [_item_request(i, q) for i, q in enumerate(questions)]
        plan = {
            "action": "create a Google form",
            "request": f"POST forms, then POST forms/<id>:batchUpdate with {len(requests)} request(s)",
            "title": title,
            "description": description or None,
            "questions": [
                q["title"]
                + (f" ({q['type']} of {len(q['choices'])})" if q["choices"] else "")
                for q in questions
            ],
        }
        if dry_run:
            return SendResult(
                ok=True,
                channel=NAME,
                conversation=ref.encoded,
                operation="send",
                dry_run=True,
                plan=plan,
            )
        form = self._call(
            "POST", "forms", {"info": {"title": title, "documentTitle": title}}
        )
        form_id = str(form.get("formId") or "")
        if not form_id:
            raise ChannelError(
                "Google Forms created a form but answered without its id: look in Google Forms before sending again",
                kind="unconfirmed",
            )
        if requests:
            try:
                self._call(
                    "POST",
                    f"forms/{quote(form_id, safe='')}:batchUpdate",
                    {"requests": requests},
                )
            except ChannelError as error:
                raise ChannelError(
                    f"the form was created (gforms:{form_id}) but its questions were not added: {error}",
                    kind="unconfirmed",
                ) from None
        link = form.get("responderUri")
        return SendResult(
            ok=True,
            channel=NAME,
            conversation=f"{NAME}:{form_id}",
            operation="send",
            message_id=form_id,
            url=link,
            account=Account(channel=NAME, id="forms", acts_as="user"),
            plan={**plan, "responder_link": link},
        )

    # -------------------------------------------------------------------- read

    def _form(self, form_id: str) -> Mapping[str, Any]:
        return self._call("GET", f"forms/{quote(form_id, safe='')}")

    @staticmethod
    def _titles(form: Mapping[str, Any]) -> dict[str, str]:
        """``{question id: the question's text}``: the text is its item's title."""
        titles = {}
        for item in form.get("items") or ():
            question = ((item or {}).get("questionItem") or {}).get("question") or {}
            if question.get("questionId"):
                titles[str(question["questionId"])] = str(item.get("title") or "")
        return titles

    def _responses(
        self, form_id: str, *, after: datetime | None
    ) -> Iterator[Mapping[str, Any]]:
        """The responses submitted at or after ``after`` rounded down to the second, every page of them.

        The filter is asked in whole seconds and inclusively, so a response stamped in the
        same second as ``after`` is never lost; the caller drops what it already has.
        """
        query: dict[str, str] = {"pageSize": str(RESPONSES_PAGE_SIZE)}
        if after is not None:
            stamp = after.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            query["filter"] = f"timestamp >= {stamp}"
        for _ in range(MAX_PAGES):
            page = self._call(
                "GET", f"forms/{quote(form_id, safe='')}/responses", query=query
            )
            yield from page.get("responses") or ()
            token = page.get("nextPageToken")
            if not token:
                return
            query = {**query, "pageToken": str(token)}
        raise ChannelError(
            f"the form has more than {MAX_PAGES * RESPONSES_PAGE_SIZE} responses in that window: pass a closer --since",
            kind="unavailable",
        )

    def _message(
        self,
        ref: ConversationRef,
        response: Mapping[str, Any],
        titles: Mapping[str, str],
        *,
        verified: bool,
    ) -> Message:
        email = str(response.get("respondentEmail") or "")
        answers: dict[str, list[str]] = {}
        files: list[str] = []
        lines = []
        for question_id, answer in (response.get("answers") or {}).items():
            title = titles.get(str(question_id)) or f"question {question_id}"
            values = [
                str(a.get("value", ""))
                for a in ((answer or {}).get("textAnswers") or {}).get("answers") or ()
            ]
            names = [
                str(f.get("fileName") or f.get("fileId") or "file")
                for f in ((answer or {}).get("fileUploadAnswers") or {}).get("answers")
                or ()
            ]
            files += names
            shown = values + [f"(file: {n})" for n in names]
            answers[title] = shown
            lines.append(f"{title}: {'; '.join(shown)}")
        created = _time(response.get("createTime")) or datetime.fromtimestamp(
            0, tz=timezone.utc
        )
        submitted = _time(response.get("lastSubmittedTime")) or created
        native: dict[str, Any] = {
            "response_id": response.get("responseId"),
            "answers": answers,
            "files": files,
            "created_at": format_time(created),
            "last_submitted_at": format_time(submitted),
        }
        if email:
            native["respondent_email"] = email
        return Message(
            id=str(response.get("responseId") or ""),
            conversation=ref,
            author=ChannelIdentity(
                channel=NAME,
                native_id=email or str(response.get("responseId") or ""),
                handle=email or None,
            ),
            authenticity=_VERIFIED if verified and email else _CLAIMED,
            sent_at=created,
            text="\n".join(lines),
            edited_at=submitted if submitted - created > EDIT_TOLERANCE else None,
            native=native,
            raw=response,
        )

    def _read_form(
        self, ref: ConversationRef, *, after: datetime | None
    ) -> list[Message]:
        form = self._form(ref.id)
        titles = self._titles(form)
        verified = (form.get("settings") or {}).get("emailCollectionType") == "VERIFIED"
        return [
            self._message(ref, r, titles, verified=verified)
            for r in self._responses(ref.id, after=after)
        ]

    def read(
        self,
        ref: ConversationRef,
        *,
        since: datetime | None = None,
        limit: int | None = None,
    ) -> list[Message]:
        """The form's responses, oldest first; ``since`` is asked of Google."""
        if not ref.id:
            raise NotSupported(
                "read of gforms: (no form named)",
                NAME,
                alternatives=("read gforms:<form id>, the id send answered with",),
            )
        messages = self._read_form(ref, after=since)
        messages.sort(key=lambda m: m.sent_at)
        return window(messages, since=since, limit=limit)

    def poll(
        self, ref: ConversationRef, *, cursor: str | None = None, limit: int | None = None
    ):
        """Responses submitted after ``cursor`` (the last submission time seen); a first poll looks back a day.

        A response edited after it was delivered is submitted again, so it comes back with
        its ``edited_at`` set as ``message.updated``.
        """
        if not ref.id:
            raise NotSupported("listen to gforms: (no form named)", NAME)
        after = _time(cursor) if cursor else None
        first = after is None
        if first:
            after = (
                datetime.fromtimestamp(self.clock(), tz=timezone.utc) - LISTEN_LOOKBACK
            )
        messages = self._read_form(ref, after=after)
        if (
            not first
        ):  # the filter is inclusive to the second: drop what the cursor already covers
            messages = [m for m in messages if _submitted(m) > after]
        messages.sort(key=_submitted)
        if limit and limit > 0:
            messages = messages[:limit]
        events = [
            Event(
                kind="message.updated" if m.edited_at else "message.created",
                channel=NAME,
                delivery_id=f"{NAME}:{ref.id}:{m.id}:{format_time(_submitted(m))}",
                message=m,
            )
            for m in messages
        ]
        newest = max((_submitted(m) for m in messages), default=None)
        final = (
            format_time(newest) if newest else (None if cursor else format_time(after))
        )
        return with_final_cursor(events, final)
