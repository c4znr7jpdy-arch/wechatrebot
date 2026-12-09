"""Bounded HTTPS downloads shared by application and environment installers."""
from __future__ import annotations

import hashlib
import os
from pathlib import Path
import urllib.request

from .payload import ProgressCallback, sha256_file
from .update_errors import UpdateFailure
from .update_manifest import UpdateChannel, UpdateError, _safe_https_url


def download_verified(
    url: str,
    target: Path,
    *,
    size: int,
    sha256: str,
    channel: UpdateChannel,
    progress_callback: ProgressCallback | None = None,
    mirrors: tuple[str, ...] = (),
) -> None:
    urls: list[str] = []
    for candidate in (url, *mirrors):
        validated = _safe_https_url(candidate)
        if validated not in urls:
            urls.append(validated)
    if target.is_symlink() or target.is_junction():
        raise UpdateError("下载缓存不能是链接。")
    if target.is_file() and target.stat().st_size == size and sha256_file(target) == sha256:
        if progress_callback:
            progress_callback("download", size, size)
        return
    temporary = target.with_suffix(target.suffix + ".download")
    if temporary.is_symlink() or temporary.is_junction():
        raise UpdateError("下载临时文件不能是链接。")
    target.parent.mkdir(parents=True, exist_ok=True)
    last_error: Exception | None = None
    for candidate_url in urls:
        request = urllib.request.Request(
            candidate_url,
            headers={"Accept": "application/zip", "User-Agent": "WeChatReBot"},
        )
        try:
            digest, received = hashlib.sha256(), 0
            with urllib.request.urlopen(request, timeout=channel.request_timeout_seconds) as response, temporary.open("wb") as output:
                _safe_https_url(response.geturl())
                length = response.headers.get("Content-Length")
                if length is not None and int(length) != size:
                    raise UpdateError("更新包大小与发布清单不一致。")
                while chunk := response.read(1024 * 1024):
                    received += len(chunk)
                    if received > min(channel.max_package_bytes, size):
                        raise UpdateError("更新包下载体积超出发布清单。")
                    output.write(chunk)
                    digest.update(chunk)
                    if progress_callback:
                        progress_callback("download", received, size)
            if received != size:
                raise UpdateFailure("UPD-1002", "更新包下载不完整。")
            if digest.hexdigest().upper() != sha256:
                raise UpdateFailure("UPD-1003", "下载文件摘要和签名清单不一致。")
            os.replace(temporary, target)
            return
        except Exception as exc:
            last_error = exc
        finally:
            temporary.unlink(missing_ok=True)
    if last_error is not None:
        raise last_error
