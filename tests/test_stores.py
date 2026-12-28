"""State stores under the data root."""

import os

import pytest


@pytest.mark.skipif(os.name == "nt", reason="Windows folders have no POSIX mode bits")
def test_a_new_state_folder_is_the_owners_only(tmp_path):
    import stat

    from correspond.stores import json_store

    store = json_store("example", data_dir=tmp_path)
    store["k"] = {"v": 1}
    assert stat.S_IMODE((tmp_path / "example").stat().st_mode) == 0o700


@pytest.mark.skipif(os.name == "nt", reason="Windows folders have no POSIX mode bits")
def test_an_existing_open_state_folder_is_tightened_on_first_use(tmp_path):
    import stat

    from correspond.stores import json_store

    folder = tmp_path / "example"
    folder.mkdir(mode=0o755)
    folder.chmod(0o755)
    json_store("example", data_dir=tmp_path)
    assert stat.S_IMODE(folder.stat().st_mode) == 0o700


def test_arrival_stamps_increase_across_handles_and_writers_take_turns(tmp_path):
    import threading
    import time

    from correspond.stores import arrival_stamps

    path = arrival_stamps("example", data_dir=tmp_path).path
    assert path.parent == tmp_path / "locks"
    with arrival_stamps("example", data_dir=tmp_path).issue(100) as first:
        pass
    # a second writer (its own handle on the file) whose clock is behind
    with arrival_stamps("example", data_dir=tmp_path).issue(50) as second:
        pass
    assert (first, second) == (100, 101)

    inside, overlapped, issued = [0], [False], []

    def write():
        with arrival_stamps("example", data_dir=tmp_path).issue(0) as stamp:
            inside[0] += 1
            time.sleep(0.01)  # give another writer the chance to barge in
            overlapped[0] |= inside[0] > 1
            issued.append(stamp)
            inside[0] -= 1

    threads = [threading.Thread(target=write) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert not overlapped[0]
    assert sorted(issued) == list(range(102, 110))


def test_arrival_stamps_refuse_a_kind_that_is_not_a_name(tmp_path):
    from correspond.stores import arrival_stamps

    with pytest.raises(ValueError):
        arrival_stamps("../elsewhere", data_dir=tmp_path)


@pytest.mark.skipif(os.name == "nt", reason="Windows folders have no POSIX mode bits")
def test_a_linked_state_folder_is_left_alone(tmp_path):
    import stat

    from correspond.stores import private_dir

    target = tmp_path / "elsewhere"
    target.mkdir()
    target.chmod(0o755)
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / "example").symlink_to(target)
    private_dir("example", data_dir=tmp_path / "data")
    assert stat.S_IMODE(target.stat().st_mode) == 0o755


def test_a_reader_holding_the_lock_takes_no_stamp(tmp_path):
    from correspond.stores import arrival_stamps

    stamps = arrival_stamps("example", data_dir=tmp_path)
    with stamps.hold():
        pass
    with stamps.issue(1) as stamp:
        pass
    assert stamp == 1


@pytest.fixture
def umask_022():
    before = os.umask(0o022)
    yield
    os.umask(before)


def _mode(path):
    import stat

    return stat.S_IMODE(path.stat().st_mode)


def _use_a_store(data_dir):
    from correspond.stores import json_store

    json_store("example", data_dir=data_dir)
    return "example"


def _use_the_hash_key(data_dir):
    from correspond.drafts import hash_key

    hash_key(data_dir=data_dir)
    return "keys"


def _claim_a_send(data_dir):
    from correspond.stores import send_store

    send_store(data_dir=data_dir).claim("k", {"state": "attempted"})
    return "sends"


def _write_a_send(data_dir):
    from correspond.stores import send_store

    send_store(data_dir=data_dir)["k"] = {"state": "sent"}
    return "sends"


def _keep_a_secret(data_dir):
    from correspond.auth import store_secret

    def no_keychain(*args, **kwargs):
        raise FileNotFoundError

    store_secret("example", "x", run=no_keychain, data_dir=data_dir)
    return "email-oauth"


posix_only = pytest.mark.skipif(
    os.name == "nt", reason="Windows folders have no POSIX mode bits"
)
every_first_use = pytest.mark.parametrize(
    "use",
    [_use_a_store, _use_the_hash_key, _claim_a_send, _write_a_send, _keep_a_secret],
)


@posix_only
@every_first_use
def test_a_fresh_data_root_is_the_owners_only(tmp_path, umask_022, use):
    root = tmp_path / "share" / "root"
    kind = use(root)
    assert _mode(root) == _mode(root / kind) == 0o700
    assert _mode(tmp_path / "share") == 0o755  # not correspond's: left as it was made


@posix_only
@every_first_use
def test_an_open_default_root_is_tightened_on_first_use(
    tmp_path, umask_022, monkeypatch, use
):
    monkeypatch.delenv("CORRESPOND_DATA_DIR")
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    root = tmp_path / "correspond"
    root.mkdir()
    assert _mode(root) == 0o755
    use(None)
    assert _mode(root) == 0o700
    root.chmod(0o755)
    use(None)
    assert _mode(root) == 0o700, "also when what it needs is there already"


@posix_only
@pytest.mark.parametrize("mode", [0o755, 0o2775, 0o1777])
def test_a_folder_somebody_named_as_the_root_keeps_its_mode(tmp_path, umask_022, mode):
    root = tmp_path / "shared"
    root.mkdir()
    root.chmod(mode)
    before = _mode(root)
    kind = _use_a_store(root)
    assert _mode(root) == before and _mode(root / kind) == 0o700


@posix_only
def test_a_folder_given_to_a_send_store_keeps_its_mode(tmp_path, umask_022):
    from correspond.stores import SendStore

    folder = tmp_path / "team"
    folder.mkdir()
    folder.chmod(0o770)
    store = SendStore(folder)
    store["k"] = {"state": "sent"}
    assert store.claim("other", {"state": "attempted"})
    assert _mode(folder) == 0o770


def test_a_named_root_needs_no_home_folder(tmp_path, monkeypatch):
    from pathlib import Path

    def no_home():
        raise RuntimeError("Could not determine home directory.")

    monkeypatch.setattr(Path, "home", no_home)
    monkeypatch.delenv("XDG_DATA_HOME", raising=False)
    monkeypatch.delenv("LOCALAPPDATA", raising=False)
    assert (tmp_path / "root" / _use_a_store(tmp_path / "root")).is_dir()


@posix_only
def test_a_linked_data_root_is_used_and_left_alone(tmp_path, umask_022):
    (tmp_path / "elsewhere").mkdir()
    (tmp_path / "root").symlink_to(tmp_path / "elsewhere")
    kind = _use_a_store(tmp_path / "root")
    assert _mode(tmp_path / "elsewhere") == 0o755
    assert (tmp_path / "elsewhere" / kind).is_dir()


@pytest.mark.parametrize("links", [True, False])
def test_a_claimed_key_is_exclusive_and_appears_whole(tmp_path, monkeypatch, links):
    import os

    from correspond.stores import SendStore

    store, seen, real = SendStore(tmp_path / "sends"), [], os.link

    def link(source, target):
        seen.append(list(store))  # what another process lists at that moment
        if not links:
            raise OSError("no hard links here")
        real(source, target)

    monkeypatch.setattr(os, "link", link)
    record = {"key": "k", "state": "attempted", "conversation": "fake:a/b"}
    assert store.claim("k", record) and not store.claim("k", {**record, "by": "another"})
    assert seen[0] == [] and store["k"] == record
    store["k"] = {**record, "state": "failed"}
    assert store.claim("k", record) and store["k"] == record
    left = {p.name for p in (tmp_path / "sends").iterdir()}
    assert left == {store.name("k"), ".claims.lock"}, "no other file left behind"


@pytest.mark.parametrize("then", ["there", "gone", "busy"])
def test_a_file_that_is_busy_for_a_moment_is_not_a_damaged_one(tmp_path, monkeypatch, then):
    """Windows refuses to open a file that another process is replacing or deleting."""
    from correspond import stores

    store = stores.SendStore(tmp_path / "sends")
    store["k"] = {"key": "k", "state": "sent", "conversation": "fake:a/b"}
    tries, real = [], stores._text_of

    def busy(path):
        tries.append(path)
        if then == "busy" or len(tries) < 3:
            raise PermissionError(13, "in use")
        if then == "gone":
            raise FileNotFoundError(path)
        return real(path)

    monkeypatch.setattr(stores, "_REFUSES_BUSY_FILES", True)
    monkeypatch.setattr(stores, "_BUSY_WAIT", 0)
    monkeypatch.setattr(stores, "_text_of", busy)
    assert list(store) == {"there": ["k"], "gone": [], "busy": [store.name("k")]}[then]
    assert len(tries) == (20 if then == "busy" else 3)


def test_a_failed_key_is_taken_again_by_one_of_many(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    from correspond.stores import SendStore

    store, together = SendStore(tmp_path / "sends"), Barrier(4)

    class Slow(SendStore):
        def _read(self, path, key):
            record = super()._read(path, key)
            if not getattr(waited, "done", False):  # all four have read `failed` before one writes
                waited.done = True
                together.wait(10)
            return record

    from threading import local

    waited = local()
    store["k"] = {"key": "k", "state": "failed"}
    slow = Slow(tmp_path / "sends")
    with ThreadPoolExecutor(4) as pool:
        won = list(pool.map(lambda n: slow.claim("k", {"key": "k", "state": "attempted", "by": n}), range(4)))
    assert won.count(True) == 1 and store["k"]["by"] == won.index(True)


@pytest.mark.parametrize(("refuses", "tries"), [(True, 20), (False, 1)])
def test_a_file_that_stays_busy_is_an_error_in_the_end(monkeypatch, refuses, tries):
    from correspond import stores

    monkeypatch.setattr(stores, "_REFUSES_BUSY_FILES", refuses)
    monkeypatch.setattr(stores, "_BUSY_WAIT", 0)
    done = []

    def busy(path):
        done.append(path)
        raise PermissionError(13, "in use")

    with pytest.raises(PermissionError):
        stores._patiently(busy, "f")
    assert len(done) == tries
