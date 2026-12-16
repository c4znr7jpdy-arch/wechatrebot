from __future__ import annotations

from contextlib import closing
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path, PurePosixPath, PureWindowsPath
import shutil
import sqlite3
import tempfile
import uuid
import zipfile

from . import __version__
from .install_paths import INSTALL_MARKER, extended_windows_path
from .payload import PayloadError, _checked_target, sha256_file

_SQLITE_MAGIC = b"SQLite format 3\x00"
_SQLITE_SIDECAR_SUFFIXES = ("-wal", "-shm", "-journal")


def _fs_path(path: Path) -> Path:
    if os.name == "nt" and len(str(path)) >= 240:
        return extended_windows_path(path)
    return path


def _is_sqlite_file(path: Path) -> bool:
    try:
        with _fs_path(path).open("rb") as handle:
            return handle.read(len(_SQLITE_MAGIC)) == _SQLITE_MAGIC
    except FileNotFoundError:
        return False
    except OSError as exc:
        raise BackupError("无法检查备份文件，已保留原备份。") from exc


def _snapshot_sqlite_file(source: Path, snapshot_dir: Path) -> Path | None:
    if not _is_sqlite_file(source):
        return None
    target = snapshot_dir / f"{uuid.uuid4().hex}.db"
    src_conn: sqlite3.Connection | None = None
    dst_conn: sqlite3.Connection | None = None
    try:
        src_conn = sqlite3.connect(source.resolve().as_uri() + "?mode=ro", uri=True, timeout=5)
        dst_conn = sqlite3.connect(target, timeout=5)
        def progress(status: int, remaining: int, total: int) -> None:
            if status in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                raise BackupError("数据库正在使用，请停止服务后重试。")
        src_conn.backup(dst_conn, pages=512, progress=progress)
        if dst_conn.execute("PRAGMA quick_check(1)").fetchone() != ("ok",):
            raise BackupError("数据库快照未通过完整性检查。")
        return target
    except (OSError, sqlite3.Error) as exc:
        raise BackupError("数据库快照创建失败，已取消备份并保留原文件。") from exc
    finally:
        if dst_conn is not None:
            dst_conn.close()
        if src_conn is not None:
            src_conn.close()


BACKUP_ROOTS = (
    "config",
    "data",
    "app/astrbot/data/config",
    "app/astrbot/data/plugin_data/astrbot_plugin_livingmemory",
    "app/astrbot/data/plugin_data/astrbot_plugin_angel_heart",
    "app/astrbot/data/self_learning_data",
    "app/astrbot/data/knowledge_base",
    "app/astrbot/data/plugin_data/jiang_knowledge_base",
    "app/astrbot/data/plugin_data/jiang_instant_memo",
    "app/astrbot/data/plugin_data/astrbot_plugin_twitter",
    "app/astrbot/data/plugin_data/jiang_bili",
    "app/astrbot/data/plugin_data/jiang_delivery",
)
BACKUP_FILES = (
    "app/astrbot/data/cmd_config.json",
    "app/bridge/config.json",
)
MAX_RESTORE_BYTES = 10 * 1024**3
MAX_RESTORE_FILES = 100_000
MAX_MANIFEST_BYTES = 32 * 1024**2
_INSTALLATION_CONTROL = frozenset({"config/installed-payload.json", "data/chat-history.db",
                                  "data/chat-history.db-wal", "data/chat-history.db-shm",
                                  "data/chat-history.db-journal"})


def account_fingerprint(account_id: str) -> str:
    value = str(account_id or "").strip()
    return hashlib.sha256(("wrb-backup-v1:" + value).encode()).hexdigest() if value else ""


class BackupError(RuntimeError):
    """Raised when a customer backup cannot be created safely."""


def _is_link(path: Path) -> bool:
    return path.is_symlink() or (
        hasattr(path, "is_junction") and path.is_junction()
    )


def _license_path(parts: tuple[str, ...]) -> bool:
    normalized = tuple(part.casefold() for part in parts)
    return normalized[:2] == ("data", "licensing") or normalized == ("config", "licensing.json")


def backup_source_files(install_root: str | Path) -> tuple[tuple[Path, Path], ...]:
    root = Path(install_root).expanduser().resolve()
    try:
        marker = json.loads((root / INSTALL_MARKER).read_text(encoding="utf-8-sig"))
    except (FileNotFoundError, OSError, json.JSONDecodeError) as exc:
        raise BackupError("安装状态无法读取，不能创建备份。") from exc
    if not isinstance(marker, dict) or marker.get("state") not in {
        "ready",
        "configured",
    }:
        raise BackupError("当前安装未处于可备份状态。")

    files: list[tuple[Path, Path]] = []
    for name in (*BACKUP_ROOTS, *BACKUP_FILES):
        try:
            source_root = _checked_target(root, Path(name), allow_directory=name in BACKUP_ROOTS)
        except PayloadError as exc:
            raise BackupError(str(exc)) from exc
        if not source_root.exists():
            continue
        if name in BACKUP_FILES:
            files.append((source_root, source_root.relative_to(root)))
            continue
        if not source_root.is_dir() or _is_link(source_root):
            raise BackupError(f"备份目录不是安全的普通目录：{name}")
        for path in sorted(source_root.rglob("*")):
            if (_license_path(path.relative_to(root).parts)
                    or path.relative_to(root).as_posix().casefold() in _INSTALLATION_CONTROL):
                continue
            relative_to_source = path.relative_to(source_root)
            if "backups" in relative_to_source.parts:
                # The memory backend keeps its own rolling snapshots. Including
                # those inside a product backup causes exponential growth and
                # does not improve recoverability of the active database.
                continue
            if _is_link(path):
                raise BackupError(
                    f"备份数据不能包含符号链接或目录联接：{path.relative_to(root)}"
                )
            if path.is_file():
                files.append((path, path.relative_to(root)))
    return tuple(files)


_PARTITIONS = {"jiang_knowledge_base", "jiang_instant_memo", "jiang_delivery",
               "jiang_bili", "astrbot_plugin_twitter"}
_POLICY_FILES = {"data/manager/group-policies.json", "data/manager/private-chat-policies.json"}


def _belongs(relative: Path, owner: str) -> bool:
    parts = tuple(p.casefold() for p in relative.parts)
    if len(parts) > 4 and parts[:4] == ("app", "astrbot", "data", "plugin_data") and parts[4] in _PARTITIONS:
        return (len(parts) > 7 and parts[5] == "accounts" and parts[6] == owner
                and bool(owner) and not parts[-1].endswith(".tmp"))
    return True


def _partition_policy(source: Path, account_id: str, existing: Path | None = None) -> str:
    try:
        data = json.loads(source.read_text("utf-8-sig"))
        accounts = data["accounts"]
        if not isinstance(accounts, dict) or data.get("schema_version") != 1:
            raise ValueError
        merged = {}
        if existing and existing.is_file():
            merged = json.loads(existing.read_text("utf-8-sig"))["accounts"]
            if not isinstance(merged, dict):
                raise ValueError
        merged.pop(account_id, None)
        if account_id in accounts:
            merged[account_id] = accounts[account_id]
        return json.dumps({**data, "accounts": merged}, ensure_ascii=False)
    except (OSError, KeyError, ValueError, TypeError) as exc:
        raise BackupError("无法确认聊天策略的账号归属，已停止操作。") from exc


_SCHEDULE_FILE = "data/manager/scheduled-tasks.db"
_SCHEDULE_TABLES = ("scheduled_tasks", "scheduled_task_runs", "scheduled_task_deliveries", "scheduled_task_owners")


def _partition_schedules(snapshot: Path, account: str, *, restore: bool = False, existing: Path | None = None):
    """Rebuild in a clean file so free SQLite pages cannot contain another login's data."""
    from .task_store import TaskStore

    clean = snapshot.with_name(uuid.uuid4().hex + ".db")
    try:
        with TaskStore(clean)._connect() as target:
            for source, selected in ((snapshot, True), (existing, False)):
                if source is None or not source.exists():
                    continue
                with closing(sqlite3.connect(source.resolve().as_uri() + "?mode=ro", uri=True)) as raw:
                    raw.row_factory = sqlite3.Row
                    raw.execute("BEGIN")
                    tables = {row[0] for row in raw.execute(
                        "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")}
                    if tables - set(_SCHEDULE_TABLES) or "scheduled_tasks" not in tables:
                        raise BackupError("定时任务数据库版本不匹配，已保留原文件。")
                    relation = "=" if selected else "!="
                    for table in _SCHEDULE_TABLES:
                        if table not in tables:
                            continue
                        cols = [c[1] for c in target.execute(f"PRAGMA table_info({table})")]
                        fields = ",".join(cols)
                        where = f"account_id {relation} ?"
                        if table == "scheduled_task_deliveries":
                            where = f"run_id IN (SELECT id FROM scheduled_task_runs WHERE {where})"
                        for row in raw.execute(f"SELECT {fields} FROM {table} WHERE {where}", (account,)):
                            item = dict(row)
                            if table in ("scheduled_tasks", "scheduled_task_runs"):
                                key = "payload" if table == "scheduled_tasks" else "task"
                                body = json.loads(item[key])
                                if body.get("account_id") != item["account_id"]:
                                    raise BackupError("任务内容与微信归属不一致。")
                            if restore and selected:
                                if table == "scheduled_tasks" and not item["deleted"]:
                                    body["enabled"] = False
                                    item.update(enabled=0, next_due=None, revision=item["revision"] + 1,
                                                status="draft" if body.get("draft") else "paused",
                                                payload=json.dumps(body, ensure_ascii=False))
                                elif table == "scheduled_task_runs" and item["status"] == "running":
                                    item["status"] = "interrupted"
                                elif table == "scheduled_task_deliveries" and item["status"] in ("pending", "sending"):
                                    item.update(status="canceled", message="备份恢复后已取消，请核实原投递结果。")
                            target.execute(f"INSERT INTO {table} ({fields}) VALUES ({','.join('?' for _ in cols)})",
                                           tuple(item[col] for col in cols))
            if target.execute("PRAGMA foreign_key_check").fetchone():
                raise BackupError("定时任务关联记录不一致。")
        clean.replace(snapshot)
    except (OSError, ValueError, AttributeError, TypeError, sqlite3.Error) as exc:
        raise BackupError("无法按微信账号核对定时任务，已保留原文件。") from exc
    finally:
        clean.unlink(missing_ok=True)


def _suspend_restored_jobs(staged: Path, relative: Path, account_id: str):
    key = relative.as_posix().casefold()
    if "/plugin_data/jiang_instant_memo/accounts/" in key and key.endswith("/memo.db"):
        with closing(sqlite3.connect(staged)) as db, db:
            for table in ("notes", "tasks", "receipts", "settings"):
                if db.execute(f"SELECT 1 FROM {table} WHERE account IS NOT ? LIMIT 1", (account_id,)).fetchone():
                    raise BackupError("备忘数据包含其他微信账号，不能恢复。")
            db.execute("""UPDATE tasks SET state='paused',version=version+1,reason='从备份恢复，请核实后启用'
                          WHERE state='active'""")
    if "/plugin_data/jiang_bili/accounts/" in key and key.endswith("/subscriptions.db"):
        with closing(sqlite3.connect(staged)) as db, db:
            db.execute("UPDATE subscriptions SET paused=1")
    if "/plugin_data/astrbot_plugin_twitter/accounts/" in key and key.endswith("/twitter_subs.json"):
        subs = json.loads(staged.read_text("utf-8"))
        for author in subs.values():
            for item in author["subscribers"].values():
                item["status"] = False
        staged.write_text(json.dumps(subs, ensure_ascii=False), encoding="utf8")


def create_customer_backup(
    install_root: str | Path,
    destination: str | Path,
    *,
    account_id: str = "",
) -> dict[str, object]:
    root = Path(install_root).expanduser().resolve()
    target = Path(destination).expanduser().resolve()
    if target.suffix.casefold() != ".zip":
        raise BackupError("备份文件必须使用 .zip 扩展名。")
    for name in (*BACKUP_ROOTS, *BACKUP_FILES):
        managed_root = root.joinpath(*PurePosixPath(name).parts)
        try:
            target.relative_to(managed_root)
        except ValueError:
            continue
        raise BackupError("备份文件不能保存在被备份的 config 或 data 目录内。")

    sources = backup_source_files(root)
    target.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=f".{target.name}.", suffix=".partial", dir=target.parent
    )
    os.close(descriptor)
    temporary = Path(temporary_name)
    manifest_files: list[dict[str, object]] = []
    sqlite_snapshot_dir = Path(tempfile.mkdtemp(prefix=".wrb-backup-sqlite-", dir=target.parent))
    try:
        snapshotted_dbs: set[str] = set()
        prepared_sources: list[tuple[Path, Path, Path]] = []
        for source, relative in sources:
            if not _belongs(relative, account_fingerprint(account_id)):
                continue
            if account_id and relative.as_posix().casefold() in _POLICY_FILES:
                part = sqlite_snapshot_dir / relative.name
                part.write_text(_partition_policy(source, account_id), encoding="utf-8")
                prepared_sources.append((part, source, relative))
                continue
            snap = _snapshot_sqlite_file(source, sqlite_snapshot_dir)
            if account_id and relative.as_posix().casefold() == _SCHEDULE_FILE:
                if not snap:
                    raise BackupError("定时任务快照无效。")
                _partition_schedules(snap, account_id)
            if snap is not None:
                snapshotted_dbs.add(relative.as_posix().casefold())
                prepared_sources.append((snap, source, relative))
            else:
                prepared_sources.append((source, source, relative))
        with zipfile.ZipFile(
            temporary,
            mode="w",
            compression=zipfile.ZIP_DEFLATED,
            compresslevel=6,
            strict_timestamps=False,
        ) as archive:
            for read_path, stat_source, relative in prepared_sources:
                rel_key = relative.as_posix().casefold()
                if any(
                    rel_key.endswith(suffix) and rel_key[: -len(suffix)] in snapshotted_dbs
                    for suffix in _SQLITE_SIDECAR_SUFFIXES
                ):
                    continue
                info = zipfile.ZipInfo.from_file(_fs_path(read_path), relative.as_posix(), strict_timestamps=False)
                info.compress_type = archive.compression
                info.compress_level = archive.compresslevel
                digest = hashlib.sha256()
                size = 0
                with _fs_path(read_path).open("rb") as reader, archive.open(info, "w", force_zip64=True) as writer:
                    while chunk := reader.read(1024 * 1024):
                        writer.write(chunk)
                        digest.update(chunk)
                        size += len(chunk)
                manifest_files.append(
                    {
                        "path": relative.as_posix(),
                        "size": size,
                        "sha256": digest.hexdigest().upper(),
                    }
                )
            manifest: dict[str, object] = {
                "schema_version": 1,
                "product": "WeChat ReBot",
                "manager_version": __version__,
                "account_fingerprint": account_fingerprint(account_id),
                "created_at_utc": datetime.now(timezone.utc).isoformat(),
                "contains_sensitive_configuration": True,
                "roots": [*BACKUP_ROOTS, *BACKUP_FILES],
                "files": manifest_files,
            }
            archive.writestr(
                "backup-manifest.json",
                json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
            )
        with zipfile.ZipFile(temporary) as archive:
            _validated_restore_entries(archive)
            bad = archive.testzip()
            if bad is not None:
                raise BackupError(f"备份压缩包校验失败：{bad}")
        os.replace(temporary, target)
    finally:
        temporary.unlink(missing_ok=True)
        shutil.rmtree(extended_windows_path(sqlite_snapshot_dir), ignore_errors=True)
    return {
        "schema_version": 1,
        "path": str(target),
        "file_count": len(manifest_files),
        "size": target.stat().st_size,
        "sha256": sha256_file(target),
        "contains_sensitive_configuration": True,
    }


def _safe_restore_path(value: object) -> Path:
    if not isinstance(value, str) or not value or "\\" in value:
        raise BackupError("备份清单包含无效文件路径。")
    posix = PurePosixPath(value)
    windows = PureWindowsPath(value)
    normalized_parts = tuple(part.casefold() for part in posix.parts)
    if (
        posix.is_absolute()
        or windows.is_absolute()
        or windows.drive
        or any(part in {"", ".", ".."} for part in posix.parts)
        or any(os.path.isreserved(part) for part in posix.parts)
        or _license_path(posix.parts)
        or not (
            any(
                normalized_parts[: len(PurePosixPath(root).parts)]
                == tuple(part.casefold() for part in PurePosixPath(root).parts)
                for root in BACKUP_ROOTS
            )
            or any(
                normalized_parts == tuple(part.casefold() for part in PurePosixPath(name).parts)
                for name in BACKUP_FILES
            )
        )
    ):
        raise BackupError(f"备份清单包含不安全路径：{value}")
    return Path(*posix.parts)


def _validated_restore_entries(
    archive: zipfile.ZipFile,
) -> tuple[dict[str, object], tuple[tuple[zipfile.ZipInfo, Path, str], ...]]:
    infos = archive.infolist()
    if len(infos) > MAX_RESTORE_FILES + 1:
        raise BackupError("备份文件数量超过安全上限。")
    names: set[str] = set()
    info_by_name: dict[str, zipfile.ZipInfo] = {}
    total_bytes = 0
    for info in infos:
        key = info.filename.casefold()
        if key in names:
            raise BackupError(f"备份包含重复路径：{info.filename}")
        names.add(key)
        if info.is_dir():
            raise BackupError(f"备份包含未登记目录条目：{info.filename}")
        mode = (info.external_attr >> 16) & 0o170000
        if mode == 0o120000:
            raise BackupError(f"备份不能包含符号链接：{info.filename}")
        total_bytes += info.file_size
        if total_bytes > MAX_RESTORE_BYTES:
            raise BackupError("备份解压后大小超过安全上限。")
        info_by_name[key] = info
    manifest_info = info_by_name.get("backup-manifest.json")
    if manifest_info is None or manifest_info.file_size > MAX_MANIFEST_BYTES:
        raise BackupError("备份清单缺失或过大。")
    try:
        manifest = json.loads(archive.read(manifest_info).decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise BackupError("备份清单无法读取。") from exc
    files = manifest.get("files") if isinstance(manifest, dict) else None
    if (
        not isinstance(manifest, dict)
        or manifest.get("schema_version") != 1
        or manifest.get("product") != "WeChat ReBot"
        or not isinstance(files, list)
    ):
        raise BackupError("备份清单格式不受支持。")

    entries: list[tuple[zipfile.ZipInfo, Path, str]] = []
    expected_names = {"backup-manifest.json"}
    manifest_paths: set[str] = set()
    for item in files:
        if not isinstance(item, dict):
            raise BackupError("备份文件条目格式错误。")
        relative = _safe_restore_path(item.get("path"))
        digest = item.get("sha256")
        size = item.get("size")
        if not isinstance(digest, str) or len(digest) != 64:
            raise BackupError(f"备份 SHA-256 格式错误：{relative.as_posix()}")
        if not isinstance(size, int) or size < 0:
            raise BackupError(f"备份文件大小格式错误：{relative.as_posix()}")
        key = relative.as_posix().casefold()
        if key in manifest_paths:
            raise BackupError(f"备份清单包含重复路径：{relative.as_posix()}")
        manifest_paths.add(key)
        info = info_by_name.get(key)
        if info is None or info.file_size != size:
            raise BackupError(f"备份文件缺失或大小不匹配：{relative.as_posix()}")
        expected_names.add(key)
        if key not in _INSTALLATION_CONTROL and _belongs(relative, manifest.get("account_fingerprint", "")):
            entries.append((info, relative, digest.upper()))
    extras = names - expected_names
    if extras:
        raise BackupError(f"备份包含未登记文件：{sorted(extras)[0]}")
    return manifest, tuple(entries)


def restore_customer_backup(
    install_root: str | Path,
    backup_path: str | Path,
    *,
    account_id: str = "",
    require_owner: bool = False,
) -> dict[str, object]:
    root = Path(install_root).expanduser().resolve()
    source = Path(backup_path).expanduser().resolve()
    if not source.is_file():
        raise BackupError("所选备份文件不存在。")
    for name in (*BACKUP_ROOTS, *BACKUP_FILES):
        managed_root = root.joinpath(*PurePosixPath(name).parts)
        try:
            source.relative_to(managed_root)
        except ValueError:
            continue
        raise BackupError("恢复文件不能存放在将被恢复的 config 或 data 目录内。")
    backup_source_files(root)

    try:
        updates = _checked_target(root, Path("updates"), allow_directory=True)
        backups = _checked_target(root, Path("backups"), allow_directory=True)
    except PayloadError as exc:
        raise BackupError(str(exc)) from exc
    updates.mkdir(parents=True, exist_ok=True)
    backups.mkdir(parents=True, exist_ok=True)
    transaction_id = uuid.uuid4().hex
    stage = updates / f".restore-{transaction_id}"
    rollback = updates / f".restore-rollback-{transaction_id}"
    stage.mkdir()
    rollback.mkdir()
    timestamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    recovery_point = backups / f"pre-restore-{timestamp}.zip"
    replaced: list[tuple[Path, Path | None]] = []
    restored_count = 0
    rollback_failed = False
    try:
        with zipfile.ZipFile(source) as archive:
            manifest, entries = _validated_restore_entries(archive)
            owner = manifest.get("account_fingerprint")
            if owner and owner != account_fingerprint(account_id):
                raise BackupError("此备份属于其他微信账号，请登录原账号并验证授权。")
            if require_owner and not owner:
                raise BackupError("旧备份没有可核验的微信账号标识，已隔离保留，未覆盖本机数据。")
            for info, relative, expected in entries:
                staged = stage / relative
                fs_staged = _fs_path(staged)
                fs_staged.parent.mkdir(parents=True, exist_ok=True)
                with archive.open(info) as source_handle, fs_staged.open("wb") as target_handle:
                    shutil.copyfileobj(source_handle, target_handle, 1024 * 1024)
                if sha256_file(fs_staged) != expected:
                    raise BackupError(f"备份文件校验失败：{relative.as_posix()}")
                if account_id:
                    if relative.as_posix().casefold() in _POLICY_FILES:
                        merged = _partition_policy(fs_staged, account_id, _checked_target(root, relative))
                        fs_staged.write_text(merged, encoding="utf-8")
                    if relative.as_posix().casefold() == _SCHEDULE_FILE:
                        _partition_schedules(fs_staged, account_id, restore=True, existing=_checked_target(root, relative))
                    _suspend_restored_jobs(fs_staged, relative, account_id)

        create_customer_backup(root, recovery_point, account_id=account_id)
        extended_stage = extended_windows_path(stage)
        staged_relatives = sorted(
            path.relative_to(extended_stage)
            for path in extended_stage.rglob("*")
            if path.is_file()
        )
        restored_keys = {
            relative.as_posix().casefold()
            for relative in staged_relatives
        }
        for relative in staged_relatives:
            staged = stage / relative
            fs_staged = _fs_path(staged)
            try:
                target = _checked_target(root, relative)
            except PayloadError as exc:
                raise BackupError(str(exc)) from exc
            fs_target = _fs_path(target)
            fs_target.parent.mkdir(parents=True, exist_ok=True)
            # Remove stale SQLite WAL/SHM/journal sidecars before replacing a
            # database so SQLite never replays newer WAL frames onto a restored DB.
            if _is_sqlite_file(staged) or _is_sqlite_file(target):
                for suffix in _SQLITE_SIDECAR_SUFFIXES:
                    sidecar_rel = relative.with_name(relative.name + suffix)
                    if sidecar_rel.as_posix().casefold() in restored_keys:
                        continue
                    try:
                        sidecar_target = _checked_target(root, sidecar_rel)
                    except PayloadError:
                        continue
                    fs_sidecar = _fs_path(sidecar_target)
                    if fs_sidecar.is_file() and not _is_link(fs_sidecar):
                        sidecar_prev = _fs_path(rollback / sidecar_rel)
                        sidecar_prev.parent.mkdir(parents=True, exist_ok=True)
                        shutil.copy2(fs_sidecar, sidecar_prev)
                        fs_sidecar.unlink()
                        replaced.append((sidecar_target, rollback / sidecar_rel))
            previous: Path | None = None
            if fs_target.exists():
                if not fs_target.is_file():
                    raise BackupError(f"恢复目标不是普通文件：{relative.as_posix()}")
                previous = rollback / relative
                fs_previous = _fs_path(previous)
                fs_previous.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(fs_target, fs_previous)
            os.replace(fs_staged, fs_target)
            replaced.append((target, previous))
            restored_count += 1
    except Exception as exc:
        rollback_errors: list[Path] = []
        for target, previous in reversed(replaced):
            try:
                fs_target = _fs_path(target)
                if previous is None:
                    fs_target.unlink(missing_ok=True)
                else:
                    os.replace(_fs_path(previous), fs_target)
            except OSError:
                rollback_errors.append(target)
        if rollback_errors:
            rollback_failed = True
            raise BackupError(
                f"恢复失败且部分文件回滚失败，已保留恢复点：{recovery_point}；"
                f"原文件备份：{rollback}。请先恢复数据再启动机器人。"
            ) from exc
        recovery_point.unlink(missing_ok=True)
        raise
    finally:
        shutil.rmtree(extended_windows_path(stage), ignore_errors=True)
        if not rollback_failed:
            shutil.rmtree(extended_windows_path(rollback), ignore_errors=True)
    return {
        "schema_version": 1,
        "restored_file_count": restored_count,
        "recovery_point": str(recovery_point),
        "backup_sha256": sha256_file(source),
    }


__all__ = [
    "BACKUP_FILES",
    "BACKUP_ROOTS",
    "BackupError",
    "backup_source_files",
    "create_customer_backup",
    "restore_customer_backup",
]
