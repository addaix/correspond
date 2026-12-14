"""What a sent message promised: short gists with a resolved date, never the text.

A reader that keeps a ledger of what the operator owes (acquaint's asks ledger) needs, per
sent message, ``promises: [{"gist", "complete_by", "basis"}]``: what was promised, in 25
words or fewer, and the day it is due when the message said one. :func:`find` reads the text
the way the outbound rulebook does (quoted replies, signatures, code and links removed) and
finds first-person commitments in English and French (``I'll send the deck by Friday``,
``je vous enverrai le devis demain``). A date phrase is resolved against the send time to
``YYYY-MM-DD`` with ``basis: "inferred"``; a phrase it cannot resolve without guessing
(``next week``, ``next Friday``) leaves the promise without a date, never with a wrong one.

>>> from datetime import datetime, timezone
>>> sent = datetime(2026, 12, 14, 9, 0, tzinfo=timezone.utc)  # a Monday
>>> find("Thanks! I'll send the deck by Friday.", now=sent)
[{'gist': 'Send the deck', 'complete_by': '2026-12-18', 'basis': 'inferred'}]
>>> find("I will call you tomorrow. See you.", now=sent)[0]["complete_by"]
'2026-12-15'
>>> find("I'll send it sometime", now=sent)
[{'gist': 'Send it sometime', 'basis': 'inferred'}]
>>> find("Could you send it? If I find it I'll forward it.", now=sent)
[]
"""

from __future__ import annotations

import calendar
import re
from collections.abc import Callable
from datetime import date, datetime, timedelta

from correspond.rulebook import strip_text

#: A gist is at most this many words (the asks ledger's limit).
MAX_GIST_WORDS = 25
#: A message that promises more than this many things keeps the first of them.
MAX_PROMISES = 10
#: What is cut from the text before it is read: quoted replies, signatures, code, links.
STRIPPED = ("quoted", "signature", "code", "urls")
#: The only basis a date here ever has: it was read off the text, not stated as data.
BASIS = "inferred"

_WEEKDAYS = {
    **{n: i for i, n in enumerate(calendar.day_name)},
    # no three-letter forms: "mon" is also French for "my", "sun" and "sat" are words
    "tues": 1, "weds": 2, "thur": 3, "thurs": 3,
    "lundi": 0, "mardi": 1, "mercredi": 2, "jeudi": 3, "vendredi": 4, "samedi": 5, "dimanche": 6,
}  # fmt: skip
_WEEKDAYS = {k.lower(): v for k, v in _WEEKDAYS.items()}
_MONTHS = {
    **{n.lower(): i for i, n in enumerate(calendar.month_name) if n},
    **{n.lower(): i for i, n in enumerate(calendar.month_abbr) if n},
    "sept": 9,
    "janvier": 1, "février": 2, "fevrier": 2, "mars": 3, "avril": 4, "mai": 5, "juin": 6,
    "juillet": 7, "août": 8, "aout": 8, "septembre": 9, "octobre": 10, "novembre": 11,
    "décembre": 12, "decembre": 12,
}  # fmt: skip
_DAY = "|".join(sorted(_WEEKDAYS, key=len, reverse=True))
_MONTH = "|".join(sorted(_MONTHS, key=len, reverse=True))
_LEAD = r"(?:(?:by|before|on|until|till|for|due|no later than|at the latest|avant|pour|d'ici|jusqu'à|le)\s+)?"

#: Each date phrase, as (pattern, resolver of its match and the send day to a day or None).
#: Longest first: the first that matches a sentence is the date, and is cut from the gist.
_DATES: list[tuple[re.Pattern, Callable[[re.Match, date], date | None]]] = []


def _on(pattern: str):
    def register(resolve):
        _DATES.append((re.compile(_LEAD + pattern + r"\b", re.I), resolve))
        return resolve

    return register


def _next_weekday(today: date, weekday: int) -> date:
    return today + timedelta(days=(weekday - today.weekday()) % 7)


@_on(r"(?P<y>\d{4})-(?P<m>\d{2})-(?P<d>\d{2})")
def _iso(m, today):
    try:
        return date(int(m["y"]), int(m["m"]), int(m["d"]))
    except ValueError:
        return None


@_on(r"(?:the\s+)?(?P<d>\d{1,2})(?:st|nd|rd|th|er)?\s+(?:of\s+)?(?P<mon>" + _MONTH + r")\.?(?:\s+(?P<y>\d{4}))?")
def _day_month(m, today):
    return _calendar(m, today)


@_on(r"(?P<mon>" + _MONTH + r")\.?\s+(?P<d>\d{1,2})(?:st|nd|rd|th)?(?:,?\s+(?P<y>\d{4}))?")
def _month_day(m, today):
    return _calendar(m, today)


def _calendar(m: re.Match, today: date) -> date | None:
    month, day = _MONTHS[m["mon"].lower()], int(m["d"])
    years = [int(m["y"])] if m["y"] else [today.year, today.year + 1]
    for year in years:
        try:
            found = date(year, month, day)
        except ValueError:
            continue
        if found >= today or m["y"]:
            return found
    return None


@_on(r"next\s+(?:" + _DAY + r")|next week|next month|la semaine prochaine|le mois prochain|lundi prochain")
def _vague(m, today):
    return None  # the day it means is a guess: no date


@_on(r"(?:the\s+)?end of (?:the\s+)?(?:day|today)|eod|tonight|today|this evening|aujourd'hui|ce soir")
def _today(m, today):
    return today


@_on(r"tomorrow|demain")
def _tomorrow(m, today):
    return today + timedelta(days=1)


@_on(r"(?:the\s+)?end of (?:the\s+)?week|eow|end of this week|fin de semaine")
def _end_of_week(m, today):
    return _next_weekday(today, 4)


@_on(r"(?:the\s+)?end of (?:the\s+)?month|fin du mois|fin de mois")
def _end_of_month(m, today):
    return today.replace(day=calendar.monthrange(today.year, today.month)[1])


@_on(r"in\s+(?P<n>\d{1,3})\s+(?P<unit>days?|weeks?)")
def _in_some(m, today):
    return today + timedelta(days=int(m["n"]) * (7 if m["unit"].startswith("w") else 1))


@_on(r"(?:this\s+)?(?P<day>" + _DAY + r")")
def _weekday(m, today):
    return _next_weekday(today, _WEEKDAYS[m["day"].lower()])


#: "I'll send", "we will confirm", "I'm going to call", "I promise to reply".
_ENGLISH = re.compile(
    r"\b(?:I|we)(?:'ll|’ll|\s+will|\s+shall|\s*(?:am|'m|’m|are|'re|’re)\s+going\s+to|\s+promise\s+to|\s+commit\s+to)\s+"
    r"(?!(?:probably|maybe|perhaps|possibly|hopefully|not|never|be|see you|let you|miss|love|think|hear|need|have to|might)\b)"
    r"(?P<what>[^\n]+)",
    re.I,
)
#: "je vous enverrai", "nous confirmerons": a future-tense verb straight after the pronoun.
_FRENCH = re.compile(
    r"\b(?:je|j'|nous)\s*(?:(?:vous|te|lui|leur|t'|m'|l'|le|la|les)\s*)*"
    r"(?!(?:ser|aur|pourr|verr|ir|saur|devr|voudr|ne)(?:ai|ons)\b)"
    r"(?P<what>\w+(?:rai|rons)\b[^\n]*)",
    re.I,
)
#: A sentence that starts conditional is not a promise (its condition may never hold).
_CONDITIONAL = re.compile(r"^\W*(?:if|unless|in case|should|si|sauf)\b", re.I)
_SENTENCE_END = re.compile(r"(?<=[.!?…])\s+|\n+")


def _clean(gist: str) -> str:
    gist = re.sub(r"\s+([,;:])", r"\1", " ".join(gist.split())).strip(" ,;:.!-–—")
    words = gist.split()
    if len(words) > MAX_GIST_WORDS:
        gist = " ".join(words[:MAX_GIST_WORDS]) + "…"
    return gist[:1].upper() + gist[1:]


def _dated(sentence: str, today: date) -> tuple[str, date | None]:
    """``sentence`` without its date phrase, and the day that phrase means (``None``: no date, or one it will not guess)."""
    for pattern, resolve in _DATES:
        found = pattern.search(sentence)
        if found:
            return (sentence[: found.start()] + " " + sentence[found.end() :]), resolve(
                found, today
            )
    return sentence, None


def find(text: str, *, now: datetime) -> list[dict]:
    """The promises ``text`` makes, in order: ``[{"gist", "complete_by"?, "basis"}]``.

    ``now`` is the send time: the day a phrase like ``Friday`` or ``tomorrow`` is resolved
    from (its own time zone's day). A gist is the committed action without its date phrase,
    25 words at most, never the sentence's other words. The same promise twice is one.
    """
    today = now.date()
    found: list[dict] = []
    seen: set[tuple] = set()
    for sentence in _SENTENCE_END.split(strip_text(text or "", STRIPPED)):
        if "?" in sentence or _CONDITIONAL.match(sentence):
            continue
        match = _ENGLISH.search(sentence) or _FRENCH.search(sentence)
        if not match:
            continue
        before = sentence[: match.start()]
        if re.search(r"\b(?:if|unless|when|once|si|quand|sauf)\b", before, re.I):
            continue  # "If I find it, I'll forward it": conditional
        rest, due = _dated(match["what"], today)
        if due is None:  # the date may open the sentence: "By Friday I'll send it"
            _, due = _dated(before, today)
        gist = _clean(rest)
        if not gist:
            continue
        key = (gist.lower(), due)
        if key in seen:
            continue
        seen.add(key)
        found.append(
            {"gist": gist, **({"complete_by": due.isoformat()} if due else {}), "basis": BASIS}
        )
    return found[:MAX_PROMISES]
