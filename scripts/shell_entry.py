"""Thin fixed shell entrypoint that loads version-slotted Python manager code."""
from __future__ import annotations

from datetime import datetime, timezone
import importlib.resources
import importlib.util
import json
import os
from pathlib import Path
import platform
import re
import struct
import subprocess
import sys
import uuid
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


CURRENT_SLOT_FILE = "current.json"
INSTALL_MARKER = ".wechatrebot-install.json"
SHELLS_DIR = "shells"
VERSIONS_DIR = "versions"
SHELL_EXECUTABLE_NAME = "WeChatReBotShell.exe"
_SLOT_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_UPDATE_ID_RE = re.compile(r"^[0-9a-f]{32}$")
_MAINTENANCE_COMMANDS = frozenset({
    "apply-update",
    "apply-uninstall",
    "uninstall",
    "install-from-native-setup",
    "prepare-native-uninstall",
    "self-test",
    "diagnose",
    "check-install-dir",
    "discover-wechat",
    "check-wechat",
    "verify-payload",
    "install-payload",
    "render-config",
})


def _is_link(path: Path) -> bool:
    return path.is_symlink() or bool(hasattr(path, "is_junction") and path.is_junction())


def _safe_slot_name(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    name = value.strip()
    if (
        not name
        or len(name) > 64
        or ".." in name
        or not _SLOT_NAME_RE.fullmatch(name)
        or os.path.isreserved(name)
    ):
        return None
    return name


def _checked_child(root: Path, *parts: str) -> Path | None:
    resolved_root = root.expanduser().resolve()
    if _is_link(resolved_root):
        return None
    current = resolved_root
    for part in parts:
        if not part or part in {".", ".."} or "/" in part or "\\" in part:
            return None
        current = current / part
        if _is_link(current):
            return None
    try:
        resolved = current.resolve()
        resolved.relative_to(resolved_root)
    except (OSError, ValueError):
        return None
    return resolved


def _write_json_atomic(path: Path, payload: dict[str, object]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        temporary.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def _shell_self_test(output: Path) -> dict[str, object]:
    frozen = bool(getattr(sys, "frozen", False))
    architecture = struct.calcsize("P") * 8
    webview_ready = importlib.util.find_spec("webview.platforms.edgechromium") is not None

    crypto_ready = False
    try:
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey  # noqa: F401
        crypto_ready = True
    except Exception:
        crypto_ready = False

    packaging_ready = False
    try:
        from packaging.version import Version  # noqa: F401
        packaging_ready = True
    except Exception:
        packaging_ready = False

    timezone_ready = False
    try:
        resource = importlib.resources.files("tzdata.zoneinfo.Asia") / "Shanghai"
        timezone_ready = bool(
            resource.is_file() and ZoneInfo.no_cache("Asia/Shanghai").key == "Asia/Shanghai"
        )
    except (ImportError, OSError, ValueError, ZoneInfoNotFoundError):
        timezone_ready = False

    tk_version = ""
    tkinter_ready = False
    try:
        import tkinter
        tk_version = str(tkinter.TkVersion)
        tkinter_ready = True
    except Exception:
        tkinter_ready = False

    no_embedded_manager = (
        True if not frozen else importlib.util.find_spec("wechatrebot_manager") is None
    )
    ok = (
        architecture == 64
        and webview_ready
        and crypto_ready
        and packaging_ready
        and timezone_ready
        and tkinter_ready
        and no_embedded_manager
    )
    report: dict[str, object] = {
        "schema_version": 1,
        "ok": ok,
        "mode": "shell",
        "python_version": platform.python_version(),
        "architecture": architecture,
        "frozen": frozen,
        "tk_version": tk_version,
        "tkinter": tkinter_ready,
        "webview2_backend": webview_ready,
        "cryptography": crypto_ready,
        "packaging": packaging_ready,
        "timezone_data": timezone_ready,
        "no_embedded_manager": no_embedded_manager,
    }
    _write_json_atomic(Path(output).expanduser().resolve(), report)
    return report


def _has_ready_marker(root: Path) -> bool:
    try:
        marker_path = _checked_child(root, INSTALL_MARKER)
        if marker_path is None or not marker_path.is_file():
            return False
        marker = json.loads(marker_path.read_text(encoding="utf-8-sig"))
        return isinstance(marker, dict) and marker.get("state") in {"ready", "configured"}
    except (OSError, UnicodeError, json.JSONDecodeError):
        return False


def _has_valid_slot_file(root: Path) -> bool:
    slot_path = _checked_child(root, CURRENT_SLOT_FILE)
    if slot_path is None or not slot_path.is_file():
        return False
    return _read_current_slot(root) is not None


def _locator_install_root() -> Path | None:
    local_app_data = os.environ.get("LOCALAPPDATA")
    base = (
        Path(local_app_data).expanduser().resolve()
        if local_app_data
        else (Path.home() / "AppData" / "Local")
    )
    locator = base / "WeChatReBot" / "install-location.json"
    try:
        payload = json.loads(locator.read_text(encoding="utf-8-sig"))
        if not isinstance(payload, dict) or payload.get("schema_version") != 1:
            return None
        candidate = Path(str(payload["install_root"])).expanduser().resolve()
        if _has_ready_marker(candidate) or _has_valid_slot_file(candidate):
            return candidate
    except (FileNotFoundError, KeyError, OSError, TypeError, ValueError, json.JSONDecodeError):
        return None
    return None


def _cli_install_root(argv: list[str]) -> Path | None:
    for index, token in enumerate(argv):
        if token == "--install-root" and index + 1 < len(argv):
            return Path(argv[index + 1]).expanduser().resolve()
        if token.startswith("--install-root="):
            value = token.split("=", 1)[1]
            if value:
                return Path(value).expanduser().resolve()
    if argv and argv[0] in {"start", "plugin-center", "diagnose"} and len(argv) >= 2:
        if not argv[1].startswith("-"):
            return Path(argv[1]).expanduser().resolve()
    return None


def _cli_payload_root(argv: list[str]) -> Path | None:
    if argv[:1] != ["install-from-native-setup"]:
        return None
    for index, token in enumerate(argv[1:], start=1):
        if token == "--payload" and index + 1 < len(argv):
            return Path(argv[index + 1]).expanduser().resolve()
        if token.startswith("--payload="):
            value = token.split("=", 1)[1]
            if value:
                return Path(value).expanduser().resolve()
    return None


def discover_install_root(
    argv: list[str], executable: str | Path | None = None,
) -> Path | None:
    explicit = _cli_install_root(argv)
    if explicit is not None:
        return explicit

    env_root = os.environ.get("WECHATREBOT_INSTALL_ROOT", "").strip()
    if env_root:
        candidate = Path(env_root).expanduser().resolve()
        if candidate.is_dir() and not _is_link(candidate):
            return candidate

    exe_path = Path(executable or sys.executable).expanduser().resolve()
    candidates = [exe_path.parent, exe_path.parent.parent]
    if len(exe_path.parents) > 2:
        candidates.append(exe_path.parents[2])
    for candidate in candidates:
        if _has_valid_slot_file(candidate) or _has_ready_marker(candidate):
            return candidate.resolve()

    return _locator_install_root()


def _read_current_slot(root: Path) -> dict[str, object] | None:
    pointer_path = _checked_child(root, CURRENT_SLOT_FILE)
    if pointer_path is None or not pointer_path.is_file():
        return None
    try:
        raw = json.loads(pointer_path.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return None
    if not isinstance(raw, dict) or raw.get("schema_version") != 1:
        return None
    active = _safe_slot_name(raw.get("active"))
    if active is None:
        return None
    active_version_raw = raw.get("active_version")
    active_version = _safe_slot_name(active_version_raw) if active_version_raw not in (None, "") else active
    if active_version is None:
        return None

    previous_raw = raw.get("previous")
    previous = "" if previous_raw in (None, "") else _safe_slot_name(previous_raw)
    if previous is None:
        return None
    previous_version_raw = raw.get("previous_version")
    previous_version = (
        (_safe_slot_name(previous_version_raw) if previous_version_raw not in (None, "") else previous)
        if previous
        else ""
    )
    if previous_version is None:
        return None

    def _opt_slot(key: str) -> str | None:
        val = raw.get(key)
        if val in (None, ""):
            return ""
        return _safe_slot_name(val)

    shell_id = _opt_slot("shell_id")
    previous_shell_id = _opt_slot("previous_shell_id")
    pending_from = _opt_slot("pending_from")
    if shell_id is None or previous_shell_id is None or pending_from is None:
        return None

    pending_id_raw = raw.get("pending_update_id")
    if pending_id_raw in (None, ""):
        pending_id = ""
    elif isinstance(pending_id_raw, str) and _UPDATE_ID_RE.fullmatch(pending_id_raw):
        pending_id = pending_id_raw
    else:
        return None

    def _non_neg(key: str) -> int | None:
        val = raw.get(key, 0)
        if val is None:
            return 0
        if type(val) is not int or val < 0:
            return None
        return val

    active_build = _non_neg("active_build")
    previous_build = _non_neg("previous_build")
    pending_attempts = _non_neg("pending_attempts")
    if active_build is None or previous_build is None or pending_attempts is None:
        return None

    return {
        "schema_version": 1,
        "active": active,
        "active_version": active_version,
        "active_build": active_build,
        "previous": previous,
        "previous_version": previous_version,
        "previous_build": previous_build,
        "shell_id": shell_id,
        "previous_shell_id": previous_shell_id,
        "pending_update_id": pending_id,
        "pending_from": pending_from,
        "pending_attempts": pending_attempts,
        "updated_at": str(raw.get("updated_at") or ""),
    }


def _write_current_slot(root: Path, slot: dict[str, object]) -> dict[str, object]:
    pointer_path = _checked_child(root, CURRENT_SLOT_FILE)
    if pointer_path is None:
        raise ValueError("版本指针路径不安全。")
    active = str(slot["active"])
    previous = str(slot.get("previous") or "")
    payload: dict[str, object] = {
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
    _write_json_atomic(pointer_path, payload)
    return payload


def _version_manager_src(root: Path, slot_name: str) -> Path | None:
    version_root = _checked_child(root, VERSIONS_DIR, slot_name)
    if version_root is None or not version_root.is_dir():
        return None
    src = _checked_child(version_root, "manager", "src")
    if src is None or not (src / "wechatrebot_manager").is_dir():
        return None
    return src


def _shell_executable_for_id(root: Path, shell_id: str) -> Path | None:
    safe = _safe_slot_name(shell_id)
    if not safe:
        return None
    exe = _checked_child(root, SHELLS_DIR, safe, SHELL_EXECUTABLE_NAME)
    if exe is None or not exe.is_file():
        return None
    return exe


def _current_shell_id(executable: Path) -> str:
    try:
        resolved = executable.expanduser().resolve()
        if resolved.parent.parent.name.casefold() == SHELLS_DIR:
            return resolved.parent.name
    except OSError:
        pass
    return ""


def _rollback_pending_slot(
    root: Path, slot: dict[str, object], *, reason: str = "",
) -> dict[str, object] | None:
    previous = str(slot.get("previous") or "")
    if not previous:
        return None
    if _version_manager_src(root, previous) is None:
        return None
    previous_version = str(slot.get("previous_version") or previous)
    failed_version = str(slot.get("active_version") or slot["active"])
    pending_id = str(slot.get("pending_update_id") or "")
    previous_shell = str(slot.get("previous_shell_id") or "")
    restored_shell = str(slot.get("shell_id") or "")
    if previous_shell and _shell_executable_for_id(root, previous_shell) is not None:
        restored_shell = previous_shell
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
    result_path = _checked_child(root, "updates", "update-result.json")
    if result_path is not None:
        payload: dict[str, object] = {
            "schema_version": 1,
            "ok": False,
            "status": "failed",
            "recovery_status": "restored",
            "error_code": "UPD-1009",
            "version": failed_version,
            "from_version": previous_version,
            "title": "更新未完成",
            "message": reason.strip() or "新版本启动未确认，已自动切回原版本。",
        }
        if pending_id:
            payload["update_id"] = pending_id
        try:
            _write_json_atomic(result_path, payload)
        except OSError:
            pass
    return updated


def _spawn_executable(
    executable: Path, argv: list[str], install_root: Path, *, rollback: bool = False,
) -> None:
    env = os.environ.copy()
    env["WECHATREBOT_SHELL_FORWARDED"] = "1"
    if rollback:
        env["WECHATREBOT_SHELL_ROLLBACK_FORWARDED"] = "1"
    env["PYINSTALLER_RESET_ENVIRONMENT"] = "1"
    env["WECHATREBOT_INSTALL_ROOT"] = str(install_root)
    env["WECHATREBOT_WAIT_PID"] = str(os.getpid())
    launch_args = [str(executable), *(argv if argv else ["gui", "--install-root", str(install_root)])]
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(subprocess, "DETACHED_PROCESS", 0)
    subprocess.Popen(
        launch_args,
        cwd=install_root,
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        close_fds=True,
        creationflags=flags,
    )


def _is_normal_gui_launch(argv: list[str], executable: Path) -> bool:
    if executable.name.casefold() in {"启动机器人.exe", "卸载机器人.exe"}:
        return False
    if not argv:
        return True
    first = argv[0]
    if first in _MAINTENANCE_COMMANDS:
        return False
    return first == "gui"


def _parse_self_test_output(argv: list[str]) -> Path | None:
    if argv[:1] != ["self-test"]:
        return None
    for index, token in enumerate(argv[1:], start=1):
        if token == "--output" and index + 1 < len(argv):
            return Path(argv[index + 1])
        if token.startswith("--output="):
            value = token.split("=", 1)[1]
            if value:
                return Path(value)
    return None


def main(argv: list[str] | None = None) -> int:
    values = list(sys.argv[1:] if argv is None else argv)
    self_test_output = _parse_self_test_output(values)
    if self_test_output is not None:
        report = _shell_self_test(self_test_output)
        return 0 if report.get("ok") else 1

    executable = Path(sys.executable).expanduser().resolve()
    install_root = discover_install_root(values, executable=executable)
    slot: dict[str, object] | None = None
    version_root: Path | None = None
    normal_gui = _is_normal_gui_launch(values, executable)
    forwarded = os.environ.get("WECHATREBOT_SHELL_FORWARDED") == "1"
    rollback_forwarded = os.environ.get("WECHATREBOT_SHELL_ROLLBACK_FORWARDED") == "1"
    current_shell = _current_shell_id(executable)

    payload_root = _cli_payload_root(values)
    if payload_root is not None:
        payload_src = _checked_child(payload_root, "manager", "src")
        if payload_src is not None and (payload_src / "wechatrebot_manager").is_dir():
            version_root = payload_root

    if version_root is None and install_root is not None:
        slot = _read_current_slot(install_root)
        if slot is not None and normal_gui:
            target_shell = str(slot.get("shell_id") or "")
            if target_shell and target_shell != current_shell and not forwarded:
                target_exe = _shell_executable_for_id(install_root, target_shell)
                if target_exe is not None:
                    _spawn_executable(target_exe, values, install_root)
                    return 0

            pending_id = str(slot.get("pending_update_id") or "")
            attempts = int(slot.get("pending_attempts", 0) or 0)
            active_src = _version_manager_src(install_root, str(slot["active"]))
            if pending_id and (attempts >= 1 or active_src is None):
                rolled_back = _rollback_pending_slot(
                    install_root,
                    slot,
                    reason=(
                        "目标版本文件不完整，已自动切回原版本。"
                        if active_src is None
                        else "新版本启动未确认，已自动切回原版本。"
                    ),
                )
                if rolled_back is not None:
                    slot = rolled_back
                    restored_shell = str(slot.get("shell_id") or "")
                    if restored_shell and restored_shell != current_shell and not rollback_forwarded:
                        restored_exe = _shell_executable_for_id(install_root, restored_shell)
                        if restored_exe is not None:
                            _spawn_executable(restored_exe, values, install_root, rollback=True)
                            return 0
            elif active_src is None and slot.get("previous"):
                rolled_back = _rollback_pending_slot(
                    install_root, slot, reason="当前版本文件不完整，已自动切回原版本。",
                )
                if rolled_back is not None:
                    slot = rolled_back
                    restored_shell = str(slot.get("shell_id") or "")
                    if restored_shell and restored_shell != current_shell and not rollback_forwarded:
                        restored_exe = _shell_executable_for_id(install_root, restored_shell)
                        if restored_exe is not None:
                            _spawn_executable(restored_exe, values, install_root, rollback=True)
                            return 0
            elif pending_id:
                slot = _write_current_slot(
                    install_root,
                    {**slot, "pending_attempts": attempts + 1},
                )
                os.environ.setdefault("WECHATREBOT_UPDATE_ID", pending_id)
                os.environ.setdefault(
                    "WECHATREBOT_UPDATE_FROM",
                    str(slot.get("pending_from") or slot.get("previous_version") or slot.get("previous") or ""),
                )
                os.environ.setdefault(
                    "WECHATREBOT_UPDATE_TO",
                    str(slot.get("active_version") or slot["active"]),
                )

        if slot is not None:
            src = _version_manager_src(install_root, str(slot["active"]))
            if src is not None:
                version_root = src.parent.parent
        if version_root is None:
            legacy_src = _checked_child(install_root, "manager", "src")
            if legacy_src is not None and (legacy_src / "wechatrebot_manager").is_dir():
                version_root = install_root

    if version_root is not None:
        manager_src = str((version_root / "manager" / "src").resolve())
        sys.path[:] = [manager_src, *(p for p in sys.path if p != manager_src)]
        if install_root is not None:
            os.environ["WECHATREBOT_INSTALL_ROOT"] = str(install_root)
        os.environ["WECHATREBOT_VERSION_ROOT"] = str(version_root)
        if getattr(sys, "frozen", False):
            os.environ["WECHATREBOT_FROZEN_SHELL"] = "1"

    try:
        from wechatrebot_manager import cli

        return int(cli.main(values))
    except Exception:
        if install_root is not None and normal_gui:
            latest_slot = _read_current_slot(install_root)
            if (
                latest_slot is not None
                and latest_slot.get("pending_update_id")
                and latest_slot.get("previous")
            ):
                rolled_back = _rollback_pending_slot(
                    install_root,
                    latest_slot,
                    reason="新版本启动异常，已自动切回原版本。",
                )
                if rolled_back is not None:
                    restored_exe: Path | None = None
                    restored_shell = str(rolled_back.get("shell_id") or "")
                    if restored_shell:
                        restored_exe = _shell_executable_for_id(install_root, restored_shell)
                    if restored_exe is None:
                        legacy_exe = _checked_child(install_root, "manager", "WeChatReBot.exe")
                        if legacy_exe is not None and legacy_exe.is_file():
                            restored_exe = legacy_exe
                    if restored_exe is not None and not rollback_forwarded:
                        _spawn_executable(restored_exe, values, install_root, rollback=True)
                    return 1
        raise


if __name__ == "__main__":
    raise SystemExit(main())
