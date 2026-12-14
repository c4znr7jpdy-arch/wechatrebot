"""Content-addressed application layers for fast A/B version assembly."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import stat
from typing import Callable, Iterable
import zipfile

from .install_paths import extended_windows_path
from .payload import (
    PayloadError,
    _checked_target,
    _copy_stream_and_hash,
    _is_runtime_user_data,
    _is_user_config,
    _is_user_managed,
    _safe_relative_path,
    _valid_digest,
)

LAYER_NAMES = ("code", "assets", "native")
LAYER_MANIFEST_FILE = "layer-manifest.json"
LARGE_DATA_ASSET_BYTES = 512 * 1024
MAX_LAYER_MANIFEST_BYTES = 32 * 1024 * 1024
MAX_LAYER_FILES = 100_000
MAX_LAYER_UNCOMPRESSED_BYTES = 4 * 1024**3

_ASSET_EXTENSIONS = frozenset({
    ".ttf", ".otf", ".woff", ".woff2", ".eot",
    ".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp", ".ico",
    ".mp3", ".wav", ".silk", ".ogg", ".mp4",
})
_ASSET_PREFIXES = (
    "app/engine/python/astrbot/dashboard/dist/",
    "app/astrbot/data/plugins/astrbot_plugin_qq_group_daily_analysis/pages/",
)
_EXCLUDED_EXACT = frozenset({
    "release-manifest.json",
    "version-manifest.json",
    LAYER_MANIFEST_FILE,
    "manager/wechatrebot.exe",
    "config/installed-payload.json",
    "legal/runtime-environment.json",
})


def _is_default_plugin_template(relative: Path) -> bool:
    parts = tuple(part.casefold() for part in relative.parts)
    return len(parts) > 4 and parts[:4] == ("app", "astrbot", "data", "config")


def _is_forbidden_slot_path(relative: Path) -> bool:
    normalized = relative.as_posix().casefold()
    if normalized in _EXCLUDED_EXACT:
        return True
    if relative.parts[0].casefold() == "runtime":
        return True
    if _is_user_managed(relative):
        return True
    if _is_default_plugin_template(relative):
        return False
    return _is_user_config(relative) or _is_runtime_user_data(relative)


def classify_application_path(relative_posix: str, *, size: int = 0) -> str | None:
    """Classify one staged application file into code, assets, native, or None."""
    relative = _safe_relative_path(relative_posix)
    if _is_forbidden_slot_path(relative):
        return None
    normalized = relative.as_posix().casefold()
    first = relative.parts[0].casefold()
    if normalized.startswith("app/bridge/vendor/") or (
        first == "app" and relative.suffix.casefold() in {".dll", ".exe", ".pyd"}
    ):
        return "native"
    if (
        relative.suffix.casefold() in _ASSET_EXTENSIONS
        or any(part.casefold() == "node_modules" for part in relative.parts)
        or any(normalized.startswith(prefix) for prefix in _ASSET_PREFIXES)
        or (size >= LARGE_DATA_ASSET_BYTES and relative.suffix.casefold() != ".py")
    ):
        return "assets"
    return "code"


def layer_content_id(files: Iterable[dict[str, object]]) -> str:
    """Return a deterministic uppercase SHA-256 over normalized file descriptors."""
    normalized: list[dict[str, object]] = []
    seen: set[str] = set()
    for item in files:
        relative = _safe_relative_path(item.get("path"))
        key = relative.as_posix().casefold()
        if key in seen:
            raise PayloadError(f"分层清单包含重复路径：{relative.as_posix()}")
        seen.add(key)
        digest = item.get("sha256")
        size = item.get("size")
        if not _valid_digest(digest) or type(size) is not int or size < 0:
            raise PayloadError(f"分层清单文件摘要或大小无效：{relative.as_posix()}")
        normalized.append({
            "path": key,
            "sha256": str(digest).upper(),
            "size": size,
        })
    normalized.sort(key=lambda entry: str(entry["path"]))
    canonical = json.dumps(normalized, ensure_ascii=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest().upper()


def _safe_shell_relative_path(value: object) -> Path:
    relative = _safe_relative_path(value)
    if any(os.path.isreserved(part) for part in relative.parts):
        raise PayloadError(f"运行壳路径包含 Windows 保留名称：{relative.as_posix()}")
    return relative


def extract_verified_layer(
    archive_path: str | Path,
    destination: str | Path,
    *,
    expected_layer: str,
    expected_id: str,
    allow_shell: bool = False,
    progress_callback: Callable[[str, int, int], None] | None = None,
) -> tuple[dict[str, object], ...]:
    """Extract and SHA-256-verify a signed layer archive in a single streaming pass."""
    if not _valid_digest(expected_id):
        raise PayloadError("分层校验标识无效。")
    expected_id = expected_id.upper()
    archive = Path(archive_path).expanduser().resolve()
    root = Path(destination).expanduser().resolve()
    if archive.is_symlink() or (hasattr(archive, "is_junction") and archive.is_junction()):
        raise PayloadError("分层更新包不能是链接。")
    if not archive.is_file():
        raise PayloadError(f"分层更新包不存在：{archive}")
    if root.is_symlink() or (hasattr(root, "is_junction") and root.is_junction()):
        raise PayloadError("分层安装目录不能是链接。")
    extended_windows_path(root).mkdir(parents=True, exist_ok=True)

    with zipfile.ZipFile(archive) as bundle:
        members: dict[str, zipfile.ZipInfo] = {}
        total_uncompressed = 0
        for info in bundle.infolist():
            if info.is_dir():
                continue
            relative = (
                _safe_shell_relative_path(info.filename)
                if allow_shell
                else _safe_relative_path(info.filename)
            )
            normalized = relative.as_posix()
            if normalized != info.filename:
                raise PayloadError(f"分层更新包路径格式不规范：{info.filename}")
            key = normalized.casefold()
            if key in members:
                raise PayloadError(f"分层更新包路径重复：{normalized}")
            mode = info.external_attr >> 16
            if stat.S_ISLNK(mode):
                raise PayloadError(f"分层更新包不能包含符号链接：{normalized}")
            if info.flag_bits & 0x1:
                raise PayloadError(f"分层更新包不能包含加密文件：{normalized}")
            total_uncompressed += info.file_size
            if len(members) >= MAX_LAYER_FILES or total_uncompressed > MAX_LAYER_UNCOMPRESSED_BYTES:
                raise PayloadError("分层更新包文件数量或体积超出限制。")
            members[key] = info

        manifest_info = members.get(LAYER_MANIFEST_FILE)
        if manifest_info is None or manifest_info.file_size > MAX_LAYER_MANIFEST_BYTES:
            raise PayloadError("分层更新包缺少有效的清单。")
        try:
            manifest = json.loads(bundle.read(manifest_info).decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise PayloadError("分层清单无法读取。") from exc
        if (
            not isinstance(manifest, dict)
            or manifest.get("schema_version") != 1
            or manifest.get("layer") != expected_layer
            or str(manifest.get("id") or "").upper() != expected_id
            or not isinstance(manifest.get("files"), list)
        ):
            raise PayloadError("分层清单标识或格式不匹配。")

        entries = manifest["files"]
        if len(entries) > MAX_LAYER_FILES:
            raise PayloadError("分层文件数量超出限制。")
        computed_id = layer_content_id(entries)
        if computed_id != expected_id:
            raise PayloadError("分层清单内容指纹与签名不一致。")

        planned: list[tuple[Path, zipfile.ZipInfo, str, int]] = []
        expected_keys = {LAYER_MANIFEST_FILE}
        seen_keys: set[str] = set()
        for entry in entries:
            if not isinstance(entry, dict):
                raise PayloadError("分层文件条目格式错误。")
            relative = (
                _safe_shell_relative_path(entry.get("path"))
                if allow_shell
                else _safe_relative_path(entry.get("path"))
            )
            if not allow_shell and _is_forbidden_slot_path(relative):
                raise PayloadError(f"分层更新包包含禁止路径：{relative.as_posix()}")
            key = relative.as_posix().casefold()
            info = members.get(key)
            if info is None or info.filename != relative.as_posix():
                raise PayloadError(f"分层文件缺失或路径不一致：{relative.as_posix()}")
            size = int(entry["size"])
            if info.file_size != size:
                raise PayloadError(f"分层文件大小与清单不一致：{relative.as_posix()}")
            seen_keys.add(key)
            expected_keys.add(key)
            planned.append((relative, info, str(entry["sha256"]).upper(), size))

        for key in seen_keys:
            parts = key.split("/")
            if any("/".join(parts[:index]) in seen_keys for index in range(1, len(parts))):
                raise PayloadError(f"分层路径存在文件与父目录冲突：{key}")
        extras = set(members) - expected_keys
        if extras:
            preview = "、".join(sorted(extras)[:5])
            raise PayloadError(f"分层更新包包含未登记文件：{preview}")

        extracted_records: list[dict[str, object]] = []
        total_files = len(planned)
        for index, (relative, info, expected_sha, expected_size) in enumerate(planned, start=1):
            target = _checked_target(root, relative)
            fs_target = extended_windows_path(target)
            if fs_target.exists() or fs_target.is_symlink() or (
                hasattr(fs_target, "is_junction") and fs_target.is_junction()
            ):
                raise PayloadError(f"分层文件目标路径已存在或与其他层冲突：{relative.as_posix()}")
            with bundle.open(info) as reader:
                actual_sha = _copy_stream_and_hash(reader, fs_target, max_bytes=expected_size)
            if fs_target.stat().st_size != expected_size or actual_sha != expected_sha:
                raise PayloadError(f"分层文件校验失败：{relative.as_posix()}")
            extracted_records.append({
                "path": relative.as_posix(),
                "sha256": expected_sha,
                "size": expected_size,
            })
            if progress_callback is not None:
                progress_callback("assemble", index, total_files)
        return tuple(extracted_records)


__all__ = [
    "LARGE_DATA_ASSET_BYTES",
    "LAYER_MANIFEST_FILE",
    "LAYER_NAMES",
    "classify_application_path",
    "extract_verified_layer",
    "layer_content_id",
]
