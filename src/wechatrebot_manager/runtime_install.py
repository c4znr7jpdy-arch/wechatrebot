"""One environment installation with the existing durable rollback journal."""
from __future__ import annotations

from contextlib import contextmanager
import json
from pathlib import Path
import shutil
import threading
import uuid

from .install_paths import extended_windows_path
from .json_io import write_json_atomic
from .payload import _checked_target, _safe_relative_path, install_payload, verify_payload
from .runtime_deployment import prepare_deployment, verify_deployment_environment
from .runtime_manifest import ENVIRONMENT_JOURNAL
from .single_instance import SingleInstanceLock
from .update_manifest import UpdateChannel, UpdateError
from .update_rollback import CONTROL_FILES, UpdateFileBackup, restore_update_targets, snapshot_update_targets

_SLOT_RECOVERY_LOCK = threading.Lock()


@contextmanager
def environment_lock(root: Path):
    lock = SingleInstanceLock(f"update-helper:{root}")
    if not lock.acquire():
        raise UpdateError("应用或环境正在更新，请稍后重试。")
    try:
        yield
    finally:
        lock.release()


def recover_environment(root: Path, *, slot_update_id: str = "", startup: bool = False) -> None:
    """Caller holds the update lock. On startup only reconcile slot transactions."""
    path = _checked_target(root, ENVIRONMENT_JOURNAL)
    if not path.exists():
        return
    journal = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(journal, dict) or journal.get("environment_transaction") != 1:
        raise UpdateError("环境恢复记录无效。")
    target = journal.get("ab_slot")
    if (startup or slot_update_id) and not target:
        return  # Standalone installs still require an explicit retry.
    committed = journal.get("state") == "committed"
    if target:
        from .version_slots import read_current_slot

        if slot_update_id and journal.get("update_id") != slot_update_id:
            raise UpdateError("运行环境恢复记录与版本更新不匹配。")
        slot = read_current_slot(root)
        if slot and slot.get("pending_update_id"):
            raise UpdateError("新版本尚未确认启动，请稍后重试。")
        # The pointer is the commit record, including after a crash between
        # confirming the slot and removing the environment journal.
        committed = bool(slot and slot["active"] == target)
    rollback = _checked_target(root, _safe_relative_path(journal.get("rollback_root")), allow_directory=True)
    if not rollback.name.startswith(".environment-rollback-") or rollback.parent != root / "updates":
        raise UpdateError("环境回滚路径无效。")
    if not isinstance(journal.get("files"), list):
        raise UpdateError("环境恢复文件清单无效。")
    from .runtime_deployment import validate_deployment_path
    for entry in journal["files"]:
        if not isinstance(entry, dict):
            raise UpdateError("环境恢复文件条目无效。")
        relative = _safe_relative_path(entry.get("path"))
        backup = _safe_relative_path(entry.get("backup"))
        if len(backup.parts) != 2 or backup.parts[0] != "files":
            raise UpdateError("环境恢复备份路径无效。")
        if relative not in CONTROL_FILES:
            validate_deployment_path(relative, kind="environment", removing=True)
    if not committed:
        if startup:
            from .launcher import installation_services_stopped

            if not installation_services_stopped(root):
                raise UpdateError("请先停止机器人，再恢复运行环境。")
        restore_update_targets(journal, root)
    path.unlink()
    shutil.rmtree(rollback, ignore_errors=True)


def reconcile_slot_environment(root: Path, update_id: str = "") -> None:
    """Resolve shared runtime changes after a manager or fixed-shell slot switch."""
    # Window confirmation and the first WebView status request can overlap.
    with _SLOT_RECOVERY_LOCK:
        if (root / ENVIRONMENT_JOURNAL).exists():
            with environment_lock(root):
                recover_environment(root, slot_update_id=update_id, startup=not update_id)


def apply_environment_transaction(staging: Path, root: Path, *, identifier: str,
                                  ab_slot: str = "", progress_callback=None) -> None:
    """Under the update lock, retain shared files until the slot is confirmed."""
    path = _checked_target(root, ENVIRONMENT_JOURNAL)
    if path.exists():
        raise UpdateError("上次环境安装未完成，请先在运行中心重试安装。")
    verified = verify_payload(staging)
    rollback = root / "updates" / f".environment-rollback-{identifier}"
    journal = snapshot_update_targets(staging, root, rollback, update_id=identifier,
                                      version="environment", verified_payload=verified)
    journal["environment_transaction"] = 1
    if ab_slot:
        journal["ab_slot"] = ab_slot
    write_json_atomic(path, journal)
    try:
        install_payload(staging, root, verified_payload=verified, preserve_existing_user_config=True,
                        unchanged_files={Path(name): digest for name, digest in journal["unchanged_files"].items()},
                        before_replace=UpdateFileBackup(journal, root).retain,
                        progress_callback=progress_callback)
        if ab_slot:
            return
        journal["state"] = "committed"
        write_json_atomic(path, journal)
    except Exception:
        restore_update_targets(journal, root)
        path.unlink()
        shutil.rmtree(rollback, ignore_errors=True)
        raise
    recover_environment(root)


def install_environment(root: Path, channel: UpdateChannel, *, progress_callback=None) -> None:
    from .launcher import installation_services_stopped

    with environment_lock(root):
        if not installation_services_stopped(root):
            raise UpdateError("请先停止机器人，再安装运行环境。")
        recover_environment(root)
        identifier = uuid.uuid4().hex
        working = _checked_target(root, Path(f"updates/.environment-{identifier}"), allow_directory=True)
        working.mkdir(parents=True)
        try:
            staging = prepare_deployment(None, root, working, channel, progress_callback=progress_callback)
            if not installation_services_stopped(root):
                raise UpdateError("机器人已开始运行，环境安装已取消。")
            verify_deployment_environment(staging, root, channel)
            apply_environment_transaction(staging, root, identifier=identifier, progress_callback=progress_callback)
        finally:
            shutil.rmtree(extended_windows_path(working), ignore_errors=True)
