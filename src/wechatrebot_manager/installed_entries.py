from __future__ import annotations

import os
from pathlib import Path
import shutil
import subprocess
import sys
import uuid

from .version_slots import SHELL_EXECUTABLE_NAME, active_manager_executable


START_EXECUTABLE_NAME = "启动机器人.exe"


def native_uninstaller(install_root: Path) -> Path | None:
    """Use Inno's entry only when its companion uninstall data is present."""
    executable = install_root / "unins000.exe"
    data = executable.with_suffix(".dat")
    if all(path.is_file() and not path.is_symlink() for path in (executable, data)):
        return executable
    return None


def copy_manager_executable(root: Path, name: str, source: Path) -> bool:
    if not source.is_file():
        return False
    target = root / name
    try:
        source_stat = source.stat()
        target_stat = target.stat()
        if (
            source_stat.st_size == target_stat.st_size
            and source_stat.st_mtime_ns == target_stat.st_mtime_ns
        ):
            return True
    except FileNotFoundError:
        pass
    temporary = root / f".{name}.{uuid.uuid4().hex}.tmp"
    try:
        shutil.copy2(source, temporary)
        os.replace(temporary, target)
    finally:
        temporary.unlink(missing_ok=True)
    return True


def ensure_launcher_executable(install_root: str | Path) -> bool:
    root = Path(install_root).expanduser().resolve()
    active = active_manager_executable(root)
    if active is not None and active.name == SHELL_EXECUTABLE_NAME:
        return True
    legacy = root / "manager" / "WeChatReBot.exe"
    if legacy.is_file():
        return copy_manager_executable(root, START_EXECUTABLE_NAME, legacy)
    return active is not None


def is_start_entrypoint(executable: str | Path | None = None) -> bool:
    return Path(executable or sys.executable).name.casefold() == START_EXECUTABLE_NAME.casefold()


def launch_installed_manager(install_root: str | Path) -> None:
    root = Path(install_root).expanduser().resolve()
    target = active_manager_executable(root)
    if target is None or not target.is_file():
        raise FileNotFoundError("机器人启动程序缺失，请重新安装软件。")
    environment = os.environ.copy()
    environment["PYINSTALLER_RESET_ENVIRONMENT"] = "1"
    environment["WECHATREBOT_INSTALL_ROOT"] = str(root)
    subprocess.Popen(
        [str(target), "gui", "--install-root", str(root)],
        cwd=root,
        env=environment,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        close_fds=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
