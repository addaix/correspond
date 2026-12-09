"""``store_secret``'s file fallback: written whole or not at all, in a private folder."""

import os
import stat

from correspond import auth


def test_the_token_file_is_replaced_atomically_in_a_private_folder(tmp_path):
    def no_keychain(*a, **k):
        raise FileNotFoundError

    where = auth.store_secret("svc", "tok-1", run=no_keychain, data_dir=tmp_path / "d")
    path = (tmp_path / "d") / auth.TOKEN_FILE
    auth.store_secret("svc", "tok-2", run=no_keychain, data_dir=tmp_path / "d")
    assert path.read_text() == "tok-2" and str(path) in where
    assert [p.name for p in path.parent.iterdir()] == [path.name]
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
    assert stat.S_IMODE(os.stat(path.parent).st_mode) == 0o700
