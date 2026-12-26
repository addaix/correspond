"""The listing of the outbound records when one of their files is damaged: the others are listed, and that one is named."""

import json

import pytest

from correspond import drafts, tools
from correspond.model import CorrespondError
from correspond.stores import json_folder

GOOD = {
    "id": "dgood",
    "ref": "fake:example/demo",
    "state": "drafted",
    "created_at": "2026-01-02T00:00:00+00:00",
    "state_at": "2026-01-02T00:00:00+00:00",
    "text": "hello",
}

DAMAGED = {
    "cut off": '{"id": "dbad", "ref": "fake:exa',
    "a JSON list": "[1, 2]",
    "a number": "5",
    "a time that is a number": json.dumps({**GOOD, "id": "dbad", "state_at": 5}),
    "a created time that is a number": json.dumps({**GOOD, "id": "dbad", "created_at": 20260102}),
    "a time that is a list": json.dumps({**GOOD, "id": "dbad", "state_at": [1]}),
    "a held part that is a list": json.dumps({**GOOD, "id": "dbad", "state": "held", "held": [1]}),
    "a held time that is a number": json.dumps({**GOOD, "id": "dbad", "state": "held", "held": {"at": 5}}),
    "a state that is a list": json.dumps({**GOOD, "id": "dbad", "state": ["held"]}),
    "a state that is a record": json.dumps({**GOOD, "id": "dbad", "state": {"a": 1}}),
    "a copy of another record": json.dumps(GOOD),
    "a message id that is a list": json.dumps({**GOOD, "id": "dbad", "message_id": ["<a@mail.example.org>"]}),
    "a history that is a text": json.dumps({**GOOD, "id": "dbad", "state": "held", "history": "none", "held": {"at": "2026-01-02T00:00:00+00:00"}}),
    "no id": json.dumps({k: v for k, v in GOOD.items() if k != "id"}),
    "no conversation": json.dumps({k: v for k, v in {**GOOD, "id": "dbad"}.items() if k != "ref"}),
}


@pytest.fixture
def folder():
    records = json_folder("drafts")
    records["dgood"] = GOOD
    return records


def _damage(folder, content, name="dbad"):
    path = folder.folder / f"{name}.json"
    path.write_bytes(content if isinstance(content, bytes) else content.encode("utf-8"))


@pytest.mark.parametrize("content", DAMAGED.values(), ids=list(DAMAGED))
def test_a_damaged_record_is_named_and_the_others_are_listed(folder, content):
    _damage(folder, content)
    found = tools.drafts()
    assert found["ok"] is True
    assert [r["id"] for r in found["drafts"]] == ["dgood"]
    assert found["unreadable"] == ["dbad"]
    assert found["summary"].startswith("1 draft record(s)")
    assert "dbad" in found["text"] and "dbad" in found["summary"]


def test_a_file_that_is_not_text_is_named_too(folder):
    _damage(folder, b"\xff\xfe\x00")
    assert tools.drafts()["unreadable"] == ["dbad"]


def test_a_copy_a_sync_tool_left_is_named(folder):
    _damage(folder, json.dumps(GOOD), name="dgood (conflicted copy)")
    found = tools.drafts()
    assert ([r["id"] for r in found["drafts"]], found["unreadable"]) == (["dgood"], ["dgood (conflicted copy)"])


def test_a_link_to_nothing_is_named(folder):
    try:
        (folder.folder / "dlink.json").symlink_to(folder.folder / "nowhere")
    except OSError:
        pytest.skip("this system makes no links")
    assert tools.drafts()["unreadable"] == ["dlink"]


def test_a_filter_does_not_hide_that_a_record_is_damaged(folder):
    _damage(folder, DAMAGED["cut off"])
    found = tools.drafts(state="sent", expects_reply=True, since="2026-06-01")
    assert (found["drafts"], found["unreadable"]) == ([], ["dbad"])


def test_nothing_damaged_says_so(folder):
    found = tools.drafts()
    assert found["unreadable"] == []
    assert found["summary"] == "1 draft record(s)"


@pytest.mark.parametrize("content", DAMAGED.values(), ids=list(DAMAGED))
def test_the_python_listing_names_the_damaged_record_unless_told_to_pass_over_it(folder, content):
    _damage(folder, content)
    with pytest.raises(CorrespondError, match="dbad"):
        drafts.drafts()
    named = []
    assert [r["id"] for r in drafts.drafts(unreadable=named)] == ["dgood"]
    assert named == ["dbad"]


def test_a_record_deleted_while_the_folder_is_read_is_not_damaged():
    class Gone(dict):
        def __getitem__(self, key):
            if key == "dgone":
                del self[key]
            return super().__getitem__(key)

    assert [r["id"] for r in drafts.drafts(store=Gone(dgood=GOOD, dgone={}))] == ["dgood"]


def test_marking_a_draft_sent_passes_over_a_damaged_record_and_names_it(folder):
    _damage(folder, DAMAGED["cut off"])
    marked = tools.draft_mark("dgood", sent="<a@mail.example.org>")
    assert marked["ok"] is True and folder["dgood"]["state"] == "sent"
    assert marked["unreadable"] == ["dbad"] and "dbad" in marked["summary"]


def test_marking_a_draft_sent_still_refuses_a_copy_that_a_record_after_a_damaged_one_has(folder):
    _damage(folder, DAMAGED["cut off"])
    folder["dlast"] = {**GOOD, "id": "dlast", "message_id": "<a@mail.example.org>"}
    marked = tools.draft_mark("dgood", sent="<a@mail.example.org>")
    assert marked["ok"] is False and "already another draft's" in marked["error"]
    assert folder["dgood"]["state"] == "drafted"


@pytest.mark.parametrize("content", [DAMAGED["cut off"], DAMAGED["a JSON list"], b"\xff\xfe\x00"], ids=["cut off", "a list", "not text"])
def test_reading_the_mailbox_back_stops_on_a_damaged_record_and_names_it(folder, content):
    _damage(folder, content)
    _damage(folder, DAMAGED["a number"], name="dbad2")
    before = {k: folder[k] for k in ["dgood"]}
    with pytest.raises(CorrespondError, match="dbad.*dbad2"):
        drafts.reconcile(registry={})
    said = tools.drafts_sync()
    assert said["ok"] is False and "'dbad'" in said["summary"] and "'dbad2'" in said["summary"]
    assert {k: folder[k] for k in ["dgood"]} == before


@pytest.mark.parametrize("damage", [{"state_at": 5}, {"created_at": "soon"}, {"ref": None}], ids=str)
def test_the_message_id_of_a_damaged_record_is_compared_too(folder, damage):
    _damage(folder, json.dumps({**GOOD, "id": "dbad", "message_id": "<a@mail.example.org>", **damage}))
    marked = tools.draft_mark("dgood", sent="<a@mail.example.org>")
    assert marked["ok"] is False and "already another draft's" in marked["error"]
    other = tools.draft_mark("dgood", sent="<b@mail.example.org>")
    assert other["ok"] is True and "unreadable" not in other, "it was compared"


def test_a_second_copy_of_a_draft_does_not_keep_it_from_being_marked(folder):
    folder["dgood"] = {**GOOD, "message_id": "<a@mail.example.org>"}
    _damage(folder, json.dumps(folder["dgood"]), name="dgood-copy")
    marked = drafts.mark("dgood", sent=True)
    assert marked["ok"] is True and "unreadable" not in marked


@pytest.mark.parametrize("damage", [{"created_at": 5}, {"created_at": "soon"}, {"state_at": 5}, {"cc": 5}, {"mailbox": [1]}, {"message_id": ["<a@mail.example.org>"]}], ids=str)
def test_reading_the_mailbox_back_names_a_followed_record_that_is_damaged(folder, damage):
    record = {**GOOD, "id": "dbad", "ref": "email:ada@example.org", "message_id": "<a@mail.example.org>"}
    _damage(folder, json.dumps({**record, **damage}))
    with pytest.raises(CorrespondError, match="'dbad'"):
        drafts.reconcile(registry={})


def test_a_record_deleted_while_the_mailbox_is_read_back_is_not_damaged():
    class Gone(dict):
        def __getitem__(self, key):
            if key == "dgone":
                del self[key]
            return super().__getitem__(key)

    assert drafts.reconcile(registry={}, store=Gone(dgood=GOOD, dgone={}), sent_log={})["ok"] is True


def test_a_disk_error_that_may_pass_is_still_one():
    class Busy(dict):
        def __getitem__(self, key):
            raise TimeoutError("the disk is busy")

    with pytest.raises(TimeoutError):
        drafts.reconcile(registry={}, store=Busy(dgood=GOOD), sent_log={})


@pytest.mark.parametrize("content", DAMAGED.values(), ids=list(DAMAGED))
def test_a_write_is_kept_beside_each_kind_of_damaged_record(folder, content):
    from correspond import ops
    from correspond.errors import NeedsApproval
    from correspond.testing import demo_channel

    _damage(folder, content)

    def hold(ref, draft, audience, **context):
        raise NeedsApproval("wait")

    result = ops.send("fake:example/demo", "Hello.", registry={"fake": demo_channel("fake")}, before_send=hold, sends={}, sent_log={})
    assert "held_draft_error" not in result.plan and result.plan["unreadable"] == ["dbad"]
    assert folder[result.plan["held_draft"]]["state"] == "held"


def test_reading_the_mailbox_back_does_not_stop_on_a_second_copy_of_a_record(folder):
    _damage(folder, json.dumps(GOOD), name="dgood-copy")
    assert drafts.reconcile(registry={})["ok"] is True


def test_a_second_copy_of_a_followed_record_is_not_called_damaged(folder):
    followed = {**GOOD, "ref": "email:ada@example.org", "message_id": "<a@mail.example.org>"}
    folder["dgood"] = followed
    _damage(folder, json.dumps(followed), name="dgood-copy")
    try:
        drafts.reconcile(registry={})
    except CorrespondError as error:  # there is no mailbox here to read
        assert "dgood-copy" not in str(error)


def test_a_subject_that_is_a_number_is_still_shown(folder):
    folder["dodd"] = {**GOOD, "id": "dodd", "subject": 2026}
    assert "2026" in tools.drafts()["text"]
