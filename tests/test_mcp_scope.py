"""The MCP server's own limits: writes plan unless told otherwise, and ``--channels`` serves only the channels named."""

import asyncio
import json

import pytest

from correspond import tools
from correspond.mcp import MCP_DEFAULTS, _parse_args, _resolve, _without, refs


def _exposed(**kwargs):
    return {
        r.split(":", 1)[1]: _without(_resolve(r), channels=kwargs.get("channels"))
        for r in refs(**kwargs)
    }


def _answer(result) -> str:
    return json.dumps(
        getattr(result, "structured_content", None) or str(result), default=str
    )


# ------------------------------------------------------------------ writes are dry runs unless the call says otherwise


def test_a_write_that_does_not_say_dry_run_only_plans(fake):
    exposed = _exposed(allow_send=True)
    result = exposed["send"](ref="fake:example/demo", text="hello")
    assert result["ok"] and result["dry_run"], result
    assert fake.sent == []


def test_a_write_sends_only_when_the_call_says_dry_run_false(fake):
    result = _exposed(allow_send=True)["send"](
        ref="fake:example/demo", text="hello", dry_run=False
    )
    assert result["ok"] and not result["dry_run"], result
    assert len(fake.sent) == 1


def test_every_write_tool_shows_dry_run_true_in_its_schema():
    exposed = _exposed(allow_send=True)
    with_dry_run = [
        name
        for name, tool in exposed.items()
        if "dry_run" in tool.__signature__.parameters
    ]
    assert "send" in with_dry_run and "edit" in with_dry_run
    for name in with_dry_run:
        assert (
            exposed[name].__signature__.parameters["dry_run"].default
            is MCP_DEFAULTS["dry_run"]
        )
    # the tools themselves keep their own default, for the CLI and Python callers
    import inspect

    assert inspect.signature(tools.send).parameters["dry_run"].default is False


def test_a_bare_send_through_the_server_itself_is_a_dry_run(fake):
    pytest.importorskip("py2mcp")
    from correspond.mcp import mk_server

    server = mk_server(allow_send=True)
    answer = asyncio.run(
        server.call_tool("send", {"ref": "fake:example/demo", "text": "hello"})
    )
    assert '"dry_run": true' in _answer(answer)
    assert fake.sent == []


# ------------------------------------------------------------------ --channels


def test_with_channels_only_tools_that_name_their_channel_are_served():
    served = [r.split(":", 1)[1] for r in refs(channels=["fake"])]
    assert "read" in served and "channels" in served and "audience" in served
    for spans_every_channel in ("search", "sync", "subscriptions", "pending", "rules"):
        assert spans_every_channel not in served
    assert set(served) <= {r.split(":", 1)[1] for r in refs()}


def test_a_listed_channel_is_read_and_another_is_refused(fake):
    exposed = _exposed(channels=["fake"])
    assert exposed["read"](ref="fake:example/demo")["ok"]
    for other in ("github:example/demo#1", "acme:general", "example/demo", ""):
        refused = exposed["read"](ref=other)
        assert (refused["ok"], refused["error_kind"]) == (False, "permission"), other
        assert "serves only fake" in refused["error"]


def test_channel_named_tools_are_checked_too(fake):
    exposed = _exposed(channels=["fake"])
    assert exposed["requirements"](channel="github")["error_kind"] == "permission"
    assert exposed["capabilities"](channel="fake").get("error_kind") != "permission"


def test_writes_are_checked_before_they_plan(fake):
    exposed = _exposed(allow_send=True, channels=["fake"])
    refused = exposed["send"](ref="acme:general", text="hello", dry_run=False)
    assert refused["error_kind"] == "permission"
    assert fake.sent == []


def test_channels_lists_only_the_served_ones(fake):
    listed = _exposed(channels=["fake"])["channels"]()
    assert [r["name"] for r in listed["channels"]] == ["fake"]
    assert listed["text"].split()[0] == "fake"
    assert "github" not in listed["text"]


def test_the_server_registers_only_the_served_tools():
    pytest.importorskip("py2mcp")
    from correspond.mcp import mk_server

    registered = asyncio.run(mk_server(channels=["fake"]).list_tools())
    assert sorted(t.name for t in registered) == sorted(
        r.split(":", 1)[1] for r in refs(channels=["fake"])
    )


def test_the_command_line_takes_channels():
    assert _parse_args([]) == (False, None)
    assert _parse_args(["--channels", "Slack, acme"]) == (False, ("slack", "acme"))
    assert _parse_args(["--allow-send", "--channels=acme"]) == (True, ("acme",))
    with pytest.raises(SystemExit, match="at least one"):
        _parse_args(["--channels", " , "])
    with pytest.raises(SystemExit, match="--channels"):
        _parse_args(["--everything"])
