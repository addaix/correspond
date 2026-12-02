"""Subscriptions, sync into a local copy, search, processing rules: offline, against fakes."""

import dataclasses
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

    def __init__(self, *args, fail=False, **kwargs):
        super().__init__(*args, **kwargs)
        self.fail = fail
        self.polls = []

    def poll(self, ref, *, cursor=None, limit=None):
        self.polls.append(cursor)
        if self.fail:
            raise ChannelError("the service is down", kind="unavailable", retryable=True)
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


def _post(channel, text, message_id, *, minutes, **kwargs):
    thread = channel.conversations.setdefault("example/demo", [])
    message = demo_message(
        conversation=f"{channel.name}:example/demo",
        text=text,
        message_id=message_id,
        sent_at=thread[0].sent_at + timedelta(minutes=minutes)
        if thread
        else demo_message().sent_at,
        **kwargs,
    )
    thread.append(message)
    return message


@pytest.fixture
def stores():
    return subs.memory_stores()


def test_read_only_channel_syncs_from_its_watermark_and_is_idempotent(stores):
    channel = demo_channel()
    registry = {"fake": channel}
    subs.subscribe("fake:example/demo", name="demo", stores=stores, registry=registry)
    first = subs.sync(stores=stores, registry=registry)
    assert [(r.ok, r.new, r.method, r.total) for r in first] == [(True, 2, "read", 2)]
    assert [(r.new, r.changed) for r in subs.sync(stores=stores, registry=registry)] == [
        (0, 0)
    ]
    _post(channel, "A third one", "m3", minutes=30)
    again = subs.sync(stores=stores, registry=registry)
    assert [(r.new, r.total) for r in again] == [(1, 3)]


def test_listening_channel_uses_its_own_cursor_and_reads_once_first(stores):
    channel = ListeningFake(conversations=demo_channel().conversations)
    registry = {"fake": channel}
    subs.subscribe("fake:example/demo", stores=stores, registry=registry)
    (first,) = subs.sync(stores=stores, registry=registry)
    # the first read and the first poll both see m1 and m2: stored once each
    assert (first.method, first.new, first.seen, first.total) == ("listen", 2, 2, 2)
    _post(channel, "news", "m3", minutes=10)
    (second,) = subs.sync(stores=stores, registry=registry)
    assert (second.new, second.total) == (1, 3)
    assert channel.polls == [None, "2"]
    state = stores["state"]["fake-example-demo.json"]
    assert state["cursor"] == "3" and state["count"] == 3


class EditAwareFake(FakeChannel):
    """Reads as real adapters do (``ops.window``): a message edited since counts."""

    def read(self, ref, *, since=None, limit=None):
        return window(self.conversations[ref.id], since=since, limit=limit)


def test_an_edited_message_replaces_its_copy(stores):
    channel = EditAwareFake(conversations=demo_channel().conversations)
    registry = {"fake": channel}
    subs.subscribe("fake:example/demo", stores=stores, registry=registry)
    subs.sync(stores=stores, registry=registry)
    thread = channel.conversations["example/demo"]
    thread[0] = dataclasses.replace(
        thread[0], text="edited", edited_at=thread[-1].sent_at + timedelta(hours=1)
    )
    (result,) = subs.sync(stores=stores, registry=registry)
    assert (result.new, result.changed, result.total) == (0, 1, 2)
    assert [m["text"] for m in subs.search("edited", stores=stores)] == ["edited"]


def test_one_failing_subscription_does_not_stop_the_others(stores):
    registry = {"fake": demo_channel(), "down": ListeningFake("down", fail=True)}
    subs.subscribe("fake:example/demo", name="ok", stores=stores, registry=registry)
    subs.subscribe("down:example/demo", name="bad", stores=stores, registry=registry)
    results = {r.name: r for r in subs.sync(stores=stores, registry=registry)}
    assert results["ok"].ok and results["ok"].new == 2
    assert not results["bad"].ok
    assert (results["bad"].error_kind, results["bad"].retryable) == ("unavailable", True)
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
    with pytest.raises(CorrespondError, match="name"):
        subs.subscribe("fake:example/demo", name="../x", stores=stores, registry=registry)
    subs.sync(stores=stores, registry=registry)
    subs.unsubscribe("demo", keep_copy=False, stores=stores)
    assert subs.subscriptions(stores=stores) == [] and not stores["copies"]


def test_search_words_name_and_since(stores):
    registry = {"fake": demo_channel()}
    subs.subscribe("fake:example/demo", name="demo", stores=stores, registry=registry)
    subs.sync(stores=stores, registry=registry)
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
        "Record each decision in the project's ADRs.",
        context="cos*",
        match="*?author=ada",
        stores=stores,
    )
    subs.set_rule("elsewhere", "Not this context.", context="billing", stores=stores)
    (result,) = subs.sync(stores=stores, registry=registry)
    assert result.queued == 1
    items = subs.pending(stores=stores)
    assert [(i["rule"], i["message"]["id"], i["context"]) for i in items] == [
        ("decisions", "m1", "cosmo")
    ]
    assert subs.done("decisions", stores=stores) == 1
    assert subs.pending(stores=stores) == []
    subs.sync(stores=stores, registry=registry)  # nothing new: nothing queued again
    assert subs.pending(stores=stores) == []
    with pytest.raises(CorrespondError):
        subs.done("decisions", ["other/x.json"], stores=stores)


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
    (first,) = subs.sync(stores=stores, registry=registry, run=run)
    assert any("exited 3 boom" in n for n in first.notes)
    assert len(subs.pending("notes", stores=stores)) == 2  # a failed command keeps them
    (second,) = subs.sync(stores=stores, registry=registry, run=run)
    command, payload = calls[-1]
    assert command == "extract-notes --quiet"
    assert payload["rule"]["instructions"] == "Summarise into the notes."
    assert [i["message"]["id"] for i in payload["items"]] == ["m1", "m2"]
    assert subs.pending(stores=stores) == []
    calls.clear()
    subs.sync(stores=stores, registry=registry, run=run, process=True)
    assert calls == []  # nothing pending: the command is not run


def test_no_process_skips_rules(stores):
    registry = {"fake": demo_channel()}
    subs.subscribe("fake:example/demo", stores=stores, registry=registry)
    subs.set_rule("all", "Everything.", command="false", stores=stores)
    (result,) = subs.sync(stores=stores, registry=registry, process=False, run=None)
    assert result.queued == 0 and subs.pending(stores=stores) == []


def test_default_stores_are_json_files_under_the_data_root(tmp_path):
    stores = subs.default_stores(data_dir=tmp_path)
    registry = {"fake": demo_channel()}
    subs.subscribe("fake:example/demo", name="demo", stores=stores, registry=registry)
    subs.sync(stores=stores, registry=registry)
    copies = sorted(
        p.relative_to(tmp_path).as_posix() for p in (tmp_path / "copies").rglob("*.json")
    )
    assert len(copies) == 2 and all(c.startswith("copies/demo/") for c in copies)
    assert (tmp_path / "subscriptions" / "demo.json").is_file()
    assert [
        m["id"] for m in subs.search("csv", stores=subs.default_stores(data_dir=tmp_path))
    ] == ["m2"]


def _cli(args, tmp_path):
    return subprocess.run(
        [sys.executable, "-m", "correspond.testing", *args, "--data-dir", str(tmp_path)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env={**os.environ, "PYTHONIOENCODING": "utf-8"},
    )


def test_the_sync_command_contract(tmp_path):
    """The form a scheduler runs: exit 0 synced (or nothing to sync), 1 a subscription failed, 2 a wrong request."""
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
    assert done.returncode == 0 and result["new"] == 2 and result["exit_status"] == 0
    again = _cli(["sync", "demo"], tmp_path)
    assert again.returncode == 0 and "0 new" in again.stdout.strip().splitlines()[-1]
    unknown = _cli(["sync", "nope"], tmp_path)
    assert unknown.returncode == 2 and "no subscription" in unknown.stderr
    assert _cli(["subscribe", "nowhere:x/y", "--name", "gone"], tmp_path).returncode == 1
    found = _cli(["search", "csv"], tmp_path)
    assert found.returncode == 0 and "CSV export" in found.stdout


def test_sync_tool_reports_a_failed_subscription_with_status_1(tmp_path, monkeypatch):
    from correspond.registry import register_channel

    register_channel(ListeningFake("down", fail=True), replace=True)
    register_channel(demo_channel(), replace=True)
    assert tools.subscribe("down:example/demo", name="bad", data_dir=str(tmp_path))["ok"]
    assert tools.subscribe("fake:example/demo", name="good", data_dir=str(tmp_path))["ok"]
    result = tools.sync(data_dir=str(tmp_path))
    assert (result["ok"], result["exit_status"], result["failed"]) == (False, 1, ["bad"])
    assert result["text"].splitlines()[-1] == result["summary"]
    assert "bad: FAILED (unavailable, retryable)" in result["text"]


def test_a_failure_only_the_operator_can_fix_exits_2(tmp_path):
    from correspond.registry import register_channel

    class Unconfigured(ListeningFake):
        def poll(self, ref, *, cursor=None, limit=None):
            raise ChannelError("no token", kind="auth", retryable=False)

    register_channel(Unconfigured("locked"), replace=True)
    assert tools.subscribe("locked:example/demo", name="locked", data_dir=str(tmp_path))[
        "ok"
    ]
    result = tools.sync(data_dir=str(tmp_path))
    assert (result["ok"], result["exit_status"]) == (False, 2)


def test_native_tuples_do_not_read_as_a_change(stores):
    channel = demo_channel()
    thread = channel.conversations["example/demo"]
    thread[0] = dataclasses.replace(thread[0], native={"labels": ("a", "b")})
    registry = {"fake": channel}
    subs.subscribe("fake:example/demo", stores=stores, registry=registry)
    subs.sync(stores=stores, registry=registry)
    stores["state"]["fake-example-demo.json"].pop("watermark")  # read it all again
    (again,) = subs.sync(stores=stores, registry=registry)
    assert (again.seen, again.new, again.changed) == (2, 0, 0)
