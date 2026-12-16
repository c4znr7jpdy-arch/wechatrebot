"""A/B version-slot pointers, fast switching, rollback, and legacy migration."""
from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import shutil
import time
import uuid

from .ab_layers import (
    LAYER_NAMES,
    classify_application_path,
    layer_content_id,
)
from .install_paths import extended_windows_path
from .json_io import write_json_atomic
from .payload import PayloadError, _checked_target, sha256_file
from .runtime_install import reconcile_slot_environment
from .runtime_manifest import ENVIRONMENT_MANIFEST

CURRENT_SLOT_FILE = "current.json"
VERSIONS_DIR = "versions"
SHELLS_DIR = "shells"
VERSION_MANIFEST_FILE = "version-manifest.json"
SHELL_EXECUTABLE_NAME = "WeChatReBotShell.exe"
_UPDATE_RESULT_FILE = "update-result.json"
_SLOT_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_UPDATE_ID_RE = re.compile(r"^[0-9a-f]{32}$")
_LEGACY_MANAGED_ROOTS = (
    "manager/src",
    "manager/pyproject.toml",
    "app/engine",
    "app/bridge/src",
    "app/bridge/vendor",
    "app/astrbot/ai_plugin",
    "app/astrbot/nonebot-plugin-mystool",
    "app/astrbot/data/plugins",
    "app/astrbot/data/dist",
    "app/astrbot/data/config",
    "config/templates",
    "legal",
)
_STAGING_KEEP_SECONDS = 3600


def _is_link(path: Path) -> bool:
    return path.is_symlink() or bool(hasattr(path, "is_junction") and path.is_junction())


def _safe_slot_name(value: object) -> str:
    if not isinstance(value, str):
        raise ValueError("版本槽位名称必须是字符串。")
    name = value.strip()
    if (
        not name
        or len(name) > 64
        or ".." in name
        or not _SLOT_NAME_RE.fullmatch(name)
        or os.path.isreserved(name)
    ):
        raise ValueError(f"版本槽位名称无效：{value}")
    return name


def _non_negative_int(value: object, *, default: int = 0) -> int:
    if value is None:
        return default
    if type(value) is not int or value < 0:
        raise ValueError("版本槽位数值字段无效。")
    return value


def _optional_slot_name(value: object) -> str:
    if value in (None, ""):
        return ""
    return _safe_slot_name(value)


def _optional_update_id(value: object) -> str:
    if value in (None, ""):
        return ""
    if not isinstance(value, str) or not _UPDATE_ID_RE.fullmatch(value):
        raise ValueError("更新事务标识无效。")
    return value


def slot_name_for_release(version: str, build: int | None = None) -> str:
    base = _safe_slot_name(version)
    build_int = _non_negative_int(build, default=0)
    if build_int > 0:
        return _safe_slot_name(f"{base}-b{build_int}")
    return base


def _check_directory(root: Path, relative: Path) -> Path:
    path = _checked_target(root, relative, allow_directory=True)
    if path.exists() and not path.is_dir():
        raise ValueError(f"版本路径不是目录：{relative.as_posix()}")
    return path


def version_dir(install_root: str | Path, version: str) -> Path:
    root = Path(install_root).expanduser().resolve()
    return _check_directory(root, Path(VERSIONS_DIR) / _safe_slot_name(version))


def shell_dir(install_root: str | Path, shell_id: str) -> Path:
    root = Path(install_root).expanduser().resolve()
    return _check_directory(root, Path(SHELLS_DIR) / _safe_slot_name(shell_id))


def shell_executable(install_root: str | Path, shell_id: str) -> Path:
    root = Path(install_root).expanduser().resolve()
    return _checked_target(root, Path(SHELLS_DIR) / _safe_slot_name(shell_id) / SHELL_EXECUTABLE_NAME)


def read_current_slot(install_root: str | Path) -> dict[str, object] | None:
    root = Path(install_root).expanduser().resolve()
    try:
        pointer_path = _checked_target(root, Path(CURRENT_SLOT_FILE))
    except PayloadError as exc:
        raise ValueError("版本指针文件位置不安全。") from exc
    if not pointer_path.is_file():
        return None
    try:
        raw = json.loads(pointer_path.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"版本指针无法读取：{exc}") from exc
    if not isinstance(raw, dict) or raw.get("schema_version") != 1:
        raise ValueError("版本指针格式不受支持。")
    active = _safe_slot_name(raw.get("active"))
    previous = _optional_slot_name(raw.get("previous"))
    return {
        "schema_version": 1,
        "active": active,
        "active_version": _optional_slot_name(raw.get("active_version")) or active,
        "active_build": _non_negative_int(raw.get("active_build", 0)),
        "previous": previous,
        "previous_version": (_optional_slot_name(raw.get("previous_version")) or previous) if previous else "",
        "previous_build": _non_negative_int(raw.get("previous_build", 0)),
        "shell_id": _optional_slot_name(raw.get("shell_id")),
        "previous_shell_id": _optional_slot_name(raw.get("previous_shell_id")),
        "pending_update_id": _optional_update_id(raw.get("pending_update_id")),
        "pending_from": _optional_slot_name(raw.get("pending_from")),
        "pending_attempts": _non_negative_int(raw.get("pending_attempts", 0)),
        "updated_at": str(raw.get("updated_at") or ""),
    }


def _write_current_slot(root: Path, slot: dict[str, object]) -> dict[str, object]:
    pointer_path = _checked_target(root, Path(CURRENT_SLOT_FILE))
    active = str(slot["active"])
    previous = str(slot.get("previous") or "")
    payload = {
        "schema_version": 1,
        "active": active,
        "active_version": str(slot.get("active_version") or active),
        "active_build": int(slot.get("active_build", 0) or 0),
        "previous": previous,
        "previous_version": (str(slot.get("previous_version") or previous) if previous else ""),
        "previous_build": int(slot.get("previous_build", 0) or 0),
        "shell_id": str(slot.get("shell_id") or ""),
        "previous_shell_id": str(slot.get("previous_shell_id") or ""),
        "pending_update_id": str(slot.get("pending_update_id") or ""),
        "pending_from": str(slot.get("pending_from") or ""),
        "pending_attempts": int(slot.get("pending_attempts", 0) or 0),
        "updated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }
    write_json_atomic(pointer_path, payload)
    return payload


def active_version_root(install_root: str | Path) -> Path:
    root = Path(install_root).expanduser().resolve()
    try:
        slot = read_current_slot(root)
    except ValueError:
        return root
    if slot is None:
        return root
    try:
        candidate = version_dir(root, str(slot["active"]))
    except (PayloadError, ValueError):
        return root
    if candidate.is_dir() and not _is_link(candidate):
        return candidate
    return root


def active_manager_executable(install_root: str | Path) -> Path | None:
    root = Path(install_root).expanduser().resolve()
    try:
        slot = read_current_slot(root)
    except ValueError:
        slot = None
    if slot is not None and slot.get("shell_id"):
        try:
            shell_exe = shell_executable(root, str(slot["shell_id"]))
            if shell_exe.is_file() and not _is_link(shell_exe):
                return shell_exe
        except (PayloadError, ValueError):
            pass
    try:
        legacy = _checked_target(root, Path("manager/WeChatReBot.exe"))
    except PayloadError:
        return None
    if legacy.is_file() and not _is_link(legacy):
        return legacy
    return None


def active_release_identity(install_root: str | Path) -> tuple[str, int] | None:
    try:
        slot = read_current_slot(install_root)
    except ValueError:
        return None
    if slot is None:
        return None
    return (
        str(slot.get("active_version") or slot["active"]),
        int(slot.get("active_build", 0) or 0),
    )


def switch_active_slot(
    install_root: str | Path,
    *,
    version: str,
    active_version: str = "",
    build: int = 0,
    shell_id: str = "",
    update_id: str = "",
    from_version: str = "",
) -> dict[str, object]:
    root = Path(install_root).expanduser().resolve()
    target_version = _safe_slot_name(version)
    resolved_active_version = _optional_slot_name(active_version) or target_version
    target_build = _non_negative_int(build)
    target_dir = version_dir(root, target_version)
    if not target_dir.is_dir() or _is_link(target_dir):
        raise ValueError(f"目标版本目录不存在：{target_version}")
    target_shell = _optional_slot_name(shell_id)
    if target_shell:
        exe = shell_executable(root, target_shell)
        if not exe.is_file() or _is_link(exe):
            raise ValueError(f"目标运行壳缺失：{target_shell}")
    pending_id = _optional_update_id(update_id)
    existing = read_current_slot(root)
    previous = ""
    previous_version = ""
    previous_build = 0
    previous_shell = ""
    if existing is not None:
        if str(existing["active"]) != target_version:
            previous = str(existing["active"])
            previous_version = str(existing.get("active_version") or previous)
            previous_build = int(existing.get("active_build", 0) or 0)
            previous_shell = str(existing.get("shell_id") or "")
        else:
            previous = str(existing.get("previous") or "")
            previous_version = (
                str(existing.get("previous_version") or previous) if previous else ""
            )
            previous_build = int(existing.get("previous_build", 0) or 0)
            previous_shell = str(existing.get("previous_shell_id") or "")
    pending_from = _optional_slot_name(from_version) or previous_version or previous
    return _write_current_slot(
        root,
        {
            "active": target_version,
            "active_version": resolved_active_version,
            "active_build": target_build,
            "previous": previous,
            "previous_version": previous_version,
            "previous_build": previous_build,
            "shell_id": target_shell or previous_shell,
            "previous_shell_id": previous_shell,
            "pending_update_id": pending_id,
            "pending_from": pending_from if pending_id else "",
            "pending_attempts": 0,
        },
    )


def _rollback_slot_state(
    root: Path,
    slot: dict[str, object],
    *,
    reason: str = "",
) -> dict[str, object] | None:
    previous = str(slot.get("previous") or "")
    if not previous:
        return None
    previous_dir = version_dir(root, previous)
    if not previous_dir.is_dir() or _is_link(previous_dir):
        return None
    previous_version = str(slot.get("previous_version") or previous)
    failed_version = str(slot.get("active_version") or slot["active"])
    pending_id = str(slot.get("pending_update_id") or "")
    previous_shell = str(slot.get("previous_shell_id") or "")
    restored_shell = str(slot.get("shell_id") or "")
    if previous_shell:
        try:
            exe = shell_executable(root, previous_shell)
            if exe.is_file() and not _is_link(exe):
                restored_shell = previous_shell
        except (PayloadError, ValueError):
            pass
    updated = _write_current_slot(
        root,
        {
            "active": previous,
            "active_version": previous_version,
            "active_build": int(slot.get("previous_build", 0) or 0),
            "previous": "",
            "previous_version": "",
            "previous_build": 0,
            "shell_id": restored_shell,
            "previous_shell_id": "",
            "pending_update_id": "",
            "pending_from": "",
            "pending_attempts": 0,
        },
    )
    reconcile_slot_environment(root, pending_id)
    message = reason.strip() or "新版本启动未确认，已自动切回原版本。"
    updates_root = root / "updates"
    updates_root.mkdir(parents=True, exist_ok=True)
    result_payload: dict[str, object] = {
        "schema_version": 1,
        "ok": False,
        "status": "failed",
        "recovery_status": "restored",
        "error_code": "UPD-1009",
        "version": failed_version,
        "from_version": previous_version,
        "title": "更新未完成",
        "message": message,
    }
    if pending_id:
        result_payload["update_id"] = pending_id
    write_json_atomic(updates_root / _UPDATE_RESULT_FILE, result_payload)
    return updated


def resolve_slot_for_launch(
    install_root: str | Path,
) -> tuple[Path, Path | None, dict[str, object]] | None:
    root = Path(install_root).expanduser().resolve()
    slot = read_current_slot(root)
    if slot is None:
        return None
    pending_id = str(slot.get("pending_update_id") or "")
    attempts = int(slot.get("pending_attempts", 0) or 0)
    if pending_id:
        if attempts >= 1:
            rolled_back = _rollback_slot_state(root, slot)
            if rolled_back is not None:
                return (
                    version_dir(root, str(rolled_back["active"])),
                    active_manager_executable(root),
                    rolled_back,
                )
        slot = _write_current_slot(
            root,
            {**slot, "pending_attempts": attempts + 1},
        )
    active_dir = version_dir(root, str(slot["active"]))
    if not active_dir.is_dir() or _is_link(active_dir):
        rolled_back = _rollback_slot_state(
            root, slot, reason="目标版本文件不完整，已自动切回原版本。"
        )
        if rolled_back is not None:
            return (
                version_dir(root, str(rolled_back["active"])),
                active_manager_executable(root),
                rolled_back,
            )
    return active_dir, active_manager_executable(root), slot


def rollback_pending_slot(
    install_root: str | Path, *, reason: str = "",
) -> dict[str, object] | None:
    root = Path(install_root).expanduser().resolve()
    slot = read_current_slot(root)
    if slot is None or not slot.get("pending_update_id"):
        return None
    return _rollback_slot_state(root, slot, reason=reason)


def _mark_config_pending(root: Path, slot: dict) -> None:
    path = _checked_target(root, Path("updates/slot-defaults.json"))
    write_json_atomic(path, {"slot": slot["active"], "update_id": slot["pending_update_id"]})


def reconcile_slot_defaults(root: Path) -> None:
    from .ab_update import _seed_missing_default_configs
    from .domain_migration import migrate_service_domains

    marker = _checked_target(root, Path("updates/slot-defaults.json"))
    if not marker.exists():
        return
    slot = read_current_slot(root)
    if not slot or slot.get("pending_update_id"):
        return
    record = json.loads(marker.read_text("utf-8"))
    if record.get("slot") == slot["active"]:
        _seed_missing_default_configs(version_dir(root, slot["active"]), root)
        migrate_service_domains(root)
    marker.unlink(missing_ok=True)


def confirm_slot_startup(
    install_root: str | Path, update_id: str = "",
) -> dict[str, object] | None:
    root = Path(install_root).expanduser().resolve()
    slot = read_current_slot(root)
    if slot is None:
        return None
    pending_id = str(slot.get("pending_update_id") or "")
    if not pending_id:
        return None
    if update_id and pending_id != update_id:
        return None
    from_version = str(slot.get("pending_from") or slot.get("previous_version") or slot.get("previous") or "")
    # A pending unconfirmed shell can still roll back without running manager
    # code. Only commit shared settings after that rollback boundary.
    _mark_config_pending(root, slot)
    committed = _write_current_slot(
        root,
        {
            **slot,
            "pending_update_id": "",
            "pending_from": "",
            "pending_attempts": 0,
        },
    )
    reconcile_slot_environment(root, pending_id)
    reconcile_slot_defaults(root)
    updates_root = root / "updates"
    updates_root.mkdir(parents=True, exist_ok=True)
    write_json_atomic(
        updates_root / _UPDATE_RESULT_FILE,
        {
            "schema_version": 1,
            "ok": True,
            "status": "success",
            "version": committed.get("active_version") or committed["active"],
            "from_version": from_version,
            "message": "更新已完成。",
        },
    )
    return committed


def _cleanup_slot_container(
    container: Path,
    keep: set[str],
    *,
    now: float,
) -> list[str]:
    removed: list[str] = []
    if not container.is_dir() or _is_link(container):
        return removed
    for entry in sorted(container.iterdir(), key=lambda item: item.name.casefold()):
        if entry.name in keep:
            continue
        if _is_link(entry):
            continue
        if entry.name.startswith(".staging-"):
            try:
                if now - entry.stat().st_mtime < _STAGING_KEEP_SECONDS:
                    continue
            except OSError:
                continue
        if entry.is_dir():
            shutil.rmtree(extended_windows_path(entry), ignore_errors=True)
            if not entry.exists():
                removed.append(entry.name)
    return removed


def cleanup_old_version_slots(
    install_root: str | Path, *, keep_previous: bool = False,
) -> tuple[str, ...]:
    root = Path(install_root).expanduser().resolve()
    slot = read_current_slot(root)
    if slot is None:
        return ()
    now = time.time()
    pending = bool(slot.get("pending_update_id"))
    keep_versions = {str(slot["active"])}
    if (pending or keep_previous) and slot.get("previous"):
        keep_versions.add(str(slot["previous"]))
    keep_shells = {
        value for value in (
            str(slot.get("shell_id") or ""),
            str(slot.get("previous_shell_id") or "") if (pending or keep_previous) else "",
        ) if value
    }
    removed = _cleanup_slot_container(root / VERSIONS_DIR, keep_versions, now=now)
    removed.extend(
        f"shells/{name}"
        for name in _cleanup_slot_container(root / SHELLS_DIR, keep_shells, now=now)
    )
    return tuple(removed)


def _link_or_copy(source: Path, destination: Path) -> None:
    fs_source = extended_windows_path(source)
    fs_dest = extended_windows_path(destination)
    fs_dest.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.link(fs_source, fs_dest)
    except OSError:
        shutil.copy2(fs_source, fs_dest)


def _iter_legacy_managed_files(root: Path) -> list[tuple[Path, str]]:
    collected: dict[str, tuple[Path, str]] = {}
    for entry in _LEGACY_MANAGED_ROOTS:
        candidate = root / entry
        if not candidate.exists() or _is_link(candidate):
            continue
        items = [candidate] if candidate.is_file() else [
            item for item in sorted(candidate.rglob("*"))
            if extended_windows_path(item).is_file() and not _is_link(extended_windows_path(item))
        ]
        for item in items:
            if "__pycache__" in item.parts or item.suffix.casefold() == ".pyc":
                continue
            rel_posix = item.relative_to(root).as_posix()
            layer = classify_application_path(rel_posix, size=extended_windows_path(item).stat().st_size)
            if layer is not None:
                collected[rel_posix.casefold()] = (item, layer)
    return [collected[key] for key in sorted(collected)]


def migrate_legacy_to_version_slot(
    install_root: str | Path,
    *,
    version: str,
    build: int = 0,
    shell_id: str = "",
    force: bool = False,
) -> dict[str, object] | None:
    """Populate versions/<version> and current.json idempotently from a legacy layout."""
    root = Path(install_root).expanduser().resolve()
    existing = read_current_slot(root)
    if existing is not None and not force:
        return existing
    if not (root / "manager" / "src" / "wechatrebot_manager").is_dir():
        return existing
    target_version = _safe_slot_name(version)
    target_build = _non_negative_int(build)
    target_slot = slot_name_for_release(target_version, target_build)
    if (
        existing is not None
        and str(existing.get("active")) == target_slot
        and str(existing.get("active_version")) == target_version
        and int(existing.get("active_build", 0) or 0) == target_build
        and not existing.get("pending_update_id")
    ):
        return existing
    target_shell = _optional_slot_name(shell_id)
    if not target_shell and existing is not None:
        target_shell = _optional_slot_name(existing.get("shell_id"))
    if target_shell:
        exe = shell_executable(root, target_shell)
        if not exe.is_file() or _is_link(exe):
            target_shell = ""
    files = _iter_legacy_managed_files(root)
    if not files:
        return existing

    versions_root = _check_directory(root, Path(VERSIONS_DIR))
    versions_root.mkdir(parents=True, exist_ok=True)
    destination = version_dir(root, target_slot)
    if not force and destination.is_dir() and (destination / VERSION_MANIFEST_FILE).is_file():
        return _write_current_slot(
            root,
            {
                "active": target_slot,
                "active_version": target_version,
                "active_build": target_build,
                "previous": "",
                "previous_version": "",
                "previous_build": 0,
                "shell_id": target_shell,
                "previous_shell_id": "",
                "pending_update_id": "",
                "pending_from": "",
                "pending_attempts": 0,
            },
        )

    staging = versions_root / f".staging-m-{uuid.uuid4().hex[:8]}"
    staging.mkdir(parents=True, exist_ok=False)
    try:
        layer_files: dict[str, list[dict[str, object]]] = {name: [] for name in LAYER_NAMES}
        for source, layer in files:
            relative = source.relative_to(root)
            rel_posix = relative.as_posix()
            fs_source = extended_windows_path(source)
            size = fs_source.stat().st_size
            digest = sha256_file(fs_source)
            _link_or_copy(source, staging / relative)
            layer_files[layer].append({
                "path": rel_posix,
                "sha256": digest,
                "size": size,
            })

        env_manifest_src = root / ENVIRONMENT_MANIFEST
        runtime_env_id = ""
        if env_manifest_src.is_file() and not _is_link(env_manifest_src):
            _link_or_copy(env_manifest_src, staging / ENVIRONMENT_MANIFEST)
            try:
                env_payload = json.loads(env_manifest_src.read_text(encoding="utf-8"))
                if isinstance(env_payload, dict) and isinstance(env_payload.get("id"), str):
                    runtime_env_id = env_payload["id"].upper()
            except (OSError, UnicodeError, json.JSONDecodeError):
                runtime_env_id = ""

        layers_manifest: dict[str, dict[str, object]] = {}
        for name in LAYER_NAMES:
            entries = sorted(layer_files[name], key=lambda item: str(item["path"]).casefold())
            if entries:
                layers_manifest[name] = {
                    "id": layer_content_id(entries),
                    "files": entries,
                }
        write_json_atomic(
            staging / VERSION_MANIFEST_FILE,
            {
                "schema_version": 1,
                "version": target_version,
                "build": target_build,
                "shell_id": target_shell,
                "runtime_environment_id": runtime_env_id,
                "layers": layers_manifest,
            },
        )
        if destination.exists():
            shutil.rmtree(extended_windows_path(destination))
        os.replace(staging, destination)
    except Exception:
        shutil.rmtree(extended_windows_path(staging), ignore_errors=True)
        raise
    return _write_current_slot(
        root,
        {
            "active": target_slot,
            "active_version": target_version,
            "active_build": target_build,
            "previous": "",
            "previous_version": "",
            "previous_build": 0,
            "shell_id": target_shell,
            "previous_shell_id": "",
            "pending_update_id": "",
            "pending_from": "",
            "pending_attempts": 0,
        },
    )


__all__ = [
    "CURRENT_SLOT_FILE",
    "SHELLS_DIR",
    "SHELL_EXECUTABLE_NAME",
    "VERSIONS_DIR",
    "VERSION_MANIFEST_FILE",
    "active_manager_executable",
    "active_release_identity",
    "active_version_root",
    "cleanup_old_version_slots",
    "confirm_slot_startup",
    "migrate_legacy_to_version_slot",
    "read_current_slot",
    "resolve_slot_for_launch",
    "rollback_pending_slot",
    "shell_dir",
    "shell_executable",
    "slot_name_for_release",
    "switch_active_slot",
    "version_dir",
]
