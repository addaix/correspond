"""What a sent message promised (#188): gists with a resolved date, never the text."""

from datetime import datetime, timezone

import pytest

from correspond import drafts, promises
from correspond.testing import FakeChannel, demo_channel

MONDAY = datetime(2026, 12, 14, 9, 0, tzinfo=timezone.utc)


def _one(text, now=MONDAY):
    found = promises.find(text, now=now)
    assert len(found) == 1, found
    return found[0]


@pytest.mark.parametrize(
    "text, gist, due",
    [
        ("I'll send the deck by Friday.", "Send the deck", "2026-12-18"),
        ("I will send the deck on Monday.", "Send the deck", "2026-12-14"),  # said on a Monday: today
        ("We'll confirm tomorrow.", "Confirm", "2026-12-15"),
        ("I'll call you tonight!", "Call you", "2026-12-14"),
        ("I'll send the report by 2027-01-05.", "Send the report", "2027-01-05"),
        ("I'll send the report by 5 January.", "Send the report", "2027-01-05"),
        ("I'll send the report by Jan 5th.", "Send the report", "2027-01-05"),
        ("I'll send it in 3 days.", "Send it", "2026-12-17"),
        ("I'll send it by the end of the week.", "Send it", "2026-12-18"),
        ("I'll send it by the end of the month.", "Send it", "2026-12-31"),
        ("By Friday I'll send the deck.", "Send the deck", "2026-12-18"),
        ("I'm going to review the draft before Thursday", "Review the draft", "2026-12-17"),
        ("Je vous enverrai le devis demain.", "Enverrai le devis", "2026-12-15"),
        ("Nous confirmerons d'ici vendredi.", "Confirmerons", "2026-12-18"),
    ],
)
def test_a_commitment_becomes_a_gist_with_its_date_resolved_against_the_send_time(text, gist, due):
    assert _one(text) == {"gist": gist, "complete_by": due, "basis": "inferred"}


@pytest.mark.parametrize(
    "text",
    [
        "I'll send it next week.",  # a day that is a guess is no date
        "I'll send it next Friday.",
        "I'll send it sometime.",
    ],
)
def test_a_phrase_that_cannot_be_resolved_leaves_the_promise_without_a_date(text):
    assert "complete_by" not in _one(text)


@pytest.mark.parametrize(
    "text",
    [
        "Could you send it by Friday?",
        "Will I send it by Friday? Maybe.",
        "If I find it, I'll forward it.",
        "If you like I'll send it Friday.",
        "I'll probably send it Friday.",
        "I'll be there on Friday.",
        "I won't send it.",
        "Je ne vous enverrai rien.",
        "Je serai là vendredi.",
        "Mon CV est en pièce jointe.",
        "> I'll send the deck by Friday.\n\nThanks.",
        "Thanks.\n\nOn Mon, 7 Dec 2026, Ada <ada@example.org> wrote:\nI'll send it Friday.",
        "```\nI'll send it Friday\n```",
        "Nothing here.",
        "",
    ],
)
def test_what_is_not_a_promise_of_the_sender_is_not_found(text):
    assert promises.find(text, now=MONDAY) == []


def test_a_message_keeps_its_promises_in_order_without_repeating_one():
    text = "I'll send the deck Friday. I'll send the deck Friday. We will call you tomorrow."
    assert [p["gist"] for p in promises.find(text, now=MONDAY)] == ["Send the deck", "Call you"]


def test_a_gist_is_cut_to_twenty_five_words():
    long = "I'll " + " ".join(f"word{i}" for i in range(60))
    gist = _one(long)["gist"]
    assert len(gist.split()) == promises.MAX_GIST_WORDS and gist.endswith("…")


def test_the_date_is_the_sends_own_day():
    late = datetime(2026, 12, 14, 23, 30, tzinfo=timezone.utc)
    assert _one("I'll send it tomorrow.", now=late)["complete_by"] == "2026-12-15"


def test_a_sent_record_carries_the_promises_and_still_no_text():
    channel = FakeChannel("fake", conversations=demo_channel().conversations)
    registry, store = {"fake": channel}, {}
    made = drafts.draft(
        "fake:example/demo", "Thanks Ada. I'll send the numbers by Friday.",
        store=store, registry=registry, now=MONDAY,
    )  # fmt: skip
    result = drafts.send_draft(
        made["draft"]["id"], store=store, registry=registry, sent_log={}, sends={}, now=MONDAY
    )
    record = store[made["draft"]["id"]]
    assert result.ok and "text" not in record
    assert record["promises"] == [
        {"gist": "Send the numbers", "complete_by": "2026-12-18", "basis": "inferred"}
    ]
    assert "Thanks Ada" not in str(record)
