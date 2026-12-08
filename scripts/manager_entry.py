from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys


def _is_link(path: Path) -> bool:
    return path.is_symlink() or bool(hasattr(path, "is_junction") and path.is_junction())


def _discover_install_root(argv: list[str]) -> Path | None:
    for index, token in enumerate(argv):
        if token == "--install-root" and index + 1 < len(argv):
            return Path(argv[index + 1]).expanduser().resolve()
        if token.startswith("--install-root="):
            value = token.split("=", 1)[1]
            if value:
                return Path(value).expanduser().resolve()
    env_root = os.environ.get("WECHATREBOT_INSTALL_ROOT", "").strip()
    if env_root:
        candidate = Path(env_root).expanduser().resolve()
        if candidate.is_dir() and not _is_link(candidate):
            return candidate
    exe_path = Path(sys.executable).expanduser().resolve()
    for candidate in (exe_path.parent.parent, exe_path.parent):
        if (candidate / "current.json").is_file() or (candidate / ".wechatrebot-install.json").is_file():
            return candidate.resolve()
    return None


def _maybe_handoff_to_shell(argv: list[str]) -> bool:
    if not getattr(sys, "frozen", False):
        return False
    if os.environ.get("WECHATREBOT_SHELL_FORWARDED") == "1":
        return False
    exe_name = Path(sys.executable).name.casefold()
    if exe_name in {"启动机器人.exe", "卸载机器人.exe"}:
        return False
    if argv and argv[0] != "gui":
        return False
    install_root = _discover_install_root(argv)
    if install_root is None:
        return False
    slot_path = install_root / "current.json"
    if not slot_path.is_file() or _is_link(slot_path):
        return False
    try:
        slot = json.loads(slot_path.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return False
    if not isinstance(slot, dict) or slot.get("schema_version") != 1:
        return False
    shell_id = str(slot.get("shell_id") or "").strip()
    if not shell_id or "/" in shell_id or "\\" in shell_id or ".." in shell_id:
        return False
    shell_dir = install_root / "shells" / shell_id
    shell_exe = shell_dir / "WeChatReBotShell.exe"
    if _is_link(shell_dir) or _is_link(shell_exe) or not shell_exe.is_file():
        return False
    env = os.environ.copy()
    env["WECHATREBOT_SHELL_FORWARDED"] = "1"
    env["PYINSTALLER_RESET_ENVIRONMENT"] = "1"
    env["WECHATREBOT_INSTALL_ROOT"] = str(install_root)
    env["WECHATREBOT_WAIT_PID"] = str(os.getpid())
    launch_args = [str(shell_exe), *(argv if argv else ["gui", "--install-root", str(install_root)])]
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
    return True


def _run() -> int:
    if _maybe_handoff_to_shell(sys.argv[1:]):
        return 0
    from wechatrebot_manager.cli import main

    return main()


if __name__ == "__main__":
    raise SystemExit(_run())
