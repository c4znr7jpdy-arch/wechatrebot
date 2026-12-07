from __future__ import annotations

from collections.abc import Iterable
import ctypes
import errno
import json
import os
import struct
import sys
import tempfile
import time
from pathlib import Path
from typing import Any


_TRANSIENT_WINDOWS_ERRORS = frozenset({5, 32, 33})
_READ_RETRY_DELAYS = (0.01, 0.02, 0.04, 0.08, 0.16, 0.25, 0.5)
_DEFAULT_PATH_OPEN = Path.open
_DEFAULT_OS_REPLACE = os.replace
_INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value
_GENERIC_READ = 0x80000000
_DELETE = 0x00010000
_FILE_SHARE_ALL = 0x00000001 | 0x00000002 | 0x00000004
_OPEN_EXISTING = 3
_FILE_ATTRIBUTE_NORMAL = 0x00000080
_FILE_RENAME_INFO_EX = 22
_FILE_RENAME_FLAGS_POSIX = 0x01 | 0x02
_POSIX_RENAME_FALLBACK_ERRORS = frozenset({1, 50, 87})


def _is_transient_windows_error(exc: OSError) -> bool:
    if getattr(exc, "winerror", None) in _TRANSIENT_WINDOWS_ERRORS:
        return True
    return os.name == "nt" and isinstance(exc, PermissionError) and exc.errno == errno.EACCES


_is_transient_windows_read_error = _is_transient_windows_error


def _open_win32_handle(path: str | os.PathLike[str], access: int):
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    create_file = kernel32.CreateFileW
    create_file.argtypes = (
        ctypes.c_wchar_p,
        ctypes.c_uint32,
        ctypes.c_uint32,
        ctypes.c_void_p,
        ctypes.c_uint32,
        ctypes.c_uint32,
        ctypes.c_void_p,
    )
    create_file.restype = ctypes.c_void_p
    close_handle = kernel32.CloseHandle
    close_handle.argtypes = (ctypes.c_void_p,)
    close_handle.restype = ctypes.c_int

    handle = create_file(
        os.fspath(path),
        access,
        _FILE_SHARE_ALL,
        None,
        _OPEN_EXISTING,
        _FILE_ATTRIBUTE_NORMAL,
        None,
    )
    if handle in (None, 0, _INVALID_HANDLE_VALUE):
        raise ctypes.WinError(ctypes.get_last_error())
    return kernel32, handle, close_handle


def _windows_share_delete_opener(path: str | os.PathLike[str], _flags: int) -> int:
    """Open a Windows file handle allowing concurrent atomic replacements."""
    import msvcrt

    _, handle, close_handle = _open_win32_handle(path, _GENERIC_READ)
    try:
        return msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY)
    except BaseException:
        close_handle(handle)
        raise


def _windows_replace_posix(source: str | os.PathLike[str], destination: str | os.PathLike[str]) -> None:
    """Replace destination atomically on NTFS even when readers hold FILE_SHARE_DELETE handles."""
    kernel32, handle, close_handle = _open_win32_handle(source, _DELETE)
    set_file_info = kernel32.SetFileInformationByHandle
    set_file_info.argtypes = (ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p, ctypes.c_uint32)
    set_file_info.restype = ctypes.c_int

    dest_bytes = os.path.abspath(os.fspath(destination)).encode("utf-16-le")
    fmt = "<I4xQI" if ctypes.sizeof(ctypes.c_void_p) == 8 else "<III"
    raw = struct.pack(fmt, _FILE_RENAME_FLAGS_POSIX, 0, len(dest_bytes)) + dest_bytes + b"\x00\x00"
    buf = ctypes.create_string_buffer(raw, len(raw))
    err = 0
    try:
        if set_file_info(handle, _FILE_RENAME_INFO_EX, buf, len(raw)) == 0:
            err = ctypes.get_last_error()
    finally:
        close_handle(handle)

    if err:
        if err in _POSIX_RENAME_FALLBACK_ERRORS:
            os.replace(source, destination)
            return
        raise ctypes.WinError(err)


def _replace_file_atomic(source: str, destination: Path) -> None:
    if sys.platform == "win32" and os.replace is _DEFAULT_OS_REPLACE:
        _windows_replace_posix(source, destination)
        return
    os.replace(source, destination)


def _open_read_bytes(path: Path):
    if sys.platform == "win32" and Path.open is _DEFAULT_PATH_OPEN:
        return open(path, "rb", opener=_windows_share_delete_opener)
    return path.open("rb")


def read_bytes_atomic(path: Path, *, max_bytes: int | None = None) -> bytes | None:
    """Read a file safely across concurrent atomic replacements on Windows.

    Returns None only on FileNotFoundError; never uses Path.exists(), which
    swallows PermissionError as a missing file.
    """
    for attempt in range(len(_READ_RETRY_DELAYS) + 1):
        try:
            with _open_read_bytes(path) as handle:
                if max_bytes is None:
                    return handle.read()
                data = handle.read(max_bytes + 1)
                if len(data) > max_bytes:
                    raise ValueError("file exceeds maximum allowed size")
                return data
        except FileNotFoundError:
            return None
        except OSError as exc:
            if not _is_transient_windows_error(exc) or attempt == len(_READ_RETRY_DELAYS):
                raise
            time.sleep(_READ_RETRY_DELAYS[attempt])
    raise AssertionError("unreachable")


def write_json_atomic(path: Path, payload: Any) -> None:
    """Write JSON without exposing readers to a partially written file."""
    rendered = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    write_text_atomic(path, rendered)


def write_text_atomic(path: Path, rendered: str | Iterable[str]) -> None:
    """Replace a UTF-8 file atomically, including structured line logs."""
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=path.parent
    )
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as handle:
            if isinstance(rendered, str):
                handle.write(rendered)
            else:
                handle.writelines(rendered)
            handle.flush()
            os.fsync(handle.fileno())
        # Windows indexers and scanners can briefly deny replacement even
        # after our own handles are closed. Keep each attempt atomic and
        # bounded; never fall back to truncating the destination in place.
        for attempt in range(5):
            try:
                _replace_file_atomic(temporary_name, path)
                break
            except OSError as exc:
                if not _is_transient_windows_error(exc) or attempt == 4:
                    raise
                time.sleep(0.05 * 2 ** attempt)
    except Exception:
        try:
            os.unlink(temporary_name)
        except FileNotFoundError:
            pass
        raise
