"""Opaque media/{id} registry and streaming disk-cached proxy for twimg.com."""
from __future__ import annotations

import asyncio
from collections import OrderedDict
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import time
from typing import Callable
from urllib.parse import urlsplit

import aiohttp

ALLOWED_MEDIA_HOSTS = frozenset({
    "pbs.twimg.com",
    "video.twimg.com",
    "abs.twimg.com",
})
MEDIA_KINDS = frozenset({"avatar", "image", "video"})
MEDIA_ID_RE = re.compile(r"[a-f0-9]{24}")
MEDIA_MAX_BYTES = {
    "avatar": 2 * 1024 * 1024,
    "image": 15 * 1024 * 1024,
    "video": 25 * 1024 * 1024,
}
MEDIA_REGISTRY_TTL = {
    "avatar": 24 * 3600,
    "image": 12 * 3600,
    "video": 4 * 3600,
}
MEDIA_DISK_TTL = {
    "avatar": 24 * 3600,
    "image": 6 * 3600,
    "video": 2 * 3600,
}
DEFAULT_MAX_DISK_BYTES = int(1.5 * 1024 * 1024 * 1024)
MAX_REGISTRY_ENTRIES = 20_000
_BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


class MediaError(RuntimeError):
    def __init__(self, code: str, message: str, status: int) -> None:
        self.code = code
        self.status = status
        super().__init__(message)


@dataclass(frozen=True, slots=True)
class RegisteredMedia:
    media_id: str
    url: str
    kind: str
    expires_at: float


@dataclass(frozen=True, slots=True)
class CachedMediaFile:
    path: Path
    content_type: str
    size: int


def is_allowed_media_url(url: str) -> bool:
    if not isinstance(url, str):
        return False
    value = url.strip()
    if not value or len(value) > 2048 or any(ord(ch) < 33 for ch in value):
        return False
    parts = urlsplit(value)
    if parts.scheme != "https" or parts.username is not None or parts.password is not None:
        return False
    host = (parts.hostname or "").lower()
    if host not in ALLOWED_MEDIA_HOSTS:
        return False
    if parts.port not in (None, 443):
        return False
    return bool(parts.path and parts.path.startswith("/"))


def _content_type_allowed(kind: str, content_type: str) -> bool:
    ct = (content_type or "").split(";", 1)[0].strip().lower()
    if kind in {"avatar", "image"}:
        return ct.startswith("image/")
    if kind == "video":
        return ct.startswith("video/") or ct == "application/octet-stream"
    return False


class MediaStore:
    """Registers parsed tweet media URLs as opaque IDs and streams them via a bounded disk LRU."""

    def __init__(
        self,
        cache_dir: Path,
        proxy_pool,
        *,
        public_base_url: str = "",
        max_disk_bytes: int = DEFAULT_MAX_DISK_BYTES,
        max_bytes_override: dict[str, int] | None = None,
        clock: Callable[[], float] = time.time,
        session_getter: Callable[[], aiohttp.ClientSession] | None = None,
    ) -> None:
        self.cache_dir = Path(cache_dir)
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.proxy_pool = proxy_pool
        self.public_base_url = public_base_url.rstrip("/")
        self.max_disk_bytes = max(1024 * 1024, int(max_disk_bytes))
        self.max_bytes = {**MEDIA_MAX_BYTES, **(max_bytes_override or {})}
        self.clock = clock
        self._session_getter = session_getter
        self._registry: OrderedDict[str, RegisteredMedia] = OrderedDict()
        self._inflight: dict[str, asyncio.Task[CachedMediaFile]] = {}
        self._disk_lock = asyncio.Lock()

    def register(self, url: str, kind: str) -> str:
        """Register an allowlisted upstream media URL and return its relay URL/path."""
        if kind not in MEDIA_KINDS or not is_allowed_media_url(url):
            return ""
        cleaned = url.strip()
        media_id = hashlib.sha256(f"{kind}:{cleaned}".encode("utf-8")).hexdigest()[:24]
        now = self.clock()
        entry = RegisteredMedia(
            media_id=media_id,
            url=cleaned,
            kind=kind,
            expires_at=now + MEDIA_REGISTRY_TTL[kind],
        )
        self._registry[media_id] = entry
        self._registry.move_to_end(media_id)
        while len(self._registry) > MAX_REGISTRY_ENTRIES:
            self._registry.popitem(last=False)
        path = f"/v1/twitter/media/{media_id}"
        return f"{self.public_base_url}{path}" if self.public_base_url else path

    def lookup(self, media_id: str) -> RegisteredMedia:
        if not isinstance(media_id, str) or not MEDIA_ID_RE.fullmatch(media_id):
            raise MediaError("media_not_found", "媒体资源不存在或已过期。", 404)
        entry = self._registry.get(media_id)
        if entry is None or entry.expires_at <= self.clock():
            self._registry.pop(media_id, None)
            raise MediaError("media_not_found", "媒体资源不存在或已过期。", 404)
        return entry

    def _bin_path(self, media_id: str) -> Path:
        return self.cache_dir / f"{media_id}.bin"

    def _meta_path(self, media_id: str) -> Path:
        return self.cache_dir / f"{media_id}.meta"

    def _read_cached(self, entry: RegisteredMedia) -> CachedMediaFile | None:
        bin_path = self._bin_path(entry.media_id)
        meta_path = self._meta_path(entry.media_id)
        if not bin_path.is_file() or not meta_path.is_file():
            return None
        try:
            meta = json.loads(meta_path.read_text("utf-8"))
            cached_at = float(meta["cached_at"])
            content_type = str(meta["content_type"])
            size = int(meta["size"])
            if self.clock() - cached_at > MEDIA_DISK_TTL[entry.kind]:
                self._unlink_pair(entry.media_id)
                return None
            stat = bin_path.stat()
            if stat.st_size != size or size <= 0 or size > self.max_bytes[entry.kind]:
                self._unlink_pair(entry.media_id)
                return None
            try:
                bin_path.touch()
            except OSError:
                pass
            return CachedMediaFile(path=bin_path, content_type=content_type, size=size)
        except (OSError, ValueError, KeyError, TypeError):
            self._unlink_pair(entry.media_id)
            return None

    def _unlink_pair(self, media_id: str) -> None:
        self._bin_path(media_id).unlink(missing_ok=True)
        self._meta_path(media_id).unlink(missing_ok=True)

    def prune_disk(self, reserve_bytes: int = 0) -> None:
        now = self.clock()
        items: list[tuple[str, int, int]] = []
        total = 0
        for child in list(self.cache_dir.iterdir()):
            if child.suffix == ".tmp":
                try:
                    if now - child.stat().st_mtime > 300:
                        child.unlink(missing_ok=True)
                except OSError:
                    pass
                continue
            if child.suffix != ".bin":
                continue
            media_id = child.stem
            if not MEDIA_ID_RE.fullmatch(media_id):
                continue
            meta_path = self._meta_path(media_id)
            try:
                st = child.stat()
                if not meta_path.is_file():
                    child.unlink(missing_ok=True)
                    continue
                meta = json.loads(meta_path.read_text("utf-8"))
                kind = str(meta.get("kind", "image"))
                ttl = MEDIA_DISK_TTL.get(kind, 6 * 3600)
                if now - float(meta.get("cached_at", 0)) > ttl:
                    self._unlink_pair(media_id)
                    continue
                total += st.st_size
                items.append((media_id, st.st_mtime_ns, st.st_size))
            except (OSError, ValueError, TypeError):
                self._unlink_pair(media_id)
        if total + reserve_bytes <= self.max_disk_bytes:
            return
        items.sort(key=lambda row: row[1])
        for media_id, _, size in items:
            if total + reserve_bytes <= self.max_disk_bytes:
                break
            self._unlink_pair(media_id)
            total -= size

    async def resolve(self, media_id: str) -> tuple[RegisteredMedia, CachedMediaFile]:
        entry = self.lookup(media_id)
        cached = await asyncio.to_thread(self._read_cached, entry)
        if cached is not None:
            return entry, cached

        task = self._inflight.get(media_id)
        if task is None:
            task = asyncio.create_task(self._download_and_cache(entry))
            self._inflight[media_id] = task
        try:
            result = await asyncio.shield(task)
            return entry, result
        finally:
            if self._inflight.get(media_id) is task and task.done():
                self._inflight.pop(media_id, None)

    async def _download_and_cache(self, entry: RegisteredMedia) -> CachedMediaFile:
        if self._session_getter is None:
            raise MediaError("service_unavailable", "媒体下载客户端未初始化。", 503)
        session = self._session_getter()
        limit = self.max_bytes[entry.kind]
        tried: set[str] = set()
        last_error: MediaError | None = None

        for _ in range(min(2, self.proxy_pool.size)):
            exit_node = self.proxy_pool.pick(purpose="general", exclude=tried)
            if exit_node is None:
                break
            tried.add(exit_node.url)
            proxy_arg = exit_node.url or None
            tmp_path = self.cache_dir / f".{entry.media_id}.{secrets.token_hex(6)}.tmp"
            try:
                target_url = entry.url
                # Follow at most 2 redirects, re-validating the allowlist on each hop.
                for hop in range(3):
                    async with session.get(
                        target_url,
                        proxy=proxy_arg,
                        allow_redirects=False,
                        headers={"User-Agent": _BROWSER_UA, "Accept-Encoding": "identity"},
                        timeout=aiohttp.ClientTimeout(total=45 if entry.kind == "video" else 20, sock_connect=8, sock_read=20),
                    ) as resp:
                        if resp.status in {301, 302, 303, 307, 308}:
                            location = resp.headers.get("Location", "")
                            if hop == 2 or not is_allowed_media_url(location):
                                raise MediaError("media_forbidden", "上游媒体重定向到非白名单域名。", 502)
                            target_url = location
                            continue
                        if resp.status == 404:
                            raise MediaError("media_not_found", "上游媒体已不存在。", 404)
                        if resp.status == 429:
                            self.proxy_pool.mark_rate_limited(exit_node, purpose="general")
                            last_error = MediaError("upstream_rate_limited", "上游媒体限流，请稍后重试。", 503)
                            break
                        if resp.status != 200:
                            self.proxy_pool.mark_error(exit_node, purpose="general")
                            last_error = MediaError("upstream_error", "上游媒体暂不可用。", 502)
                            break

                        content_type = resp.headers.get("Content-Type", "")
                        if not _content_type_allowed(entry.kind, content_type):
                            raise MediaError("media_invalid", "上游返回了不支持的媒体类型。", 502)
                        declared = resp.headers.get("Content-Length", "")
                        if declared.isdigit() and int(declared) > limit:
                            raise MediaError("media_too_large", f"媒体文件超过单文件上限（{limit // (1024 * 1024)} MiB）。", 413)

                        written = 0
                        with tmp_path.open("wb") as handle:
                            async for chunk in resp.content.iter_chunked(65536):
                                written += len(chunk)
                                if written > limit:
                                    raise MediaError(
                                        "media_too_large",
                                        f"媒体文件超过单文件上限（{limit // (1024 * 1024)} MiB）。",
                                        413,
                                    )
                                handle.write(chunk)
                        if written <= 0:
                            raise MediaError("media_invalid", "上游媒体内容为空。", 502)

                        clean_ct = content_type.split(";", 1)[0].strip().lower()
                        async with self._disk_lock:
                            await asyncio.to_thread(self.prune_disk, written)
                            meta_tmp = self.cache_dir / f".{entry.media_id}.{secrets.token_hex(6)}.meta.tmp"
                            try:
                                meta_tmp.write_text(
                                    json.dumps({
                                        "kind": entry.kind,
                                        "content_type": clean_ct,
                                        "size": written,
                                        "cached_at": self.clock(),
                                    }),
                                    encoding="utf-8",
                                )
                                os.replace(tmp_path, self._bin_path(entry.media_id))
                                os.replace(meta_tmp, self._meta_path(entry.media_id))
                            finally:
                                meta_tmp.unlink(missing_ok=True)
                        self.proxy_pool.mark_success(exit_node)
                        return CachedMediaFile(
                            path=self._bin_path(entry.media_id),
                            content_type=clean_ct,
                            size=written,
                        )
            except MediaError:
                tmp_path.unlink(missing_ok=True)
                raise
            except (aiohttp.ClientError, TimeoutError, OSError):
                tmp_path.unlink(missing_ok=True)
                self.proxy_pool.mark_error(exit_node, purpose="general")
                last_error = MediaError("upstream_error", "上游媒体连接超时，请稍后重试。", 503)

        raise last_error or MediaError("upstream_error", "上游媒体暂不可用。", 503)

    def stats(self) -> dict:
        disk_bytes = 0
        files = 0
        for child in self.cache_dir.iterdir():
            if child.suffix == ".bin":
                try:
                    disk_bytes += child.stat().st_size
                    files += 1
                except OSError:
                    pass
        return {
            "registered": len(self._registry),
            "cached_files": files,
            "cached_bytes": disk_bytes,
            "max_disk_bytes": self.max_disk_bytes,
        }
