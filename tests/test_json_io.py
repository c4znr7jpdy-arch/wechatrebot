import ctypes
import errno
import json
from pathlib import Path
import sys
import threading
import time
from types import SimpleNamespace

import pytest

from wechatrebot_manager import json_io


def windows_lock(winerror=32):
    error = PermissionError("temporarily locked")
    error.winerror = winerror
    return error


def test_atomic_config_save_retries_temporary_windows_lock(tmp_path, monkeypatch):
    path = tmp_path / "config.json"
    path.write_text('{"value":"old"}', encoding="utf-8")
    replace = json_io.os.replace
    calls, waits = [], []
    def locked_once(source, destination):
        calls.append(source)
        assert json.loads(path.read_text("utf-8"))["value"] == "old"
        if len(calls) == 1:
            raise windows_lock()
        replace(source, destination)
    monkeypatch.setattr(json_io.os, "replace", locked_once)
    monkeypatch.setattr(json_io.time, "sleep", waits.append)
    json_io.write_json_atomic(path, {"value": "new"})
    assert waits == [0.05]
    assert json.loads(path.read_text("utf-8")) == {"value": "new"}
    assert list(tmp_path.iterdir()) == [path]


@pytest.mark.parametrize("transient", [True, False])
def test_atomic_config_save_failure_keeps_original_and_is_bounded(tmp_path, monkeypatch, transient):
    path = tmp_path / "config.json"
    path.write_text('{"value":"old"}', encoding="utf-8")
    waits, calls = [], []
    def denied(*args):
        calls.append(args)
        raise windows_lock() if transient else PermissionError("not writable")
    monkeypatch.setattr(json_io.os, "replace", denied)
    monkeypatch.setattr(json_io.time, "sleep", waits.append)
    with pytest.raises(PermissionError):
        json_io.write_json_atomic(path, {"value": "new"})
    assert len(calls) == (5 if transient else 1)
    assert len(waits) == (4 if transient else 0)
    assert json.loads(path.read_text("utf-8")) == {"value": "old"}
    assert list(tmp_path.iterdir()) == [path]


@pytest.mark.parametrize("winerror", [32, 5, 33])
def test_read_bytes_atomic_retries_transient_windows_errors(tmp_path, monkeypatch, winerror):
    path = tmp_path / "state.json"
    path.write_bytes(b'{"value":"ok"}')
    original_open = Path.open
    attempts, waits = 0, []

    def flaky_open(self, mode="r", *args, **kwargs):
        nonlocal attempts
        if self == path and mode == "rb":
            attempts += 1
            if attempts <= 2:
                raise windows_lock(winerror)
        return original_open(self, mode, *args, **kwargs)

    monkeypatch.setattr(Path, "open", flaky_open)
    monkeypatch.setattr(json_io.time, "sleep", waits.append)
    assert json_io.read_bytes_atomic(path, max_bytes=1024) == b'{"value":"ok"}'
    assert attempts == 3 and waits == [0.01, 0.02]


def test_read_bytes_atomic_retries_windows_eacces_without_winerror(tmp_path, monkeypatch):
    path = tmp_path / "state.json"
    path.write_bytes(b"ok")
    original_open = Path.open
    attempts, waits = 0, []

    def eacces_once(self, mode="r", *args, **kwargs):
        nonlocal attempts
        if self == path and mode == "rb":
            attempts += 1
            if attempts == 1:
                raise PermissionError(errno.EACCES, "Permission denied")
        return original_open(self, mode, *args, **kwargs)

    monkeypatch.setattr(json_io.os, "name", "nt")
    monkeypatch.setattr(Path, "open", eacces_once)
    monkeypatch.setattr(json_io.time, "sleep", waits.append)
    assert json_io.read_bytes_atomic(path, max_bytes=1024) == b"ok"
    assert attempts == 2 and waits == [0.01]


def test_read_bytes_atomic_missing_exhausted_and_oversized(tmp_path, monkeypatch):
    missing = tmp_path / "missing.json"
    waits = []
    monkeypatch.setattr(json_io.time, "sleep", waits.append)
    assert json_io.read_bytes_atomic(missing, max_bytes=1024) is None
    assert waits == []

    locked = tmp_path / "locked.json"
    locked.write_bytes(b"data")
    original_open = Path.open

    def always_locked(self, mode="r", *args, **kwargs):
        if self == locked and mode == "rb":
            raise windows_lock(32)
        return original_open(self, mode, *args, **kwargs)

    monkeypatch.setattr(Path, "open", always_locked)
    with pytest.raises(PermissionError):
        json_io.read_bytes_atomic(locked, max_bytes=1024)
    assert waits == list(json_io._READ_RETRY_DELAYS)

    oversized = tmp_path / "oversized.json"
    oversized.write_bytes(b"012345")
    with pytest.raises(ValueError):
        json_io.read_bytes_atomic(oversized, max_bytes=4)


def test_read_bytes_atomic_concurrent_with_write_json_atomic(tmp_path):
    path = tmp_path / "state.json"
    json_io.write_json_atomic(path, {"seq": 0})
    stop = threading.Event()
    failures, reads = [], []

    def writer():
        seq = 1
        while not stop.is_set() and seq <= 40:
            try:
                json_io.write_json_atomic(path, {"seq": seq})
            except Exception as exc:  # pragma: no cover - asserted empty below
                failures.append(("write", exc))
            seq += 1

    def reader():
        while not stop.is_set():
            try:
                raw = json_io.read_bytes_atomic(path, max_bytes=64 * 1024)
                if raw is None:
                    failures.append(("missing", None))
                else:
                    reads.append(json.loads(raw)["seq"])
            except Exception as exc:  # pragma: no cover - asserted empty below
                failures.append(("read", exc))
            time.sleep(0.003)

    writer_thread = threading.Thread(target=writer)
    reader_threads = [threading.Thread(target=reader) for _ in range(3)]
    for thread in reader_threads:
        thread.start()
    writer_thread.start()
    writer_thread.join(timeout=10)
    stop.set()
    for thread in reader_threads:
        thread.join(timeout=5)
    assert not failures and reads


def test_write_json_atomic_retries_windows_eacces_without_winerror(tmp_path, monkeypatch):
    path = tmp_path / "state.json"
    json_io.write_json_atomic(path, {"value": "old"})
    replace = json_io.os.replace
    attempts, waits = 0, []

    def eacces_once(source, destination):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise PermissionError(errno.EACCES, "Permission denied")
        replace(source, destination)

    monkeypatch.setattr(json_io.os, "name", "nt")
    monkeypatch.setattr(json_io.os, "replace", eacces_once)
    monkeypatch.setattr(json_io.time, "sleep", waits.append)
    json_io.write_json_atomic(path, {"value": "new"})
    assert attempts == 2 and waits == [0.05]
    assert json.loads(path.read_text("utf-8")) == {"value": "new"}
    assert list(tmp_path.iterdir()) == [path]


@pytest.mark.skipif(sys.platform != "win32", reason="Windows FILE_SHARE_DELETE integration")
def test_windows_share_delete_opener_allows_atomic_replace_while_open(tmp_path):
    path = tmp_path / "state.json"
    json_io.write_json_atomic(path, {"value": "old"})
    with open(path, "rb", opener=json_io._windows_share_delete_opener) as handle:
        json_io.write_json_atomic(path, {"value": "new"})
        assert list(tmp_path.iterdir()) == [path]
        assert json.loads(handle.read()) == {"value": "old"}
        assert json.loads(json_io.read_bytes_atomic(path)) == {"value": "new"}


def test_atomic_io_ignores_monkeypatched_ctypes_windll(tmp_path, monkeypatch):
    path = tmp_path / "state.json"
    monkeypatch.setattr(ctypes, "WinDLL", lambda *_args, **_kwargs: SimpleNamespace(), raising=False)
    monkeypatch.setattr(ctypes, "get_last_error", lambda: 5, raising=False)
    json_io.write_json_atomic(path, {"value": 1})
    json_io.write_json_atomic(path, {"value": 2})
    assert json.loads(json_io.read_bytes_atomic(path)) == {"value": 2}
