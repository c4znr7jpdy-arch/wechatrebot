from __future__ import annotations

import base64
from dataclasses import dataclass, replace
from datetime import datetime, timezone
import hashlib
from importlib import resources
import json
import os
import math
import re
from pathlib import Path, PurePosixPath, PureWindowsPath
import shutil
import stat
import subprocess
import sys
import threading
import time
from typing import Callable
import urllib.error
import urllib.parse
import urllib.request
import uuid
import zipfile

from packaging.version import InvalidVersion, Version

from .install_paths import INSTALL_MARKER
from .install_paths import extended_windows_path as _extended_windows_path
from .json_io import write_json_atomic
from .payload import (
    COPY_BACKUP_PATHS,
    PayloadError,
    _checked_target,
    _manifest_specs,
    _read_directory_manifest,
    _read_installed_manifest_for_merge,
    _replace_file,
    _valid_digest,
    install_payload,
    installed_payload_fingerprint,
    payload_relative_paths,
    payload_requires_runtime_stop,
    sha256_file as sha256_file,  # Retain the existing caller/test import surface.
    validate_incremental_base,
    verify_payload,
)
from .single_instance import SingleInstanceLock
from .update_cache import (
    UPDATE_CACHE_MAX_AGE_SECONDS,
    has_update_cache_receipt,
    record_update_archive,
    restore_update_archive,
)
from .update_errors import UpdateFailure
from .update_download import download_verified
from .update_logger import UpdateLogger
from .update_rollback import (
    UpdateFileBackup,
    restore_update_targets as _restore_update_targets,
    snapshot_update_targets as _snapshot_update_targets,
    update_target_paths as _update_target_paths,
)
# Re-export manifest contracts for existing callers; installation I/O stays here.
from .update_manifest import (
    ABLayerSpec as ABLayerSpec,
    ABReleaseSpec as ABReleaseSpec,
    ABShellSpec as ABShellSpec,
    PRODUCT_ID as PRODUCT_ID,
    MAX_UNCOMPRESSED_BYTES as MAX_UNCOMPRESSED_BYTES,
    MAX_INCREMENTAL_PACKAGES as MAX_INCREMENTAL_PACKAGES,
    PackageSource as PackageSource,
    UpdateError as UpdateError,
    MandatoryUpdateUnavailable as MandatoryUpdateUnavailable,
    UpdateChannel as UpdateChannel,
    UpdateRelease as UpdateRelease,
    _safe_https_url as _safe_https_url,
    _safe_mirrors as _safe_mirrors,
    candidate_release_urls as candidate_release_urls,
    canonical_manifest_bytes as canonical_manifest_bytes,
    _verify_manifest_signature as _verify_manifest_signature,
    _manifest_release_metadata as _manifest_release_metadata,
    _manifest_package_fields as _manifest_package_fields,
    _manifest_package_releases as _manifest_package_releases,
    _component_only_manifest as _component_only_manifest,
    manifest_package_releases as manifest_package_releases,
    is_newer_update as is_newer_update,
)
from .windows_process_job import OwnedProcess, ProcessTreeStopError, start_owned_process


UPDATE_RESULT_FILE = "update-result.json"
UPDATE_JOURNAL_FILE = "update-journal.json"
UPDATE_STARTUP_TIMEOUT_SECONDS = 90
MAX_MANIFEST_BYTES = 1024 * 1024
MAX_ARCHIVE_FILES = 200_000
ProgressCallback = Callable[[str, int, int], None]


@dataclass(frozen=True, slots=True)
class PreparedUpdate:
    release: UpdateRelease
    working_root: Path
    payload_root: Path
    archive_path: Path


@dataclass(frozen=True, slots=True)
class UpdatePlan:
    plan_path: Path
    helper_executable: Path
    automatic_install: bool = False
    update_id: str = ""


def _read_json_object(path: Path) -> dict[str, object]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError) as exc:
        raise UpdateError(f"更新配置无法读取：{exc}") from exc
    if not isinstance(payload, dict):
        raise UpdateError("更新配置格式错误。")
    return payload


def _embedded_channel_payload() -> dict[str, object]:
    try:
        text = (
            resources.files("wechatrebot_manager")
            .joinpath("update-channel.json")
            .read_text(encoding="utf-8")
        )
        payload = json.loads(text)
    except (OSError, TypeError, json.JSONDecodeError) as exc:
        raise UpdateError(f"内置更新配置无法读取：{exc}") from exc
    if not isinstance(payload, dict):
        raise UpdateError("内置更新配置格式错误。")
    return payload


def load_update_channel(install_root: str | Path | None = None) -> UpdateChannel:
    payload = _embedded_channel_payload()
    if payload.get("schema_version") != 1:
        raise UpdateError("不支持的更新配置版本。")
    manifest_url = _safe_https_url(payload.get("manifest_url"), allow_empty=True)
    mirror_base_urls = _safe_mirrors(payload.get("mirror_base_urls"))
    check_interval = payload.get("check_interval_seconds", 600)
    timeout = payload.get("request_timeout_seconds", 20)
    if install_root is not None:
        override_path = (
            Path(install_root).expanduser().resolve()
            / "config"
            / "update-channel.json"
        )
        if override_path.is_file():
            override = _read_json_object(override_path)
            if override.get("schema_version") != 1:
                raise UpdateError("本机更新配置版本不受支持。")
            manifest_url = _safe_https_url(
                override.get("manifest_url", manifest_url), allow_empty=True
            )
            if "mirror_base_urls" in override:
                mirror_base_urls = _safe_mirrors(override.get("mirror_base_urls"))
            check_interval = override.get(
                "check_interval_seconds", check_interval
            )
            timeout = override.get("request_timeout_seconds", timeout)
    try:
        public_key = base64.b64decode(
            str(payload["public_key_base64"]), validate=True
        )
        key_id = str(payload["key_id"]).strip()
        channel = str(payload.get("channel") or "stable").strip()
        check_interval_int = int(check_interval)
        timeout_int = int(timeout)
        max_package_bytes = int(payload.get("max_package_bytes", 2 * 1024**3))
    except (KeyError, TypeError, ValueError) as exc:
        raise UpdateError("更新配置缺少可信公钥或限制参数。") from exc
    expected_key_id = hashlib.sha256(public_key).hexdigest().upper()[:16]
    if len(public_key) != 32 or key_id != expected_key_id:
        raise UpdateError("更新公钥指纹不匹配。")
    if not channel or not (300 <= check_interval_int <= 604_800):
        raise UpdateError("更新检查间隔无效。")
    if not (5 <= timeout_int <= 120):
        raise UpdateError("更新请求超时无效。")
    if not (1024 * 1024 <= max_package_bytes <= 8 * 1024**3):
        raise UpdateError("更新包大小限制无效。")
    return UpdateChannel(
        manifest_url=manifest_url,
        channel=channel,
        key_id=key_id,
        public_key=public_key,
        check_interval_seconds=check_interval_int,
        request_timeout_seconds=timeout_int,
        max_package_bytes=max_package_bytes,
        mirror_base_urls=mirror_base_urls,
    )


def installed_release_identity(
    install_root: str | Path, manager_version: str
) -> tuple[str, int]:
    """Read the installed component release without letting stale records downgrade the manager."""
    fallback = (manager_version, 0)
    root = Path(install_root).expanduser().resolve()
    from .version_slots import active_release_identity

    slot_identity = active_release_identity(root)
    if slot_identity is not None:
        recorded, slot_build = slot_identity
        try:
            version = Version(recorded)
            if str(version) == recorded and version >= Version(manager_version):
                return recorded, slot_build
        except (TypeError, ValueError, InvalidVersion):
            pass
    try:
        manifest = _read_installed_manifest_for_merge(root)
        recorded = manifest.get("release_version")
        if not isinstance(recorded, str):
            return fallback
        version = Version(recorded)
        if str(version) != recorded or version < Version(manager_version):
            return fallback
        return recorded, manifest.get("release_build", 0)
    except (OSError, PayloadError, TypeError, ValueError, InvalidVersion):
        return fallback


def parse_update_manifest(
    payload: dict[str, object],
    channel: UpdateChannel,
    *,
    current_version: str,
    current_build: int = 0,
    current_fingerprint: str = "",
    install_root: str | Path | None = None,
) -> UpdateRelease | None:
    metadata = _manifest_release_metadata(payload, channel)
    try:
        current = Version(current_version)
    except (TypeError, ValueError, InvalidVersion) as exc:
        raise UpdateError("更新版本格式错误。") from exc
    component_only = _component_only_manifest(payload)
    releases = _manifest_package_releases(payload, channel, metadata) if component_only else ()
    latest = Version(metadata["version"])
    minimum = Version(metadata["minimum_supported_version"])
    build = metadata["build"]
    if current < minimum and latest <= current:
        raise MandatoryUpdateUnavailable("当前版本低于最低支持版本，但更新清单未提供可用的新版本。")
    if not is_newer_update(metadata["version"], build, current_version=current_version, current_build=current_build):
        return None
    releases = releases or _manifest_package_releases(payload, channel, metadata)
    selected = releases[0]
    if install_root is not None and (component_only or len(releases) > 1):
        try:
            current_fingerprint = installed_payload_fingerprint(install_root)
        except (OSError, PayloadError, ValueError):
            # Legacy releases can fall back; components require an exact base.
            current_fingerprint = ""
    fingerprint = current_fingerprint.upper() if _valid_digest(current_fingerprint) else ""
    for candidate in releases if component_only else releases[1:]:
        if (
            candidate.base_fingerprint == fingerprint
            and (component_only or candidate.package_size < selected.package_size)
        ):
            selected = candidate
            break
    else:
        if component_only:
            raise UpdateError("当前安装基线没有匹配的组件更新包，请联系技术支持获取适配当前安装的更新；未下载任何更新包。")
    if selected.ab_release is not None and install_root is not None:
        from .ab_update import estimate_ab_download_size
        from .runtime_manifest import environment_receipt_matches

        delta_size = estimate_ab_download_size(selected.ab_release, install_root)
        env_id = selected.ab_release.runtime_environment_id
        env_size = (
            0
            if env_id and environment_receipt_matches(env_id, install_root)
            else selected.environment_size
        )
        return replace(
            selected,
            package_kind="ab_layered",
            package_size=delta_size,
            environment_size=env_size,
            mandatory=selected.mandatory or current < minimum,
        )
    return replace(selected, mandatory=selected.mandatory or current < minimum)


def _read_limited(response, limit: int) -> bytes:
    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = response.read(min(64 * 1024, limit + 1 - total))
        if not chunk:
            break
        chunks.append(chunk)
        total += len(chunk)
        if total > limit:
            raise UpdateError("更新清单过大。")
    return b"".join(chunks)


def fresh_stable_manifest_url(url: str, *, mirror_base_urls: tuple[str, ...] = ()) -> str:
    """Avoid cached redirects or edge caches after replacing the fixed stable manifest asset."""
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme != "https" or parsed.fragment:
        return url
    is_github_stable = (
        parsed.netloc == "github.com"
        and bool(re.fullmatch(
            r"/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+/releases/download/stable/stable\.json",
            parsed.path,
        ))
    )
    is_configured_mirror_stable = any(
        url == f"{base.rstrip('/')}/stable/stable.json"
        for base in mirror_base_urls
    )
    if not (is_github_stable or is_configured_mirror_stable):
        return url
    query = f"{parsed.query}&" if parsed.query else ""
    return urllib.parse.urlunsplit(parsed._replace(query=query + "_wrb_check=" + uuid.uuid4().hex))


def check_for_update(
    channel: UpdateChannel,
    *,
    current_version: str,
    current_build: int = 0,
    install_root: str | Path | None = None,
) -> UpdateRelease | None:
    if not channel.enabled:
        return None
    candidates = candidate_release_urls(channel.manifest_url, channel)
    last_error: UpdateError | None = None
    for index, candidate_url in enumerate(candidates):
        is_last = index + 1 >= len(candidates)
        attempts = 3 if is_last else 2
        content: bytes | None = None
        last_exc: Exception | None = None
        for attempt in range(attempts):
            request = urllib.request.Request(
                fresh_stable_manifest_url(candidate_url, mirror_base_urls=channel.mirror_base_urls),
                headers={
                    "Accept": "application/json",
                    "User-Agent": f"WeChatReBot/{current_version}",
                    "Cache-Control": "no-cache",
                },
            )
            try:
                with urllib.request.urlopen(
                    request, timeout=channel.request_timeout_seconds
                ) as response:
                    _safe_https_url(response.geturl())
                    content = _read_limited(response, MAX_MANIFEST_BYTES)
                break
            except urllib.error.HTTPError as exc:
                last_exc = exc
                if 400 <= exc.code < 500:
                    break
            except (OSError, urllib.error.URLError, ValueError) as exc:
                last_exc = exc
                if isinstance(exc, ValueError) and not isinstance(exc, OSError):
                    break
            if attempt + 1 < attempts:
                time.sleep(0.3 * (attempt + 1))
        if content is None:
            last_error = UpdateError(f"暂时无法连接更新服务：{last_exc}")
            if is_last:
                raise last_error from last_exc
            continue
        try:
            payload = json.loads(content.decode("utf-8-sig"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            last_error = UpdateError("更新清单不是有效 JSON。")
            if is_last:
                raise last_error from exc
            continue
        if not isinstance(payload, dict):
            last_error = UpdateError("更新清单根节点格式错误。")
            if is_last:
                raise last_error
            continue
        try:
            release = parse_update_manifest(
                payload,
                channel,
                current_version=current_version,
                current_build=current_build,
                install_root=install_root,
            )
        except UpdateError as exc:
            last_error = exc
            if is_last:
                raise
            continue
        if release is not None:
            from .update_message import load_update_message

            message = load_update_message(channel, version=release.version,
                                          manifest_sha256=hashlib.sha256(content).hexdigest())
            if message is not None:
                release = replace(release, title=message["title"], notes=(message["notes"],))
        return release
    raise last_error or UpdateError("暂时无法连接更新服务。")


def _safe_archive_path(value: str) -> Path:
    if not value or "\\" in value:
        raise UpdateError("更新包包含不安全路径。")
    posix = PurePosixPath(value)
    windows = PureWindowsPath(value)
    if (
        posix.is_absolute()
        or windows.is_absolute()
        or windows.drive
        or any(part in {"", ".", ".."} for part in posix.parts)
        or not posix.parts
        or posix.parts[0] != "payload"
    ):
        raise UpdateError(f"更新包路径越界：{value}")
    if any(os.path.isreserved(part) for part in posix.parts):
        raise UpdateError(f"更新包包含 Windows 保留路径：{value}")
    return Path(*posix.parts)


def _path_within(path: Path, parent: Path) -> bool:
    """Compare paths consistently when one side uses a Win32 extended prefix."""
    try:
        _extended_windows_path(path).relative_to(_extended_windows_path(parent))
        return True
    except ValueError:
        return False


def extract_update_archive(
    archive_path: str | Path,
    destination: str | Path,
    *,
    progress_callback: ProgressCallback | None = None,
) -> Path:
    archive = Path(archive_path).expanduser().resolve()
    root = Path(destination).expanduser().resolve()
    root.mkdir(parents=True, exist_ok=True)
    try:
        with zipfile.ZipFile(archive) as package:
            items = package.infolist()
            if not items or len(items) > MAX_ARCHIVE_FILES:
                raise UpdateError("更新包文件数量异常。")
            total_size = sum(item.file_size for item in items)
            if total_size > MAX_UNCOMPRESSED_BYTES:
                raise UpdateError("更新包展开后体积超出限制。")
            planned: list[tuple[zipfile.ZipInfo, Path]] = []
            for item in items:
                relative = _safe_archive_path(item.filename)
                mode = item.external_attr >> 16
                if stat.S_ISLNK(mode):
                    raise UpdateError("更新包不能包含符号链接。")
                planned.append((item, relative))

            # ZIP entries can legitimately be longer than the legacy Win32
            # MAX_PATH limit once the update's temporary directories are added.
            # Keep normal paths for ordinary archives and opt into the extended
            # namespace only when an entry needs it.
            filesystem_root = root
            if os.name == "nt" and any(
                len(str(root / relative)) >= 248 for _item, relative in planned
            ):
                filesystem_root = _extended_windows_path(root)

            for index, (item, relative) in enumerate(planned, start=1):
                target = filesystem_root / relative
                if not _path_within(target, filesystem_root):
                    raise UpdateError("更新包文件越过暂存目录。")
                if item.is_dir():
                    target.mkdir(parents=True, exist_ok=True)
                else:
                    target.parent.mkdir(parents=True, exist_ok=True)
                    with package.open(item) as source, target.open("wb") as output:
                        shutil.copyfileobj(source, output, length=1024 * 1024)
                if progress_callback is not None:
                    progress_callback("extract", index, len(items))
    except (OSError, zipfile.BadZipFile, zipfile.LargeZipFile) as exc:
        raise UpdateError(f"更新包无法展开：{exc}") from exc
    payload_root = filesystem_root / "payload"
    if not payload_root.is_dir():
        raise UpdateError("更新包缺少 payload 目录。")
    return payload_root


def _validate_update_baseline(payload_root: Path, install_root: Path) -> None:
    validate_incremental_base(payload_root, install_root)


def _assert_manager_executable_available(
    payload_root: Path, install_root: Path, *, source_executable: Path | None = None,
) -> None:
    """Leave independent configuration windows open and ask for an explicit close."""
    if os.name != "nt" or Path("manager/WeChatReBot.exe") not in payload_relative_paths(payload_root):
        return
    from .launcher import _normalized_executable, process_identity
    from .windows_file_holders import file_holders

    retry_hint = "；已下载的更新会保留。" if source_executable is not None else "。"
    try:
        allowed = {}
        if source_executable is not None:
            for pid in _update_wait_pids(source_executable, os.getpid(), include_bootloader=True):
                identity = process_identity(pid)
                if identity is not None and identity.executable == _normalized_executable(source_executable):
                    allowed[pid] = identity
        target = _checked_target(install_root, Path("manager/WeChatReBot.exe"))
        blockers = [pid for pid, identity in file_holders((target,)) if allowed.get(pid) != identity]
    except (OSError, PayloadError) as exc:
        raise UpdateFailure(
            "UPD-1005", str(exc),
            public_message="暂时无法确认客户端文件占用，请关闭独立配置窗口后重试更新" + retry_hint,
        ) from exc
    if blockers:
        raise UpdateFailure(
            "UPD-1005", "客户端文件仍被进程占用：" + ", ".join(map(str, blockers)),
            public_message="请先关闭独立的功能配置窗口及其他客户端窗口，再重试更新" + retry_hint,
        )


def assert_update_runtime_stopped(
    payload_root: str | Path, install_root: str | Path
) -> None:
    """Read-only guard: never replace runtime files while their users are alive."""
    payload = Path(payload_root).expanduser().resolve()
    if not payload_requires_runtime_stop(payload):
        return
    root = Path(install_root).expanduser().resolve()
    if os.name != "nt":
        raise UpdateError("当前平台无法确认机器人运行状态，已取消运行时更新。")
    from .launcher import process_identity
    from .uninstaller import _iter_windows_process_ids, _process_module_paths
    from .windows_file_holders import file_holders

    processes = _iter_windows_process_ids()
    if not processes:
        raise UpdateError("无法检查机器人进程状态，已取消运行时更新。")
    try:
        changed_binaries = {
            os.path.normcase(str(_checked_target(root, relative)))
            for relative in _update_target_paths(payload)
            if relative.suffix.casefold() in {".dll", ".pyd", ".exe"}
            and relative.parts[0].casefold() in {"app", "runtime"}
        }
    except PayloadError as exc:
        raise UpdateError("更新文件路径无法安全校验，已取消运行时更新。") from exc
    blockers: list[int] = []
    for pid in processes:
        if pid in {0, os.getpid()}:
            continue
        identity = process_identity(pid)
        in_runtime = bool(
            identity
            and any(
                _path_within(Path(identity.executable), root / directory)
                for directory in ("app", "runtime")
            )
        )
        holds_binary = bool(changed_binaries) and any(
            os.path.normcase(str(path.resolve())) in changed_binaries
            for path in _process_module_paths(pid)
        )
        if in_runtime or holds_binary:
            blockers.append(pid)
    try:
        # ToolHelp omits some image/resource mappings. Register only the exact
        # binaries in this update, then validate each native process identity.
        blockers.extend(pid for pid, _identity in file_holders(changed_binaries))
    except OSError as exc:
        raise UpdateError("无法确认更新文件的占用状态，已取消运行时更新。") from exc
    blockers = sorted(set(blockers))
    if blockers:
        raise UpdateFailure(
            "UPD-1005",
            "更新文件仍被进程占用：" + ", ".join(map(str, blockers)),
            public_message="请先停止机器人；若微信仍占用待更新文件，请退出微信后重试。",
        )


def _ensure_update_disk_space(
    install_root: Path,
    release: UpdateRelease,
    *,
    uncompressed_size: int | None = None,
    staged: bool = False,
) -> None:
    expanded = uncompressed_size or release.uncompressed_size
    if not expanded:
        expanded = max(release.package_size * 4, 64 * 1024**2)
    # Runtime/app originals are renamed on the same volume, without allocating
    # another copy. Only launch/recovery entries and control files retain copies.
    copied_backups = sum(
        target.stat().st_size
        for relative in COPY_BACKUP_PATHS
        if (target := _checked_target(install_root, relative)).is_file()
    )
    required = (0 if staged else release.package_size) + expanded * (1 if staged else 2)
    required += copied_backups + 64 * 1024**2
    _require_update_disk_space(install_root, required)


def _require_update_disk_space(install_root: Path, required: int) -> None:
    try:
        free = shutil.disk_usage(install_root).free
    except OSError as exc:
        raise UpdateFailure("UPD-1015", "无法检查更新目录所在磁盘空间。") from exc
    if free < required:
        missing_mb = max(1, math.ceil((required - free) / (1024 * 1024)))
        raise UpdateFailure(
            "UPD-1004",
            f"预计需要 {required} 字节，可用 {free} 字节。",
            public_message=f"磁盘空间不足，请至少释放 {missing_mb} MB 空间后重试。",
        )


def _validate_selected_package(release: UpdateRelease, manifest: dict[str, object]) -> None:
    if release.package_kind != "incremental":
        return
    if (
        not _valid_digest(release.base_fingerprint)
        or manifest.get("schema_version") != 2
        or manifest.get("update_kind") != "incremental"
        or manifest.get("base_fingerprint", "").upper() != release.base_fingerprint
        or manifest.get("release_version") != release.version
        or (release.build is not None and manifest.get("release_build") != release.build)
    ):
        raise UpdateFailure("UPD-1003", "增量更新包的类型、基线或版本与签名清单不一致。")


def prepare_update(
    release: UpdateRelease,
    channel: UpdateChannel,
    install_root: str | Path,
    *,
    progress_callback: ProgressCallback | None = None,
) -> PreparedUpdate:
    root = Path(install_root).expanduser().resolve()
    updates_root = (root / "updates").resolve()
    try:
        updates_root.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise UpdateFailure("UPD-1015", str(exc)) from exc
    try:
        updates_root.relative_to(root)
    except ValueError as exc:
        raise UpdateFailure("UPD-1015", "更新暂存目录越过安装根目录。") from exc
    working = updates_root / f".pending-{release.version}-{uuid.uuid4().hex}"
    logger = UpdateLogger(root)
    _ensure_update_disk_space(root, release)
    try:
        working.mkdir()
    except OSError as exc:
        raise UpdateFailure("UPD-1015", str(exc)) from exc
    try:
        final_archive = working / "update.zip"
        cached = restore_update_archive(
            updates_root, release, final_archive, progress_callback=progress_callback,
        )
        if cached is None:
            logger.write("download_started", state="downloading", version=release.version)
            download_verified(release.package_url, final_archive, size=release.package_size,
                              sha256=release.package_sha256, channel=channel,
                              progress_callback=progress_callback,
                              mirrors=release.package_mirrors)
        else:
            logger.write("download_restored", state="verified", version=release.version)
        try:
            payload_root = extract_update_archive(
                final_archive,
                working / "extracted",
                progress_callback=progress_callback,
            )
        except UpdateError as exc:
            raise UpdateFailure("UPD-1012", str(exc)) from exc
        actual_uncompressed = sum(
            item.stat().st_size
            for item in payload_root.rglob("*")
            if item.is_file()
        )
        if release.uncompressed_size and actual_uncompressed != release.uncompressed_size:
            raise UpdateFailure("UPD-1003", "更新包展开体积和签名清单不一致。")
        verified = verify_payload(
            payload_root,
            progress_callback=progress_callback,
        )
        _validate_selected_package(release, verified.manifest)
        _validate_update_baseline(payload_root, root)
        _ensure_update_disk_space(
            root,
            release,
            uncompressed_size=actual_uncompressed,
            staged=True,
        )
        manager = payload_root / "manager" / "WeChatReBot.exe"
        if not manager.is_file() and verified.manifest.get("schema_version") != 2:
            raise UpdateError("更新包缺少桌面管理器。")
        try:
            record_update_archive(working, release, previous=cached)
        except OSError as exc:
            logger.write("cache_receipt_failed", state="verified", version=release.version,
                         message=str(exc))
        logger.write("package_verified", state="verified", version=release.version)
        if verified.manifest.get("application_package") == 1:
            from .runtime_deployment import prepare_deployment
            payload_root = prepare_deployment(payload_root, root, working, channel,
                                              progress_callback=progress_callback,
                                              verified_payload=verified)
        return PreparedUpdate(release, working, payload_root, final_archive)
    except Exception as exc:
        if isinstance(exc, UpdateFailure):
            logger.write(
                "prepare_failed",
                state="failed",
                version=release.version,
                error_code=exc.definition.code,
                message=exc.detail,
            )
        elif isinstance(exc, PayloadError):
            logger.write(
                "package_verification_failed",
                state="failed",
                version=release.version,
                error_code="UPD-1003",
                message=str(exc),
            )
        else:
            logger.write(
                "download_failed",
                state="failed",
                version=release.version,
                error_code="UPD-1002",
                message=str(exc),
            )
        shutil.rmtree(_extended_windows_path(working), ignore_errors=True)
        if isinstance(exc, UpdateFailure):
            raise
        if isinstance(exc, PayloadError):
            raise UpdateFailure("UPD-1003", str(exc)) from exc
        if isinstance(exc, PermissionError):
            raise UpdateFailure("UPD-1015", str(exc)) from exc
        if isinstance(exc, (OSError, urllib.error.URLError)):
            raise UpdateFailure("UPD-1002", str(exc)) from exc
        if isinstance(exc, UpdateError):
            raise UpdateFailure("UPD-1003", str(exc)) from exc
        raise


def create_update_plan(
    prepared: PreparedUpdate,
    install_root: str | Path,
    *,
    executable: str | Path | None = None,
    parent_pid: int | None = None,
    current_version: str = "",
    automatic_install: bool = False,
) -> UpdatePlan:
    root = Path(install_root).expanduser().resolve()
    updates_root = (root / "updates").resolve()
    working = prepared.working_root.resolve()
    try:
        working.relative_to(updates_root)
    except ValueError as exc:
        raise UpdateError("更新计划引用了暂存目录之外的文件。") from exc
    if not _path_within(prepared.payload_root, working):
        raise UpdateError("更新计划引用了暂存目录之外的文件。")
    if (prepared.payload_root.parent / "payload-consumed.json").exists():
        raise UpdateError("上次安装已使用暂存文件，请重新准备更新；已下载的包会保留。")
    if automatic_install and prepared.payload_root.is_dir():
        # The automatic helper is copied from the running manager. It checks
        # the staged file bytes after handoff, before installing them.
        manifest = _read_directory_manifest(prepared.payload_root)
        _manifest_specs(manifest)
    else:
        manifest = verify_payload(prepared.payload_root).manifest
        _validate_update_baseline(prepared.payload_root, root)
    _validate_selected_package(prepared.release, manifest)
    source_executable = Path(executable or sys.executable).expanduser().resolve()
    if not source_executable.is_file() or source_executable.suffix.casefold() != ".exe":
        raise UpdateError("无法创建独立更新程序。")
    _assert_manager_executable_available(prepared.payload_root, root, source_executable=source_executable)
    helper = working / "WeChatReBot-Updater.exe"
    helper_source = prepared.payload_root / "manager" / "WeChatReBot.exe"
    if automatic_install:
        # The running manager declares support for this handoff protocol. Use
        # its detached helper, never assume an arbitrary incoming EXE does.
        helper_source = source_executable
    if not helper_source.is_file():
        if manifest.get("schema_version") != 2:
            raise UpdateError("更新包缺少可运行的独立更新程序。")
        helper_source = source_executable
    shutil.copy2(helper_source, helper)
    application_pid = int(parent_pid if parent_pid is not None else os.getpid())
    update_id = uuid.uuid4().hex
    plan_path = working / "update-plan.json"
    write_json_atomic(
        plan_path,
        {
            "schema_version": 1,
            "update_id": update_id,
            "version": prepared.release.version,
            "current_version": current_version,
            # The initiating manager implements schema 2 recovery. Old managers
            # and local scripts omit this; the incoming helper must not infer
            # the installed recovery capability from its own version.
            "rollback_journal_schema": 2,
            "automatic_install": 1 if automatic_install else 0,
            "consume_prepared_payload": automatic_install and manifest.get("schema_version") in {1, 3},
            "install_root": str(root),
            "payload_root": str(prepared.payload_root.resolve()),
            "target_executable": str(root / "manager" / "WeChatReBot.exe"),
            # parent_pid is retained for update helpers shipped before 0.8.7.
            "parent_pid": application_pid,
            "wait_pids": list(
                _update_wait_pids(
                    source_executable,
                    application_pid,
                    include_bootloader=parent_pid is None,
                )
            ),
            "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        },
    )
    return UpdatePlan(plan_path, helper, automatic_install, update_id)


def launch_update_helper(plan: UpdatePlan) -> subprocess.Popen:
    environment = os.environ.copy()
    environment["WECHATREBOT_UPDATE_HELPER"] = "1"
    environment["PYINSTALLER_RESET_ENVIRONMENT"] = "1"
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(
        subprocess, "DETACHED_PROCESS", 0
    )
    return subprocess.Popen(
        [str(plan.helper_executable), "apply-update", "--plan", str(plan.plan_path),
         *(["--automatic"] if plan.automatic_install else [])],
        cwd=plan.plan_path.parent,
        env=environment,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        close_fds=True,
        creationflags=flags,
    )


def _wait_for_process_exit(
    pid: int, timeout_seconds: int = 180, *, cancel_check: Callable[[], None] | None = None,
) -> None:
    if cancel_check:
        cancel_check()
    if pid <= 0 or pid == os.getpid():
        return
    if os.name == "nt":
        import ctypes

        synchronize = 0x00100000
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
        kernel32.OpenProcess.restype = ctypes.c_void_p
        kernel32.WaitForSingleObject.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
        kernel32.WaitForSingleObject.restype = ctypes.c_uint32
        kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
        kernel32.CloseHandle.restype = ctypes.c_int
        handle = kernel32.OpenProcess(synchronize, False, pid)
        if not handle:
            error = ctypes.get_last_error()
            # A PID can disappear between planning and the wait. Every other
            # failure is ambiguous and must block replacement of live files.
            if error == 87:  # ERROR_INVALID_PARAMETER: the nonzero PID no longer exists.
                return
            raise UpdateError(f"无法确认旧版本进程是否已退出（错误 {error}）。")
        try:
            if cancel_check is None:
                result = kernel32.WaitForSingleObject(handle, timeout_seconds * 1000)
            else:
                deadline = time.monotonic() + timeout_seconds
                while True:
                    cancel_check()
                    remaining = max(0, round((deadline - time.monotonic()) * 1000))
                    result = kernel32.WaitForSingleObject(handle, min(250, remaining))
                    if result != 0x00000102 or time.monotonic() >= deadline:
                        break
            error = ctypes.get_last_error() if result == 0xFFFFFFFF else None
        finally:
            kernel32.CloseHandle(handle)
        if result == 0x00000102:
            raise UpdateError("等待旧版本退出超时。")
        if result != 0:  # WAIT_OBJECT_0 is the only confirmed process exit.
            detail = f"错误 {error}" if error is not None else f"等待结果 {result}"
            raise UpdateError(f"无法确认旧版本进程是否已退出（{detail}）。")
        return
    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        if cancel_check:
            cancel_check()
        try:
            os.kill(pid, 0)
        except OSError:
            return
        time.sleep(0.25)
    raise UpdateError("等待旧版本退出超时。")


def _process_executable(pid: int) -> Path | None:
    """Return a Windows process image path without requiring elevated access."""
    if os.name != "nt" or pid <= 0:
        return None
    import ctypes
    from ctypes import wintypes

    query_limited_information = 0x1000
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.QueryFullProcessImageNameW.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        wintypes.LPWSTR,
        ctypes.POINTER(wintypes.DWORD),
    ]
    kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL
    handle = kernel32.OpenProcess(
        query_limited_information,
        False,
        pid,
    )
    if not handle:
        return None
    try:
        size = wintypes.DWORD(32_768)
        buffer = ctypes.create_unicode_buffer(size.value)
        if not kernel32.QueryFullProcessImageNameW(
            handle,
            0,
            buffer,
            ctypes.byref(size),
        ):
            return None
        return Path(buffer.value)
    finally:
        kernel32.CloseHandle(handle)


def _update_wait_pids(
    source_executable: Path,
    application_pid: int,
    *,
    include_bootloader: bool,
) -> tuple[int, ...]:
    """Include PyInstaller's one-file bootloader when it owns the same EXE."""
    candidates = [application_pid]
    if include_bootloader and os.name == "nt" and getattr(sys, "frozen", False):
        bootloader_pid = os.getppid()
        bootloader_executable = _process_executable(bootloader_pid)
        if (
            bootloader_pid > 0
            and bootloader_pid != application_pid
            and bootloader_executable is not None
            and os.path.normcase(str(bootloader_executable.resolve()))
            == os.path.normcase(str(source_executable.resolve()))
        ):
            candidates.append(bootloader_pid)
    return tuple(dict.fromkeys(candidates))


def _plan_wait_pids(plan: dict[str, object], parent_pid: int) -> tuple[int, ...]:
    raw = plan.get("wait_pids", [parent_pid])
    if not isinstance(raw, list) or not raw or len(raw) > 4:
        raise UpdateError("更新计划包含无效的进程等待列表。")
    try:
        result = tuple(dict.fromkeys(int(item) for item in raw))
    except (TypeError, ValueError) as exc:
        raise UpdateError("更新计划包含无效的进程等待列表。") from exc
    if any(pid < 0 for pid in result):
        raise UpdateError("更新计划包含无效的进程等待列表。")
    return result


def _validated_plan(plan_path: str | Path) -> tuple[dict[str, object], Path, Path, Path]:
    path = Path(plan_path).expanduser().resolve()
    payload = _read_json_object(path)
    try:
        root = Path(str(payload["install_root"])).expanduser().resolve()
        payload_root = Path(str(payload["payload_root"])).expanduser().resolve()
        target = Path(str(payload["target_executable"])).expanduser().resolve()
        parent_pid = int(payload["parent_pid"])
        update_id = str(payload["update_id"])
    except (KeyError, TypeError, ValueError) as exc:
        raise UpdateError("更新计划缺少必要字段。") from exc
    updates_root = (root / "updates").resolve()
    expected_target = (root / "manager" / "WeChatReBot.exe").resolve()
    try:
        path.relative_to(updates_root)
    except ValueError as exc:
        raise UpdateError("更新计划路径越过安装目录。") from exc
    if not _path_within(payload_root, path.parent):
        raise UpdateError("更新计划路径越过安装目录。")
    if (
        payload.get("schema_version") != 1
        or len(update_id) != 32
        or any(character not in "0123456789abcdef" for character in update_id)
        or target != expected_target
        or parent_pid < 0
        or not (root / INSTALL_MARKER).is_file()
    ):
        raise UpdateError("更新计划与当前安装不匹配。")
    _plan_wait_pids(payload, parent_pid)
    return payload, root, payload_root, target


def _restart_manager(
    target: Path,
    install_root: Path,
    *,
    update_id: str = "",
    current_version: str = "",
    version: str = "",
) -> subprocess.Popen | OwnedProcess | None:
    if not target.is_file():
        return None
    environment = os.environ.copy()
    # Consumed by the desktop entry before taking the manager lock. Both the
    # new manager and rollback restart must pass the active helper's gate.
    environment["WECHATREBOT_UPDATE_RELAUNCH_ROOT"] = str(install_root.resolve())
    environment["PYINSTALLER_RESET_ENVIRONMENT"] = "1"
    for name, value in (
        ("WECHATREBOT_UPDATE_ID", update_id),
        ("WECHATREBOT_UPDATE_FROM", current_version),
        ("WECHATREBOT_UPDATE_TO", version),
    ):
        # A failed update restarts the previous manager without a handshake.
        # Never inherit a successful earlier update's confirmation into it.
        environment.pop(name, None)
        if update_id and value:
            environment[name] = value
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    if os.name == "nt":
        return start_owned_process([str(target)], cwd=install_root, env=environment)
    return subprocess.Popen(
        [str(target)],
        cwd=install_root,
        env=environment,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        close_fds=True,
        creationflags=flags,
    )


def _startup_confirmed(flag_path: Path, update_id: str) -> bool:
    try:
        payload = _read_json_object(flag_path)
    except UpdateError:
        return False
    return payload.get("update_id") == update_id and payload.get("ok") is True


def _wait_for_startup_confirmation(
    flag_path: Path,
    update_id: str,
    process: subprocess.Popen | None,
    *,
    timeout_seconds: int = UPDATE_STARTUP_TIMEOUT_SECONDS,
) -> None:
    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        if _startup_confirmed(flag_path, update_id):
            return
        if process is not None and process.poll() is not None:
            # PyInstaller's one-file parent stays alive until the application
            # child exits. Keep polling briefly for OS process hand-off.
            time.sleep(0.5)
        else:
            time.sleep(0.25)
    raise UpdateFailure("UPD-1009", "新版本未在规定时间内完成启动确认。")


def _stop_restarted_manager(process: subprocess.Popen | OwnedProcess | None) -> None:
    if process is None:
        return
    if isinstance(process, OwnedProcess):
        process.terminate_tree()
        return
    if process.poll() is not None:
        return
    try:
        process.terminate()
        process.wait(timeout=5)
    except Exception:
        try:
            process.kill()
            process.wait(timeout=5)
        except Exception as exc:
            raise ProcessTreeStopError("无法确认本次重启的客户端已退出。") from exc


def _cleanup_successful_update_files(
    rollback_root: Path, flag_path: Path, logger: UpdateLogger, version: str,
) -> None:
    try:
        if rollback_root.exists():
            shutil.rmtree(_extended_windows_path(rollback_root))
        flag_path.unlink(missing_ok=True)
    except OSError as exc:
        logger.write("cleanup_deferred", state="success", version=version, message=str(exc))


def _complete_successful_update(
    root: Path,
    journal: dict[str, object],
    logger: UpdateLogger,
    *,
    current_version: str | None = None,
    defer_cleanup: bool = False,
) -> None:
    """Commit a confirmed update; cleanup failures must never roll it back."""
    update_id = str(journal["update_id"])
    version = str(journal.get("version") or "")
    updates_root = root / "updates"
    journal_path = updates_root / UPDATE_JOURNAL_FILE
    flag_path = updates_root / f"startup-success-{update_id}.json"
    rollback_root = (root / str(journal["rollback_root"])).resolve()
    rollback_root.relative_to(updates_root.resolve())
    try:
        write_json_atomic(
            updates_root / UPDATE_RESULT_FILE,
            {
                "schema_version": 1,
                "ok": True,
                "version": version,
                **(
                    {"status": "success", "from_version": current_version}
                    if current_version is not None else {}
                ),
                "message": "更新已完成。",
            },
        )
        # Keep the startup proof and backups until the journal is gone. If
        # Windows temporarily locks it, the next startup can safely retry.
        journal_path.unlink(missing_ok=True)
        if defer_cleanup:
            # The transaction is committed under the helper lock. Deleting a
            # large old backup must not hold up the first visible window.
            threading.Thread(
                target=_cleanup_successful_update_files,
                args=(rollback_root, flag_path, logger, version),
                daemon=True,
            ).start()
        else:
            _cleanup_successful_update_files(rollback_root, flag_path, logger, version)
    except (OSError, RuntimeError) as exc:
        logger.write(
            "cleanup_deferred",
            state="success",
            version=version,
            message=str(exc),
        )


def apply_update_plan(
    plan_path: str | Path,
    *,
    restart: bool = True,
    progress_callback: ProgressCallback | None = None,
    before_wait: Callable[[], None] | None = None,
) -> int:
    try:
        plan_probe = _read_json_object(Path(plan_path).expanduser().resolve())
    except UpdateError:
        plan_probe = {}
    if plan_probe.get("action") == "recover-interrupted-update":
        return recover_update_plan(plan_path)
    root: Path | None = None
    target: Path | None = None
    version = ""
    current_version = ""
    update_id = ""
    logger: UpdateLogger | None = None
    rollback_root: Path | None = None
    journal_path: Path | None = None
    journal: dict[str, object] | None = None
    restarted: subprocess.Popen | OwnedProcess | None = None
    lock: SingleInstanceLock | None = None
    failure: BaseException | None = None
    result = 1
    recovery_status = "not_needed"
    parents_exited = False
    try:
        plan, root, payload_root, target = _validated_plan(plan_path)
        version = str(plan.get("version") or "")
        current_version = str(plan.get("current_version") or "")
        update_id = str(plan["update_id"])
        logger = UpdateLogger(root)
        lock = SingleInstanceLock(f"update-helper:{root}")
        if not lock.acquire():
            logger.write("duplicate_helper", state="rejected", version=version)
            return 2
        if plan.get("automatic_install") == 1:
            # A command-line invocation alone cannot authorize shutdown/install.
            if before_wait is None:
                return 2
            from .update_handoff import HandoffCancelled, check_cancelled
            try:
                if progress_callback:
                    progress_callback("waiting", 0, 0)
                before_wait()
            except HandoffCancelled:
                return 0
            except Exception:
                restart = False  # The initiating manager is still running.
                raise
        logger.write("apply_started", state="waiting", version=version)
        if progress_callback:
            progress_callback("waiting", 0, 0)
        for pid in _plan_wait_pids(plan, int(plan["parent_pid"])):
            try:
                if plan.get("automatic_install") == 1:
                    try:
                        _wait_for_process_exit(
                            pid, cancel_check=lambda: check_cancelled(Path(plan_path), update_id),
                        )
                    except HandoffCancelled:
                        return 0
                else:
                    _wait_for_process_exit(pid)
            except UpdateError as exc:
                raise UpdateFailure("UPD-1005", str(exc)) from exc
        if plan.get("automatic_install") == 1:
            try:
                check_cancelled(Path(plan_path), update_id)
            except HandoffCancelled:
                return 0
        parents_exited = True
        if progress_callback:
            progress_callback("verify", 0, 0)
        verified = verify_payload(payload_root, progress_callback=progress_callback)
        if verified.manifest.get("application_package") == 1:
            # A legacy manager can hand the small application to its new helper.
            # Prepare its environment before changing any installed application bytes.
            from .runtime_deployment import prepare_deployment
            if progress_callback:
                progress_callback("checking_processes", 0, 0)
            assert_update_runtime_stopped(payload_root, root)
            payload_root = prepare_deployment(payload_root, root, Path(plan_path).parent,
                                              load_update_channel(root), progress_callback=progress_callback,
                                              verified_payload=verified)
            plan["payload_root"] = str(payload_root)
            write_json_atomic(Path(plan_path), plan)
            if progress_callback:
                progress_callback("verify", 0, 0)
            verified = verify_payload(payload_root, progress_callback=progress_callback)
        if progress_callback:
            progress_callback("checking_processes", 0, 0)
        assert_update_runtime_stopped(payload_root, root)
        if verified.manifest.get("schema_version") == 3:
            from .runtime_deployment import verify_deployment_environment
            from .runtime_install import recover_environment
            recover_environment(root)
            verify_deployment_environment(payload_root, root, load_update_channel(root),
                                          verified_payload=verified, check_installed=False)
        manager_changed = Path("manager/WeChatReBot.exe") in {item.relative_path for item in verified.files}
        consume_prepared = (
            plan.get("consume_prepared_payload") is True
            and plan.get("automatic_install") == 1
            and verified.manifest.get("schema_version") in {1, 3}
        )
        _assert_manager_executable_available(payload_root, root)
        move_existing = (
            type(plan.get("rollback_journal_schema")) is int
            and plan["rollback_journal_schema"] == 2
        )
        if not move_existing:
            # Legacy recovery needs complete copies. Recheck that single-copy
            # budget before snapshotting, even for plans made by local scripts.
            copied_bytes = sum(
                path.stat().st_size for relative in _update_target_paths(payload_root)
                if (path := _checked_target(root, relative)).is_file()
            )
            stage_bytes = sum(item.source_path.stat().st_size for item in verified.files)
            _require_update_disk_space(root, copied_bytes + stage_bytes + 64 * 1024**2)
        rollback_root = root / "updates" / f".rollback-{update_id}"
        rollback_root.mkdir(parents=True, exist_ok=False)
        if progress_callback:
            progress_callback("backup", 0, 0)
        backup_started = time.monotonic()
        journal = _snapshot_update_targets(
            payload_root,
            root,
            rollback_root,
            update_id=update_id,
            version=version,
            verified_payload=verified,
            move_existing=move_existing,
            progress_callback=progress_callback,
        )
        journal_path = root / "updates" / UPDATE_JOURNAL_FILE
        write_json_atomic(journal_path, journal)
        backup = UpdateFileBackup(journal, root)
        logger.write(
            "rollback_prepared", state="prepared", version=version,
            details={
                "seconds": round(time.monotonic() - backup_started, 3),
                "copy_files": sum(item["existed"] and item["backup_mode"] == "copy" for item in journal["files"]),
                "move_files": sum(item["existed"] and item["backup_mode"] == "move" for item in journal["files"]),
                "unchanged_files": len(journal["unchanged_files"]),
            },
        )
        progress_phase = ""
        phase_started = time.monotonic()
        logged_progress: set[tuple[str, int]] = set()

        def log_install_progress(phase: str, completed: int, total: int) -> None:
            nonlocal progress_phase, phase_started
            if phase != progress_phase:
                progress_phase, phase_started = phase, time.monotonic()
            percent = min(100, max(0, round(completed * 100 / total))) if total else 0
            if completed in {1, total} or (
                percent in {10, 20, 30, 40, 50, 60, 70, 80, 90}
                and (phase, percent) not in logged_progress
            ):
                logged_progress.add((phase, percent))
                logger.write(
                    "install_progress",
                    state=phase,
                    version=version,
                    details={
                        "percent": percent, "completed": completed, "total": total,
                        "seconds": round(time.monotonic() - phase_started, 3),
                    },
                )
            if progress_callback:
                progress_callback(phase, completed, total)

        if consume_prepared:
            # Retry reconstructs the extracted tree from the retained archive.
            write_json_atomic(payload_root.parent / "payload-consumed.json", {"update_id": update_id})
        install_payload(
            payload_root,
            root,
            progress_callback=log_install_progress,
            preserve_existing_user_config=True,
            verified_payload=verified,
            unchanged_files={Path(path): digest for path, digest in journal["unchanged_files"].items()},
            before_replace=backup.retain,
            consume_prepared=consume_prepared,
        )
        # Manager-only updates must also refresh the standalone uninstall
        # entrypoint.  Otherwise a customer who double-clicks the old copy
        # could still run pre-update deletion rules.
        if manager_changed:
            from .installed_entries import START_EXECUTABLE_NAME, ensure_launcher_executable, native_uninstaller
            from .uninstaller import UNINSTALL_EXECUTABLE_NAME, ensure_uninstall_executable

            backup.retain(root / START_EXECUTABLE_NAME, target)

            if not ensure_launcher_executable(root):
                raise UpdateError("无法刷新启动程序。")
            backup.retain(root / UNINSTALL_EXECUTABLE_NAME, None if native_uninstaller(root) else target)
            if not ensure_uninstall_executable(root):
                raise UpdateError("无法刷新卸载程序。")
        ready_marker = rollback_root / "ready-marker.json"
        write_json_atomic(ready_marker, {"schema_version": 1, "state": "ready"})
        backup.retain(root / INSTALL_MARKER, ready_marker)
        _replace_file(ready_marker, root / INSTALL_MARKER)
        journal["state"] = "awaiting_startup"
        write_json_atomic(journal_path, journal)
        flag_path = root / "updates" / f"startup-success-{update_id}.json"
        flag_path.unlink(missing_ok=True)
        logger.write("files_applied", state="awaiting_startup", version=version)
        if restart:
            if progress_callback:
                progress_callback("restarting", 0, 0)
            restarted = _restart_manager(
                target,
                root,
                update_id=update_id,
                current_version=current_version,
                version=version,
            )
            if restarted is None:
                raise UpdateFailure("UPD-1009", "更新后的管理器程序不存在。")
            if progress_callback:
                progress_callback("awaiting_startup", 0, 0)
            _wait_for_startup_confirmation(flag_path, update_id, restarted)
        else:
            # Local updates intentionally do not start the manager, but need
            # the same durable commit proof if result/cleanup writes fail.
            write_json_atomic(flag_path, {"update_id": update_id, "ok": True})
        if progress_callback:
            progress_callback("cleanup", 0, 0)
        _complete_successful_update(
            root, journal, logger,
            current_version=current_version if restart else None,
        )
        logger.write("apply_succeeded", state="success", version=version)
        result = 0
    except Exception as exc:
        failure = exc
        if logger is not None:
            if isinstance(exc, UpdateFailure):
                code = exc.definition.code
                detail = exc.detail
            elif isinstance(exc, PermissionError):
                code = "UPD-1008"
                detail = str(exc)
            else:
                code = "UPD-1007"
                detail = str(exc)
            logger.write(
                "apply_failed",
                state="rolling_back" if journal is not None else "failed",
                version=version,
                error_code=code,
                message=detail or str(exc),
            )
        if journal is not None and root is not None:
            processes_stopped = False
            try:
                if isinstance(exc, ProcessTreeStopError):
                    raise exc
                _stop_restarted_manager(restarted)
                processes_stopped = True
            except (OSError, RuntimeError) as stop_error:
                failure = UpdateFailure(
                    "UPD-1010", str(stop_error),
                    public_message="新版本客户端尚未完全退出，已保留恢复文件。请关闭所有机器人客户端窗口后重新打开软件，以继续恢复。",
                )
                restart = False
                recovery_status = "blocked"
                if logger is not None:
                    logger.write(
                        "rollback_blocked", state="failed", version=version,
                        error_code="UPD-1010", message=str(stop_error),
                    )
            if processes_stopped:
                try:
                    if progress_callback:
                        progress_callback("rolling_back", 0, 0)
                    journal["state"] = "rolling_back"
                    if journal_path is not None:
                        write_json_atomic(journal_path, journal)
                    _restore_update_targets(journal, root)
                    recovery_status = "restored"
                    if journal_path is not None:
                        journal_path.unlink(missing_ok=True)
                    if rollback_root is not None:
                        shutil.rmtree(_extended_windows_path(rollback_root), ignore_errors=True)
                    result = 1
                except UpdateFailure as rollback_error:
                    recovery_status = "failed"
                    failure = rollback_error
                    code = rollback_error.definition.code
                    if logger is not None:
                        logger.write(
                            "rollback_failed", state="failed", version=version,
                            error_code=code, message=rollback_error.detail,
                        )
                    result = 1
        elif rollback_root is not None:
            shutil.rmtree(_extended_windows_path(rollback_root), ignore_errors=True)
        if root is not None:
            try:
                if isinstance(failure, UpdateFailure):
                    error = failure.to_public_dict()
                elif isinstance(failure, PermissionError):
                    error = UpdateFailure("UPD-1008").to_public_dict()
                else:
                    error = UpdateFailure("UPD-1007").to_public_dict()
                write_json_atomic(
                    root / "updates" / UPDATE_RESULT_FILE,
                    {
                        "schema_version": 1,
                        "ok": False,
                        "status": "failed",
                        "update_id": update_id,
                        "recovery_status": recovery_status,
                        "version": version,
                        "from_version": current_version,
                        "error_code": error["code"],
                        "title": error["title"],
                        "message": error["message"],
                    },
                )
            except OSError:
                pass
        if restart and parents_exited and root is not None and target is not None:
            try:
                _restart_manager(target, root)
            except OSError:
                result = 1
    finally:
        if lock is not None:
            lock.release()
    return result


def recover_update_plan(plan_path: str | Path) -> int:
    plan_path = Path(plan_path).expanduser().resolve()
    root: Path | None = None
    logger: UpdateLogger | None = None
    lock: SingleInstanceLock | None = None
    target: Path | None = None
    try:
        plan = _read_json_object(plan_path)
        root = Path(str(plan.get("install_root") or "")).expanduser().resolve()
        updates_root = (root / "updates").resolve()
        plan_path.relative_to(updates_root)
        target = (root / "manager" / "WeChatReBot.exe").resolve()
        update_id = str(plan.get("update_id") or "")
        if (
            plan.get("schema_version") != 1
            or plan.get("action") != "recover-interrupted-update"
            or len(update_id) != 32
            or any(character not in "0123456789abcdef" for character in update_id)
            or Path(str(plan.get("target_executable") or "")).resolve() != target
            or not (root / INSTALL_MARKER).is_file()
        ):
            raise UpdateError("自动恢复计划与当前安装不匹配。")
        wait_pids = _plan_wait_pids(plan, int(plan.get("parent_pid") or 0))
        logger = UpdateLogger(root)
        lock = SingleInstanceLock(f"update-helper:{root}")
        for pid in wait_pids:
            _wait_for_process_exit(pid)
        if not lock.acquire():
            logger.write("recovery_skipped", state="another_helper_active")
            return 2
        journal_path = updates_root / UPDATE_JOURNAL_FILE
        journal = _read_json_object(journal_path)
        if journal.get("update_id") != update_id:
            raise UpdateError("自动恢复记录与更新目录不匹配。")
        rollback_relative = Path(
            *PurePosixPath(str(journal.get("rollback_root") or "")).parts
        )
        rollback_root = (root / rollback_relative).resolve()
        rollback_root.relative_to(updates_root)
        flag_path = updates_root / f"startup-success-{update_id}.json"
        if _startup_confirmed(flag_path, update_id):
            _complete_successful_update(root, journal, logger, current_version="")
            logger.write(
                "recovery_confirmed_success",
                state="success",
                version=str(journal.get("version") or ""),
            )
            _restart_manager(target, root)
            return 0
        else:
            try:
                _restore_update_targets(journal, root)
            except UpdateFailure as exc:
                write_json_atomic(
                    updates_root / UPDATE_RESULT_FILE,
                    {
                        "schema_version": 1,
                        "ok": False,
                        "status": "failed",
                        "version": journal.get("version", ""),
                        "error_code": "UPD-1010",
                        "title": UpdateFailure("UPD-1010").definition.title,
                        "message": UpdateFailure("UPD-1010").definition.message,
                    },
                )
                logger.write(
                    "recovery_failed",
                    state="failed",
                    version=str(journal.get("version") or ""),
                    error_code="UPD-1010",
                    message=exc.detail,
                )
                return 1
            failure_code = (
                "UPD-1009"
                if journal.get("state") == "awaiting_startup"
                else "UPD-1007"
            )
            failure = UpdateFailure(failure_code)
            write_json_atomic(
                updates_root / UPDATE_RESULT_FILE,
                {
                    "schema_version": 1,
                    "ok": False,
                    "status": "failed",
                    "version": journal.get("version", ""),
                    "error_code": failure.definition.code,
                    "title": failure.definition.title,
                    "message": failure.definition.message,
                },
            )
            logger.write(
                "recovery_rolled_back",
                state="success",
                version=str(journal.get("version") or ""),
                error_code=failure.definition.code,
            )
        journal_path.unlink(missing_ok=True)
        shutil.rmtree(_extended_windows_path(rollback_root), ignore_errors=True)
        flag_path.unlink(missing_ok=True)
        if target is not None:
            _restart_manager(target, root)
        return 0
    except (OSError, ValueError, UpdateError, UpdateFailure) as exc:
        if root is not None:
            try:
                failure = UpdateFailure("UPD-1010")
                write_json_atomic(
                    root / "updates" / UPDATE_RESULT_FILE,
                    {
                        "schema_version": 1,
                        "ok": False,
                        "status": "failed",
                        "error_code": failure.definition.code,
                        "title": failure.definition.title,
                        "message": failure.definition.message,
                    },
                )
            except OSError:
                pass
        if logger is not None:
            logger.write(
                "recovery_failed",
                state="failed",
                error_code=(
                    exc.definition.code if isinstance(exc, UpdateFailure) else "UPD-1010"
                ),
                message=exc.detail if isinstance(exc, UpdateFailure) else str(exc),
            )
        if root is not None and target is not None:
            try:
                _restart_manager(target, root)
            except OSError:
                pass
        return 1
    finally:
        if lock is not None:
            lock.release()


def recover_interrupted_update(
    install_root: str | Path,
    *,
    executable: str | Path | None = None,
    parent_pid: int | None = None,
) -> bool:
    """Schedule rollback recovery before opening the normal manager window."""
    root = Path(install_root).expanduser().resolve()
    updates_root = (root / "updates").resolve()
    journal_path = updates_root / UPDATE_JOURNAL_FILE
    if not journal_path.is_file():
        return False
    logger = UpdateLogger(root)
    lock = SingleInstanceLock(f"update-helper:{root}")
    try:
        if not lock.acquire():
            # The helper owns both the journal and its cleanup until it exits.
            # Let its new manager open normally and emit the startup handshake.
            return False
        if not journal_path.is_file():
            return False
        journal = _read_json_object(journal_path)
        update_id = str(journal.get("update_id") or "")
        if len(update_id) != 32 or any(
            character not in "0123456789abcdef" for character in update_id
        ):
            raise UpdateError("自动恢复记录中的更新编号无效。")
        flag_path = updates_root / f"startup-success-{update_id}.json"
        if _startup_confirmed(flag_path, update_id):
            rollback_relative = Path(
                *PurePosixPath(str(journal.get("rollback_root") or "")).parts
            )
            rollback_root = (root / rollback_relative).resolve()
            rollback_root.relative_to(updates_root)
            _complete_successful_update(root, journal, logger, current_version="", defer_cleanup=True)
            logger.write(
                "startup_recovery_cleanup",
                state="success",
                version=str(journal.get("version") or ""),
            )
            return False
        source = Path(executable or sys.executable).expanduser().resolve()
        if not source.is_file() or source.suffix.casefold() != ".exe":
            raise UpdateError("无法创建独立恢复程序。")
        helper = updates_root / f".recovery-helper-{update_id}.exe"
        shutil.copy2(source, helper)
        pid = int(parent_pid if parent_pid is not None else os.getpid())
        plan_path = updates_root / f".recovery-plan-{update_id}.json"
        write_json_atomic(
            plan_path,
            {
                "schema_version": 1,
                "action": "recover-interrupted-update",
                "update_id": update_id,
                "install_root": str(root),
                "target_executable": str(root / "manager" / "WeChatReBot.exe"),
                "parent_pid": pid,
                "wait_pids": list(
                    _update_wait_pids(
                        source,
                        pid,
                        include_bootloader=parent_pid is None,
                    )
                ),
            },
        )
        environment = os.environ.copy()
        environment["WECHATREBOT_UPDATE_HELPER"] = "1"
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(
            subprocess, "DETACHED_PROCESS", 0
        )
        subprocess.Popen(
            [str(helper), "apply-update", "--plan", str(plan_path)],
            cwd=root,
            env=environment,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            close_fds=True,
            creationflags=flags,
        )
        logger.write(
            "recovery_helper_started",
            state="interrupted_update",
            version=str(journal.get("version") or ""),
        )
        return True
    except (OSError, ValueError, UpdateError) as exc:
        logger.write(
            "recovery_helper_start_failed",
            state="failed",
            error_code="UPD-1010",
            message=str(exc),
        )
        try:
            write_json_atomic(
                updates_root / UPDATE_RESULT_FILE,
                {
                    "schema_version": 1,
                    "ok": False,
                    "status": "failed",
                    "version": journal.get("version", "") if "journal" in locals() else "",
                    "error_code": "UPD-1010",
                    "title": UpdateFailure("UPD-1010").definition.title,
                    "message": UpdateFailure("UPD-1010").definition.message,
                },
            )
        except OSError:
            pass
        return False
    finally:
        lock.release()


def cleanup_stale_update_workdirs(
    install_root: str | Path,
    *,
    minimum_age_seconds: int = 3600,
    current_version: str = "",
) -> int:
    updates = Path(install_root).expanduser().resolve() / "updates"
    try:
        candidates = tuple(updates.glob(".pending-*"))
    except OSError:
        return 0
    cutoff = time.time() - max(60, minimum_age_seconds)
    parsed_current: Version | None = None
    if current_version:
        try:
            parsed_current = Version(current_version)
        except InvalidVersion:
            parsed_current = None
    removed = 0
    for candidate in candidates:
        try:
            if candidate.is_symlink() or (
                hasattr(candidate, "is_junction") and candidate.is_junction()
            ):
                continue
            if not candidate.is_dir():
                continue
            superseded = False
            if parsed_current is not None:
                parts = candidate.name.removeprefix(".pending-").rsplit("-", 1)
                if len(parts) == 2 and parts[0]:
                    try:
                        superseded = Version(parts[0]) <= parsed_current
                    except InvalidVersion:
                        superseded = False
            if not superseded and candidate.stat().st_mtime > cutoff:
                continue
            candidate.resolve().relative_to(updates.resolve())
            if (
                not superseded
                and candidate.stat().st_mtime > time.time() - UPDATE_CACHE_MAX_AGE_SECONDS
                and has_update_cache_receipt(candidate)
            ):
                continue
            shutil.rmtree(_extended_windows_path(candidate))
            removed += 1
        except (OSError, ValueError):
            continue
    return removed


def consume_update_result(install_root: str | Path) -> dict[str, object] | None:
    target = (
        Path(install_root).expanduser().resolve()
        / "updates"
        / UPDATE_RESULT_FILE
    )
    try:
        payload = json.loads(target.read_text(encoding="utf-8-sig"))
        target.unlink()
    except (FileNotFoundError, OSError, json.JSONDecodeError):
        return None
    if not isinstance(payload, dict) or payload.get("schema_version") != 1:
        return None
    if payload.get("status") not in {"success", "failed"}:
        payload["status"] = "success" if payload.get("ok") is True else "failed"
    return payload


__all__ = [
    "ABLayerSpec",
    "ABReleaseSpec",
    "ABShellSpec",
    "PackageSource",
    "PreparedUpdate",
    "PRODUCT_ID",
    "UpdateChannel",
    "UpdateError",
    "MandatoryUpdateUnavailable",
    "UpdatePlan",
    "UpdateRelease",
    "apply_update_plan",
    "assert_update_runtime_stopped",
    "canonical_manifest_bytes",
    "check_for_update",
    "cleanup_stale_update_workdirs",
    "consume_update_result",
    "create_update_plan",
    "extract_update_archive",
    "launch_update_helper",
    "load_update_channel",
    "installed_release_identity",
    "is_newer_update",
    "manifest_package_releases",
    "parse_update_manifest",
    "prepare_update",
    "recover_interrupted_update",
    "recover_update_plan",
]
