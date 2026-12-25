"""A file sent alone (``correspond.upload``) is in the sent log as a send is. A fake channel in memory: nothing leaves the process."""

from dataclasses import replace
from datetime import timedelta

import pytest

import correspond
from correspond import tools
from correspond.errors import ChannelError, MissingRequirement, Refused
from correspond.model import Support
from correspond.testing import _EPOCH, FakeChannel, demo_message

REF = "fake:example/demo"
LONG_AGO = (_EPOCH - timedelta(days=1)).isoformat()


class Files(FakeChannel):
    """The fake channel, taking files too; ``fail`` is the error its next upload ends with."""

    fail = None

    @property
    def capabilities(self):
        return replace(super().capabilities, upload=Support.FULL)

    def upload(self, ref, name, data, *, media_type="", dry_run=False):
        if self.fail and not dry_run:
            raise self.fail
        return self.send(ref, correspond.Draft(text=name), dry_run=dry_run)


@pytest.fixture
def files():
    return Files("fake", conversations={"example/demo": []})


def _upload(files, log, **kwargs):
    kwargs.setdefault("sends", {})
    return correspond.upload(
        REF, "plan.pdf", b"x", registry={"fake": files}, sent_log=log, **kwargs
    )


def test_a_real_upload_is_recorded_without_the_files_name(files):
    log = {}
    result = _upload(files, log, source="/tmp/example/plan.pdf")
    [(key, record)] = log.items()
    assert result.ok and result.plan["sent_record"] == key
    assert (record["conversation"], record["message_id"]) == (REF, result.message_id)
    assert (record["operation"], record["state"]) == ("upload", "sent")
    assert "plan.pdf" not in str(record)


def test_a_dry_run_and_a_refused_upload_are_not_recorded(files):
    def refuse(*args, **kwargs):
        raise Refused("no")

    log = {}
    assert _upload(files, log, dry_run=True).ok
    assert not _upload(files, log, before_send=refuse).ok
    files.fail = ChannelError("no", kind="auth")
    assert not _upload(files, log).ok
    assert log == {}


def test_an_upload_that_may_have_gone_out_is_recorded_as_unconfirmed(files):
    log = {}
    files.fail = ChannelError("down", kind="network", retryable=True)
    assert not _upload(files, log).ok
    [record] = log.values()
    assert (record["state"], record["operation"]) == ("unconfirmed", "upload")


def test_an_upload_that_never_left_is_not_recorded(files):
    log = {}
    files.fail = MissingRequirement("fake", "no password", fix="Set one.")
    failed = _upload(files, log)
    assert (failed.error_kind, failed.plan["nothing_posted"]) == ("unavailable", True)
    assert log == {}


@pytest.mark.parametrize("write", ["upload", "send"])
@pytest.mark.parametrize("still_there", [True, False], ids=["under way", "given up since"])
def test_what_another_call_with_the_key_is_sending_is_not_recorded_here(files, write, still_there):
    class Taken(dict):
        """Somebody claims the key between the look and the claim, and has not finished."""

        def claim(self, key, record):
            if still_there:
                self[key] = record
            return False

    log = {}
    if write == "upload":
        result = _upload(files, log, idempotency_key="k", sends=Taken())
    else:
        result = correspond.send(
            REF, "hi", registry={"fake": files}, sent_log=log, sends=Taken(), idempotency_key="k"
        )
    assert (result.ok, result.error_kind) == (False, "unconfirmed")
    assert "nothing_posted" not in result.plan, "the other call may have posted it"
    assert (files.sent, log) == ([], {})


def test_an_upload_repeated_with_its_key_is_recorded_once(files):
    log, sends = {}, {}
    first = _upload(files, log, idempotency_key="k", sends=sends)
    again = _upload(files, log, idempotency_key="k", sends=sends)
    assert again.ok and "idempotency" in again.plan and len(files.sent) == 1
    [record] = log.values()
    assert record["idempotency_key"] == "k"
    assert again.plan["sent_record"] == first.plan["sent_record"]


def test_a_log_that_cannot_be_written_never_undoes_the_upload(files):
    class Full(dict):
        def __setitem__(self, key, value):
            raise OSError("disk full")

    result = _upload(files, Full())
    assert result.ok and "not recorded" in result.plan["sent_log"]


def test_a_send_is_recorded_as_before(files):
    log = {}
    assert correspond.send(REF, "hi", registry={"fake": files}, sent_log=log, sends={}).ok
    [record] = log.values()
    assert "operation" not in record


def test_a_file_sent_after_a_question_does_not_hide_its_answers(files):
    log, registry = {}, {"fake": files}
    asked = correspond.send(REF, "Which one?", registry=registry, sent_log=log, sends={})
    sent = _upload(files, log)
    for message_id, answers, minutes in (("a1", asked, 5), ("a2", sent, 6)):
        files.conversations["example/demo"].append(
            demo_message(
                conversation=REF,
                message_id=message_id,
                handle="ada",
                reply_to=answers.message_id,
                sent_at=_EPOCH + timedelta(minutes=minutes),
            )
        )

    def found(**kwargs):
        result = correspond.replies(
            REF, since=LONG_AGO, sent_log=log, registry=registry, **kwargs
        )
        return [r["message"]["id"] for r in result["replies"]]

    assert found() == ["a1"]
    assert found(to=sent.message_id) == ["a2"]


def test_the_sent_tool_lists_the_upload(files, monkeypatch):
    correspond.upload(REF, "plan.pdf", b"x", registry={"fake": files})
    [record] = tools.sent(REF)["sent"]
    assert record["operation"] == "upload"
