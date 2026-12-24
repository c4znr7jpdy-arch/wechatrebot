from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import uuid

from .ab_layers import LAYER_MANIFEST_FILE, layer_content_id
from .brand import BrandProfile
from .install_paths import INSTALL_MARKER, extended_windows_path
from .installed_entries import ensure_launcher_executable
from .installer import InstallRequest, perform_install
from .json_io import write_json_atomic
from .location import load_install_location, locator_path
from .payload import _checked_target, sha256_file
from .shortcuts import refresh_windows_shortcuts
from .uninstaller import (
    remove_local_residuals,
    stop_installation_processes,
    validate_uninstall_root,
)
from .version_slots import (
    SHELLS_DIR,
    SHELL_EXECUTABLE_NAME,
    _safe_slot_name,
    read_current_slot,
    shell_dir as installed_shell_dir,
    shell_executable,
    switch_active_slot,
)


DEFAULT_NATIVE_BRAND = BrandProfile(
    display_name="小妹",
    short_name="小妹",
    persona_name="小妹",
)


def _is_link(path: Path) -> bool:
    return path.is_symlink() or bool(hasattr(path, "is_junction") and path.is_junction())


def _installed_shell_matches(target_dir: Path, expected_id: str) -> bool:
    exe = target_dir / SHELL_EXECUTABLE_NAME
    manifest_path = target_dir / LAYER_MANIFEST_FILE
    if not target_dir.is_dir() or _is_link(target_dir) or not exe.is_file() or _is_link(exe):
        return False
    if not manifest_path.is_file() or _is_link(manifest_path):
        return False
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return False
    return (
        isinstance(manifest, dict)
        and manifest.get("schema_version") == 1
        and manifest.get("layer") == "shell"
        and str(manifest.get("id") or "").upper() == expected_id
    )


def install_shell_directory(
    shell_source: str | Path,
    install_root: str | Path,
    *,
    shell_id: str | None = None,
) -> tuple[str, str]:
    """Install a verified --onedir WeChatReBotShell directory under shells/<shell_id>."""

    source = Path(shell_source).expanduser().resolve()
    root = Path(install_root).expanduser().resolve()
    if not source.is_dir() or _is_link(source):
        raise ValueError(f"运行壳目录无效：{source}")
    source_exe = source / SHELL_EXECUTABLE_NAME
    if not source_exe.is_file() or _is_link(source_exe):
        raise ValueError(f"运行壳缺少 {SHELL_EXECUTABLE_NAME}：{source}")
    with source_exe.open("rb") as handle:
        if handle.read(2) != b"MZ":
            raise ValueError(f"运行壳主程序不是有效的 Windows EXE：{source_exe}")

    records: list[dict[str, object]] = []
    source_files: list[tuple[Path, str]] = []
    for item in sorted(source.rglob("*")):
        if _is_link(item):
            raise ValueError(f"运行壳目录不能包含符号链接：{item.name}")
        if not item.is_file():
            continue
        relative = item.relative_to(source).as_posix()
        if relative.casefold() == LAYER_MANIFEST_FILE:
            continue
        fs_item = extended_windows_path(item)
        records.append({
            "path": relative,
            "sha256": sha256_file(fs_item),
            "size": fs_item.stat().st_size,
        })
        source_files.append((item, relative))

    if not records:
        raise ValueError("运行壳目录为空。")
    content_id = layer_content_id(records)
    resolved_shell_id = (
        _safe_slot_name(shell_id)
        if shell_id and str(shell_id).strip()
        else f"shell-{content_id[:16].lower()}"
    )

    source_manifest = source / LAYER_MANIFEST_FILE
    if source_manifest.is_file() and not _is_link(source_manifest):
        try:
            declared = json.loads(source_manifest.read_text(encoding="utf-8-sig"))
        except (OSError, UnicodeError, json.JSONDecodeError) as exc:
            raise ValueError("运行壳清单无法读取。") from exc
        if (
            not isinstance(declared, dict)
            or declared.get("schema_version") != 1
            or declared.get("layer") != "shell"
            or str(declared.get("id") or "").upper() != content_id
        ):
            raise ValueError("运行壳清单指纹与文件不一致。")
        declared_shell_id = str(declared.get("shell_id") or "").strip()
        if declared_shell_id and declared_shell_id != resolved_shell_id:
            raise ValueError("运行壳标识与清单不一致。")

    shells_root = _checked_target(root, Path(SHELLS_DIR), allow_directory=True)
    shells_root.mkdir(parents=True, exist_ok=True)
    target_dir = installed_shell_dir(root, resolved_shell_id)
    if _installed_shell_matches(target_dir, content_id):
        return resolved_shell_id, content_id

    staging = shells_root / f".staging-{uuid.uuid4().hex[:8]}"
    staging.mkdir(parents=True, exist_ok=False)
    try:
        for src_file, relative in source_files:
            dst = extended_windows_path(staging / Path(relative))
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(extended_windows_path(src_file), dst)
        write_json_atomic(
            staging / LAYER_MANIFEST_FILE,
            {
                "schema_version": 1,
                "layer": "shell",
                "id": content_id,
                "shell_id": resolved_shell_id,
                "files": records,
            },
        )
        if not (staging / SHELL_EXECUTABLE_NAME).is_file():
            raise RuntimeError(f"暂存运行壳缺少 {SHELL_EXECUTABLE_NAME}。")
        if target_dir.exists():
            shutil.rmtree(extended_windows_path(target_dir))
        os.replace(extended_windows_path(staging), extended_windows_path(target_dir))
    except Exception:
        shutil.rmtree(extended_windows_path(staging), ignore_errors=True)
        raise

    if not shell_executable(root, resolved_shell_id).is_file():
        raise RuntimeError(f"运行壳部署不完整：{resolved_shell_id}")
    return resolved_shell_id, content_id


def install_from_native_setup(
    payload_root: str | Path,
    install_root: str | Path,
    *,
    shell_dir: str | Path | None = None,
    shell_id: str | None = None,
) -> dict[str, object]:
    """Install a verified payload behind a native Windows setup shell."""

    root = Path(install_root).expanduser().resolve()
    stopped = 0
    existing_install = (root / INSTALL_MARKER).is_file()
    if existing_install:
        stopped = stop_installation_processes(root)
    verified = perform_install(
        InstallRequest(
            install_root=root,
            payload_root=Path(payload_root),
            brand=DEFAULT_NATIVE_BRAND,
        ),
        create_shortcuts=False,
        create_entrypoints=False,
        preserve_existing_settings=existing_install,
    )
    if verified is None:
        raise RuntimeError("原生安装程序未提供有效载荷。")

    installed_shell_id = ""
    if shell_dir is not None:
        installed_shell_id, _ = install_shell_directory(
            shell_dir,
            root,
            shell_id=shell_id,
        )
        slot = read_current_slot(root)
        if slot is not None:
            switch_active_slot(
                root,
                version=str(slot["active"]),
                active_version=str(slot.get("active_version") or slot["active"]),
                build=int(slot.get("active_build", 0) or 0),
                shell_id=installed_shell_id,
            )

    if not ensure_launcher_executable(root):
        raise RuntimeError("无法创建安装目录的启动程序。")

    if installed_shell_id and existing_install:
        try:
            refresh_windows_shortcuts(
                root,
                description=f"启动{DEFAULT_NATIVE_BRAND.display_name}",
            )
        except Exception:
            pass

    result: dict[str, object] = {
        "ok": True,
        "install_root": str(root),
        "file_count": len(verified.files),
        "stopped_processes": stopped,
    }
    if installed_shell_id:
        result["shell_id"] = installed_shell_id
    return result


def prepare_native_uninstall(install_root: str | Path) -> dict[str, object]:
    """Stop processes and remove locator/log residue before Inno removes files."""

    root = validate_uninstall_root(install_root)
    stopped = stop_installation_processes(root)
    residual_root = locator_path().parent.resolve()
    if residual_root.parent == residual_root or residual_root.name != "WeChatReBot":
        raise RuntimeError("本机残留目录无效，已停止卸载。")
    if residual_root != root and load_install_location() == root:
        remove_local_residuals(residual_root.parent)
    return {"ok": True, "stopped_processes": stopped}


__all__ = [
    "DEFAULT_NATIVE_BRAND",
    "install_from_native_setup",
    "install_shell_directory",
    "prepare_native_uninstall",
]
