"""The alias helpers webhook and apprise share: spelling, environment name, Keychain item, lookup order."""

import pytest

from correspond.channels import _alias
from correspond.errors import InvalidRef


@pytest.mark.parametrize("bad", ["", "a_b", "a b", "x" * 65, "http://x", "ops\n"])
def test_an_alias_has_one_spelling(bad):
    with pytest.raises(InvalidRef):
        _alias.parse_alias("webhook", bad)


def test_an_alias_is_case_folded_and_reserved_names_are_refused():
    assert _alias.parse_alias("webhook", "Job-Done") == "job-done"
    with pytest.raises(InvalidRef, match="match-everything"):
        _alias.parse_alias("apprise", "ALL", reserved={"all"})


def test_names_are_derived_from_channel_and_alias():
    assert _alias.alias_env("apprise", "a-b") == "CORRESPOND_APPRISE_URL_A_B"
    assert _alias.alias_env("webhook", "a-b", kind="secret") == "CORRESPOND_WEBHOOK_SECRET_A_B"
    assert _alias.keychain_service("webhook", "url", "a-b") == "correspond-webhook-url-a-b"


def _lookup(dry_run=False, keychain="kc-url", available=True):
    return _alias.lookup_url(
        "webhook",
        "ops",
        dry_run=dry_run,
        keychain_get=lambda service: keychain if service == "correspond-webhook-url-ops" else "",
        has_keychain=lambda: available,
    )


def test_lookup_prefers_the_environment_then_the_keychain(monkeypatch):
    monkeypatch.delenv("CORRESPOND_WEBHOOK_URL_OPS", raising=False)
    assert _lookup() == _alias.AliasLookup("kc-url", "keychain")
    monkeypatch.setenv("CORRESPOND_WEBHOOK_URL_OPS", "  env-url ")
    assert _lookup() == _alias.AliasLookup("env-url", "env")


def test_a_dry_run_never_reads_the_keychain(monkeypatch):
    monkeypatch.delenv("CORRESPOND_WEBHOOK_URL_OPS", raising=False)
    found = _lookup(dry_run=True)
    assert found == _alias.AliasLookup(None, "pending", "correspond-webhook-url-ops")


def test_nothing_found_is_missing(monkeypatch):
    monkeypatch.delenv("CORRESPOND_WEBHOOK_URL_OPS", raising=False)
    assert _lookup(available=False).source == "missing"
    assert _lookup(keychain="").source == "missing"
