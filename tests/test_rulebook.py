"""The outbound rulebook (issue #175): declarative checks that send, edit and upload run before the before_send check, and the check tool every surface reaches."""

import subprocess
import sys

import pytest

import correspond
from correspond import rulebook, tools
from correspond.errors import RULEBOOK_KINDS
from correspond.model import Attachment, Draft
from correspond.render import exit_status

SHIPPED = rulebook.shipped()


def _examples():
    for rule in SHIPPED:
        for kind in ("fire", "pass"):
            for i, example in enumerate(rule.examples[kind]):
                yield pytest.param(rule, kind, example, id=f"{rule.id}-{kind}-{i}")


@pytest.mark.parametrize("rule, kind, example", list(_examples()))
def test_every_shipped_rules_examples(rule, kind, example):
    """Each rule fires on its fire examples and passes its pass examples, through the runner."""
    if isinstance(example, str):
        draft, record = example, None
    else:
        draft, record = example, example.get("record")
    verdict = rulebook.check(
        draft,
        when=rule.when if rule.when != "both" else "send",
        record=record,
        rulebook=SHIPPED,
    )
    fired = {f.rule for f in verdict.findings}
    assert (rule.id in fired) == (kind == "fire"), verdict.to_dict()


def test_the_shipped_rules_are_the_issue_s_table():
    expected = {
        "placeholder.slot": ("both", "block"),
        "placeholder.note": ("both", "block"),
        "placeholder.optional-label": ("both", "block"),
        "placeholder.marker": ("both", "block"),
        "placeholder.undecided": ("both", "warn"),
        "placeholder.unfilled": ("both", "block"),
        "attachment.mentioned-missing": ("both", "block"),
        "attachment.intended-missing": ("both", "block"),
        "attachment.wrong-version": ("send", "block"),
        "deixis.see-below": ("both", "warn"),
        "conversation.moved": ("send", "block"),
        "draft.expired": ("send", "block"),
        "draft.precondition-unmet": ("send", "block"),
    }
    assert {r.id: (r.when, r.severity) for r in SHIPPED} == expected
    # the two pinned-file rules have no override: nothing lifts them
    assert {r.id for r in SHIPPED if r.override is None} == {
        "attachment.intended-missing",
        "attachment.wrong-version",
        "deixis.see-below",  # warnings: nothing to lift
        "placeholder.undecided",
    }


RULE = """
[[rule]]
id = "local.greeting"
version = 1
description = "No 'Hey'."
message = "{match!r} is too casual"
check = { type = "regex", pattern = '\\bHey\\b' }
severity = "block"
override = "send it casual"
examples.fire = ["Hey Ada"]
examples.pass = ["Hello Ada"]
"""


def test_a_rule_without_both_kinds_of_example_does_not_load():
    with pytest.raises(rulebook.RulebookError, match="examples.pass"):
        rulebook.loads(RULE.replace('examples.pass = ["Hello Ada"]', ""))
    with pytest.raises(rulebook.RulebookError, match="examples.fire"):
        rulebook.loads(RULE.replace('examples.fire = ["Hey Ada"]', "examples.fire = []"))


def test_a_rule_whose_examples_are_wrong_does_not_load():
    with pytest.raises(rulebook.RulebookError, match="does not fire"):
        rulebook.loads(RULE.replace('["Hey Ada"]', '["Hi Ada"]'))
    with pytest.raises(rulebook.RulebookError, match="fires"):
        rulebook.loads(RULE.replace('["Hello Ada"]', '["Hey there"]'))


@pytest.mark.parametrize(
    "change, words",
    [
        (('type = "regex"', 'type = "llm"'), "type is one of"),
        (('severity = "block"', 'severity = "fatal"'), "severity"),
        (("version = 1", "version = 0"), "version"),
        (("override = ", "overide = "), "unknown key"),
        (("'\\bHey\\b'", "'('"), "does not compile"),
        (("pattern = ", "regexp = "), "does not take"),
    ],
)
def test_a_malformed_rule_is_named(change, words):
    with pytest.raises(rulebook.RulebookError, match=words):
        rulebook.loads(RULE.replace(*change))


def test_the_operator_file_adds_and_replaces_rules_and_extends_lists(tmp_path):
    path = tmp_path / "rulebook.toml"
    path.write_text(
        RULE
        + """
[[rule]]
id = "placeholder.marker"
version = 2
description = "Markers, as a warning only."
message = "{match!r} is a marker"
check = { type = "regex", pattern = '\\bTODO\\b' }
severity = "warn"
examples.fire = ["TODO"]
examples.pass = ["done"]

[[rule]]
id = "deixis.see-below"
version = 1
description = "off"
message = "off"
check = { type = "regex", pattern = 'below' }
severity = "off"
examples.fire = ["below"]
examples.pass = ["above"]

[keywords.attachment]
de = ["anbei", "im Anhang"]
""",
        encoding="utf-8",
    )
    book = rulebook.load(path, base=SHIPPED)
    assert [r.id for r in book][-1] == "local.greeting"
    assert book.get("placeholder.marker").severity == "warn"
    assert len(book) == len(SHIPPED) + 1
    verdict = rulebook.check(
        "TODO: Hey, the CV im Anhang. See below.", when="send", rulebook=book
    )
    by_rule = {f.rule: f.severity for f in verdict.findings}
    assert by_rule == {
        "placeholder.marker": "warn",
        "local.greeting": "block",
        "attachment.mentioned-missing": "block",
    }


def test_the_default_rulebook_reads_the_file_beside_the_config(tmp_path, fake):
    (tmp_path / "rulebook.toml").write_text(RULE, encoding="utf-8")
    result = correspond.send("fake:example/demo", "Hey Ada", dry_run=True)
    assert (result.ok, result.error_kind) == (False, "rulebook")
    assert "local.greeting" in result.error


def test_a_rulebook_the_config_names_must_exist(config_file, fake):
    config_file('rulebook = "nowhere.toml"\n')
    result = correspond.send("fake:example/demo", "Hello Ada")
    assert (result.ok, result.error_kind) == (False, "rulebook_unavailable")
    assert "names no file" in result.error
    assert fake.sent == []


def test_an_operator_rulebook_that_does_not_load_stops_every_write(tmp_path, fake):
    (tmp_path / "rulebook.toml").write_text("[[rule]]\nid = 'broken'\n", encoding="utf-8")
    result = correspond.send("fake:example/demo", "Hello Ada")
    assert (result.ok, result.error_kind) == (False, "rulebook_unavailable")
    assert "nothing is sent" in result.error
    assert fake.sent == []


# -------------------------------------------------------------------------- the write verbs


def test_a_block_finding_stops_the_send_and_the_plan_says_why(fake):
    result = correspond.send("fake:example/demo", "Hi [name], I have attached the report")
    assert (result.ok, result.error_kind) == (False, "rulebook")
    assert "rulebook" in RULEBOOK_KINDS
    assert fake.sent == []
    assert result.plan["rulebook"].startswith("block: placeholder.slot")
    assert {f["rule"] for f in result.plan["rulebook_findings"]} == {
        "placeholder.slot",
        "attachment.mentioned-missing",
    }
    assert (
        'override with "placeholder.slot: send with the brackets as written"'
        in result.error
    )


def test_the_dry_run_shows_the_verdict_next_to_the_before_send_line(fake):
    result = correspond.send("fake:example/demo", "Hello Ada", dry_run=True)
    keys = list(result.plan)
    assert result.ok and result.plan["rulebook"].startswith("passed")
    assert keys.index("rulebook") < keys.index("before_send")


def test_the_rulebook_runs_before_any_configured_check_and_is_not_replaced_by_it(fake):
    seen = []

    def allow(ref, draft, audience, **context):
        seen.append(draft.text)

    result = correspond.send("fake:example/demo", "TODO", before_send=allow)
    assert (result.ok, result.error_kind) == (False, "rulebook")
    assert seen == [] and fake.sent == []
    assert correspond.send("fake:example/demo", "Done.", before_send=allow).ok
    assert seen == ["Done."]


def test_an_override_with_the_phrase_and_a_reason_lifts_a_finding_and_is_recorded(fake):
    result = correspond.send(
        "fake:example/demo",
        "I have attached the report.",
        override="attachment.mentioned-missing: Send  WITHOUT attachment",
        reason="it is shared by link",
    )
    assert result.ok, result.error
    assert result.plan["rulebook_overrides"] == [
        {"rule": "attachment.mentioned-missing", "reason": "it is shared by link"}
    ]
    (record,) = correspond.sent("fake:example/demo")
    assert "it is shared by link" in str(record)


def test_an_override_without_a_reason_or_with_the_wrong_phrase_lifts_nothing(fake):
    no_reason = correspond.send(
        "fake:example/demo",
        "I have attached the report.",
        override={"attachment.mentioned-missing": "send without attachment"},
    )
    assert (no_reason.ok, no_reason.error_kind) == (False, "validation")
    assert "needs a reason" in no_reason.error
    wrong = correspond.send(
        "fake:example/demo",
        "I have attached the report.",
        override={"attachment.mentioned-missing": "just send it"},
        reason="hurry",
    )
    assert (wrong.ok, wrong.error_kind) == (False, "rulebook")
    assert 'lifted only by "send without attachment"' in wrong.plan["rulebook"]
    assert fake.sent == []


def test_a_rule_without_an_override_phrase_cannot_be_lifted():
    verdict = rulebook.check(
        "Here it is.",
        when="send",
        record={"attachments": [{"name": "cv.pdf"}]},
        override={"attachment.intended-missing": "anything"},
        reason="a reason",
        rulebook=SHIPPED,
    )
    assert verdict.blocked
    assert verdict.unapplied == ("attachment.intended-missing cannot be overridden",)
    assert "cannot be overridden" in verdict.reason()


def test_rulebook_takes_a_list_of_rules_and_an_empty_one_checks_nothing(fake):
    greeting = rulebook.loads(RULE).get("local.greeting")
    stopped = correspond.send("fake:example/demo", "Hey Ada", rulebook=[greeting])
    assert stopped.error_kind == "rulebook"
    assert correspond.send("fake:example/demo", "TODO [name]", rulebook=[]).ok


def test_edit_runs_the_rulebook_and_upload_only_its_file_rules(fake, monkeypatch):
    written = []
    monkeypatch.setattr(
        fake,
        "edit",
        lambda ref, mid, draft, dry_run=False: (
            (dry_run or written.append(draft))
            and None
            or correspond.SendResult(
                ok=True,
                channel="fake",
                conversation=ref.encoded,
                operation="edit",
                dry_run=dry_run,
            )
        ),
        raising=False,
    )
    monkeypatch.setattr(
        fake,
        "upload",
        lambda ref, name, data, media_type="", dry_run=False: (
            (dry_run or written.append(name))
            and None
            or correspond.SendResult(
                ok=True,
                channel="fake",
                conversation=ref.encoded,
                operation="upload",
                dry_run=dry_run,
            )
        ),
        raising=False,
    )
    edited = correspond.edit("fake:example/demo", "m1", "Dear {{first_name}}")
    assert (edited.ok, edited.error_kind) == (False, "rulebook")
    # a file's name is not prose: "TODO [name].txt" is a fine name for a file
    assert correspond.upload("fake:example/demo", "TODO [name].txt", b"x").ok
    assert written == ["TODO [name].txt"]
    planned = correspond.upload("fake:example/demo", "notes.txt", b"x", dry_run=True)
    assert planned.plan["rulebook"].startswith("passed")
    # an edit cannot tell which files the message already has: no "mentioned, missing"
    assert correspond.edit("fake:example/demo", "m1", "I have attached the report.").ok


def test_react_is_not_ruled(fake, monkeypatch):
    monkeypatch.setattr(
        fake,
        "react",
        lambda ref, mid, reaction, dry_run=False: correspond.SendResult(
            ok=True,
            channel="fake",
            conversation=ref.encoded,
            operation="react",
            dry_run=dry_run,
        ),
        raising=False,
    )
    result = correspond.react("fake:example/demo", "m1", "eyes", dry_run=True)
    assert result.ok and "rulebook" not in result.plan


def test_a_draft_with_the_mentioned_file_attached_passes():
    draft = Draft(
        text="I have attached the report.",
        attachments=(
            Attachment(ref="file:report.pdf", name="report.pdf", size=1, sha256="s"),
        ),
    )
    assert rulebook.check(draft, when="send", rulebook=SHIPPED).outcome == "pass"


# -------------------------------------------------------------------------- the check tool


def test_the_check_tool_blocks_and_names_both_rules(fake):
    result = tools.check(
        "fake:example/demo", "Hi [name], I have attached the report", when="draft"
    )
    assert (result["ok"], result["error_kind"], result["outcome"]) == (
        False,
        "rulebook",
        "block",
    )
    assert {f["rule"] for f in result["findings"]} == {
        "placeholder.slot",
        "attachment.mentioned-missing",
    }
    assert exit_status(result) != 0
    passed = tools.check("fake:example/demo", "Hello Ada, see you Monday.")
    assert passed["ok"] and passed["outcome"] == "pass"
    assert tools.SIDE_EFFECTS["check"] == "read"


def test_the_check_tool_reads_attached_files_and_a_record(fake, tmp_path):
    report = tmp_path / "report.txt"
    report.write_text("figures", encoding="utf-8")
    attached = tools.check(
        "fake:example/demo", "I have attached the report.", attach=str(report)
    )
    assert attached["ok"], attached
    pinned = tools.check(
        "fake:example/demo",
        "Here it is.",
        attach=str(report),
        record='{"attachments": [{"name": "report.txt", "sha256": "an-earlier-version"}]}',
    )
    assert [f["rule"] for f in pinned["findings"]] == ["attachment.wrong-version"]
    bad = tools.check("fake:example/demo", "x", record="[1]")
    assert (bad["ok"], bad["error_kind"]) == (False, "validation")


def test_the_check_command_exits_non_zero_and_names_the_rules(isolated):
    """The issue's acceptance line, run as a command."""
    found = subprocess.run(
        [
            sys.executable,
            "-m",
            "correspond.testing",
            "check",
            "fake:example/demo",
            "Hi [name], report attached",
            "--when",
            "draft",
        ],
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert found.returncode != 0
    out = found.stdout + found.stderr
    assert "placeholder.slot" in out and "attachment.mentioned-missing" in out


KEYWORD_RULE = """
[[rule]]
id = "local.shipped"
version = 1
description = "Says it shipped."
message = "{match!r}"
check = { type = "keywords", lists = "shipped" }
severity = "block"
examples.fire = ["The parcel shipped.", "Box shipped"]
examples.pass = ["The parcel shipped to Lyon.", "Has the box shipped?"]

[keywords.shipped]
en = ["{thing} shipped ."]

[keywords.thing]
en = ["parcel", "box"]
"""


def test_a_phrase_can_name_a_list_and_require_the_end_of_its_clause():
    """#195: "{list}" is each word of another list, a trailing " ." ends the clause."""
    book = rulebook.loads(KEYWORD_RULE)
    assert book.get("local.shipped").id == "local.shipped"
    assert rulebook.check("Box shipped, thanks", when="send", rulebook=book).findings
    assert not rulebook.check("The crate shipped.", when="send", rulebook=book).findings


@pytest.mark.parametrize(
    "change, words",
    [
        (('en = ["parcel", "box"]', 'fr = ["colis"]'), "no 'en' words"),
        (('en = ["parcel", "box"]', 'en = ["{shipped}"]'), "names another list"),
    ],
)
def test_a_phrase_naming_a_missing_or_nested_list_does_not_load(change, words):
    with pytest.raises(rulebook.RulebookError, match=words):
        rulebook.loads(KEYWORD_RULE.replace(*change))


@pytest.mark.parametrize(
    "text",
    ["Hi Ada, report attached", "The report is attached.", "CV attached", "CV en PJ"],
)
def test_the_short_forms_of_an_attachment_claim_fire(text):
    """#195: the forms #175's acceptance line uses, which 0.0.100 let through."""
    found = rulebook.check(text, when="draft")
    assert "attachment.mentioned-missing" in {f.rule for f in found.findings}


# ------------------------------------------------------------------- review round 1 of #175


def test_an_operator_entry_with_only_an_id_changes_only_what_it_names(tmp_path):
    path = tmp_path / "rulebook.toml"
    path.write_text(
        '[[rule]]\nid = "placeholder.marker"\nseverity = "off"\n'
        '[[rule]]\nid = "deixis.see-below"\nwhen = "send"\nscope = { channels = ["email"] }\n',
        encoding="utf-8",
    )
    book = rulebook.load(path, base=SHIPPED)
    assert book.get("placeholder.marker").severity == "off"
    assert book.get("placeholder.marker").check == SHIPPED.get("placeholder.marker").check
    see_below = book.get("deixis.see-below")
    assert (see_below.when, see_below.scope) == ("send", {"channels": ("email",)})
    assert not rulebook.check("TODO: figures", when="draft", rulebook=book).findings
    path.write_text(
        '[[rule]]\nid = "placeholder.marker"\nmessage = "x"\n', encoding="utf-8"
    )
    with pytest.raises(rulebook.RulebookUnavailable, match="takes only"):
        rulebook.load(path, base=SHIPPED)


def test_an_operator_file_may_take_words_out_of_a_list(tmp_path):
    path = tmp_path / "rulebook.toml"
    path.write_text('[keywords.attachment]\nremove = ["PFA"]\n', encoding="utf-8")
    book = rulebook.load(path, base=SHIPPED)
    assert "PFA" not in book.keywords["attachment"]["en"]
    assert not rulebook.check("PFA the minutes.", when="draft", rulebook=book).findings
    assert rulebook.check("PFA the minutes.", when="draft", rulebook=SHIPPED).blocked


def test_two_rules_with_one_id_in_one_file_do_not_load():
    with pytest.raises(rulebook.RulebookUnavailable, match="share the id"):
        rulebook.loads(RULE + RULE)


def test_an_operator_file_that_is_not_utf8_stops_every_write(tmp_path, fake):
    (tmp_path / "rulebook.toml").write_bytes(b"\xff\xfe[[rule]]")
    result = correspond.send("fake:example/demo", "Hello Ada")
    assert (result.ok, result.error_kind) == (False, "rulebook_unavailable")
    assert fake.sent == []


def test_a_rulebook_that_does_not_load_needs_the_operator(tmp_path, fake):
    (tmp_path / "rulebook.toml").write_text("[[rule]]\nid = 'broken'\n", encoding="utf-8")
    result = tools.send("fake:example/demo", "Hello Ada")
    assert result["needs_operator"] and result["error_kind"] == "rulebook_unavailable"
    checked = tools.check("fake:example/demo", "Hello Ada")
    assert checked["needs_operator"] and checked["error_kind"] == "rulebook_unavailable"


def test_a_file_pinned_by_hash_counts_under_another_name():
    record = {"attachments": [{"name": "report.pdf", "sha256": "a" * 64}]}
    renamed = {
        "text": "Here it is.",
        "attachments": [{"name": "r2.pdf", "sha256": "a" * 64}],
    }
    verdict = rulebook.check(renamed, when="send", record=record, rulebook=SHIPPED)
    assert not verdict.findings
    changed = {
        "text": "Here.",
        "attachments": [{"name": "report.pdf", "sha256": "b" * 64}],
    }
    verdict = rulebook.check(changed, when="send", record=record, rulebook=SHIPPED)
    assert [f.rule for f in verdict.findings] == ["attachment.wrong-version"]


def test_unknown_attachments_never_fire_the_mentioned_missing_rule():
    draft = {"text": "I have attached the report.", "attachments": None}
    assert not rulebook.check(draft, when="send", rulebook=SHIPPED).findings


def test_an_inline_image_counts_as_an_attachment():
    text = "The report is attached: ![report](https://example.org/r.png)"
    assert not rulebook.check(text, when="draft", rulebook=SHIPPED).findings


def test_a_scope_matches_an_account_by_its_own_name_or_its_channel():
    book = rulebook.loads(
        RULE.replace("severity", 'scope = { channels = ["slack"] }\nseverity')
    )
    assert rulebook.check(
        "Hey Ada", when="send", channel=("work", "slack"), rulebook=book
    ).blocked
    assert not rulebook.check(
        "Hey Ada", when="send", channel="email", rulebook=book
    ).findings
    assert rulebook.check("Hey Ada", when="send", channel=None, rulebook=book).blocked


def test_draft_time_leaves_out_the_send_only_rules():
    record = {"newer_messages": [{"id": "m9"}], "send_by": "2000-01-01"}
    draft = rulebook.check("Hello Ada", when="draft", record=record, rulebook=SHIPPED)
    assert not draft.findings and "conversation.moved" not in draft.rules
    sent = rulebook.check("Hello Ada", when="send", record=record, rulebook=SHIPPED)
    assert {f.rule for f in sent.findings} == {"conversation.moved", "draft.expired"}


def test_a_record_the_rules_cannot_read_is_a_caller_mistake():
    with pytest.raises(rulebook.RulebookError, match="newer_messages"):
        rulebook.check("Hi", when="send", record={"newer_messages": 5}, rulebook=SHIPPED)
    with pytest.raises(rulebook.RulebookError, match="mapping"):
        rulebook.check("Hi", when="send", record=["x"], rulebook=SHIPPED)
    assert (
        tools.check("fake:example/demo", "Hi", record='{"newer_messages": 5}')[
            "error_kind"
        ]
        == "validation"
    )


def test_a_reason_is_one_line_and_short():
    over = {"attachment.mentioned-missing": "send without attachment"}
    verdict = rulebook.check(
        "I have attached the report.",
        when="send",
        override=over,
        reason="a\nb",
        rulebook=SHIPPED,
    )
    assert verdict.overrides == (
        {"rule": "attachment.mentioned-missing", "reason": "a b"},
    )
    with pytest.raises(rulebook.RulebookError, match="at most"):
        rulebook.check(
            "I have attached the report.",
            when="send",
            override=over,
            reason="x" * (rulebook.MAX_REASON_CHARS + 1),
            rulebook=SHIPPED,
        )


@pytest.mark.parametrize(
    "text",
    [
        "Thanks.\n\n~~~\nHi [name]\n~~~\n",
        "Thanks.\n\n-----Original Message-----\nHi [name], TODO: the figures",
    ],
)
def test_tilde_fences_and_outlook_quotes_are_not_checked(text):
    assert not rulebook.check(text, when="draft", rulebook=SHIPPED).findings


# ------------------------------------------------------------------- review round 2 of #175


def _growth(small, large, *, runs: int = 3) -> float:
    """How many times the CPU time a check of the message ``large`` takes that of ``small``
    (the best of ``runs`` each): two sizes, so a slow or busy machine changes nothing."""
    import time

    def cost(text):
        started = time.thread_time()
        rulebook.check(text, when="send", rulebook=SHIPPED)
        return time.thread_time() - started

    best_small, best_large = (
        min(cost(text) for _ in range(runs)) for text in (small, large)
    )
    return best_large / best_small


#: Four times the text: about 4 times the time when the cost is linear, up to 16 when quadratic.
FOUR_TIMES, LINEAR = 4, 8


def test_a_long_message_full_of_brackets_and_links_is_checked_in_linear_time():
    def text(chunks):
        chunk = "See [the docs] and [ref 2] and [ERROR] and <b>x</b> here.\n" * 50
        return chunk * chunks + "\n[the docs]: https://example.org/docs\n"

    assert _growth(text(25), text(25 * FOUR_TIMES)) < LINEAR


def test_a_line_of_open_brackets_quoted_from_a_hostile_message_never_hangs_a_send():
    def text(brackets):  # longer lines, not more of them: the scan is along a line
        line = "[" * brackets + "![" * (brackets // 2) + "\n"
        return line * 20 + "Please find the report attached."

    assert rulebook.check(text(1000), when="send", rulebook=SHIPPED).blocked
    assert _growth(text(1000), text(1000 * FOUR_TIMES)) < LINEAR


def test_a_from_line_in_ones_own_text_hides_nothing_below_it():
    text = "From: Monday\nTo: Friday\n\nHi [name], please find the report attached."
    found = {f.rule for f in rulebook.check(text, when="send", rulebook=SHIPPED).findings}
    assert {"placeholder.slot", "attachment.mentioned-missing"} <= found


def test_a_definition_that_is_not_a_link_hides_no_slot():
    text = "[your name]: TBD\n\nSigned [your name]"
    assert rulebook.check(text, when="send", rulebook=SHIPPED).blocked


def test_an_on_wrote_line_without_a_date_or_address_hides_nothing():
    text = "On the first point, here is what I wrote:\nHi [name], see you then."
    assert rulebook.check(text, when="draft", rulebook=SHIPPED).blocked


def test_a_record_may_pin_files_by_name():
    record = {"attachments": ["cv.pdf"]}
    with_it = {"text": "Here.", "attachments": [{"name": "cv.pdf"}]}
    assert not rulebook.check(
        with_it, when="send", record=record, rulebook=SHIPPED
    ).findings
    without = rulebook.check("Here.", when="send", record=record, rulebook=SHIPPED)
    assert [f.matches for f in without.findings] == [("cv.pdf",)]


def test_rule_ids_have_one_spelling_and_one_rule_each(tmp_path):
    with pytest.raises(rulebook.RulebookUnavailable, match="no spaces"):
        rulebook.loads(RULE.replace('id = "local.greeting"', 'id = " placeholder.slot"'))
    path = tmp_path / "rulebook.toml"
    path.write_text(
        '[[rule]]\nid = "attachment.intended-missing"\noverride = "send it anyway"\n',
        encoding="utf-8",
    )
    with pytest.raises(rulebook.RulebookUnavailable, match="cannot be given one"):
        rulebook.load(path, base=SHIPPED)
    with pytest.raises(rulebook.RulebookError, match="overridden twice"):
        rulebook.parse_overrides("a.b: one; a.b: two")


def test_the_check_tool_scopes_rules_like_send(fake, tmp_path, monkeypatch):
    monkeypatch.setattr(
        correspond.ops, "_channel_names", lambda ref: (ref.channel, "slack")
    )
    (tmp_path / "rulebook.toml").write_text(
        RULE.replace("severity", 'scope = { channels = ["slack"] }\nseverity'),
        encoding="utf-8",
    )
    assert tools.check("fake:example/demo", "Hey Ada")["error_kind"] == "rulebook"
    assert correspond.send("fake:example/demo", "Hey Ada").error_kind == "rulebook"


# ------------------------------------------------------------------- the follow-ups of #179


def test_an_html_body_is_checked_as_its_reader_sees_it_without_the_quoted_reply():
    quoted = (
        "<p>Thanks, the figures are in.</p>"
        '<div class="gmail_quote">On Mon, 2 Nov 2026, ada@example.org wrote:'
        "<blockquote>Dear [Name], TODO: send the figures</blockquote></div>"
    )
    assert (
        rulebook.check(
            {"text": "", "html": quoted}, when="send", rulebook=SHIPPED
        ).outcome
        == "pass"
    )
    own = "<p>Dear [Name],</p><p>the figures are in.</p>"
    found = rulebook.check({"text": "", "html": own}, when="send", rulebook=SHIPPED)
    assert [f.rule for f in found.findings] == ["placeholder.slot"]
    # a read message whose body is HTML (an adopted draft) is checked the same way
    from correspond.testing import demo_message

    message = demo_message(text="Dear Name, the figures are in.")
    import dataclasses

    message = dataclasses.replace(message, body=own, body_format="html")
    assert rulebook.check(message, when="send", rulebook=SHIPPED).blocked


def test_outlook_markers_and_conditional_comments_are_not_the_message():
    outlook = (
        "<html><head><style>p {margin:0}</style></head><body>"
        "<p>Done&nbsp;&amp; sent.</p><!--[if mso]><p>TODO: mso only</p><![endif]-->"
        '<div id="appendonsend"></div><hr><div id="divRplyFwdMsg"><b>From:</b> ada@example.org</div>'
        "<p>TODO: their old note</p></body></html>"
    )
    assert rulebook.html_text(outlook, quoted=False) == "Done & sent."
    assert "TODO: their old note" in rulebook.html_text(
        outlook
    )  # kept when not stripping


def test_a_rule_can_warn_on_one_channel_and_block_on_the_others():
    text = "TODO: the release notes"
    on_github = rulebook.check(text, when="send", channel="github", rulebook=SHIPPED)
    assert (on_github.outcome, on_github.blocked) == ("warn", False)
    # an account of github is github too
    assert not rulebook.check(
        text, when="send", channel=("work", "github"), rulebook=SHIPPED
    ).blocked
    assert rulebook.check(text, when="send", channel="email", rulebook=SHIPPED).blocked
    assert (
        rulebook.check(
            "Reply by DD/MM/YYYY.", when="send", channel="github", rulebook=SHIPPED
        ).outcome
        == "warn"
    )


def test_an_operator_entry_sets_a_channel_severity_and_a_bad_one_stops_the_rulebook(
    tmp_path,
):
    path = tmp_path / "rulebook.toml"
    path.write_text(
        '[[rule]]\nid = "placeholder.marker"\nchannel_severity = { github = "block", slack = "off" }\n',
        encoding="utf-8",
    )
    book = rulebook.load(path, base=SHIPPED)
    assert rulebook.check("TODO: x", when="send", channel="github", rulebook=book).blocked
    assert (
        rulebook.check("TODO: x", when="send", channel="slack", rulebook=book).outcome
        == "pass"
    )
    path.write_text(
        '[[rule]]\nid = "placeholder.marker"\nchannel_severity = { github = "loud" }\n',
        encoding="utf-8",
    )
    with pytest.raises(rulebook.RulebookUnavailable, match="channel_severity"):
        rulebook.load(path, base=SHIPPED)


def test_a_negated_mention_of_an_attachment_is_not_one():
    for text in ("I can't see the attached file.", "I don't see the attached PDF."):
        assert not rulebook.check(text, when="send", rulebook=SHIPPED).blocked, text
    for text in ("Not sure you got it, so see the attached.", "See the attached report."):
        assert rulebook.check(text, when="send", rulebook=SHIPPED).blocked, text


def test_the_check_tool_has_an_exit_status_per_outcome(fake):
    blocked = tools.check("fake:example/demo", "Hi [name], see you.")
    assert (blocked["error_kind"], exit_status(blocked)) == ("rulebook", 4)
    moved = tools.check(
        "fake:example/demo", "Sounds good.", record='{"newer_messages": [{"id": "m3"}]}'
    )
    assert (moved["error_kind"], exit_status(moved)) == ("conversation_moved", 3)
    bad = tools.check("fake:example/demo", "x", record="[1]")
    assert (bad["error_kind"], exit_status(bad)) == ("validation", 1)
    assert exit_status(tools.check("fake:example/demo", "Hello Ada.")) == 0


# ------------------------------------------------------------- review round 1 of #179


def test_an_operator_severity_holds_on_every_channel_and_channel_entries_merge(tmp_path):
    path = tmp_path / "rulebook.toml"

    def book(entry):
        path.write_text(
            f'[[rule]]\nid = "placeholder.marker"\n{entry}\n', encoding="utf-8"
        )
        return rulebook.load(path, base=SHIPPED)

    def outcome(channel, entry):
        return rulebook.check(
            "TODO: x", when="send", channel=channel, rulebook=book(entry)
        ).outcome

    # the operator's own severity wins over the shipped per-channel one
    assert outcome("github", 'severity = "off"') == "pass"
    assert outcome("github", 'severity = "block"') == "block"
    # an entry for another channel keeps the shipped github one (merged, not replaced)
    assert outcome("github", 'channel_severity = { slack = "off" }') == "warn"
    assert outcome("slack", 'channel_severity = { slack = "off" }') == "pass"
    # "inherit" drops a shipped entry; names are not case-sensitive
    assert outcome("github", 'channel_severity = { github = "inherit" }') == "block"
    assert outcome("github", 'channel_severity = { GitHub = "note" }') == "note"


def test_a_bare_blockquote_is_the_senders_own_indented_text():
    indented = '<p>Hello,</p><blockquote style="margin:0 0 0 40px;border:none">Dear [Name], TODO</blockquote>'
    assert rulebook.check(
        {"text": "", "html": indented}, when="send", rulebook=SHIPPED
    ).blocked
    cited = '<p>Hello,</p><blockquote style="margin:0 0 0 .8ex;border-left:1px solid #ccc">TODO</blockquote>'
    assert rulebook.html_text(cited, quoted=False) == "Hello,"


def test_both_the_plain_part_and_the_html_part_are_checked():
    found = rulebook.check(
        {"text": "Dear [Name],", "html": "<p>Hi Ada</p>"}, when="send", rulebook=SHIPPED
    )
    assert found.blocked


def test_html_cells_signatures_and_code_are_read_as_a_mail_client_shows_them():
    assert (
        rulebook.html_text("<table><tr><td>Dear</td><td>[Name]</td></tr></table>")
        == "Dear\n[Name]"
    )
    signed = '<p>Thanks.</p><div class="gmail_signature">Firstname Lastname</div>'
    assert rulebook.html_text(signed, signature=False) == "Thanks."
    assert rulebook.html_text("<p>Run</p><pre>TODO = 1</pre>", code=False) == "Run"
    shown = '<p>See the attached screenshot</p><img src="https://example.org/user-attachments/assets/1">'
    assert not rulebook.check(
        {"text": "", "html": shown}, when="send", rulebook=SHIPPED
    ).blocked


def test_deeply_nested_quoted_html_ends_and_keeps_what_follows():
    html = (
        '<div class="gmail_quote">'
        + "<div>" * 2000
        + "TODO"
        + "</span>" * 2000
        + "</div>" * 2001
    )
    assert rulebook.html_text(html + "<p>after</p>", quoted=False) == "after"


def test_a_check_flag_must_be_true_or_false(tmp_path):
    path = tmp_path / "rulebook.toml"
    path.write_text(
        '[[rule]]\nid = "my.rule"\nversion = 1\ndescription = "d"\nmessage = "m"\n'
        'check = { type = "keywords", lists = "attachment", unless_negated = "false" }\n',
        encoding="utf-8",
    )
    with pytest.raises(
        rulebook.RulebookUnavailable, match="unless_negated is true or false"
    ):
        rulebook.load(path, base=SHIPPED)


def test_a_moved_conversation_has_one_error_kind_everywhere():
    record = {"newer_messages": [{"id": "m3"}]}
    verdict = rulebook.check("Sounds good.", when="send", record=record, rulebook=SHIPPED)
    assert verdict.error_kind == "conversation_moved"
    assert (
        rulebook.check("Hi [name]", when="send", rulebook=SHIPPED).error_kind
        == "rulebook"
    )
    assert rulebook.check("Hello.", when="send", rulebook=SHIPPED).error_kind is None


# ------------------------------------------------------------- review round 2 of #179


def test_a_record_stale_for_its_date_is_a_rulebook_stop_not_a_moved_conversation():
    dated = {"state": "stale", "stale_reason": "its stale_when date passed"}
    assert (
        rulebook.check(
            "Sounds good.", when="send", record=dated, rulebook=SHIPPED
        ).error_kind
        == "rulebook"
    )
    moved_and_wrong = {"newer_messages": [{"id": "m3"}]}
    both = rulebook.check(
        "Hi [name]", when="send", record=moved_and_wrong, rulebook=SHIPPED
    )
    assert both.error_kind == "rulebook"  # the text needs fixing too: not only a re-read


def test_a_read_html_message_is_read_as_html_alone():
    import dataclasses

    from correspond.testing import demo_message

    body = '<p>Thanks, done.</p><div class="gmail_quote">On Mon, a wrote:<blockquote>TODO: see the attached</blockquote></div>'
    derived = "Thanks, done.\nOn Mon, a wrote:TODO: see the attached"  # how a mail adapter flattens it
    message = dataclasses.replace(
        demo_message(text=derived), body=body, body_format="html"
    )
    assert rulebook.check(message, when="send", rulebook=SHIPPED).outcome == "pass"
    assert (
        rulebook.check(
            {"text": "", "html": body.encode()}, when="send", rulebook=SHIPPED
        ).outcome
        == "pass"
    )


def test_a_file_shown_only_in_the_quoted_part_is_not_this_messages_file():
    quoted_image = (
        '<p>See the attached.</p><div class="gmail_quote">'
        '<img src="https://example.org/user-attachments/assets/1"></div>'
    )
    assert rulebook.check(
        {"text": "", "html": quoted_image}, when="send", rulebook=SHIPPED
    ).blocked
    own = '<p>See the attached.</p><img src="https://example.org/user-attachments/assets/2">'
    assert not rulebook.check(
        {"text": "", "html": own}, when="send", rulebook=SHIPPED
    ).blocked


def test_an_operator_off_with_a_channel_entry_turns_the_rule_off_elsewhere(tmp_path):
    path = tmp_path / "rulebook.toml"
    path.write_text('[[rule]]\nid = "placeholder.marker"\nseverity = "off"\nchannel_severity = { slack = "block" }\n',
                    encoding="utf-8")  # fmt: skip
    book = rulebook.load(path, base=SHIPPED)
    assert (
        rulebook.check("TODO: x", when="send", channel="github", rulebook=book).outcome
        == "pass"
    )
    assert rulebook.check("TODO: x", when="send", channel="slack", rulebook=book).blocked
    path.write_text('[[rule]]\nid = "placeholder.marker"\nchannel_severity = { github = "block", GITHUB = "off" }\n',
                    encoding="utf-8")  # fmt: skip
    with pytest.raises(rulebook.RulebookUnavailable, match="twice"):
        rulebook.load(path, base=SHIPPED)


def test_a_drawn_border_is_a_quote_and_no_border_is_not():
    assert (
        rulebook.html_text(
            '<blockquote style="border-left: none">mine</blockquote>', quoted=False
        )
        == "mine"
    )
    assert (
        rulebook.html_text(
            '<blockquote style="border-left:2px solid">theirs</blockquote>', quoted=False
        )
        == ""
    )
    assert (
        rulebook.html_text(
            '<div class="protonmail_quote">theirs</div><p>mine</p>', quoted=False
        )
        == "mine"
    )


# ------------------------------------------------------------- review round 3 of #179


def test_a_signature_image_or_a_pixel_is_never_the_file_the_text_mentions():
    for html in (
        '<p>Please see the attached report.</p><img src="cid:image001.png@01D9">',
        '<p>Please see the attached report.</p><div class="gmail_signature"><a href="https://example.org/brochure.pdf">x</a></div>',
    ):
        assert rulebook.check(
            {"text": "", "html": html}, when="send", rulebook=SHIPPED
        ).blocked, html
    linked = '<p>Please see the attached report.</p><a href="https://example.org/user-attachments/files/1/r.pdf">r.pdf</a>'
    assert not rulebook.check(
        {"text": "", "html": linked}, when="send", rulebook=SHIPPED
    ).blocked


def test_an_outlook_reply_header_starts_the_quoted_part():
    html = ('<p>Thanks, done.</p><div style="border:none;border-top:solid #E1E1E1 1.0pt;padding:3.0pt 0cm 0cm 0cm">'
            "<p>From: Ada</p></div><p>TODO: send the figures</p>")  # fmt: skip
    assert rulebook.html_text(html, quoted=False).strip() == "Thanks, done."


def test_a_read_message_as_a_dict_is_read_as_its_object_is():
    body = '<p>Thanks, done.</p><div class="gmail_quote"><blockquote>TODO: see the attached</blockquote></div>'
    as_dict = {
        "text": "Thanks, done.\nTODO: see the attached",
        "body": body,
        "body_format": "html",
    }
    assert rulebook.check(as_dict, when="send", rulebook=SHIPPED).outcome == "pass"


def test_html_bytes_that_are_not_utf8_are_refused_not_guessed():
    with pytest.raises(rulebook.RulebookError, match="charset"):
        rulebook.check({"text": "", "html": "<p>Voir la pièce jointe.</p>".encode("cp1252")}, when="send",
                       rulebook=SHIPPED)  # fmt: skip


def test_a_bordered_box_of_the_senders_own_is_read_and_outlooks_header_is_not():
    box = '<div style="border-top: solid 2px #c00; padding: 8px">Note</div><p>Dear [Name], TODO: fix</p>'
    assert rulebook.check(
        {"text": "", "html": box}, when="send", rulebook=SHIPPED
    ).blocked
    word = '<p style="border:none;border-top:solid windowtext 1.0pt;padding:0">Heading</p><p>TODO: fix</p>'
    assert rulebook.check(
        {"text": "", "html": word}, when="send", rulebook=SHIPPED
    ).blocked
    french = ('<p>Merci.</p><div style="border:none;border-top:solid #E1E1E1 1.0pt;padding:3.0pt 0cm 0cm 0cm">'
              "<p class=MsoNormal><b>De :</b> Ada</p></div><p>TODO: old</p>")  # fmt: skip
    assert rulebook.html_text(french, quoted=False).strip() == "Merci."


def test_a_link_in_an_outlook_signature_is_not_this_messages_file():
    html = '<p>Please see the attached report.</p><div id="Signature"><a href="https://example.org/brochure.pdf">b</a></div>'
    assert rulebook.check(
        {"text": "", "html": html}, when="send", rulebook=SHIPPED
    ).blocked


def test_a_from_line_after_an_empty_bordered_div_is_the_senders_own():
    html = ('<p>Hi,</p><div style="border-top:solid 1px #ccc"></div><p>From: the board, item 3.</p>'
            "<p>Dear [Name], TODO: fix</p>")  # fmt: skip
    assert "TODO: fix" in rulebook.html_text(html, quoted=False)
    assert rulebook.check(
        {"text": "", "html": html}, when="send", rulebook=SHIPPED
    ).blocked
    cjk = ('<p>了解。</p><div style="border:none;border-top:solid #E1E1E1 1.0pt;padding:3.0pt 0cm 0cm 0cm">'
           "<p><b>差出人：</b> Ada</p></div><p>TODO: old</p>")  # fmt: skip
    assert rulebook.html_text(cjk, quoted=False).strip() == "了解。"


# ------------------------------------------------------------- the leftovers of #179 (#185)

SEE_ATTACHED = "<p>Please see the attached screenshot.</p>"
CID_IMG = '<img src="cid:shot1@example.org">'


def _inline(html, *parts):
    return {
        "text": "",
        "html": html,
        "native": {"inline_images": [{"cid": c, "size": n} for c, n in parts]},
    }


def test_a_pasted_screenshot_that_the_message_carries_counts_as_attached():
    shown = _inline(SEE_ATTACHED + CID_IMG, ("shot1@example.org", 20_000))
    assert not rulebook.check(shown, when="send", rulebook=SHIPPED).blocked
    assert not rulebook.check(_inline(SEE_ATTACHED + '<img src="CID:%3Cshot1@example.org%3E">',
                                      ("<Shot1@example.org>", 20_000)), when="send", rulebook=SHIPPED).blocked  # fmt: skip


@pytest.mark.parametrize(
    "case",
    [
        _inline(SEE_ATTACHED + CID_IMG),  # a cid with no part behind it
        _inline(SEE_ATTACHED + CID_IMG, ("other@example.org", 20_000)),  # another part
        _inline(SEE_ATTACHED + CID_IMG, ("shot1@example.org", 43)),  # a one-pixel gif
        _inline(
            SEE_ATTACHED + '<img src="cid:shot1@example.org" width="1" height="1">',
            ("shot1@example.org", 20_000),
        ),
        _inline(
            SEE_ATTACHED + '<div class="gmail_signature">' + CID_IMG + "</div>",
            ("shot1@example.org", 20_000),
        ),
        _inline(
            SEE_ATTACHED + '<div id="Signature">' + CID_IMG + "</div>",
            ("shot1@example.org", 20_000),
        ),
        _inline(
            SEE_ATTACHED + '<div class="gmail_quote">' + CID_IMG + "</div>",
            ("shot1@example.org", 20_000),
        ),
    ],
)
def test_a_logo_a_pixel_a_quoted_image_or_a_cid_with_no_part_is_not_the_file_mentioned(
    case,
):
    assert rulebook.check(case, when="send", rulebook=SHIPPED).blocked


def test_a_message_object_reports_its_inline_images_through_native():
    class Message:
        text, title, attachments, html = "", None, (), SEE_ATTACHED + CID_IMG
        native = {"inline_images": [{"cid": "shot1@example.org", "size": 5000}]}

    assert not rulebook.check(Message(), when="send", rulebook=SHIPPED).blocked
    Message.native = {"inline_images": "garbage"}  # malformed: no image, never an error
    assert rulebook.check(Message(), when="send", rulebook=SHIPPED).blocked


@pytest.mark.parametrize(
    "text",
    [
        "Unless I'm mistaken I don't see the attached file.",
        "Even if I refresh I can't see the attached file.",
        "Sorry if this is me, I can't see the attached file.",
    ],
)
def test_a_condition_on_the_senders_side_leaves_a_real_negation_standing(text):
    assert not rulebook.check(text, when="send", rulebook=SHIPPED).findings


@pytest.mark.parametrize(
    "text",
    [
        "Let me know if you can't see the attached file.",
        "Tell me if you don't see the attached PDF.",
        "Dites-moi si vous ne pouvez pas voir la pièce jointe.",
        "Even if I send it twice, tell me if you can't see the attached file.",
    ],
)
def test_a_condition_on_the_readers_trouble_still_means_the_file_is_attached(text):
    assert rulebook.check(text, when="send", rulebook=SHIPPED).blocked


def test_a_self_closed_or_unclosed_bordered_div_is_open_as_a_browser_reads_it_and_pinned_so():
    own = "<p>Dear [Name], TODO: fix</p>"
    for box in (
        '<div style="border-top:solid 1px #ccc"/>',
        '<div style="border-top:solid 1px #ccc">',
    ):
        html = "<p>Hi,</p>" + box + "<p>From: the board, item 3.</p>" + own
        assert "TODO: fix" not in rulebook.html_text(html, quoted=False), (
            box
        )  # what follows is inside the box


@pytest.mark.parametrize(
    "header",
    [
        "<p><b>From</b>: Ada</p>",  # the label and its colon in two text nodes
        "<p>​From: Ada</p>",  # a zero-width space before the label
        "<p>Fro​m: Ada</p>",
        "<p><b>Kimden:</b> Ada</p>",
        "<p><b>Από:</b> Ada</p>",
        "<p><b>Lähettäjä:</b> Ada</p>",
        "<p><b>Dari:</b> Ada</p>",
        "<p><b>מאת:</b> Ada</p>",
        "<p><b>من:</b> Ada</p>",
        "<p><b>De la:</b> Ada</p>",
    ],
)
def test_outlooks_reply_header_is_read_whatever_splits_or_names_its_label(header):
    html = (
        '<p>Thanks.</p><div style="border:none;border-top:solid #E1E1E1 1.0pt;padding:3.0pt 0cm 0cm 0cm">'
        + header
        + "</div><p>TODO: old</p>"
    )
    assert rulebook.html_text(html, quoted=False).strip() == "Thanks."


def test_a_bordered_box_that_is_not_a_header_is_still_the_senders_own():
    html = '<div style="border-top:solid 1px #c00"><p>Note: the board agreed</p></div><p>TODO: fix</p>'
    assert "TODO: fix" in rulebook.html_text(html, quoted=False)
    long = (
        '<div style="border-top:solid 1px #c00"><p>'
        + "word " * 10
        + "From: x</p></div><p>TODO: fix</p>"
    )
    assert "TODO: fix" in rulebook.html_text(long, quoted=False)


def test_the_moved_finding_is_marked_not_found_by_its_wording():
    book = SHIPPED
    moved = rulebook.check(
        "Hello Ada", when="send", record={"newer_messages": [{"id": "m9"}]}, rulebook=book
    )
    assert [f.moved for f in moved.findings] == [
        True
    ] and moved.error_kind == "conversation_moved"
    stale = rulebook.check(
        "Hello Ada",
        when="send",
        record={"state": "stale", "stale_reason": "x"},
        rulebook=book,
    )
    assert [f.moved for f in stale.findings] == [False] and stale.error_kind == "rulebook"
    assert moved.to_dict()["findings"][0]["moved"] is True


# ------------------------------------------------------------ the first review of #185


#: Said of someone else's trouble: the sender did attach a file, so a missing one must block.
@pytest.mark.parametrize(
    "text",
    [
        "If they can't see the attached file, tell them to refresh.",
        "Let me know if your colleagues can't see the attached file.",
        "If anyone cannot see the attached report, ping me.",
        "In case the team can't see the attached file, I'll resend.",
        "Let me know if Bob can't see the attached file.",
        "If your browser can't see the attached report, use another.",
        "If u can't see the attached file, tell me.",
        "Si vous ne pouvez pas voir la pièce jointe, prévenez-moi.",
    ],
)
def test_a_condition_on_anyone_elses_trouble_still_means_the_file_is_attached(text):
    assert rulebook.check(text, when="send", rulebook=SHIPPED).blocked


SIGNED = "<p>See the attached report.</p>"


@pytest.mark.parametrize(
    "html",
    [
        SIGNED
        + '<p>Best regards,<br>Jane<br>ACME<br><img src="cid:logo@x" width="120"></p>',  # no signature marker
        SIGNED + '<p>Cordialement,<br>Jane<br><img src="cid:logo@x"></p>',
        SIGNED + '<p>--</p><p>Jane</p><img src="cid:logo@x">',
        SIGNED + '<img src="cid:logo@x" width="120" height="40">',  # drawn small
        SIGNED + '<img src="cid:logo@x" style="width:1px;height:1px">',
    ],
)
def test_a_logo_after_a_sign_off_or_drawn_small_is_not_the_file_the_text_mentions(html):
    assert rulebook.check(
        _inline(html, ("logo@x", 5_000)), when="send", rulebook=SHIPPED
    ).blocked


def test_a_screenshot_pasted_at_its_own_size_before_the_sign_off_counts():
    html = '<p>Thanks. See the attached screenshot.</p><img src="cid:s@x" width="624" height="300"><p>Best regards, Jane</p>'
    assert not rulebook.check(
        _inline(html, ("s@x", 30_000)), when="send", rulebook=SHIPPED
    ).blocked


def test_a_malformed_inline_size_is_no_image_and_never_an_error():
    case = _inline(SEE_ATTACHED + CID_IMG, ("shot1@example.org", "abc"))
    assert rulebook.check(case, when="send", rulebook=SHIPPED).blocked


def test_a_record_stale_for_another_reason_is_not_moved_whatever_its_reason_says():
    record = {"state": "stale", "stale_reason": f"2 {rulebook.MOVED_MATCH} wrote"}
    verdict = rulebook.check("Hello Ada", when="send", record=record, rulebook=SHIPPED)
    assert verdict.error_kind == "rulebook" and [f.moved for f in verdict.findings] == [
        False
    ]


# ------------------------------------------------------------ the second review of #185


@pytest.mark.parametrize(
    "html",
    [
        SIGNED + '<p>Best,<br>Ada<br><img src="cid:logo@x"></p>',
        SIGNED
        + "<p>Thanks,<br>Ada<br>"
        + "x" * 300
        + '<br><img src="cid:logo@x"></p>',  # far from the sign-off, same signature block
        SIGNED + '<p>Merci,</p><p>Ada</p><img src="cid:logo@x">',
        SIGNED
        + '<p>Kind regards</p><p>Ada</p><img src="cid:logo@x" style="width:80px;height:30px">',
        SIGNED + '<img src="cid:logo@x" width="60pt">',
        SIGNED + '<img src="cid:logo@x" width="80.5">',
        SIGNED + '<img src="cid:logo@x" width="600" height="120">',  # a banner
        SIGNED + '<a href="https://example.org"><img src="cid:logo@x"></a>',
        SIGNED + '<img src="cid:logo@x" style="display:none">',
        SIGNED + '<img src="cid:logo@x" hidden>',
        SIGNED
        + '<p>-----Original Message-----</p><p>From: Ada</p><img src="cid:logo@x">',
        SIGNED
        + '<div style="border:none;border-top:solid #E1E1E1 1.0pt"><p><b>Nuo:</b> Ada</p></div><img src="cid:logo@x">',
        SIGNED
        + '<div style="border:none;border-top:solid #E1E1E1 1.0pt"><p><b>Fr­om:</b> Ada</p></div><img src="cid:logo@x">',
    ],
)
def test_a_logo_a_banner_a_hidden_or_quoted_image_never_stands_for_the_file_mentioned(
    html,
):
    assert rulebook.check(
        _inline(html, ("logo@x", 50_000)), when="send", rulebook=SHIPPED
    ).blocked


def test_with_regards_in_a_sentence_is_no_sign_off_and_many_images_are_cheap():
    html = '<p>With regards to the bug, please see the attached screenshot:</p><img src="cid:s@x" width="624" height="300">'
    assert not rulebook.check(
        _inline(html, ("s@x", 30_000)), when="send", rulebook=SHIPPED
    ).blocked

    def many(images):
        return _inline(SIGNED + '<p>Hello</p><img src="cid:a@x">' * images)

    assert _growth(many(1000), many(1000 * FOUR_TIMES)) < LINEAR


@pytest.mark.parametrize(
    "text",
    [
        "If I don't see the attached file signed by Friday the deal is off.",
    ],
)
def test_a_first_person_condition_that_goes_on_does_not_say_the_file_is_missing(text):
    assert rulebook.check(text, when="send", rulebook=SHIPPED).blocked


def test_the_check_tool_takes_files_attached_elsewhere_by_name(fake):
    """A mailbox draft's files are known by name only: present for the mention rules, unconfirmed for a pinned version."""
    text = "Mon CV est en pièce jointe."
    assert not tools.check("fake:example/demo", text, when="draft")["ok"]
    assert tools.check("fake:example/demo", text, attached="cv.pdf", when="draft")["ok"]
    pinned = tools.check(
        "fake:example/demo",
        text,
        attached="cv.pdf",
        record='{"attachments": [{"name": "cv.pdf", "sha256": "pinned"}]}',
    )
    assert [f["rule"] for f in pinned["findings"]] == ["attachment.wrong-version"]


def test_the_check_command_reads_the_text_from_stdin(isolated):
    found = subprocess.run(
        [sys.executable, "-m", "correspond.testing", "check", "fake:example/demo", "-"],
        input="Hello,\n\nPlease find the report attached.\n",
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert (
        found.returncode != 0
        and "attachment.mentioned-missing" in found.stdout + found.stderr
    )


@pytest.mark.parametrize(
    "body,outcome",
    [
        ("<p>Tarif</p><p>[à&nbsp;compléter]</p>", "block"),
        ("<style>/* [name] */</style><p>Merci.</p>", "pass"),
        (
            '<p>Merci.</p><div class="gmail_quote"><blockquote>Hi [name],</blockquote></div>',
            "pass",
        ),
    ],
)
def test_check_reads_an_html_body_as_its_reader_sees_it(body, outcome):
    from correspond import tools

    found = tools.check("email:ada@example.org", body, html=True, when="draft")
    assert found["outcome"] == outcome
