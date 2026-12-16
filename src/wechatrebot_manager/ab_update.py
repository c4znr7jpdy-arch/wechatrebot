"""Fast layered download, verification, assembly, and atomic A/B slot switching."""
from __future__ import annotations

from dataclasses import dataclass
import json
import os
from pathlib import Path
import shutil
import subprocess
import urllib.error
import uuid

from .ab_layers import (
    LAYER_MANIFEST_FILE,
    LAYER_NAMES,
    extract_verified_layer,
    layer_content_id,
)
from .install_paths import extended_windows_path
from .json_io import write_json_atomic
from .payload import (
    PayloadError,
    _checked_target,
    _safe_relative_path,
    sha256_file,
)
from .runtime_deployment import prepare_deployment
from .runtime_install import apply_environment_transaction, environment_lock, recover_environment
from .runtime_manifest import (
    ENVIRONMENT_JOURNAL,
    ENVIRONMENT_MANIFEST,
    environment_receipt_matches,
    load_environment,
)
from .update_download import download_verified
from .update_errors import UpdateFailure
from .update_logger import UpdateLogger
from .update_manifest import (
    ABLayerSpec,
    ABReleaseSpec,
    ABShellSpec,
    PackageSource,
    UpdateChannel,
    UpdateError,
    UpdateRelease,
)
from .version_slots import (
    SHELLS_DIR,
    SHELL_EXECUTABLE_NAME,
    VERSIONS_DIR,
    VERSION_MANIFEST_FILE,
    active_version_root,
    migrate_legacy_to_version_slot,
    read_current_slot,
    shell_dir,
    shell_executable,
    slot_name_for_release,
    switch_active_slot,
    version_dir,
)


@dataclass(frozen=True, slots=True)
class PreparedABUpdate:
    release: UpdateRelease
    slot_name: str
    shell_id: str
    version_root: Path
    shell_executable: Path
    working_root: Path
    runtime_staging: Path | None = None
    runtime_working: Path | None = None


@dataclass(frozen=True, slots=True)
class AppliedABUpdate:
    update_id: str
    process: subprocess.Popen | None
    version_root: Path
    shell_executable: Path


def _is_link(path: Path) -> bool:
    return path.is_symlink() or bool(hasattr(path, "is_junction") and path.is_junction())


def _installed_shell_matches(root: Path, shell_spec: ABShellSpec) -> bool:
    try:
        sdir = shell_dir(root, shell_spec.shell_id)
        exe = shell_executable(root, shell_spec.shell_id)
        manifest_path = _checked_target(sdir, Path(LAYER_MANIFEST_FILE))
    except (PayloadError, ValueError):
        return False
    if not sdir.is_dir() or _is_link(sdir) or not exe.is_file() or _is_link(exe):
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
        and str(manifest.get("id") or "").upper() == shell_spec.id
    )


def _read_version_manifest_layers(version_root: Path) -> dict[str, dict[str, object]]:
    try:
        manifest_path = _checked_target(version_root, Path(VERSION_MANIFEST_FILE))
    except PayloadError:
        return {}
    if not manifest_path.is_file() or _is_link(manifest_path):
        return {}
    try:
        payload = json.loads(manifest_path.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return {}
    layers = payload.get("layers") if isinstance(payload, dict) else None
    if not isinstance(layers, dict):
        return {}
    return {
        str(name): value
        for name, value in layers.items()
        if isinstance(name, str) and isinstance(value, dict)
    }


def estimate_ab_download_size(
    ab_release: ABReleaseSpec, install_root: str | Path | None,
) -> int:
    """Return total download bytes needed for shell + changed layers on this host."""
    full_size = ab_release.shell.package.size + sum(
        layer.package.size for layer in ab_release.layers
    )
    if install_root is None:
        return full_size
    try:
        root = Path(install_root).expanduser().resolve()
        total = 0 if _installed_shell_matches(root, ab_release.shell) else ab_release.shell.package.size
        active_root = active_version_root(root)
        active_layers = _read_version_manifest_layers(active_root)
        for layer in ab_release.layers:
            recorded = active_layers.get(layer.name)
            if isinstance(recorded, dict) and str(recorded.get("id") or "").upper() == layer.id:
                continue
            total += layer.package.size
        return total
    except (OSError, PayloadError, ValueError):
        return full_size


def _verify_reusable_layer(
    active_root: Path,
    recorded_layer: object,
    expected_id: str,
) -> tuple[dict[str, object], ...] | None:
    if not isinstance(recorded_layer, dict):
        return None
    if str(recorded_layer.get("id") or "").upper() != expected_id:
        return None
    raw_files = recorded_layer.get("files")
    if not isinstance(raw_files, list):
        return None
    try:
        if layer_content_id(raw_files) != expected_id:
            return None
        verified_records: list[dict[str, object]] = []
        for entry in raw_files:
            rel = _safe_relative_path(entry.get("path"))
            source = _checked_target(active_root, rel)
            fs_source = extended_windows_path(source)
            expected_size = int(entry["size"])
            expected_sha = str(entry["sha256"]).upper()
            if (
                not fs_source.is_file()
                or _is_link(fs_source)
                or fs_source.stat().st_size != expected_size
                or sha256_file(fs_source) != expected_sha
            ):
                return None
            verified_records.append({
                "path": rel.as_posix(),
                "sha256": expected_sha,
                "size": expected_size,
            })
        return tuple(verified_records)
    except (OSError, PayloadError, TypeError, ValueError):
        return None


def _link_or_copy_file(source: Path, target: Path) -> None:
    fs_source = extended_windows_path(source)
    fs_target = extended_windows_path(target)
    if fs_target.exists() or _is_link(fs_target):
        raise PayloadError(f"版本槽位目标文件已存在：{target.name}")
    fs_target.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.link(fs_source, fs_target)
    except OSError:
        shutil.copy2(fs_source, fs_target)


def _download_source(
    source: PackageSource,
    target: Path,
    *,
    channel: UpdateChannel,
    completed_before: int,
    total_bytes: int,
    progress_callback,
) -> None:
    def _progress(_phase: str, received: int, _size: int) -> None:
        if progress_callback is not None:
            progress_callback("download", completed_before + received, total_bytes)

    download_verified(
        source.url,
        target,
        size=source.size,
        sha256=source.sha256,
        channel=channel,
        progress_callback=_progress,
        mirrors=source.mirrors,
    )


def _install_shell_from_archive(
    root: Path,
    shell_spec: ABShellSpec,
    archive: Path,
    *,
    progress_callback=None,
) -> Path:
    shells_root = _checked_target(root, Path(SHELLS_DIR), allow_directory=True)
    shells_root.mkdir(parents=True, exist_ok=True)
    target_dir = shell_dir(root, shell_spec.shell_id)
    staging = shells_root / f".staging-{uuid.uuid4().hex[:8]}"
    staging.mkdir(parents=True, exist_ok=False)
    try:
        records = extract_verified_layer(
            archive,
            staging,
            expected_layer="shell",
            expected_id=shell_spec.id,
            allow_shell=True,
            progress_callback=progress_callback,
        )
        exe_in_staging = staging / SHELL_EXECUTABLE_NAME
        if not exe_in_staging.is_file() or _is_link(exe_in_staging):
            raise PayloadError(f"运行壳更新包缺少 {SHELL_EXECUTABLE_NAME}。")
        write_json_atomic(
            staging / LAYER_MANIFEST_FILE,
            {
                "schema_version": 1,
                "layer": "shell",
                "id": shell_spec.id,
                "shell_id": shell_spec.shell_id,
                "files": list(records),
            },
        )
        if target_dir.exists():
            current = read_current_slot(root)
            if current is not None and current.get("shell_id") == shell_spec.shell_id:
                raise UpdateFailure("UPD-1005", "当前正在运行的启动壳已损坏。")
            shutil.rmtree(extended_windows_path(target_dir))
        os.replace(staging, target_dir)
    except Exception:
        shutil.rmtree(extended_windows_path(staging), ignore_errors=True)
        raise
    return shell_executable(root, shell_spec.shell_id)


def _best_effort_migrate_legacy(root: Path) -> None:
    try:
        if read_current_slot(root) is not None:
            return
    except ValueError:
        return
    if not (root / "manager" / "src" / "wechatrebot_manager").is_dir():
        return
    try:
        from .updates import installed_release_identity

        version, build = installed_release_identity(root, "0.0.0")
        migrate_legacy_to_version_slot(root, version=version, build=build)
    except Exception:
        return


def _prepare_runtime_for_ab(
    ab: ABReleaseSpec,
    *,
    root: Path,
    active_root: Path,
    staging: Path,
    cache_dir: Path,
    release: UpdateRelease,
    channel: UpdateChannel,
    progress_callback,
) -> tuple[Path | None, Path | None]:
    if ab.runtime_environment is None:
        return None, None
    env_spec = ab.runtime_environment
    env_id = ab.runtime_environment_id
    staging_env_path = _checked_target(staging, ENVIRONMENT_MANIFEST)

    existing_env_path: Path | None = None
    for candidate in (active_root / ENVIRONMENT_MANIFEST, root / ENVIRONMENT_MANIFEST):
        try:
            if (
                candidate.is_file()
                and not _is_link(candidate)
                and candidate.stat().st_size == env_spec.size
                and sha256_file(candidate) == env_spec.sha256
            ):
                existing_env_path = candidate
                break
        except OSError:
            continue

    if env_id and environment_receipt_matches(env_id, root) and existing_env_path is not None:
        _link_or_copy_file(existing_env_path, staging_env_path)
        if progress_callback is not None:
            progress_callback("runtime_check", 1, 1)
        return None, None

    if existing_env_path is not None:
        _link_or_copy_file(existing_env_path, staging_env_path)
    else:
        cached_env = cache_dir / f"runtime-env-{env_spec.sha256}.json"
        if not (
            cached_env.is_file()
            and not _is_link(cached_env)
            and cached_env.stat().st_size == env_spec.size
            and sha256_file(cached_env) == env_spec.sha256
        ):
            download_verified(
                env_spec.url,
                cached_env,
                size=env_spec.size,
                sha256=env_spec.sha256,
                channel=channel,
                progress_callback=progress_callback,
                mirrors=env_spec.mirrors,
            )
        staging_env_path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(cached_env, staging_env_path)

    environment = load_environment(staging, channel)
    if environment is None:
        raise UpdateError("运行环境清单无法读取。")
    if env_id and environment.identity != env_id:
        raise PayloadError("运行环境清单指纹与发布清单不一致。")
    if environment_receipt_matches(environment.identity, root):
        return None, None

    # Even a removal-only change needs a new receipt and a reversible inventory.
    runtime_working = root / "updates" / f".ab-rt-{uuid.uuid4().hex[:8]}"
    extended_windows_path(runtime_working).mkdir(parents=True, exist_ok=True)
    try:
        runtime_staging = prepare_deployment(
            None,
            root,
            runtime_working,
            channel,
            progress_callback=progress_callback,
            environment_root=staging,
        )
        return runtime_staging, runtime_working
    except Exception:
        shutil.rmtree(extended_windows_path(runtime_working), ignore_errors=True)
        raise


def prepare_ab_update(
    release: UpdateRelease,
    channel: UpdateChannel,
    install_root: str | Path,
    *,
    progress_callback=None,
) -> PreparedABUpdate:
    """Download changed layers, hardlink unchanged layers, and prepare version slot."""
    from . import updates as updates_module

    ab = release.ab_release
    if ab is None:
        raise UpdateFailure("UPD-1003", "当前发布不包含分层更新清单。")
    root = Path(install_root).expanduser().resolve()
    logger = UpdateLogger(root)
    updates_root = _checked_target(root, Path("updates"), allow_directory=True)
    updates_root.mkdir(parents=True, exist_ok=True)
    cache_dir = _checked_target(root, Path("cache/layers"), allow_directory=True)
    cache_dir.mkdir(parents=True, exist_ok=True)

    _best_effort_migrate_legacy(root)

    slot_name = slot_name_for_release(release.version, release.build)
    current = read_current_slot(root)
    if current is not None and current.get("active") == slot_name:
        raise UpdateFailure("UPD-1003", f"目标版本槽位 {slot_name} 正在运行中。")

    shell_needed = not _installed_shell_matches(root, ab.shell)
    active_root = active_version_root(root)
    active_layers = _read_version_manifest_layers(active_root)

    reusable_layers: dict[str, tuple[dict[str, object], ...]] = {}
    layers_to_download: list[ABLayerSpec] = []
    for layer in ab.layers:
        verified_existing = _verify_reusable_layer(
            active_root, active_layers.get(layer.name), layer.id
        )
        if verified_existing is not None:
            reusable_layers[layer.name] = verified_existing
        else:
            layers_to_download.append(layer)

    download_bytes = (
        (ab.shell.package.size if shell_needed else 0)
        + sum(layer.package.size for layer in layers_to_download)
    )
    uncompressed_needed = (
        (ab.shell.package.uncompressed_size or ab.shell.package.size) if shell_needed else 0
    ) + sum(
        (layer.package.uncompressed_size or layer.package.size)
        for layer in layers_to_download
    )
    updates_module._require_update_disk_space(
        root, download_bytes + uncompressed_needed + 64 * 1024**2
    )

    versions_root = _checked_target(root, Path(VERSIONS_DIR), allow_directory=True)
    versions_root.mkdir(parents=True, exist_ok=True)
    target_version_dir = version_dir(root, slot_name)
    staging = versions_root / f".staging-{uuid.uuid4().hex[:8]}"
    staging.mkdir(parents=True, exist_ok=False)
    runtime_working: Path | None = None

    try:
        total_download = max(1, download_bytes)
        completed_bytes = 0
        logger.write("ab_download_started", state="downloading", version=release.version)

        if shell_needed:
            shell_archive = cache_dir / f"shell-{ab.shell.package.sha256}.zip"
            _download_source(
                ab.shell.package,
                shell_archive,
                channel=channel,
                completed_before=completed_bytes,
                total_bytes=total_download,
                progress_callback=progress_callback,
            )
            completed_bytes += ab.shell.package.size
            shell_exe = _install_shell_from_archive(
                root, ab.shell, shell_archive, progress_callback=progress_callback
            )
        else:
            shell_exe = shell_executable(root, ab.shell.shell_id)

        layer_archives: dict[str, Path] = {}
        for layer in layers_to_download:
            archive = cache_dir / f"{layer.name}-{layer.package.sha256}.zip"
            _download_source(
                layer.package,
                archive,
                channel=channel,
                completed_before=completed_bytes,
                total_bytes=total_download,
                progress_callback=progress_callback,
            )
            completed_bytes += layer.package.size
            layer_archives[layer.name] = archive
        if download_bytes == 0 and progress_callback is not None:
            progress_callback("download", 1, 1)

        layers_manifest: dict[str, dict[str, object]] = {}
        seen_paths: set[str] = set()

        def _claim_layer_paths(records: tuple[dict[str, object], ...], layer_name: str) -> None:
            for item in records:
                key = str(item["path"]).casefold()
                if key in seen_paths:
                    raise PayloadError(f"版本层 {layer_name} 与其他层存在重复路径：{item['path']}")
                seen_paths.add(key)

        # Extract freshly downloaded layers first so a duplicate path across
        # layers can never overwrite a hardlinked file in the live active slot.
        for layer in ab.layers:
            if layer.name in reusable_layers:
                continue
            records = extract_verified_layer(
                layer_archives[layer.name],
                staging,
                expected_layer=layer.name,
                expected_id=layer.id,
                allow_shell=False,
                progress_callback=progress_callback,
            )
            _claim_layer_paths(records, layer.name)
            layers_manifest[layer.name] = {
                "id": layer.id,
                "files": list(records),
            }
        for layer in ab.layers:
            if layer.name not in reusable_layers:
                continue
            records = reusable_layers[layer.name]
            _claim_layer_paths(records, layer.name)
            total_reused = len(records)
            for idx, entry in enumerate(records, start=1):
                rel = Path(str(entry["path"]))
                _link_or_copy_file(
                    _checked_target(active_root, rel),
                    _checked_target(staging, rel),
                )
                if progress_callback is not None:
                    progress_callback("assemble", idx, total_reused)
            layers_manifest[layer.name] = {
                "id": layer.id,
                "files": list(records),
            }

        runtime_staging, runtime_working = _prepare_runtime_for_ab(
            ab,
            root=root,
            active_root=active_root,
            staging=staging,
            cache_dir=cache_dir,
            release=release,
            channel=channel,
            progress_callback=progress_callback,
        )

        manager_pkg = staging / "manager" / "src" / "wechatrebot_manager"
        if not manager_pkg.is_dir() or _is_link(manager_pkg):
            raise UpdateError("更新包缺少管理器源码。")

        write_json_atomic(
            staging / VERSION_MANIFEST_FILE,
            {
                "schema_version": 1,
                "version": release.version,
                "build": release.build or 0,
                "shell_id": ab.shell.shell_id,
                "runtime_environment_id": ab.runtime_environment_id,
                "layers": layers_manifest,
            },
        )
        if target_version_dir.exists():
            shutil.rmtree(extended_windows_path(target_version_dir))
        os.replace(staging, target_version_dir)
        logger.write(
            "ab_package_verified",
            state="verified",
            version=release.version,
            details={
                "slot": slot_name,
                "shell_downloaded": shell_needed,
                "layers_downloaded": [layer.name for layer in layers_to_download],
                "layers_reused": sorted(reusable_layers),
            },
        )
        return PreparedABUpdate(
            release=release,
            slot_name=slot_name,
            shell_id=ab.shell.shell_id,
            version_root=target_version_dir,
            shell_executable=shell_exe,
            working_root=cache_dir,
            runtime_staging=runtime_staging,
            runtime_working=runtime_working,
        )
    except Exception as exc:
        shutil.rmtree(extended_windows_path(staging), ignore_errors=True)
        if runtime_working is not None:
            shutil.rmtree(extended_windows_path(runtime_working), ignore_errors=True)
        if isinstance(exc, UpdateFailure):
            logger.write(
                "ab_prepare_failed",
                state="failed",
                version=release.version,
                error_code=exc.definition.code,
                message=exc.detail,
            )
            raise
        if isinstance(exc, (PayloadError, UpdateError)):
            logger.write(
                "ab_verify_failed",
                state="failed",
                version=release.version,
                error_code="UPD-1003",
                message=str(exc),
            )
            raise UpdateFailure("UPD-1003", str(exc)) from exc
        if isinstance(exc, PermissionError):
            logger.write(
                "ab_prepare_failed",
                state="failed",
                version=release.version,
                error_code="UPD-1015",
                message=str(exc),
            )
            raise UpdateFailure("UPD-1015", str(exc)) from exc
        if isinstance(exc, (OSError, urllib.error.URLError)):
            logger.write(
                "ab_download_failed",
                state="failed",
                version=release.version,
                error_code="UPD-1002",
                message=str(exc),
            )
            raise UpdateFailure("UPD-1002", str(exc)) from exc
        raise


def _seed_missing_default_configs(version_root: Path, install_root: Path) -> None:
    rel_dir = Path("app") / "astrbot" / "data" / "config"
    src_dir = version_root / rel_dir
    if not src_dir.is_dir() or _is_link(src_dir):
        return
    for source in sorted(src_dir.rglob("*")):
        fs_source = extended_windows_path(source)
        if not fs_source.is_file() or _is_link(fs_source):
            continue
        rel = source.relative_to(version_root)
        target = _checked_target(install_root, rel)
        fs_target = extended_windows_path(target)
        if not fs_target.exists() and not _is_link(fs_target):
            fs_target.parent.mkdir(parents=True, exist_ok=True)
            # Never replace a file created during startup by another writer.
            temporary = fs_target.with_name("." + uuid.uuid4().hex + ".seed")
            try:
                shutil.copy2(fs_source, temporary)
                try:
                    os.link(temporary, fs_target)
                except FileExistsError:
                    pass
                except OSError:
                    if os.name != "nt":
                        raise
                    try:
                        os.rename(temporary, fs_target)
                    except FileExistsError:
                        pass
            finally:
                temporary.unlink(missing_ok=True)


def _switch_with_environment(
    prepared: PreparedABUpdate, root: Path, update_id: str, current_version: str,
) -> None:
    from .updates import assert_update_runtime_stopped

    with environment_lock(root):
        if (root / ENVIRONMENT_JOURNAL).exists():
            raise UpdateError("上次环境安装未完成，请先在运行中心重试安装。")
        staging = prepared.runtime_staging
        if staging is not None:
            previous = read_current_slot(root)
            if previous is None and (root / "manager/src/wechatrebot_manager").is_dir():
                raise UpdateError("未能保留当前版本，已取消运行环境更新。")
            if previous and (previous.get("pending_update_id") or previous["active"] == prepared.slot_name):
                raise UpdateError("当前版本尚未确认或已发生变化，请重新检查更新。")
            assert_update_runtime_stopped(staging, root)
            apply_environment_transaction(staging, root, identifier=update_id, ab_slot=prepared.slot_name)
        else:
            ab = prepared.release.ab_release
            if ab and ab.runtime_environment_id and not environment_receipt_matches(ab.runtime_environment_id, root):
                raise UpdateError("运行环境在更新准备后已改变，请重新下载更新。")
        try:
            switch_active_slot(
                root,
                version=prepared.slot_name,
                active_version=prepared.release.version,
                build=prepared.release.build or 0,
                shell_id=prepared.shell_id,
                update_id=update_id,
                from_version=current_version,
            )
        except Exception:
            if staging is not None:
                recover_environment(root, slot_update_id=update_id)
            raise


def apply_ab_update(
    prepared: PreparedABUpdate,
    install_root: str | Path,
    *,
    current_version: str = "",
    parent_pid: int | None = None,
    launch: bool = True,
) -> AppliedABUpdate:
    """Install any missing runtime deltas, atomically flip current.json, and launch the shell."""
    root = Path(install_root).expanduser().resolve()
    version_manifest = prepared.version_root / VERSION_MANIFEST_FILE
    if (
        _is_link(prepared.version_root)
        or not prepared.version_root.is_dir()
        or not version_manifest.is_file()
        or _is_link(version_manifest)
    ):
        raise PayloadError("准备就绪的目标版本槽位不完整。")
    if not prepared.shell_executable.is_file() or _is_link(prepared.shell_executable):
        raise PayloadError("目标运行壳可执行文件缺失。")

    # Shared customer files must stay untouched until the new shell has
    # confirmed startup. A refused switch or shell rollback needs no undo.
    update_id = uuid.uuid4().hex
    _switch_with_environment(prepared, root, update_id, current_version)
    Logger = UpdateLogger(root)
    Logger.write(
        "ab_slot_switched",
        state="awaiting_startup",
        version=prepared.release.version,
        details={"slot": prepared.slot_name, "shell_id": prepared.shell_id, "update_id": update_id},
    )

    process: subprocess.Popen | None = None
    if launch:
        environment = os.environ.copy()
        environment.pop("WECHATREBOT_SHELL_FORWARDED", None)
        environment.pop("WECHATREBOT_SHELL_ROLLBACK_FORWARDED", None)
        environment["PYINSTALLER_RESET_ENVIRONMENT"] = "1"
        environment["WECHATREBOT_INSTALL_ROOT"] = str(root)
        environment["WECHATREBOT_VERSION_ROOT"] = str(prepared.version_root)
        environment["WECHATREBOT_FROZEN_SHELL"] = "1"
        environment["WECHATREBOT_UPDATE_ID"] = update_id
        if current_version:
            environment["WECHATREBOT_UPDATE_FROM"] = current_version
        else:
            environment.pop("WECHATREBOT_UPDATE_FROM", None)
        environment["WECHATREBOT_UPDATE_TO"] = prepared.release.version
        environment["WECHATREBOT_UPDATE_RELAUNCH_ROOT"] = str(root)
        environment["WECHATREBOT_WAIT_PID"] = str(
            int(parent_pid if parent_pid is not None else os.getpid())
        )
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(
            subprocess, "DETACHED_PROCESS", 0
        )
        try:
            process = subprocess.Popen(
                [str(prepared.shell_executable), "gui", "--install-root", str(root)],
                cwd=root,
                env=environment,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                close_fds=True,
                creationflags=flags,
            )
        except Exception:
            from .version_slots import rollback_pending_slot

            rollback_pending_slot(root, reason="新版本进程未能启动，已自动切回原版本。")
            raise

    if prepared.runtime_working is not None:
        shutil.rmtree(extended_windows_path(prepared.runtime_working), ignore_errors=True)
    return AppliedABUpdate(
        update_id=update_id,
        process=process,
        version_root=prepared.version_root,
        shell_executable=prepared.shell_executable,
    )


__all__ = [
    "AppliedABUpdate",
    "PreparedABUpdate",
    "apply_ab_update",
    "estimate_ab_download_size",
    "prepare_ab_update",
]
