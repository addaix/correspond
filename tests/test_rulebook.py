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
        draft, when=rule.when if rule.when != "both" else "send", record=record,
        rulebook=SHIPPED,
    )
    fired = {f.rule for f in verdict.findings}
    assert (rule.id in fired) == (kind == "fire"), verdict.to_dict()


def test_the_shipped_rules_are_the_issue_s_table():
    expected = {
        "placeholder.slot": ("both", "block"),
        "placeholder.marker": ("both", "block"),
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
        "deixis.see-below",  # a warning: nothing to lift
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
        rulebook.load(RULE.replace('examples.pass = ["Hello Ada"]', ""))
    with pytest.raises(rulebook.RulebookError, match="examples.fire"):
        rulebook.load(RULE.replace('examples.fire = ["Hey Ada"]', "examples.fire = []"))


def test_a_rule_whose_examples_are_wrong_does_not_load():
    with pytest.raises(rulebook.RulebookError, match="does not fire"):
        rulebook.load(RULE.replace('["Hey Ada"]', '["Hi Ada"]'))
    with pytest.raises(rulebook.RulebookError, match="fires"):
        rulebook.load(RULE.replace('["Hello Ada"]', '["Hey there"]'))


@pytest.mark.parametrize(
    "change, words",
    [
        (('type = "regex"', 'type = "llm"'), "type is one of"),
        (("severity = \"block\"", "severity = \"fatal\""), "severity"),
        (("version = 1", "version = 0"), "version"),
        (("override = ", "overide = "), "unknown key"),
        (("'\\bHey\\b'", "'('"), "does not compile"),
        (("pattern = ", "regexp = "), "does not take"),
    ],
)
def test_a_malformed_rule_is_named(change, words):
    with pytest.raises(rulebook.RulebookError, match=words):
        rulebook.load(RULE.replace(*change))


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
    verdict = rulebook.check("TODO: Hey, the CV im Anhang. See below.", when="send", rulebook=book)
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
    assert (result.ok, result.error_kind) == (False, "rulebook")
    assert "names no file" in result.error
    assert fake.sent == []


def test_an_operator_rulebook_that_does_not_load_stops_every_write(tmp_path, fake):
    (tmp_path / "rulebook.toml").write_text("[[rule]]\nid = 'broken'\n", encoding="utf-8")
    result = correspond.send("fake:example/demo", "Hello Ada")
    assert (result.ok, result.error_kind) == (False, "rulebook")
    assert "nothing is sent" in result.error
    assert fake.sent == []


# -------------------------------------------------------------------------- the write verbs


def test_a_block_finding_stops_the_send_and_the_plan_says_why(fake):
    result = correspond.send("fake:example/demo", "Hi [name], report attached")
    assert (result.ok, result.error_kind) == (False, "rulebook")
    assert "rulebook" in RULEBOOK_KINDS
    assert fake.sent == []
    assert result.plan["rulebook"].startswith("block: placeholder.slot")
    assert {f["rule"] for f in result.plan["rulebook_findings"]} == {
        "placeholder.slot",
        "attachment.mentioned-missing",
    }
    assert 'override with "placeholder.slot: send with the brackets as written"' in result.error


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
        "The report is attached.",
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
        "The report is attached.",
        override={"attachment.mentioned-missing": "send without attachment"},
    )
    assert (no_reason.ok, no_reason.error_kind) == (False, "rulebook")
    assert "needs a reason" in no_reason.error
    wrong = correspond.send(
        "fake:example/demo",
        "The report is attached.",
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
    greeting = rulebook.load(RULE).get("local.greeting")
    stopped = correspond.send("fake:example/demo", "Hey Ada", rulebook=[greeting])
    assert stopped.error_kind == "rulebook"
    assert correspond.send("fake:example/demo", "TODO [name]", rulebook=[]).ok


def test_edit_runs_the_rulebook_and_upload_only_its_file_rules(fake, monkeypatch):
    written = []
    monkeypatch.setattr(
        type(fake), "edit", lambda self, ref, mid, draft, dry_run=False: (dry_run or written.append(draft)) and None or
        correspond.SendResult(ok=True, channel="fake", conversation=ref.encoded, operation="edit", dry_run=dry_run),
        raising=False,
    )
    monkeypatch.setattr(
        type(fake), "upload", lambda self, ref, name, data, media_type="", dry_run=False: (dry_run or written.append(name)) and None or
        correspond.SendResult(ok=True, channel="fake", conversation=ref.encoded, operation="upload", dry_run=dry_run),
        raising=False,
    )
    edited = correspond.edit("fake:example/demo", "m1", "Dear {{first_name}}")
    assert (edited.ok, edited.error_kind) == (False, "rulebook")
    # a file's name is not prose: "TODO [name].txt" is a fine name for a file
    assert correspond.upload("fake:example/demo", "TODO [name].txt", b"x").ok
    assert written == ["TODO [name].txt"]


def test_react_is_not_ruled(fake, monkeypatch):
    monkeypatch.setattr(
        type(fake), "react", lambda self, ref, mid, reaction, dry_run=False:
        correspond.SendResult(ok=True, channel="fake", conversation=ref.encoded, operation="react", dry_run=dry_run),
        raising=False,
    )
    result = correspond.react("fake:example/demo", "m1", "eyes", dry_run=True)
    assert result.ok and "rulebook" not in result.plan


def test_a_draft_with_the_mentioned_file_attached_passes():
    draft = Draft(
        text="The report is attached.",
        attachments=(Attachment(ref="file:report.pdf", name="report.pdf", size=1, sha256="s"),),
    )
    assert rulebook.check(draft, when="send", rulebook=SHIPPED).outcome == "pass"


# -------------------------------------------------------------------------- the check tool


def test_the_check_tool_blocks_and_names_both_rules(fake):
    result = tools.check("fake:example/demo", "Hi [name], report attached", when="draft")
    assert (result["ok"], result["error_kind"], result["outcome"]) == (False, "rulebook", "block")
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
    attached = tools.check("fake:example/demo", "Report attached.", attach=str(report))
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
