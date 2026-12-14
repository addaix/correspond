"""What a sent message promised (#188): gists with a resolved date, never the text."""

from datetime import datetime, timedelta, timezone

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
        ("I will send the deck on Monday.", "Send the deck", "2026-12-21"),  # said on a Monday: next week's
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
        ("Je vous enverrai le devis demain.", "Vous enverrai le devis", "2026-12-15"),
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


# ------------------------------------------------------------ the first review of #191


@pytest.mark.parametrize(
    "text, gist, due",
    [
        ("I'll send Arthur the deck.", "Send Arthur the deck", None),  # "thur" inside a name
        ("I'll send Theodore the contract.", "Send Theodore the contract", None),  # "eod" inside one
        ("I'll send it by EOD.", "Send it", "2026-12-14"),
        ("I'll send it by tonight.", "Send it", "2026-12-14"),
        ("I'll send you the 12 Dec invoice by Friday.", "Send you the 12 Dec invoice", "2026-12-18"),
        ("I'll send it may 2 people agree.", "Send it may 2 people agree", None),
        ("I'll send it by Dec. 20.", "Send it", "2026-12-20"),
        ("I'll call Mr. Smith tomorrow.", "Call Mr. Smith", "2026-12-15"),
        ("I'll send it by Monday.", "Send it", "2026-12-21"),  # sent on a Monday: not due on send
        ("I'll let you know by Friday.", "Let you know", "2026-12-18"),
        ("Je vais envoyer le devis vendredi.", "Envoyer le devis", "2026-12-18"),
        ("I'll send it on Friday or Monday.", "Send it on Friday or Monday", None),  # two dates: no guess
    ],
)
def test_a_name_a_second_date_or_an_abbreviation_never_makes_a_wrong_date(text, gist, due):
    found = _one(text)
    assert found["gist"] == gist and found.get("complete_by") == due


@pytest.mark.parametrize("text", ["We'll see.", "I will no longer send updates.", "Nous sommes environs dix."])
def test_not_every_will_is_a_promise(text):
    assert promises.find(text, now=MONDAY) == []


def test_a_gist_never_holds_an_address_or_a_handle_and_is_cut_to_two_hundred_characters():
    found = _one("I'll send the report to ada@example.org and @ada by Friday.")
    assert found["gist"] == "Send the report" and "@" not in str(found)
    gist = _one("I'll " + " ".join(["extraordinarily"] * 24))["gist"]
    assert len(gist) <= promises.MAX_GIST_CHARS and gist.endswith("…")


def test_the_day_is_read_in_the_senders_zone():

    late = datetime(2026, 12, 15, 1, 30, tzinfo=timezone.utc)  # still Monday evening in Los Angeles
    assert _one("I'll call tomorrow.", now=late)["complete_by"] == "2026-12-16"
    pacific = promises.find("I'll call tomorrow.", now=late, tz=timezone(timedelta(hours=-8)))  # a fixed offset: Windows has no tz database
    assert pacific[0]["complete_by"] == "2026-12-15"


def _sent_record(text="Thanks Ada. I'll send the numbers to Jane Doe by Friday."):
    channel = FakeChannel("fake", conversations=demo_channel().conversations)
    registry, store = {"fake": channel}, {}
    made = drafts.draft("fake:example/demo", text, store=store, registry=registry, now=MONDAY)
    return registry, store, made["draft"]["id"]


def test_the_promises_of_a_sent_record_go_through_the_deidentifier_and_never_stay_in_clear_on_failure():
    registry, store, draft_id = _sent_record()
    seen = []

    def deidentify(texts, *, learn=True):
        seen.append(texts)
        return [t.replace("Jane Doe", "Alex Q") for t in texts]

    record = store[draft_id]
    drafts._promises_of(record, sent_at=MONDAY, deidentify=deidentify, local=False)
    assert record["promises"][0]["gist"] == "Send the numbers to Alex Q" and "Jane" not in str(record["promises"])

    def broken(texts, *, learn=True):
        raise RuntimeError("the name list is unavailable")

    drafts._promises_of(record, sent_at=MONDAY, deidentify=broken, local=False)
    assert record["promises"] == [] and "unavailable" in record["promises_error"]
    assert "Jane" not in str({k: v for k, v in record.items() if k != "text"})


def test_a_draft_sent_from_the_mail_client_keeps_its_promises_dated_from_the_sent_copy():
    registry, store, draft_id = _sent_record("I'll send the numbers by Friday.")
    from correspond import drafts as d

    record = store[draft_id]
    sent_log = {}
    what = d._apply(
        record,
        {"state": "sent", "by": "message-id", "sent_at": "2026-12-09T09:00:00+00:00", "message_id": "<x@example.org>"},
        refreshed=None, sent_log=sent_log, registry=registry, rulebook=None, key=b"k", now=MONDAY,
    )  # fmt: skip
    assert what == "sent" and "text" not in record
    assert record["promises"] == [{"gist": "Send the numbers", "complete_by": "2026-12-11", "basis": "inferred"}]


# ------------------------------------------------------------ the second review of #191


@pytest.mark.parametrize(
    "text",
    [
        "Nous allons recevoir les documents lundi.",
        "Je vais partir en vacances demain.",
        "Je mangerai demain.",
        "I'll pass, thanks.",
        "I'll take that as a no.",
        "lol I'll die if this works",
        "I'll call you when I land.",
        "I'll may send it.",
    ],
)
def test_a_future_tense_that_commits_no_one_is_not_a_promise(text):
    assert promises.find(text, now=MONDAY) == []


@pytest.mark.parametrize(
    "text, gist, due",
    [
        ("Je t'appellerai samedi.", "T'appellerai", "2026-12-19"),
        ("Nous livrerons le 15 janvier.", "Livrerons", "2027-01-15"),
        ("Je lui dirai demain.", "Lui dirai", "2026-12-15"),
        ("Je vais vous envoyer le devis lundi.", "Vous envoyer le devis", "2026-12-21"),
    ],
)
def test_a_french_gist_keeps_the_object_the_promise_is_made_to(text, gist, due):
    assert _one(text) == {"gist": gist, "complete_by": due, "basis": "inferred"}


@pytest.mark.parametrize(
    "text, due",
    [
        ("I'll send it by Dec 1.", None),  # a date just passed is not next year's
        ("I'll send it by Dec 20.", "2026-12-20"),
        ("I'll ship v2 on 2026-01-15.", None),  # already past
        ("I'll send it by Jan 2.", "2027-01-02"),
        ("I'll send it by Feb 29.", None),  # no such day in 2027
    ],
)
def test_a_past_or_impossible_date_is_never_a_due_date(text, due):
    assert _one(text).get("complete_by") == due


def test_a_hostile_body_costs_a_bounded_time():
    import time

    started = time.perf_counter()
    promises.find("I'll send it " + "5 Jan " * 32_000, now=MONDAY)
    assert time.perf_counter() - started < 5


def test_an_injected_deidentifier_reaches_the_gists_of_a_draft_sent_from_the_mail_client_and_by_send_draft():
    registry, store, draft_id = _sent_record()
    seen = []

    def deidentify(texts, *, learn=True):
        seen.append(texts)
        return [t.replace("Jane Doe", "Alex Q") for t in texts]

    result = drafts.send_draft(draft_id, store=store, registry=registry, sent_log={}, sends={},
                               now=MONDAY, deidentify=deidentify)  # fmt: skip
    assert result.ok and store[draft_id]["promises"][0]["gist"] == "Send the numbers to Alex Q" and seen
    registry, store, draft_id = _sent_record()
    drafts._apply(store[draft_id], {"state": "sent", "by": "message-id", "sent_at": "2026-12-09T09:00:00+00:00",
                                    "message_id": "<x@example.org>"}, refreshed=None, sent_log={}, registry=registry,
                  rulebook=None, key=b"k", now=MONDAY, deidentify=deidentify)  # fmt: skip
    assert "Jane" not in str(store[draft_id]["promises"]) and "Alex Q" in str(store[draft_id]["promises"])
