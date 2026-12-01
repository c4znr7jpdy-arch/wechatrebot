from __future__ import annotations

from collections.abc import Iterable
import errno
import json
import os
import tempfile
import time
from pathlib import Path
from typing import Any


_TRANSIENT_WINDOWS_ERRORS = frozenset({5, 32, 33})
_READ_RETRY_DELAYS = (0.01, 0.02, 0.04, 0.08, 0.16, 0.25)


def _is_transient_windows_read_error(exc: OSError) -> bool:
    if getattr(exc, "winerror", None) in _TRANSIENT_WINDOWS_ERRORS:
        return True
    return os.name == "nt" and isinstance(exc, PermissionError) and exc.errno == errno.EACCES


def read_bytes_atomic(path: Path, *, max_bytes: int | None = None) -> bytes | None:
    """Read a file safely across concurrent atomic replacements on Windows.

    Returns None only on FileNotFoundError; never uses Path.exists(), which
    swallows PermissionError as a missing file.
    """
    for attempt in range(len(_READ_RETRY_DELAYS) + 1):
        try:
            with path.open("rb") as handle:
                if max_bytes is None:
                    return handle.read()
                data = handle.read(max_bytes + 1)
                if len(data) > max_bytes:
                    raise ValueError("file exceeds maximum allowed size")
                return data
        except FileNotFoundError:
            return None
        except OSError as exc:
            if not _is_transient_windows_read_error(exc) or attempt == len(_READ_RETRY_DELAYS):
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
                os.replace(temporary_name, path)
                break
            except OSError as exc:
                if getattr(exc, "winerror", None) not in {5, 32, 33} or attempt == 4:
                    raise
                time.sleep(0.05 * 2 ** attempt)
    except Exception:
        try:
            os.unlink(temporary_name)
        except FileNotFoundError:
            pass
        raise
