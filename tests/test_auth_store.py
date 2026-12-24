"""``store_secret``'s file fallback: written whole or not at all, in a private folder."""

import os
import stat
import sys

import pytest

from correspond import auth


def test_the_token_file_is_replaced_atomically_in_a_private_folder(tmp_path):
    def no_keychain(*a, **k):
        raise FileNotFoundError

    where = auth.store_secret("svc", "tok-1", run=no_keychain, data_dir=tmp_path / "d")
    path = (tmp_path / "d") / auth.TOKEN_FILE
    auth.store_secret("svc", "tok-2", run=no_keychain, data_dir=tmp_path / "d")
    assert path.read_text() == "tok-2" and str(path) in where
    assert [p.name for p in path.parent.iterdir()] == [path.name]
    if sys.platform != "win32":  # Windows has no POSIX modes
        assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
        assert stat.S_IMODE(os.stat(path.parent).st_mode) == 0o700


def test_an_existing_loose_folder_is_tightened_and_no_temp_file_survives_a_failure(
    tmp_path, monkeypatch
):
    def no_keychain(*a, **k):
        raise FileNotFoundError

    folder = tmp_path / "d" / auth.TOKEN_FILE.rsplit("/", 1)[0]
    folder.mkdir(parents=True, mode=0o755)
    os.chmod(folder, 0o755)
    auth.store_secret("svc", "tok", run=no_keychain, data_dir=tmp_path / "d")
    if sys.platform != "win32":
        assert stat.S_IMODE(os.stat(folder).st_mode) == 0o700

    def failing(*a, **k):
        raise OSError("disk")

    monkeypatch.setattr(os, "replace", failing)
    try:
        auth.store_secret("svc", "tok-2", run=no_keychain, data_dir=tmp_path / "d")
    except OSError:
        pass
    assert [p.name for p in folder.iterdir()] == [auth.TOKEN_FILE.rsplit("/", 1)[1]]


def test_a_folder_of_another_user_gets_no_token(tmp_path, monkeypatch):
    from pathlib import Path

    def no_keychain(*a, **k):
        raise FileNotFoundError

    def not_ours(self, mode, **k):
        raise PermissionError(f"Operation not permitted: {self}")

    monkeypatch.setattr(Path, "chmod", not_ours)
    with pytest.raises(PermissionError):
        auth.store_secret("svc", "tok", run=no_keychain, data_dir=tmp_path / "d")
    assert not ((tmp_path / "d") / auth.TOKEN_FILE).exists()
