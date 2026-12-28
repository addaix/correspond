"""Subscriptions, sync into a local copy, search, processing rules: offline, against fakes."""

import dataclasses
import inspect
import json
import os
import subprocess
import sys
from datetime import timedelta

import pytest

from correspond import subscriptions as subs
from correspond import tools
from correspond.errors import ChannelError, CorrespondError
from correspond.model import Event
from correspond.ops import window
from correspond.testing import FakeChannel, demo_channel, demo_message


class ListeningFake(FakeChannel):
    """A fake that also listens: events after the cursor (the index of the last one seen)."""

    def __init__(self, *args, fail=None, read_fails=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.fail, self.read_fails = fail, read_fails
        self.polls, self.events = [], []

    def read(self, ref, *, since=None, limit=None):
        if self.read_fails:
            raise self.read_fails
        return super().read(ref, since=since, limit=limit)

    def poll(self, ref, *, cursor=None, limit=None):
        self.polls.append(cursor)
        if self.fail:
            raise self.fail
        messages = self.conversations.get(ref.id, [])
        start = int(cursor) if cursor else 0
        for i, message in enumerate(messages[start:], start + 1):
            yield Event(
                kind="message.created",
                channel=self.name,
                delivery_id=f"{ref.id}-{i}",
                cursor=str(i),
                message=message,
            )
        yield from self.events
        self.events = []


class EditAwareFake(FakeChannel):
    """Reads as real adapters do (``ops.window``): a message edited since counts."""

    def read(self, ref, *, since=None, limit=None):
        return window(self.conversations[ref.id], since=since, limit=limit)


def _post(channel, text, message_id, *, minutes):
    thread = channel.conversations.setdefault("example/demo", [])
    message = demo_message(
        conversation=f"{channel.name}:example/demo",
        text=text,
        message_id=message_id,
        sent_at=thread[0].sent_at + timedelta(minutes=minutes),
    )
    thread.append(message)
    return message


def _sync(stores, registry, **kwargs):
    return subs.sync(stores=stores, registry=registry, **kwargs).results


@pytest.fixture
def stores():
    return subs.memory_stores()


def test_read_only_channel_syncs_from_its_watermark_and_is_idempotent(stores):
    channel = demo_channel()
    registry = {"fake": channel}
    subs.subscribe("fake:example/demo", name="demo", stores=stores, registry=registry)
    first = _sync(stores, registry)
    assert [(r.ok, r.new, r.method, r.total) for r in first] == [(True, 2, "read", 2)]
    assert [(r.new, r.changed) for r in _sync(stores, registry)] == [(0, 0)]
    _post(channel, "A third one", "m3", minutes=30)
    assert [(r.new, r.total) for r in _sync(stores, registry)] == [(1, 3)]
    assert sorted(stores["copies"]) == [
        f"demo/{subs.message_key('fake:example/demo', m)}" for m in ("m1", "m2", "m3")
    ]


def test_listening_channel_uses_its_own_cursor_and_reads_once_first(stores):
    channel = ListeningFake(conversations=demo_channel().conversations)
    registry = {"fake": channel}
    subs.subscribe("fake:example/demo", stores=stores, registry=registry)
    (first,) = _sync(stores, registry)
    # the first read and the first poll both see m1 and m2: stored once each
    assert (first.method, first.new, first.seen, first.total) == ("listen", 2, 2, 2)
    _post(channel, "news", "m3", minutes=10)
    (second,) = _sync(stores, registry)
    assert (second.new, second.total) == (1, 3)
    assert channel.polls == [None, "2"]
    state = stores["state"]["fake-example-demo"]
    assert state["cursor"] == "3" and state["count"] == 3 and state["backfilled"]


def test_a_reference_the_channel_only_reads_is_synced_by_read(stores):
    """A channel that listens may still only read some references (GitHub's notifications inbox)."""
    from correspond.errors import NotSupported

    channel = ListeningFake(
        conversations=demo_channel().conversations,
        fail=NotSupported("anything but read on fake:example/demo", "fake"),
    )
    registry = {"fake": channel}
    subs.subscribe("fake:example/demo", name="demo", stores=stores, registry=registry)
    (first,) = _sync(stores, registry)
    assert (first.ok, first.method, first.new) == (True, "read", 2)
    assert [(r.new, r.changed) for r in _sync(stores, registry)] == [(0, 0)]
    assert "cursor" not in stores["state"]["demo"]


def test_a_retryable_first_read_failure_fails_the_sync_and_is_tried_again(stores):
    channel = ListeningFake(
        conversations=demo_channel().conversations,
        read_fails=ChannelError("slow down", kind="rate_limited", retryable=True),
    )
    registry = {"fake": channel}
    subs.subscribe("fake:example/demo", stores=stores, registry=registry)
    (first,) = _sync(stores, registry)
    assert (first.ok, first.retryable, channel.polls) == (False, True, [])
    channel.read_fails = None
    (second,) = _sync(stores, registry)
    assert (second.ok, second.new) == (True, 2)


def test_a_deletion_without_a_message_marks_the_copy(stores):
    channel = ListeningFake(conversations=demo_channel().conversations)
    registry = {"fake": channel}
    subs.subscribe("fake:example/demo", name="demo", stores=stores, registry=registry)
    _sync(stores, registry)
    channel.events = [
        Event(
            kind="message.deleted",
            channel="fake",
            delivery_id="d1",
            payload={"message_id": "m1", "conversation": "fake:example/demo"},
        )
    ]
    (result,) = _sync(stores, registry)
    assert result.deleted == 1
    record = stores["copies"][f"demo/{subs.message_key('fake:example/demo', 'm1')}"]
    assert (
        record["native"]["deleted"] and record["text"] == "The export drops the last row."
    )


def test_channels_that_hand_a_message_to_one_consumer_are_read_not_polled(stores):
    channel = ListeningFake("signal", conversations={"example/demo": []})
    registry = {"signal": channel}
    subs.subscribe("signal:example/demo", stores=stores, registry=registry)
    (result,) = _sync(stores, registry)
    assert result.method == "read" and channel.polls == []


def test_an_edited_message_replaces_its_copy_and_is_queued_again(stores):
    channel = EditAwareFake(conversations=demo_channel().conversations)
    registry = {"fake": channel}
    subs.subscribe("fake:example/demo", stores=stores, registry=registry)
    subs.set_rule("all", "Everything.", stores=stores)
    _sync(stores, registry)
    subs.done("all", stores=stores)
    thread = channel.conversations["example/demo"]
    thread[0] = dataclasses.replace(
        thread[0], text="edited", edited_at=thread[-1].sent_at + timedelta(hours=1)
    )
    (result,) = _sync(stores, registry)
    assert (result.new, result.changed, result.total, result.queued) == (0, 1, 2, 1)
    assert [m["text"] for m in subs.search("edited", stores=stores)] == ["edited"]


def test_metadata_changes_are_stored_but_not_queued(stores):
    channel = EditAwareFake(conversations=demo_channel().conversations)
    registry = {"fake": channel}
    subs.subscribe("fake:example/demo", stores=stores, registry=registry)
    subs.set_rule("all", "Everything.", stores=stores)
    _sync(stores, registry)
    subs.done("all", stores=stores)
    thread = channel.conversations["example/demo"]
    thread[0] = dataclasses.replace(thread[0], native={"labels": ["closed"]})
    stores["state"]["fake-example-demo"].pop("watermark")  # read it all again
    (result,) = _sync(stores, registry)
    assert (result.changed, result.queued) == (0, 0)
    assert subs.search("export row", stores=stores)[0]["native"] == {"labels": ["closed"]}


def test_native_tuples_do_not_read_as_a_change(stores):
    channel = demo_channel()
    thread = channel.conversations["example/demo"]
    thread[0] = dataclasses.replace(thread[0], native={"labels": ("a", "b")})
    registry = {"fake": channel}
    subs.subscribe("fake:example/demo", stores=stores, registry=registry)
    _sync(stores, registry)
    stores["state"]["fake-example-demo"].pop("watermark")
    (again,) = _sync(stores, registry)
    assert (again.seen, again.new, again.changed) == (2, 0, 0)


def test_one_failing_subscription_does_not_stop_the_others(stores):
    down = ListeningFake(
        "down", fail=ChannelError("down", kind="unavailable", retryable=True)
    )
    registry = {"fake": demo_channel(), "down": down}
    subs.subscribe("fake:example/demo", name="ok", stores=stores, registry=registry)
    subs.subscribe("down:example/demo", name="bad", stores=stores, registry=registry)
    report = subs.sync(stores=stores, registry=registry)
    results = {r.name: r for r in report.results}
    assert results["ok"].ok and results["ok"].new == 2
    assert (results["bad"].error_kind, results["bad"].retryable) == ("unavailable", True)
    assert not report.ok and not report.needs_operator
    status = {s["name"]: s for s in subs.status(stores=stores)}
    assert "down" in status["bad"]["last_error"] and status["ok"]["count"] == 2


def test_names_refs_and_unknown_subscriptions(stores):
    registry = {"fake": demo_channel()}
    subs.subscribe(
        "fake:example/demo", name="demo", context="demo", stores=stores, registry=registry
    )
    assert subs.find("fake:example/demo", stores=stores).name == "demo"
    with pytest.raises(CorrespondError, match="no subscription"):
        subs.sync(["nope"], stores=stores, registry=registry)
    for bad in ("../x", "Demo"):
        with pytest.raises(CorrespondError, match="name"):
            subs.subscribe(
                "fake:example/demo", name=bad, stores=stores, registry=registry
            )
    with pytest.raises(CorrespondError, match="already follows"):
        subs.subscribe(
            "fake:example/other", name="demo", stores=stores, registry=registry
        )
    subs.subscribe(
        "fake:example/demo", name="demo", context="new", stores=stores, registry=registry
    )
    _sync(stores, registry)
    subs.unsubscribe("demo", keep_copy=False, stores=stores)
    assert subs.subscriptions(stores=stores) == [] and not stores["copies"]


def test_search_words_name_and_since(stores):
    registry = {"fake": demo_channel()}
    subs.subscribe("fake:example/demo", name="demo", stores=stores, registry=registry)
    _sync(stores, registry)
    assert [m["id"] for m in subs.search("", stores=stores)] == ["m2", "m1"]
    assert [m["id"] for m in subs.search("export ROW", stores=stores)] == ["m1"]
    assert [m["id"] for m in subs.search("ada", name="demo", stores=stores)] == ["m1"]
    assert [
        m["id"] for m in subs.search(since="2026-09-11T09:01:00Z", stores=stores)
    ] == ["m2"]


def test_rules_queue_matching_messages_for_an_agent(stores):
    registry = {"fake": demo_channel()}
    subs.subscribe(
        "fake:example/demo",
        name="demo",
        context="cosmo",
        stores=stores,
        registry=registry,
    )
    subs.set_rule(
        "decisions",
        "Record each decision.",
        context="cos*",
        match="*?author=ada",
        stores=stores,
    )
    subs.set_rule("elsewhere", "Not this context.", context="billing", stores=stores)
    (result,) = _sync(stores, registry)
    assert result.queued == 1
    items = subs.pending(stores=stores)
    assert [(i["rule"], i["message"]["id"], i["context"]) for i in items] == [
        ("decisions", "m1", "cosmo")
    ]
    assert subs.done("decisions", stores=stores) == 1
    assert subs.pending(stores=stores) == []
    _sync(stores, registry)  # nothing new: nothing queued again
    assert subs.pending(stores=stores) == []
    with pytest.raises(CorrespondError):
        subs.done("decisions", ["other/x"], stores=stores)
    with pytest.raises(CorrespondError, match="no condition"):
        subs.set_rule("broken", "x", match="*?", stores=stores)


def test_messages_are_queued_even_when_commands_do_not_run(stores):
    registry = {"fake": demo_channel()}
    subs.subscribe("fake:example/demo", stores=stores, registry=registry)
    subs.set_rule("all", "Everything.", command="false", stores=stores)
    report = subs.sync(stores=stores, registry=registry, process=False, run=None)
    assert report.results[0].queued == 2 and report.commands == []
    assert len(subs.pending(stores=stores)) == 2


def test_a_rule_command_gets_the_items_on_stdin_and_exit_0_settles_them(stores):
    registry = {"fake": demo_channel()}
    calls = []

    def run(command, **kwargs):
        calls.append((command, json.loads(kwargs["input"])))
        return subprocess.CompletedProcess(
            command, 0 if len(calls) > 1 else 3, "", "boom"
        )

    subs.subscribe("fake:example/demo", stores=stores, registry=registry)
    subs.set_rule(
        "notes",
        "Summarise into the notes.",
        command="extract-notes --quiet",
        stores=stores,
    )
    first = subs.sync(stores=stores, registry=registry, run=run)
    (outcome,) = first.commands
    assert (outcome.ok, outcome.retryable) == (
        False,
        True,
    ) and "exited 3 boom" in outcome.note
    assert len(subs.pending("notes", stores=stores)) == 2  # a failed command keeps them
    second = subs.sync(stores=stores, registry=registry, run=run)
    assert second.ok
    command, payload = calls[-1]
    assert command == "extract-notes --quiet"
    assert payload["rule"]["instructions"] == "Summarise into the notes."
    assert [i["message"]["id"] for i in payload["items"]] == ["m1", "m2"]
    assert subs.pending(stores=stores) == []
    calls.clear()
    subs.sync(stores=stores, registry=registry, run=run)
    assert calls == []  # nothing pending: the command is not run


def test_a_command_that_cannot_run_needs_the_operator(stores):
    registry = {"fake": demo_channel()}
    subs.subscribe("fake:example/demo", stores=stores, registry=registry)
    subs.set_rule("notes", "Notes.", command="no-such-tool", stores=stores)

    def run(command, **kwargs):
        return subprocess.CompletedProcess(command, 127, "", "not found")

    report = subs.sync(stores=stores, registry=registry, run=run)
    assert not report.ok and report.needs_operator


def test_an_item_queued_again_while_its_command_ran_stays_pending(stores):
    registry = {"fake": demo_channel()}
    subs.subscribe("fake:example/demo", stores=stores, registry=registry)
    subs.set_rule("notes", "Notes.", stores=stores)
    _sync(stores, registry)
    items = subs.pending("notes", stores=stores)
    given = {i["key"]: i["queued_at"] for i in items}
    requeued = {k: v for k, v in items[0].items() if k != "key"}
    stores["queue"][items[0]["key"]] = {**requeued, "queued_at": "later"}
    assert subs.done("notes", list(given), expected=given, stores=stores) == 1
    assert [i["key"] for i in subs.pending(stores=stores)] == [items[0]["key"]]


def test_default_stores_are_json_records_under_the_data_root(tmp_path):
    stores = subs.default_stores(data_dir=tmp_path)
    registry = {"fake": demo_channel()}
    subs.subscribe("fake:example/demo", name="demo", stores=stores, registry=registry)
    _sync(stores, registry)
    copies = sorted(
        p.relative_to(tmp_path).as_posix() for p in (tmp_path / "copies").rglob("*.json")
    )
    assert len(copies) == 2 and all(c.startswith("copies/demo/") for c in copies)
    assert (tmp_path / "subscriptions" / "demo.json").is_file()
    assert [
        m["id"] for m in subs.search("csv", stores=subs.default_stores(data_dir=tmp_path))
    ] == ["m2"]


def test_an_unreadable_record_is_reported_not_fatal(tmp_path):
    stores = subs.default_stores(data_dir=tmp_path)
    registry = {"fake": demo_channel()}
    subs.subscribe("fake:example/demo", name="demo", stores=stores, registry=registry)
    (tmp_path / "rules").mkdir(exist_ok=True)
    (tmp_path / "rules" / "broken.json").write_text("{not json", encoding="utf-8")
    report = subs.sync(stores=stores, registry=registry)
    assert report.results[0].new == 2
    assert report.needs_operator and "broken" in report.problems[0]


def _cli(args, tmp_path):
    return subprocess.run(
        [sys.executable, "-m", "correspond.testing", *args, "--data-dir", str(tmp_path)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env={**os.environ, "PYTHONIOENCODING": "utf-8"},
    )


def test_the_sync_command_contract(tmp_path):
    """The form a scheduler runs: exit 0 synced (or nothing to sync), 1 retryable failures, 2 the operator must act."""
    empty = _cli(["sync"], tmp_path)
    assert empty.returncode == 0 and empty.stdout.strip().splitlines()[-1].startswith(
        "synced 0 of 0"
    )
    assert (
        _cli(["subscribe", "fake:example/demo", "--name", "demo"], tmp_path).returncode
        == 0
    )
    done = _cli(["sync", "--json"], tmp_path)
    result = json.loads(done.stdout)
    assert done.returncode == 0 and result["new"] == 2 and not result["needs_operator"]
    again = _cli(["sync", "demo"], tmp_path)
    assert again.returncode == 0 and "0 new" in again.stdout.strip().splitlines()[-1]
    unknown = _cli(["sync", "nope"], tmp_path)
    assert unknown.returncode == 2 and "no subscription" in unknown.stderr
    assert unknown.stdout.strip().splitlines()[-1].startswith("sync did not run")
    assert _cli(["subscribe", "nowhere:x/y", "--name", "gone"], tmp_path).returncode == 1
    found = _cli(["search", "csv"], tmp_path)
    assert found.returncode == 0 and "CSV export" in found.stdout


def test_sync_tool_exit_statuses(tmp_path):
    from correspond.registry import register_channel
    from correspond.render import exit_status

    register_channel(
        ListeningFake(
            "down", fail=ChannelError("down", kind="unavailable", retryable=True)
        ),
        replace=True,
    )
    register_channel(
        ListeningFake(
            "locked", fail=ChannelError("no token", kind="auth", retryable=False)
        ),
        replace=True,
    )
    register_channel(demo_channel(), replace=True)
    assert tools.subscribe("down:example/demo", name="bad", data_dir=str(tmp_path))["ok"]
    assert tools.subscribe("fake:example/demo", name="good", data_dir=str(tmp_path))["ok"]
    result = tools.sync(data_dir=str(tmp_path))
    assert (result["ok"], exit_status(result), result["failed"]) == (False, 1, ["bad"])
    assert result["text"].splitlines()[-1] == result["summary"]
    assert "bad: FAILED (unavailable, retryable)" in result["text"]
    assert tools.subscribe("locked:example/demo", name="locked", data_dir=str(tmp_path))[
        "ok"
    ]
    assert exit_status(tools.sync(data_dir=str(tmp_path))) == 2


def test_over_mcp_sync_never_runs_rule_commands():
    from correspond.mcp import _without

    seen = {}

    def sync(name=None, *, no_process=False, limit=None, data_dir=None):
        seen.update(no_process=no_process)
        return {"ok": True}

    wrapped = _without(sync)
    wrapped(no_process=False)
    assert seen == {"no_process": True}
    assert "no_process" not in inspect.signature(wrapped).parameters


# ------------------------------------------------------------ de-identification


class FakeDeidentifier:
    """Replaces names with a fixed surrogate, as a keyed-hash de-identifier would: same input, same output."""

    def __init__(self, fail=None):
        self.batches, self.fail = [], fail

    def __call__(self, texts, *, learn=True):
        if self.fail:
            raise self.fail
        self.batches.append((list(texts), learn))
        return [
            t.replace("Ada", "##NAME_1##").replace("ada", "##NAME_1##") for t in texts
        ]


def test_copies_and_work_items_hold_de_identified_text_and_rules_match_the_original(
    stores,
):
    channel = demo_channel()
    registry = {"fake": channel}
    subs.subscribe("fake:example/demo", name="demo", stores=stores, registry=registry)
    subs.set_rule("from-ada", "Note it.", match="*?author=ada", stores=stores)
    deid = FakeDeidentifier()
    report = subs.sync(stores=stores, registry=registry, deidentify=deid)
    assert report.results[0].queued == 1  # matched on the original handle
    (item,) = subs.pending(stores=stores)
    assert item["message"]["author"]["handle"] == "##NAME_1##"
    assert item["message"]["author"]["display_name"] == "##NAME_1##"
    assert stores["copies"][item["key"].split("/", 1)[1]] == item["message"]
    # unchanged messages are not de-identified again, and compare equal
    deid.batches.clear()
    assert (
        subs.sync(stores=stores, registry=registry, deidentify=deid).results[0].changed
        == 0
    )
    assert deid.batches == []


def test_switching_de_identification_on_rewrites_the_copies_already_kept(stores):
    registry = {"fake": demo_channel()}
    subs.subscribe("fake:example/demo", name="demo", stores=stores, registry=registry)
    subs.set_rule("all", "Note it.", stores=stores)
    subs.sync(stores=stores, registry=registry, deidentify=None, process=False)
    assert any(r["author"]["handle"] == "ada" for r in stores["copies"].values())
    deid = FakeDeidentifier()
    subs.sync(stores=stores, registry=registry, deidentify=deid, process=False)
    assert all(r["author"]["handle"] != "ada" for r in stores["copies"].values())
    assert all(
        i["message"]["author"]["handle"] != "ada" for i in subs.pending(stores=stores)
    )
    deid.batches.clear()
    subs.sync(stores=stores, registry=registry, deidentify=deid, process=False)
    assert deid.batches == []  # done once


def test_what_was_stored_while_de_identification_was_off_is_rewritten_when_it_returns(
    stores,
):
    channel = ListeningFake(conversations=demo_channel().conversations)
    registry = {"fake": channel}
    subs.subscribe("fake:example/demo", name="demo", stores=stores, registry=registry)
    deid = FakeDeidentifier()
    subs.sync(stores=stores, registry=registry, deidentify=deid, process=False)
    _post(channel, "Ada says hi (while off)", "m9", minutes=5)
    subs.sync(stores=stores, registry=registry, deidentify=None, process=False)
    assert any("Ada says hi" in (r.get("text") or "") for r in stores["copies"].values())
    deid.batches.clear()
    subs.sync(stores=stores, registry=registry, deidentify=deid, process=False)
    assert not any("Ada" in (r.get("text") or "") for r in stores["copies"].values())
    (rewritten,) = [
        texts for texts, _ in deid.batches if any("while off" in t for t in texts)
    ]
    assert not any(
        "##NAME_1##" in t for t in rewritten
    )  # surrogates never go through again


def test_a_failing_de_identifier_stores_nothing_and_keeps_the_cursor(stores):
    channel = ListeningFake(conversations=demo_channel().conversations)
    registry = {"fake": channel}
    subs.subscribe("fake:example/demo", name="demo", stores=stores, registry=registry)
    report = subs.sync(
        stores=stores,
        registry=registry,
        deidentify=FakeDeidentifier(fail=RuntimeError("model down")),
    )
    assert not report.results[0].ok and report.results[0].retryable
    assert dict(stores["copies"]) == {} and "cursor" not in stores["state"]["demo"]
    report = subs.sync(stores=stores, registry=registry, deidentify=FakeDeidentifier())
    assert report.results[0].new == 2


def test_search_de_identifies_the_query_and_names_the_context(stores):
    registry = {"fake": demo_channel()}
    subs.subscribe(
        "fake:example/demo", name="demo", context="work", stores=stores, registry=registry
    )
    deid = FakeDeidentifier()
    subs.sync(stores=stores, registry=registry, deidentify=deid)
    found = subs.search("Ada", stores=stores, deidentify=deid)
    assert found and all(r["context"] == "work" for r in found)
    assert deid.batches[-1] == (["Ada"], False)  # the query learns nothing


def test_the_config_names_the_de_identifier(config_file, monkeypatch, tmp_path):
    module = tmp_path / "example_deid.py"
    module.write_text(
        "seen = []\n"
        "def run(texts, *, project, learn=True):\n"
        "    seen.append(project)\n"
        "    return [t.upper() for t in texts]\n"
    )
    monkeypatch.syspath_prepend(str(tmp_path))
    config_file('deidentify = "example_deid:run"\ndeidentify_project = "mail"\n')
    deid = subs.configured_deidentify()
    assert deid(["ada"]) == ["ADA"]
    import example_deid

    assert example_deid.seen == ["mail"]
    config_file('deidentify = "example_deid:missing"\n')
    with pytest.raises(CorrespondError, match="nothing is synced"):
        subs.configured_deidentify()


# ---------------------------------------------- by position: a thread, a time window


def _threaded(stores):
    """A synced subscription 'demo' whose copy also holds a thread (t1 <- t2 <- t3, and a reply to t1 by thread_root) and a lookalike id in another conversation."""
    from correspond.testing import _EPOCH

    registry = {"fake": demo_channel()}
    subs.subscribe("fake:example/demo", name="demo", stores=stores, registry=registry)
    _sync(stores, registry)

    def put(conversation, message_id, minutes, **fields):
        message = dataclasses.replace(
            demo_message(
                conversation=conversation,
                message_id=message_id,
                sent_at=_EPOCH + timedelta(minutes=minutes),
                text=f"text {message_id}",
            ),
            **fields,
        )
        stores["copies"][
            f"demo/{subs.message_key(message.conversation.encoded, message.id)}"
        ] = message.to_dict()

    put("fake:example/demo", "t1", 100)
    put("fake:example/demo", "t2", 101, reply_to="t1")
    put("fake:example/demo", "t3", 102, reply_to="t2")
    put("fake:example/demo", "t4", 103, thread_root="t1")
    put("fake:example/demo", "lone", 104)
    put("fake:example/other", "t1", 100)  # same id, another conversation
    return stores


def test_a_thread_is_read_from_the_copy_by_root_and_reply_chain(stores):
    _threaded(stores)
    for start in ("t1", "t2", "t3", "t4"):
        found = subs.thread(
            "demo", start, conversation="fake:example/demo", stores=stores
        )
        assert [m["id"] for m in found] == ["t1", "t2", "t3", "t4"], start
    assert [m["id"] for m in subs.thread("demo", "lone", stores=stores)] == ["lone"]
    assert found[0]["subscription"] == "demo"


def test_a_thread_names_what_is_ambiguous_or_missing(stores):
    _threaded(stores)
    with pytest.raises(CorrespondError, match="several conversations"):
        subs.thread("demo", "t1", stores=stores)
    with pytest.raises(CorrespondError, match="holds no message"):
        subs.thread("demo", "nope", stores=stores)


def test_a_reply_whose_parent_was_never_copied_still_groups_by_that_parent(stores):
    _threaded(stores)
    from correspond.testing import _EPOCH

    for i, mid in enumerate(("r1", "r2")):
        message = dataclasses.replace(
            demo_message(message_id=mid, sent_at=_EPOCH + timedelta(minutes=200 + i)),
            reply_to="gone",
        )
        stores["copies"][
            f"demo/{subs.message_key(message.conversation.encoded, mid)}"
        ] = message.to_dict()
    assert [m["id"] for m in subs.thread("demo", "r1", stores=stores)] == ["r1", "r2"]


def test_a_window_is_the_copied_messages_around_a_time(stores):
    from correspond.testing import _EPOCH

    _threaded(stores)
    around = (_EPOCH + timedelta(minutes=102)).isoformat()
    in_demo = subs.window(
        "demo", around, minutes=1, conversation="fake:example/demo", stores=stores
    )
    assert [m["id"] for m in in_demo] == ["t2", "t3", "t4"]
    assert [m["id"] for m in subs.window("demo", around, minutes=0, stores=stores)] == [
        "t3"
    ]
    assert len(subs.window("demo", around, minutes=1, stores=stores)) == 3
    assert (
        subs.window("demo", (_EPOCH + timedelta(days=9)).isoformat(), stores=stores) == []
    )
    with pytest.raises(CorrespondError):
        subs.window("demo", "not a time", stores=stores)
    with pytest.raises(CorrespondError):
        subs.window("demo", around, minutes=-1, stores=stores)


def test_thread_and_window_are_tools_that_contact_nobody(tmp_path):
    from correspond.testing import _EPOCH

    registry = {"fake": demo_channel()}
    stores = subs.default_stores(data_dir=tmp_path)
    subs.subscribe("fake:example/demo", name="demo", stores=stores, registry=registry)
    _sync(stores, registry)
    assert tools.SIDE_EFFECTS["thread"] == tools.SIDE_EFFECTS["window"] == "read"
    result = tools.thread("demo", "m1", data_dir=str(tmp_path))
    assert result["ok"] and [m["id"] for m in result["messages"]] == ["m1", "m2"]
    around = (_EPOCH + timedelta(minutes=2)).isoformat()
    assert tools.window("demo", around, minutes=10, data_dir=str(tmp_path))["count"] == 2
    missing = tools.thread("demo", "zzz", data_dir=str(tmp_path))
    assert not missing["ok"]


def _put(stores, conversation, message_id, minutes, *, kind=None, native=None, **fields):
    from correspond.testing import _EPOCH

    message = dataclasses.replace(
        demo_message(
            conversation=conversation,
            message_id=message_id,
            sent_at=_EPOCH + timedelta(minutes=minutes),
        ),
        **fields,
    )
    record = message.to_dict()
    if kind:
        record["conversation"] = {**record["conversation"], "kind": kind}
    if native:
        record["native"] = {**record.get("native", {}), **native}
    stores["copies"][
        f"demo/{subs.message_key(message.conversation.encoded, message_id)}"
    ] = record


def _demo_stores(stores):
    registry = {"fake": demo_channel()}
    subs.subscribe("fake:example/demo", name="demo", stores=stores, registry=registry)
    _sync(stores, registry)
    return stores


def test_a_github_style_issue_is_one_thread_whatever_its_replies_say(stores):
    _demo_stores(stores)
    for i, mid in enumerate(("issue-9", "issuecomment-1", "issuecomment-2")):
        _put(stores, "fake:example/9", mid, 300 + i, kind="issue")
    _put(stores, "fake:example/10", "issue-10", 300, kind="issue")
    found = subs.thread("demo", "issuecomment-2", stores=stores)
    assert [m["id"] for m in found] == ["issue-9", "issuecomment-1", "issuecomment-2"]


def test_a_cycle_of_replies_is_one_thread_from_either_end(stores):
    _demo_stores(stores)
    _put(stores, "fake:example/demo", "a", 300, reply_to="b")
    _put(stores, "fake:example/demo", "b", 301, reply_to="a")
    _put(stores, "fake:example/demo", "c", 302, reply_to="b")
    for start in ("a", "b", "c"):
        assert [m["id"] for m in subs.thread("demo", start, stores=stores)] == [
            "a",
            "b",
            "c",
        ]


def test_a_reply_chain_that_reaches_a_thread_root_joins_it(stores):
    _demo_stores(stores)
    _put(stores, "fake:example/demo", "p", 300)
    _put(stores, "fake:example/demo", "q", 301, thread_root="p")
    _put(stores, "fake:example/demo", "r", 302, reply_to="q")
    assert [m["id"] for m in subs.thread("demo", "r", stores=stores)] == ["p", "q", "r"]


def test_deleted_messages_are_left_out_unless_asked_for(stores):
    from correspond.testing import _EPOCH

    _demo_stores(stores)
    _put(stores, "fake:example/demo", "x1", 300)
    _put(stores, "fake:example/demo", "x2", 301, reply_to="x1", native={"deleted": True})
    around = (_EPOCH + timedelta(minutes=300)).isoformat()
    assert [m["id"] for m in subs.thread("demo", "x1", stores=stores)] == ["x1"]
    assert [
        m["id"] for m in subs.thread("demo", "x1", include_deleted=True, stores=stores)
    ] == ["x1", "x2"]
    assert [m["id"] for m in subs.window("demo", around, minutes=5, stores=stores)] == [
        "x1"
    ]
    assert (
        len(subs.window("demo", around, minutes=5, include_deleted=True, stores=stores))
        == 2
    )


def test_a_window_takes_a_naive_datetime_and_survives_a_corrupt_record_and_a_huge_reach(
    stores,
):
    from correspond.testing import _EPOCH

    _demo_stores(stores)
    _put(stores, "fake:example/demo", "ok", 300)
    stores["copies"][f"demo/{subs.message_key('fake:example/demo', 'bad')}"] = {
        **stores["copies"][f"demo/{subs.message_key('fake:example/demo', 'ok')}"],
        "id": "bad",
        "sent_at": "yesterday-ish",
    }
    naive = (_EPOCH + timedelta(minutes=300)).replace(tzinfo=None)
    assert [m["id"] for m in subs.window("demo", naive, minutes=1, stores=stores)] == [
        "ok"
    ]
    with pytest.raises(CorrespondError):
        subs.window("demo", naive, minutes=1e12, stores=stores)
    result = tools.window("demo", naive.isoformat(), minutes=10**9)
    assert not result["ok"] and "minutes" in result["error"]


class RereadAll(FakeChannel):
    """Reads everything every time, as a cursor read back a day does."""

    def read(self, ref, *, since=None, limit=None):
        return super().read(ref, since=None, limit=limit)


def test_deleted_marks_a_stored_copy_and_revoked_never_stores_one(stores):
    """#167: ``native`` ``deleted`` on a message already copied is a deletion, as ``revoked``
    is; ``revoked`` on a message never copied stores nothing."""
    channel = RereadAll("fake", conversations=demo_channel().conversations)
    registry = {"fake": channel}
    subs.subscribe("fake:example/demo", name="demo", stores=stores, registry=registry)
    _sync(stores, registry)
    thread = channel.conversations["example/demo"]
    thread[0] = dataclasses.replace(thread[0], text="", native={"deleted": True})
    gone = _post(channel, "", "m9", minutes=40)
    thread[-1] = dataclasses.replace(gone, native={"revoked": True})
    (result,) = _sync(stores, registry)
    assert result.deleted == 1 and result.new == 0
    first = stores["copies"][f"demo/{subs.message_key('fake:example/demo', 'm1')}"]
    assert (
        first["text"] == "The export drops the last row." and first["native"]["deleted"]
    )
    assert f"demo/{subs.message_key('fake:example/demo', 'm9')}" not in stores["copies"]


def test_a_reread_without_its_edit_time_keeps_the_one_its_copy_had(stores):
    channel = RereadAll("fake", conversations=demo_channel().conversations)
    registry = {"fake": channel}
    subs.subscribe("fake:example/demo", name="demo", stores=stores, registry=registry)
    thread = channel.conversations["example/demo"]
    edited = thread[0].sent_at + timedelta(hours=1)
    thread[0] = dataclasses.replace(thread[0], text="edited", edited_at=edited)
    _sync(stores, registry)
    thread[0] = dataclasses.replace(thread[0], edited_at=None)  # read back as created
    (result,) = _sync(stores, registry)
    key = f"demo/{subs.message_key('fake:example/demo', 'm1')}"
    assert result.changed == 0 and stores["copies"][key]["edited_at"]
    thread[0] = dataclasses.replace(thread[0], text="edited again")  # new words: no time
    _sync(stores, registry)
    assert stores["copies"][key]["edited_at"] is None


@pytest.mark.parametrize("deleted_first", [False, True])
def test_a_message_and_its_deletion_in_one_read_keep_the_words_marked_deleted(
    stores, deleted_first
):
    """#167 review: ``native`` ``deleted`` on a message whose created twin is in the same
    read is a deletion, in either order, never an empty placeholder over the words."""
    channel = RereadAll("fake", conversations=demo_channel().conversations)
    registry = {"fake": channel}
    subs.subscribe("fake:example/demo", name="demo", stores=stores, registry=registry)
    thread = channel.conversations["example/demo"]
    created = demo_message(
        conversation="fake:example/demo",
        text="the words",
        message_id="m7",
        sent_at=thread[0].sent_at + timedelta(minutes=30),
    )
    gone = dataclasses.replace(created, text="", native={"deleted": True})
    thread.extend([gone, created] if deleted_first else [created, gone])
    (result,) = _sync(stores, registry)
    copy = stores["copies"][f"demo/{subs.message_key('fake:example/demo', 'm7')}"]
    assert (copy["text"], copy["native"].get("deleted"), result.deleted) == (
        "the words",
        True,
        1,
    )


def test_a_reread_keeps_its_edit_time_when_the_copy_is_deidentified(stores):
    channel = RereadAll("fake", conversations=demo_channel().conversations)
    registry = {"fake": channel}
    subs.subscribe("fake:example/demo", name="demo", stores=stores, registry=registry)
    thread = channel.conversations["example/demo"]
    edited = thread[0].sent_at + timedelta(hours=1)
    thread[0] = dataclasses.replace(thread[0], text="Ada edited it", edited_at=edited)
    deid = FakeDeidentifier()
    _sync(stores, registry, deidentify=deid)
    key = f"demo/{subs.message_key('fake:example/demo', 'm1')}"
    assert stores["copies"][key]["text"] != "Ada edited it"  # de-identified
    thread[0] = dataclasses.replace(thread[0], edited_at=None)  # read back as created
    (result,) = _sync(stores, registry, deidentify=deid)
    assert result.changed == 0 and stores["copies"][key]["edited_at"]
    _assert_settled(stores, registry, deid, key)


def _assert_settled(stores, registry, deid, key):
    """Once restored, a copy is left alone: later syncs neither de-identify it again nor queue or rewrite it (#178)."""
    subs.set_rule("settled", "Everything.", stores=stores)  # so a re-queue would show
    copy = dict(stores["copies"][key])
    deid.batches.clear()
    for _ in range(3):
        (result,) = _sync(stores, registry, deidentify=deid)
        assert (result.changed, result.queued) == (0, 0)
    assert deid.batches == [] and stores["copies"][key] == copy


def test_a_reread_that_changes_only_native_keeps_the_edit_time_of_a_deidentified_copy(
    stores,
):
    channel = RereadAll("fake", conversations=demo_channel().conversations)
    registry = {"fake": channel}
    subs.subscribe("fake:example/demo", name="demo", stores=stores, registry=registry)
    thread = channel.conversations["example/demo"]
    edited = thread[0].sent_at + timedelta(hours=1)
    thread[0] = dataclasses.replace(thread[0], text="Ada edited it", edited_at=edited)
    deid = FakeDeidentifier()
    _sync(stores, registry, deidentify=deid)
    key = f"demo/{subs.message_key('fake:example/demo', 'm1')}"
    kept = stores["copies"][key]["edited_at"]
    assert kept
    # read back as created, and a label moved: the digest of the whole record differs
    thread[0] = dataclasses.replace(thread[0], edited_at=None, native={"labels": ["new"]})
    (result,) = _sync(stores, registry, deidentify=deid)
    copy = stores["copies"][key]
    assert result.changed == 0 and copy["edited_at"] == kept
    assert copy["native"] == {"labels": ["new"]}  # the new native fields are stored
    _assert_settled(stores, registry, deid, key)


class VaryingDeidentifier(FakeDeidentifier):
    """Stable surrogates until ``vary`` is set, then new ones on every call, as a model-based de-identifier's may be: running it again rewrites the copy."""

    vary, calls = False, 0

    def __call__(self, texts, *, learn=True):
        super().__call__(texts, learn=learn)
        self.calls += 1
        name = f"##VARY_{self.calls}##" if self.vary else "##NAME_1##"
        return [t.replace("Ada", name) for t in texts]


def test_a_restored_copy_is_not_rewritten_or_queued_again_when_surrogates_vary(stores):
    channel = RereadAll("fake", conversations=demo_channel().conversations)
    registry = {"fake": channel}
    subs.subscribe("fake:example/demo", name="demo", stores=stores, registry=registry)
    subs.set_rule("all", "Everything.", stores=stores)
    thread = channel.conversations["example/demo"]
    edited = thread[0].sent_at + timedelta(hours=1)
    thread[0] = dataclasses.replace(thread[0], text="Ada edited it", edited_at=edited)
    deid = VaryingDeidentifier()
    _sync(stores, registry, deidentify=deid)
    key = f"demo/{subs.message_key('fake:example/demo', 'm1')}"
    # read back as created with a label moved: restored, its edit time kept
    thread[0] = dataclasses.replace(thread[0], edited_at=None, native={"labels": ["new"]})
    (result,) = _sync(stores, registry, deidentify=deid)
    assert result.changed == 0 and stores["copies"][key]["edited_at"]
    # were it de-identified again, new surrogates would rewrite it and queue it again
    deid.vary = True
    _assert_settled(stores, registry, deid, key)


def test_a_restored_copy_stored_with_the_old_wrong_digest_heals_after_one_sync(stores):
    channel = RereadAll("fake", conversations=demo_channel().conversations)
    registry = {"fake": channel}
    subs.subscribe("fake:example/demo", name="demo", stores=stores, registry=registry)
    subs.set_rule("all", "Everything.", stores=stores)
    thread = channel.conversations["example/demo"]
    edited = thread[0].sent_at + timedelta(hours=1)
    thread[0] = dataclasses.replace(thread[0], text="Ada edited it", edited_at=edited)
    deid = FakeDeidentifier()
    _sync(stores, registry, deidentify=deid)
    key = f"demo/{subs.message_key('fake:example/demo', 'm1')}"
    # a copy restored by a version before #178: a label moved, its digest one no re-read matches
    thread[0] = dataclasses.replace(thread[0], edited_at=None, native={"labels": ["new"]})
    _sync(stores, registry, deidentify=deid)
    stores["copies"][key] = {
        **stores["copies"][key],
        "digest": "made-by-an-older-version",
    }
    (result,) = _sync(stores, registry, deidentify=deid)
    healed = stores["copies"][key]
    assert (result.changed, result.queued) == (0, 0)
    assert healed["digest"] != "made-by-an-older-version" and healed["edited_at"]
    _assert_settled(stores, registry, deid, key)


def test_the_first_reread_after_deidentification_is_switched_on_keeps_the_edit_time(
    stores,
):
    channel = RereadAll("fake", conversations=demo_channel().conversations)
    registry = {"fake": channel}
    subs.subscribe("fake:example/demo", name="demo", stores=stores, registry=registry)
    thread = channel.conversations["example/demo"]
    edited = thread[0].sent_at + timedelta(hours=1)
    # words the de-identifier leaves alone, so the copy's content is the same before and after
    thread[0] = dataclasses.replace(
        thread[0], text="nothing private here", edited_at=edited
    )
    _sync(
        stores, registry
    )  # no de-identifier: the stored digest was made with the empty tag
    key = f"demo/{subs.message_key('fake:example/demo', 'm1')}"
    kept = stores["copies"][key]["edited_at"]
    assert kept
    thread[0] = dataclasses.replace(thread[0], edited_at=None)  # read back as created
    deid = FakeDeidentifier()
    (result,) = _sync(stores, registry, deidentify=deid)
    assert result.changed == 0 and stores["copies"][key]["edited_at"] == kept
    _assert_settled(stores, registry, deid, key)


def test_new_words_still_drop_the_edit_time_of_a_deidentified_copy(stores):
    channel = RereadAll("fake", conversations=demo_channel().conversations)
    registry = {"fake": channel}
    subs.subscribe("fake:example/demo", name="demo", stores=stores, registry=registry)
    thread = channel.conversations["example/demo"]
    edited = thread[0].sent_at + timedelta(hours=1)
    thread[0] = dataclasses.replace(thread[0], text="Ada edited it", edited_at=edited)
    deid = FakeDeidentifier()
    _sync(stores, registry, deidentify=deid)
    thread[0] = dataclasses.replace(thread[0], text="Ada edited it again", edited_at=None)
    (result,) = _sync(stores, registry, deidentify=deid)
    key = f"demo/{subs.message_key('fake:example/demo', 'm1')}"
    assert result.changed == 1 and stores["copies"][key]["edited_at"] is None


def _one_message(native, **fields):
    """A channel whose one conversation holds one message with this ``native``."""
    channel = demo_channel()
    thread = channel.conversations["example/demo"]
    thread[:] = [dataclasses.replace(thread[0], native=native, **fields)]
    return {"fake": channel}


def _stored(stores):
    return [*stores["copies"].values(), *stores["queue"].values()]


def test_a_deidentified_email_is_kept_without_its_html_part(stores):
    native = {
        "subject": "Hi Ada",
        "html": "<p>Hi A<b>d</b>a</p>",
        "to": ["x@example.org"],
    }
    registry = _one_message(native, text="Hi Ada")
    subs.subscribe("fake:example/demo", name="demo", stores=stores, registry=registry)
    subs.set_rule("all", "Everything.", stores=stores)
    deid = FakeDeidentifier()
    _sync(stores, registry, deidentify=deid)
    copy, item = _stored(stores)
    for record in (copy, item["message"]):
        assert record["native"] == {"subject": "Hi ##NAME_1##", "to": ["x@example.org"]}
        assert record["text"] == "Hi ##NAME_1##"
    (again,) = _sync(stores, registry, deidentify=deid)
    assert (again.changed, again.queued) == (0, 0) and len(deid.batches) == 1


@pytest.mark.parametrize("text", ["", "  \n", "\u200b\u200c "])
def test_the_words_of_the_html_form_are_the_text_when_there_is_no_other(stores, text):
    native = {"html": "<style>p {}</style><p>The meeting moved, says Ada</p>"}
    registry = _one_message(native, text=text)
    subs.subscribe("fake:example/demo", name="demo", stores=stores, registry=registry)
    subs.set_rule("all", "Everything.", stores=stores)
    deid = FakeDeidentifier()
    _sync(stores, registry, deidentify=deid)
    copy, item = _stored(stores)
    for record in (copy, item["message"]):
        assert record["text"] == "The meeting moved, says ##NAME_1##"
        assert "html" not in record["native"]
    (again,) = _sync(stores, registry, deidentify=deid)
    assert (again.changed, again.queued) == (0, 0)


@pytest.mark.parametrize(
    "html",
    [
        "<html><head><style>p{}</style><body><p>The meeting moved</p></body></html>",
        "<p>The meeting moved</p><![foo[x]]>",
        "<style>The meeting moved",
        "<p>The meeting moved &#" + "9" * 5000 + ";</p>",
    ],
    ids=["an open style", "a marked section", "only an open style", "a long number"],
)
@pytest.mark.parametrize("parser_fails", [False, True])
def test_no_html_form_stops_a_sync_or_loses_its_words(
    stores, monkeypatch, html, parser_fails
):
    from correspond import markup

    def fail(html):
        raise AssertionError("unknown status keyword")

    if parser_fails:  # as Python 3.11 to 3.13 do on some of these
        monkeypatch.setattr(markup, "html_words", fail)
    registry = _one_message({"html": html}, text="")
    subs.subscribe("fake:example/demo", name="demo", stores=stores, registry=registry)
    (result,) = _sync(stores, registry, deidentify=FakeDeidentifier())
    assert result.ok and "The meeting moved" in _stored(stores)[0]["text"]


def test_a_blank_email_stored_before_is_not_queued_again(stores):
    native = {"html": "<p>Hi Ada</p>", "labels": ["new"]}
    registry = _one_message(native, text="")
    subs.subscribe("fake:example/demo", name="demo", stores=stores, registry=registry)
    subs.set_rule("all", "Everything.", stores=stores)
    deid = FakeDeidentifier()
    _sync(stores, registry, deidentify=deid)
    (key,) = stores["copies"]
    old = {**stores["copies"][key], "text": "", "native": native}
    stores["copies"][key] = old  # as an earlier release stored it
    for item in list(stores["queue"]):
        del stores["queue"][item]
    registry = _one_message({**native, "labels": []}, text="")
    (again,) = _sync(stores, registry, deidentify=deid)
    assert (again.changed, again.queued) == (0, 0)
    assert stores["copies"][key]["text"] == "Hi ##NAME_1##"
    registry = _one_message({"html": "<p>Bye Ada</p>"}, text="")
    (edited,) = _sync(stores, registry, deidentify=deid)
    assert (edited.changed, edited.queued) == (1, 1)


def test_the_path_of_a_deidentified_drive_file_is_text(stores):
    native = {
        "path": "HR/Ada/cv.pdf",
        "path_parts": ["HR", "Ada", "cv.pdf"],
        "version": "1",
    }
    registry = _one_message(native, text="HR/Ada/cv.pdf")
    subs.subscribe("fake:example/demo", name="demo", stores=stores, registry=registry)
    subs.set_rule("all", "Everything.", stores=stores)
    _sync(stores, registry, deidentify=FakeDeidentifier())
    assert len(_stored(stores)) == 2 and "Ada" not in json.dumps(
        [r.get("message", r)["native"] for r in _stored(stores)]
    )
    (copy,) = stores["copies"].values()
    assert copy["native"]["path"] == copy["text"] == "HR/##NAME_1##/cv.pdf"
    assert copy["native"]["path_parts"] == ["HR", "##NAME_1##", "cv.pdf"]


def test_a_path_that_is_not_a_drive_files_is_left_as_it_is(stores):
    registry = _one_message({"path": "docs/Ada.md", "line": 3})
    subs.subscribe("fake:example/demo", name="demo", stores=stores, registry=registry)
    _sync(stores, registry, deidentify=FakeDeidentifier())
    (copy,) = stores["copies"].values()
    assert copy["native"] == {"path": "docs/Ada.md", "line": 3}


def test_without_a_deidentifier_every_native_field_is_kept(stores):
    native = {"html": "<p>Hi Ada</p>", "path": "HR/Ada", "path_parts": ["HR", "Ada"]}
    registry = _one_message(native)
    subs.subscribe("fake:example/demo", name="demo", stores=stores, registry=registry)
    _sync(stores, registry)
    (copy,) = stores["copies"].values()
    assert copy["native"] == native


def test_a_copy_stored_before_keeps_the_fields_it_was_stored_with(stores):
    native = {"path": "HR/Ada", "path_parts": ["HR", "Ada"]}
    registry = _one_message(native, text="HR/Ada")
    subs.subscribe("fake:example/demo", name="demo", stores=stores, registry=registry)
    deid = FakeDeidentifier()
    _sync(stores, registry, deidentify=deid)
    (key,) = stores["copies"]
    before = {**stores["copies"][key], "native": {**native, "html": "<p>x</p>"}}
    stores["copies"][key] = before  # as an earlier release stored it
    (again,) = _sync(stores, registry, deidentify=deid)
    assert again.changed == 0 and stores["copies"][key] == before


@pytest.mark.parametrize("deid", [None, FakeDeidentifier()])
def test_new_words_beside_the_same_html_form_are_a_change(stores, deid):
    native = {"html": "<p>Hi</p>"}
    registry = _one_message(native, text="")
    subs.subscribe("fake:example/demo", name="demo", stores=stores, registry=registry)
    _sync(stores, registry, deidentify=deid)
    (key,) = stores["copies"]
    stores["copies"][key] = {**stores["copies"][key], "text": "", "native": native}
    (result,) = _sync(stores, _one_message(native, text="Cancelled"), deidentify=deid)
    assert result.changed == 1


def test_an_html_email_is_kept_as_its_words_when_deidentified(stores):
    html = "<style>p{}</style><p>Hi A<b>d</b>a</p>"
    registry = _one_message({}, text="Hi Ada", body=html, body_format="html")
    subs.subscribe("fake:example/demo", name="demo", stores=stores, registry=registry)
    subs.set_rule("all", "Everything.", stores=stores)
    deid = FakeDeidentifier()
    _sync(stores, registry, deidentify=deid)
    copy, item = _stored(stores)
    for record in (copy, item["message"]):
        assert record["text"] == record["body"] == "Hi ##NAME_1##"
        assert record["body_format"] == "plain"
    (again,) = _sync(stores, registry, deidentify=deid)
    assert (again.changed, again.queued) == (0, 0)


def test_an_html_email_is_kept_as_it_is_without_a_deidentifier(stores):
    html = "<p>Hi Ada</p>"
    registry = _one_message({}, text="Hi Ada", body=html, body_format="html")
    subs.subscribe("fake:example/demo", name="demo", stores=stores, registry=registry)
    _sync(stores, registry)
    (copy,) = stores["copies"].values()
    assert (copy["body"], copy["body_format"]) == (html, "html")
    _sync(stores, registry, deidentify=FakeDeidentifier())  # switched on: rewritten
    (copy,) = stores["copies"].values()
    assert (copy["body"], copy["body_format"]) == ("Hi ##NAME_1##", "plain")


def test_an_html_email_stored_before_with_its_markup_is_not_queued_again(stores):
    def registry(words, labels):
        return _one_message(
            {"labels": labels}, text=words, body=f"<p>{words}</p>", body_format="html"
        )

    subs.subscribe(
        "fake:example/demo", name="demo", stores=stores, registry=registry("Hi Ada", [])
    )
    subs.set_rule("all", "Everything.", stores=stores)
    deid = FakeDeidentifier()
    _sync(stores, registry("Hi Ada", []), deidentify=deid)
    (key,) = stores["copies"]
    old = {"body": "<p>Hi ##NAME_1##</p>", "body_format": "html"}
    stores["copies"][key] = {**stores["copies"][key], **old}  # as an earlier release
    (again,) = _sync(stores, registry("Hi Ada", ["new"]), deidentify=deid)
    assert (again.changed, again.queued) == (0, 0)
    assert stores["copies"][key]["body"] == "Hi ##NAME_1##"
    stores["copies"][key] = {**stores["copies"][key], **old}
    (edited,) = _sync(stores, registry("Bye Ada", []), deidentify=deid)
    assert edited.changed == 1


def test_an_edit_that_turns_the_html_body_into_other_plain_words_is_queued(stores):
    first = _one_message({}, text="Hello", body="<p>Hello</p>", body_format="html")
    then = _one_message({}, text="Hello", body="Hello and goodbye", body_format="plain")
    subs.subscribe("fake:example/demo", name="demo", stores=stores, registry=first)
    subs.set_rule("all", "Everything.", stores=stores)
    _sync(stores, first)
    (edited,) = _sync(stores, then)
    assert (edited.changed, edited.queued) == (1, 1), "no de-identifier wrote the copy"


def test_a_name_that_a_tag_split_in_an_earlier_copy_is_not_queued_again(stores):
    def registry(labels):
        body = "<p>Hi A<b>d</b>a</p>"
        return _one_message({"labels": labels}, text="Hi Ada", body=body, body_format="html")

    subs.subscribe("fake:example/demo", name="demo", stores=stores, registry=registry([]))
    subs.set_rule("all", "Everything.", stores=stores)
    deid = FakeDeidentifier()
    _sync(stores, registry([]), deidentify=deid)
    (key,) = stores["copies"]
    old = {"body": "<p>Hi A<b>d</b>a</p>", "body_format": "html"}
    stores["copies"][key] = {**stores["copies"][key], **old}  # as an earlier release
    (again,) = _sync(stores, registry(["new"]), deidentify=deid)
    assert (again.changed, again.queued) == (0, 0)
    assert stores["copies"][key]["body"] == "Hi ##NAME_1##"


@pytest.mark.parametrize("words", ["Hi <b>all</b>", '<img src="logo.png">'], ids=["words", "an image"])
def test_switching_the_deidentifier_off_queues_no_html_email_again(stores, words):
    def registry(labels=(), body=f"<p>{words}</p>", text="" if "img" in words else "Hi all"):
        return _one_message({"labels": list(labels)}, text=text, body=body, body_format="html")

    subs.subscribe("fake:example/demo", name="demo", stores=stores, registry=registry())
    subs.set_rule("all", "Everything.", stores=stores)
    _sync(stores, registry(), deidentify=FakeDeidentifier())
    (off,) = _sync(stores, registry(["new"]))
    assert (off.changed, off.queued) == (0, 0)
    (copy,) = stores["copies"].values()
    assert (copy["body"], copy["body_format"]) == (f"<p>{words}</p>", "html")
    (relabelled,) = _sync(stores, registry(["newer"]))
    assert (relabelled.changed, relabelled.queued) == (0, 0)
    _sync(stores, registry(), deidentify=FakeDeidentifier())
    (edited,) = _sync(stores, registry(body=f"<p>{words} and more</p>"))
    assert edited.changed == 1, "its body alone changed"
    (edited,) = _sync(stores, registry(body="<p>Bye</p>", text="Bye"))
    assert edited.changed == 1


@pytest.mark.parametrize(
    "html",
    [
        "<style>p { color: red }</style>",
        "<!-- a note --><p></p>",
        '<img src="https://example.org/logo.png">',
    ],
    ids=["a style", "a comment", "an image"],
)
def test_an_html_form_without_words_gives_no_text(stores, html):
    registry = _one_message({"html": html}, text="")
    subs.subscribe("fake:example/demo", name="demo", stores=stores, registry=registry)
    _sync(stores, registry, deidentify=FakeDeidentifier())
    (copy,) = stores["copies"].values()
    assert copy["text"] == "" and "html" not in copy["native"]


@pytest.mark.parametrize(
    "text",
    ["\u034f", "\ufffc", "\u034f \u200c\u034f", "\u0301\ufe0f", "\u3164\u2800"],
    ids=["a joiner", "an object", "joiners", "marks", "fillers"],
)
def test_a_plain_form_nobody_can_see_is_blank(stores, text):
    registry = _one_message({"html": "<p>The meeting moved</p>"}, text=text)
    subs.subscribe("fake:example/demo", name="demo", stores=stores, registry=registry)
    _sync(stores, registry, deidentify=FakeDeidentifier())
    assert _stored(stores)[0]["text"] == "The meeting moved"


@pytest.mark.parametrize("text", ["e\u0301", "\u2764\ufe0f", "\u0928\u093f", "."])
def test_a_plain_form_with_one_visible_character_is_the_text(stores, text):
    registry = _one_message({"html": "<p>The meeting moved</p>"}, text=text)
    subs.subscribe("fake:example/demo", name="demo", stores=stores, registry=registry)
    _sync(stores, registry, deidentify=FakeDeidentifier())
    assert _stored(stores)[0]["text"] == text


# ---------------------------------------------- copies de-identified by an older version

DRIVE = {"google_native": False, "path": "HR/Ada/cv.pdf", "path_parts": ["HR", "Ada", "cv.pdf"], "version": "1"}
HTML = {"html": "<p>Hi <b>A</b>da</p>"}


def _as_older(record, native, text):
    """``record`` as a version up to 0.0.123 stored it: its text de-identified, ``native`` as it came."""
    message = record.get("message", record)
    message.update(text=text.replace("Ada", "##NAME_1##"), native=dict(native))
    return record


def _older(stores, native, text, *, name="demo"):
    """A subscription whose copy and work item an older version wrote, and what a sync stores today."""
    registry = _one_message(native, text=text)
    subs.subscribe("fake:example/demo", name=name, stores=stores, registry=registry)
    subs.set_rule("all", "Everything.", stores=stores)
    _sync(stores, registry, deidentify=FakeDeidentifier())
    today = json.loads(json.dumps(_stored(stores)))
    for store in (stores["copies"], stores["queue"]):
        for key in store:
            store[key] = _as_older(json.loads(json.dumps(store[key])), native, text)
    return registry, today


@pytest.mark.parametrize(
    ("native", "text", "field"),
    [(DRIVE, "HR/Ada/cv.pdf", "path"), (HTML, "", "html"), (HTML, "Hi Ada", "html")],
)
def test_older_copies_are_rewritten_as_a_sync_stores_them_today(stores, native, text, field):
    registry, today = _older(stores, native, text)
    before = json.dumps(_stored(stores))
    assert "Ada" in before or "<b>A</b>da" in before
    dry = subs.rewrite_copies(stores=stores)
    assert dry == {"written": False, "copies": 1, "work_items": 1, "fields": {field: 2}, "html_bodies": 0, "unreadable": []}
    assert json.dumps(_stored(stores)) == before, "a dry run writes nothing"

    done = subs.rewrite_copies(write=True, stores=stores, deidentify=FakeDeidentifier())
    assert done == {**dry, "written": True}
    assert _stored(stores) == today and "Ada" not in json.dumps(_stored(stores))
    again = subs.rewrite_copies(write=True, stores=stores, deidentify=(deid := FakeDeidentifier()))
    assert (again["copies"], again["work_items"], deid.batches) == (0, 0, [])
    (synced,) = _sync(stores, registry, deidentify=FakeDeidentifier())
    assert (synced.new, synced.changed, synced.queued) == (0, 0, 0)


def test_only_what_came_as_it_was_is_given_to_the_deidentifier(stores):
    """A second pass over surrogates would garble them, and an original is a sync's to rewrite."""
    _older(stores, {**DRIVE, **HTML, "title": "##NAME_1##"}, "HR/Ada/cv.pdf")
    (key,) = stores["copies"]
    copy = stores["copies"][key]
    stores["copies"]["demo/original"] = {**copy, "deidentified_by": ""}
    stores["copies"]["demo/plain-path"] = {**copy, "native": {"path": "docs/Ada.md"}}
    stores["copies"]["demo/other"] = {**copy, "native": None}
    # a plugin's own path, whose text is something else, as today's sync stores it
    plugin = {"path": "HR/##NAME_1##.md", "path_parts": ["HR", "##NAME_1##.md"]}
    stores["copies"]["demo/plugin"] = {**copy, "native": plugin}
    odd = {**DRIVE, "path_parts": ["HR", "##NAME_1##", "cv.pdf"]}  # its parts are done
    stores["copies"]["demo/parts-done"] = {**copy, "native": odd}
    untouched = {k: json.dumps(v) for k, v in stores["copies"].items() if k != key}
    subs.rewrite_copies(write=True, stores=stores, deidentify=(deid := FakeDeidentifier()))
    assert deid.batches == [(["HR", "Ada", "cv.pdf"], True)] * 2  # the copy, the work item
    assert {k: json.dumps(v) for k, v in stores["copies"].items() if k != key} == untouched
    assert stores["copies"][key]["author"] == copy["author"]


def test_a_rewrite_that_fails_leaves_its_batch_as_it_was_and_goes_on_from_there(stores, monkeypatch):
    monkeypatch.setattr(subs, "REWRITE_BATCH", 1)
    _older(stores, DRIVE, "HR/Ada/cv.pdf")
    (key,) = stores["copies"]
    stores["copies"]["demo/second"] = json.loads(json.dumps(stores["copies"][key]))
    second = json.dumps(stores["copies"]["demo/second"])
    deid = FakeDeidentifier()

    def stops(texts, *, learn=True):
        if deid.batches:
            raise RuntimeError("the service is down")
        return deid(texts, learn=learn)

    with pytest.raises(CorrespondError, match="RuntimeError: the service is down.*1 records are"):
        subs.rewrite_copies(write=True, stores=stores, deidentify=stops)
    assert json.dumps(stores["copies"]["demo/second"]) == second
    assert subs.rewrite_copies(stores=stores)["copies"] == 1
    subs.rewrite_copies(write=True, stores=stores, deidentify=FakeDeidentifier())
    assert "Ada" not in json.dumps(_stored(stores))


def test_a_rewrite_brings_back_nothing_that_was_settled_or_removed_meanwhile(stores):
    _older(stores, DRIVE, "HR/Ada/cv.pdf")
    (item,) = stores["queue"]
    stores["queue"]["all/demo/again"] = json.loads(json.dumps(stores["queue"][item]))
    deid, new = FakeDeidentifier(), "2030-01-01T00:00:00Z"

    def meanwhile(texts, *, learn=True):
        if not deid.batches:
            subs.unsubscribe("demo", keep_copy=False, stores=stores)
        else:
            subs.done("all", [item], stores=stores)
            again = stores["queue"]["all/demo/again"]
            stores["queue"]["all/demo/again"] = {**again, "queued_at": new}
        return deid(texts, learn=learn)

    done = subs.rewrite_copies(write=True, stores=stores, deidentify=meanwhile)
    assert len(deid.batches) == 2 and (done["copies"], done["work_items"]) == (0, 0)
    assert not list(stores["copies"]) and list(stores["queue"]) == ["all/demo/again"]
    assert stores["queue"]["all/demo/again"]["queued_at"] == new


def test_an_empty_part_of_a_path_is_not_given_to_the_deidentifier(stores):
    native = {**DRIVE, "path": "HR//Ada.pdf", "path_parts": ["HR", "", "Ada.pdf"]}
    _older(stores, native, "HR//Ada.pdf")
    subs.rewrite_copies(write=True, stores=stores, deidentify=(deid := FakeDeidentifier()))
    assert deid.batches == [(["HR", "Ada.pdf"], True)] * 2


def test_an_html_body_an_older_version_deidentified_is_counted_and_left(stores):
    _older(stores, {}, "Hi Ada")
    (key,) = stores["copies"]
    body = {"body": "<p>Hi A<b>da</b> and ##NAME_1##</p>", "body_format": "html"}
    stores["copies"][key] = {**stores["copies"][key], **body}
    found = subs.rewrite_copies(write=True, stores=stores, deidentify=(deid := FakeDeidentifier()))
    assert (found["html_bodies"], found["copies"], deid.batches) == (1, 0, [])
    assert stores["copies"][key]["body"] == body["body"]


def test_a_rewrite_holds_the_lock_a_sync_takes(tmp_path, monkeypatch):
    import threading

    from correspond import tools
    from correspond.stores import arrival_stamps

    _older(subs.default_stores(data_dir=tmp_path), DRIVE, "HR/Ada/cv.pdf")
    got, early = threading.Event(), []

    def sync_starts():
        with arrival_stamps("subscriptions", data_dir=str(tmp_path)).hold():
            got.set()

    waiting = threading.Thread(target=sync_starts, daemon=True)

    def deidentify(texts, *, learn=True):
        if not waiting.ident:
            waiting.start()
        early.append(got.wait(0.2))
        return texts

    monkeypatch.setattr(subs, "configured_deidentify", lambda **_: deidentify)
    tools.rewrite_copies(write=True, data_dir=str(tmp_path))
    assert early and not any(early) and got.wait(30)


def test_a_rewrite_needs_a_deidentifier_and_names_what_it_cannot_read(stores):
    _older(stores, DRIVE, "HR/Ada/cv.pdf")
    before = json.dumps(_stored(stores))
    with pytest.raises(CorrespondError, match="no de-identifier"):
        subs.rewrite_copies(write=True, stores=stores, deidentify=None)
    assert json.dumps(_stored(stores)) == before

    class Damaged(dict):
        def __getitem__(self, key):
            if key == "demo/bad":
                raise ValueError("not JSON")
            return super().__getitem__(key)

    stores["copies"] = Damaged(stores["copies"], **{"demo/bad": None})
    stores["queue"]["all/demo/odd"] = {"rule": "all"}
    found = subs.rewrite_copies(stores=stores)
    assert found["unreadable"] == ["copies/demo/bad", "queue/all/demo/odd"] and found["copies"] == 1


def test_the_command_rewrites_only_when_told_to_and_no_agent_has_it(tmp_path, monkeypatch):
    from correspond import tools

    stores = subs.default_stores(data_dir=tmp_path)
    _older(stores, DRIVE, "HR/Ada/cv.pdf")
    before = json.dumps(_stored(stores))
    monkeypatch.setattr(subs, "configured_deidentify", lambda **_: FakeDeidentifier())
    said = tools.rewrite_copies(data_dir=str(tmp_path))
    assert said["ok"] and said["summary"].startswith("would rewrite 1 copies and 1 work items; path: 2")
    assert "--write" in said["summary"] and json.dumps(_stored(stores)) == before
    done = tools.rewrite_copies(write=True, data_dir=str(tmp_path))
    assert done["ok"] and done["written"] and "Ada" not in json.dumps(_stored(stores))
    assert tools.rewrite_copies in tools.OPERATOR_TOOLS and tools.rewrite_copies not in tools.TOOLS
