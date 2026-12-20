"""The hatchway profiles correspond ships are correspond's own command line, read only.

A profile restates commands, so each rule is parsed here with correspond's real command
line (``correspond.__main__.main`` with every tool replaced by a recorder): a renamed tool
or flag fails this test instead of making the gate refuse calls. No hatchway needed; when
hatchway is installed, the profile also loads there and its gate refuses every write.
"""

import functools
import inspect
import re
import tomllib
from pathlib import Path

import pytest

import correspond
from correspond import tools

PROFILES = Path(correspond.__file__).parent / "data" / "hatchway"
WHATSAPP = PROFILES / "whatsapp-read.toml"
#: A sample value each value flag of the shipped profiles accepts.
SAMPLES = {"--since": "7d", "--limit": "5"}
POSITIONAL_SAMPLES = ("wa:15550000000@s.whatsapp.net", "invoice")
WRITES = {name for name, effect in tools.SIDE_EFFECTS.items() if effect != "read" and effect != "external-read"}


def _rules(path=WHATSAPP):
    return tomllib.loads(path.read_text(encoding="utf-8"))["rule"]


def _parsed(argv, monkeypatch):
    """What correspond's command line makes of ``argv``: the tool's name and its arguments."""
    from correspond import __main__ as cli

    seen = {}

    def recorder(tool):
        @functools.wraps(tool)
        def record(*args, **kwargs):
            seen.update(tool=tool.__name__, args=args, kwargs=kwargs)
            return {"ok": True, "summary": "recorded", "text": "recorded"}

        record.__signature__ = inspect.signature(tool)
        return record

    monkeypatch.setattr(cli.tools, "TOOLS", [recorder(t) for t in tools.TOOLS])
    with pytest.raises(SystemExit) as done:
        cli.main(list(argv))
    assert done.value.code == 0, argv
    return seen


def _sample(rule):
    """A request the rule admits, as argv: its command, every flag, a sample per value flag and positional."""
    argv = list(rule["argv"]) + list(rule.get("flags", ()))
    for flag in rule.get("value_flags", ()):
        name = flag["names"][0]
        assert re.fullmatch(flag["pattern"], SAMPLES[name]), (rule["tool"], name)
        argv += [name, SAMPLES[name]]
    for _ in range(rule.get("min_positional", 0)):
        argv.append(next(s for s in POSITIONAL_SAMPLES if re.fullmatch(rule["positional_pattern"], s)))
    return argv


def test_the_profile_is_found_by_hatchway_through_the_entry_point():
    text = (Path(correspond.__file__).parents[1] / "pyproject.toml").read_text()
    assert '[project.entry-points."hatchway.profiles"]' in text
    assert 'correspond = "correspond.data.hatchway"' in text


@pytest.mark.parametrize("rule", _rules(), ids=lambda r: r["tool"])
def test_every_rule_parses_with_correspond_s_own_command_line(rule, monkeypatch):
    argv = _sample(rule)
    assert argv[0] == "correspond"
    seen = _parsed(argv[1:], monkeypatch)
    assert seen["tool"] == argv[1].replace("-", "_")
    assert tools.SIDE_EFFECTS[seen["tool"]] in ("read", "external-read")


def test_the_whatsapp_profile_reads_one_account_and_withholds_every_argument():
    rules = _rules()
    assert {r["tool"] for r in rules} == {
        "whatsapp_unanswered",
        "whatsapp_chats",
        "whatsapp_read",
        "whatsapp_search",
    }
    for rule in rules:
        assert rule["withhold"] is True and rule.get("class", "read") == "read"
        command = rule["argv"][1].replace("-", "_")
        assert command not in WRITES
        fixed = rule["argv"][2:]
        assert fixed in ([], ["wa"], ["wa:*"]), rule["tool"]
    read = next(r for r in rules if r["tool"] == "whatsapp_read")
    for ref in ("wa:120363000000000001@g.us", "wa:book-club", "wa:15550000000@s.whatsapp.net"):
        assert re.fullmatch(read["positional_pattern"], ref)
    for ref in ("wa:*", "whatsapp-desktop:book-club", "slack:general", "wa:x;id", "wa:", "fake:example/demo"):
        assert not re.fullmatch(read["positional_pattern"], ref), ref
    search = next(r for r in rules if r["tool"] == "whatsapp_search")
    for words in ("--since", "a;b", "$(id)", "-x", "x" * 81):
        assert not re.fullmatch(search["positional_pattern"], words), words


def test_hatchway_loads_it_and_its_gate_refuses_every_write():
    policy = pytest.importorskip("hatchway.policy")
    if "withhold" not in {f.name for f in __import__("dataclasses").fields(policy.Rule)}:
        pytest.skip("this hatchway predates withhold")
    profile = policy.Profile.from_dict(
        tomllib.loads(WHATSAPP.read_text(encoding="utf-8")), name="whatsapp-read"
    )
    allowed = policy.decide("whatsapp unanswered --since 7d", profile)
    assert allowed.allowed and list(allowed.argv)[:3] == ["correspond", "unanswered", "wa"]
    for request in (
        "correspond send wa:book-club hi",
        "whatsapp send wa:book-club hi",
        "whatsapp read whatsapp-desktop:book-club",
        "whatsapp read wa:*",
        "whatsapp read wa:book-club --dry-run",
        "whatsapp search 'a;b'",
        "whatsapp chats --limit 500",
    ):
        assert not policy.decide(request, profile).allowed, request


@pytest.mark.parametrize("rule", _rules(), ids=lambda r: r["tool"])
def test_what_the_gate_runs_parses_with_correspond_s_command_line(rule, monkeypatch):
    """The argv hatchway's gate builds (its `--` before positionals included), not ours."""
    import dataclasses
    import shlex

    policy = pytest.importorskip("hatchway.policy")
    if "withhold" not in {f.name for f in dataclasses.fields(policy.Rule)}:
        pytest.skip("this hatchway predates withhold")
    profile = policy.Profile.from_dict(
        tomllib.loads(WHATSAPP.read_text(encoding="utf-8")), name="whatsapp-read"
    )
    rest = _sample(rule)[len(rule["argv"]) :]
    if rule["tool"] == "whatsapp_search":
        rest[-1] = "tax return"  # several words, one argument
    decided = policy.decide(shlex.join([*rule["match"], *rest]), profile)
    assert decided.allowed, decided.reason
    argv = list(decided.argv)
    assert argv[0] == "correspond"
    seen = _parsed(argv[1:], monkeypatch)
    assert seen["tool"] == argv[1].replace("-", "_")
