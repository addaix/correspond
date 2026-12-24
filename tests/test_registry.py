"""The registry: lazy, gated on optional modules; settings resolved in order; requirements explained without secrets."""

import importlib.util
import json
import os
import shutil
import sys

import pytest

from correspond import registry
from correspond.errors import MissingRequirement, UnknownChannel
from correspond.registry import (
    ChannelInfo,
    Setting,
    build_registry,
    check_requirements,
    require,
    value,
)
from correspond.testing import FakeChannel

SECRET = "123456:example-token-value-for-tests-only"


def test_every_built_channel_registers_lazily_and_planned_ones_do_not():
    built = build_registry()
    importable = {
        c.name
        for c in registry.CHANNELS
        if all(importlib.util.find_spec(m) is not None for m in c.modules)
    }
    assert set(built) == {c.name for c in registry.CHANNELS if not c.planned} & importable
    assert {c.name for c in registry.CHANNELS if c.planned}.isdisjoint(built)
    # apprise is built, but registers only when its extra is installed
    assert ("apprise" in built) == (importlib.util.find_spec("apprise") is not None)


def test_a_channel_registers_only_when_its_optional_modules_import():
    infos = [
        ChannelInfo(name="present", summary="", factory="correspond.testing:FakeChannel"),
        ChannelInfo(
            name="absent",
            summary="",
            factory="nowhere:Adapter",
            modules=("a_module_that_is_not_installed_xyz",),
            extra="absent",
        ),
        ChannelInfo(
            name="broken",
            summary="",
            factory="a_module_that_is_not_installed_xyz:Adapter",
        ),
    ]
    built = build_registry(infos)
    assert set(built) == {"present", "broken"}
    assert isinstance(built["present"], FakeChannel)
    with pytest.raises(ModuleNotFoundError):
        built["broken"]  # lazy: the factory is imported only when the channel is used


def test_planned_and_unknown_channels_explain_themselves(monkeypatch):
    entry = ChannelInfo(
        name="pigeon", summary="", planned=f"{registry.ISSUES}/999"
    )
    monkeypatch.setitem(registry._INFO, "pigeon", entry)
    pigeon = check_requirements("pigeon")
    assert not pigeon["ok"] and pigeon["planned"].endswith("/issues/999")
    unknown = check_requirements("carrier-pigeon")
    assert not unknown["ok"] and "built in:" in unknown["summary"]
    with pytest.raises(UnknownChannel):
        registry.info("carrier-pigeon")


def test_requirements_name_the_variable_and_where_to_get_it_and_never_show_a_secret(
    monkeypatch,
):
    missing = check_requirements("telegram")
    assert not missing["ok"]
    assert any(
        "TELEGRAM_BOT_TOKEN" in p and "core.telegram.org" in p
        for p in missing["problems"]
    )
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", SECRET)
    ready = check_requirements("telegram")
    assert ready["ok"], ready["problems"]
    token = next(row for row in ready["settings"] if row["key"] == "token")
    assert token["source"] == "env" and token["secret"]
    assert SECRET not in json.dumps(ready)


def test_values_come_from_env_then_config_then_default(monkeypatch, config_file):
    assert value("ntfy", "url") == "https://ntfy.sh"
    config_file('[ntfy]\nurl = "https://ntfy.example.org"\n')
    assert value("ntfy", "url") == "https://ntfy.example.org"
    monkeypatch.setenv("NTFY_URL", "https://push.example.org")
    assert value("ntfy", "url") == "https://push.example.org"


def test_a_secret_is_never_read_from_the_config_file(config_file):
    config_file(f'[telegram]\ntoken = "{SECRET}"\n')
    assert value("telegram", "token") is None
    with pytest.raises(MissingRequirement) as caught:
        require("telegram", "token")
    assert caught.value.kind == "auth" and "TELEGRAM_BOT_TOKEN" in str(caught.value)
    report = check_requirements("telegram")
    assert any("ignored" in w for w in report["warnings"])
    assert SECRET not in json.dumps(report)


def test_a_secret_can_come_from_the_keychain_under_a_configurable_service(
    monkeypatch, config_file
):
    from correspond import settings

    asked = []
    monkeypatch.setattr(
        settings,
        "keychain_get",
        lambda service, **kw: asked.append(service) or "kc-topic-value",
    )
    assert registry.resolve("ntfy", registry.info("ntfy").setting("topic")) == (
        "kc-topic-value",
        "keychain",
    )
    config_file('[ntfy]\ntopic_keychain_service = "my-ntfy-topic"\n')
    registry.resolve("ntfy", registry.info("ntfy").setting("topic"))
    assert asked == ["correspond-ntfy-topic", "my-ntfy-topic"]


def test_missing_modules_binaries_and_platforms_are_reported(monkeypatch):
    info = ChannelInfo(
        name="exotic",
        summary="needs everything",
        factory="nowhere:X",
        modules=("a_module_that_is_not_installed_xyz",),
        extra="exotic",
        binaries=(("a-binary-that-is-not-there", "neither-is-this"),),
        platforms=("plan9",),
        settings=(Setting(key="key", env="EXOTIC_KEY", what="a key", required=True),),
    )
    monkeypatch.setitem(registry._INFO, "exotic", info)
    report = check_requirements("exotic", registry={})
    assert report["install"] == 'pip install "correspond[exotic]"'
    text = "\n".join(report["problems"])
    assert (
        "a-binary-that-is-not-there or neither-is-this" in text
        and "plan9" in text
        and "EXOTIC_KEY" in text
    )


def test_macos_requirements_on_another_platform(monkeypatch):
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(shutil, "which", lambda name: None)
    report = check_requirements("macos")
    assert not report["ok"] and any("darwin" in p for p in report["problems"])


def test_registering_a_channel_refuses_a_second_one_unless_replacing():
    built = build_registry([])
    registry.register_channel(FakeChannel(), registry=built)
    with pytest.raises(Exception, match="already registered"):
        registry.register_channel(FakeChannel(), registry=built)
    replacement = FakeChannel()
    assert (
        registry.register_channel(replacement, replace=True, registry=built)
        is replacement
    )
    plain = {}
    registry.register_channel(FakeChannel("other"), registry=plain)
    assert list(plain) == ["other"]
    registry.unregister_channel("other", registry=plain)
    assert plain == {}


def test_skipping_the_keychain_runs_nothing(monkeypatch):
    from correspond import settings

    def refuse(service, **kwargs):
        raise AssertionError(f"looked in the Keychain for {service}")

    monkeypatch.setattr(settings, "keychain_get", refuse)
    assert value("telegram", "token", keychain=False) is None
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", SECRET)
    assert value("telegram", "token", keychain=False) == SECRET


@pytest.fixture
def config_folder(tmp_path, monkeypatch):
    """An empty config file named by the environment, in a folder that others can reach."""
    folder = tmp_path / "my config"
    folder.mkdir()
    file = folder / "config.toml"
    file.write_text("", encoding="utf-8")
    monkeypatch.setenv("CORRESPOND_CONFIG", str(file))
    file.chmod(0o644)
    folder.chmod(0o755)
    real, above = os.stat, {str(p) for p in folder.resolve().parents}

    def stat(path, *args, **kw):  # the temporary folder itself is private
        found = real(path, *args, **kw)
        if str(path) in above:
            return os.stat_result((found.st_mode | 0o011, *found[1:]))
        return found

    monkeypatch.setattr(os, "stat", stat)
    return folder


def _config_warnings():
    return [w for w in check_requirements("telegram")["warnings"] if "chmod 600" in w]


posix_only = pytest.mark.skipif(
    os.name == "nt", reason="Windows files have no POSIX mode bits"
)


@posix_only
@pytest.mark.parametrize(
    "file_mode, folder_mode, own_group, told",
    [
        (0o644, 0o755, False, True),
        (0o644, 0o755, True, True),
        (0o640, 0o750, False, True),
        (0o640, 0o750, True, False),
        (0o600, 0o755, False, False),
        (0o644, 0o700, False, False),
        (0o604, 0o750, False, True),
        (0o604, 0o750, True, False),
    ],
)
def test_requirements_say_when_others_can_read_the_config_file(
    config_folder, monkeypatch, file_mode, folder_mode, own_group, told
):
    import grp
    import pwd
    from types import SimpleNamespace

    name = pwd.getpwuid(os.getuid()).pw_name if own_group else "everyone-here"
    group = SimpleNamespace(gr_name=name, gr_mem=[])
    monkeypatch.setattr(grp, "getgrgid", lambda gid: group)
    (config_folder / "config.toml").chmod(file_mode)
    config_folder.chmod(folder_mode)
    assert bool(_config_warnings()) is told


@posix_only
def test_a_group_named_as_the_user_with_others_in_it_is_shared(
    config_folder, monkeypatch
):
    import grp
    import pwd
    from types import SimpleNamespace

    name = pwd.getpwuid(os.getuid()).pw_name
    group = SimpleNamespace(gr_name=name, gr_mem=[name, "somebody-else"])
    monkeypatch.setattr(grp, "getgrgid", lambda gid: group)
    (config_folder / "config.toml").chmod(0o640)
    assert _config_warnings()


@posix_only
@pytest.mark.parametrize("path", ["/dev/null", "loop"])
def test_a_config_path_that_is_no_file_gets_no_command(
    config_folder, tmp_path, monkeypatch, path
):
    if path == "loop":
        (tmp_path / path).symlink_to(tmp_path / path)
        path = str(tmp_path / path)
    else:
        owner = os.stat(path).st_uid
        monkeypatch.setattr(os, "getuid", lambda: owner)
    monkeypatch.setenv("CORRESPOND_CONFIG", path)
    assert _config_warnings() == []


@posix_only
def test_the_config_warning_names_the_whole_path(config_folder, monkeypatch):
    (config_folder / "-c.toml").write_text("", encoding="utf-8")
    (config_folder / "-c.toml").chmod(0o644)
    monkeypatch.chdir(config_folder)
    monkeypatch.setenv("CORRESPOND_CONFIG", "-c.toml")
    [warning] = _config_warnings()
    assert warning.endswith("/-c.toml'")


@posix_only
def test_the_config_warning_names_the_file_that_is_read(
    config_folder, tmp_path, monkeypatch
):
    (config_folder / "sub").mkdir()
    (tmp_path / "link").symlink_to(config_folder / "sub")
    path = f"{tmp_path}/link/../config.toml"
    monkeypatch.setenv("CORRESPOND_CONFIG", path)
    [warning] = _config_warnings()
    assert path in warning, "the .. is after the link"


@posix_only
def test_the_config_warning_gives_a_command_that_runs(config_folder):
    import shlex

    [warning] = _config_warnings()
    command = shlex.split(warning.partition(": ")[2])
    assert command == ["chmod", "600", str(config_folder / "config.toml")]


@posix_only
@pytest.mark.parametrize("open_target", [True, False])
def test_a_linked_config_file_is_judged_where_it_is(
    config_folder, tmp_path, monkeypatch, open_target
):
    links = tmp_path / "links"
    links.mkdir(mode=0o700 if open_target else 0o755)
    config_folder.chmod(0o755 if open_target else 0o700)
    (links / "config.toml").symlink_to(config_folder / "config.toml")
    monkeypatch.setenv("CORRESPOND_CONFIG", str(links / "config.toml"))
    assert bool(_config_warnings()) is open_target


@posix_only
def test_a_config_file_of_another_user_is_not_ours_to_change(
    config_folder, monkeypatch
):
    uid = os.getuid()
    monkeypatch.setattr(os, "getuid", lambda: uid + 1)
    assert _config_warnings() == []
