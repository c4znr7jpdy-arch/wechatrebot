"""Forced multi-instance launcher and PID ownership tracking for Weixin 4.2.2.13."""
from __future__ import annotations

import asyncio
from collections.abc import Callable, Sequence
import ctypes
from ctypes import wintypes
from dataclasses import dataclass
import json
import logging
import os
from pathlib import Path
import subprocess
import time
from typing import Any


logger = logging.getLogger(__name__)

WECHAT_INSTANCE_MUTEX_NAMES = (
    "XWeChat_App_Instance_Identity_Mutex_Name",
    "_WeChat_App_Instance_Identity_Mutex_Name",
)
WECHAT_USER_IDENTITY_MUTEX_SUFFIX = "_WeChat_Win_User_Identity_Mutex_Name"
ATTACHED_WECHAT_FILENAME = "attached-wechat.json"

_PROCESS_DUP_HANDLE = 0x0040
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_DUPLICATE_CLOSE_SOURCE = 0x00000001
_DUPLICATE_SAME_ACCESS = 0x00000002
_SYSTEM_EXTENDED_HANDLE_INFORMATION = 64
_OBJECT_NAME_INFORMATION = 1
_STATUS_INFO_LENGTH_MISMATCH = 0xC0000004
_TH32CS_SNAPPROCESS = 0x00000002
_GW_OWNER = 4
_STILL_ACTIVE = 259
_FILE_TYPE_DISK = 1
_GENERIC_READ = 0x80000000
_FILE_SHARE_ALL = 0x00000007
_OPEN_EXISTING = 3
_INVALID_HANDLE_VALUE = wintypes.HANDLE(-1).value


class VxApiLaunchError(RuntimeError):
    """Raised when a dedicated multi-instance WeChat process cannot be started."""


@dataclass(frozen=True, slots=True)
class ProcessSnapshot:
    pid: int
    executable: str
    creation_time: int
    parent_pid: int = 0


@dataclass(frozen=True, slots=True)
class MutexReleaseReport:
    closed_count: int = 0
    access_denied_pids: tuple[int, ...] = ()
    scanned_pids: tuple[int, ...] = ()


@dataclass(frozen=True, slots=True)
class LaunchedWechat:
    pid: int
    creation_time: int
    executable: str
    hwnd: int = 0


def _normalized_path(value: str | Path) -> str:
    return os.path.normcase(os.path.abspath(str(value)))


def _is_windows() -> bool:
    return os.name == "nt"


def _filetime_to_int(ft: wintypes.FILETIME) -> int:
    return (int(ft.dwHighDateTime) << 32) | int(ft.dwLowDateTime)


def query_process_identity(pid: int) -> ProcessSnapshot | None:
    """Read (executable, creation_time) for one Windows process."""
    if not _is_windows() or pid <= 0:
        return None
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL
    kernel32.GetProcessTimes.argtypes = [
        wintypes.HANDLE,
        ctypes.POINTER(wintypes.FILETIME),
        ctypes.POINTER(wintypes.FILETIME),
        ctypes.POINTER(wintypes.FILETIME),
        ctypes.POINTER(wintypes.FILETIME),
    ]
    kernel32.GetProcessTimes.restype = wintypes.BOOL
    kernel32.QueryFullProcessImageNameW.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        wintypes.LPWSTR,
        ctypes.POINTER(wintypes.DWORD),
    ]
    kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL
    kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    kernel32.GetExitCodeProcess.restype = wintypes.BOOL

    handle = kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
    if not handle:
        return None
    try:
        exit_code = wintypes.DWORD(0)
        if kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
            if exit_code.value != _STILL_ACTIVE:
                return None
        created = wintypes.FILETIME()
        exited = wintypes.FILETIME()
        kernel_t = wintypes.FILETIME()
        user_t = wintypes.FILETIME()
        if not kernel32.GetProcessTimes(
            handle,
            ctypes.byref(created),
            ctypes.byref(exited),
            ctypes.byref(kernel_t),
            ctypes.byref(user_t),
        ):
            return None
        size = wintypes.DWORD(32768)
        buf = ctypes.create_unicode_buffer(size.value)
        if not kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
            return None
        return ProcessSnapshot(
            pid=int(pid),
            executable=buf.value,
            creation_time=_filetime_to_int(created),
        )
    finally:
        kernel32.CloseHandle(handle)


def is_process_alive(pid: int, expected_creation_time: int) -> bool:
    """Confirm the exact process instance (immune to PID reuse) is still running."""
    snapshot = query_process_identity(pid)
    if snapshot is None:
        return False
    return snapshot.creation_time == int(expected_creation_time)


def snapshot_weixin_processes() -> dict[int, ProcessSnapshot]:
    """Enumerate running Weixin.exe processes via Win32 ToolHelp."""
    if not _is_windows():
        return {}

    class PROCESSENTRY32W(ctypes.Structure):
        _fields_ = [
            ("dwSize", wintypes.DWORD),
            ("cntUsage", wintypes.DWORD),
            ("th32ProcessID", wintypes.DWORD),
            ("th32DefaultHeapID", ctypes.c_size_t),
            ("th32ModuleID", wintypes.DWORD),
            ("cntThreads", wintypes.DWORD),
            ("th32ParentProcessID", wintypes.DWORD),
            ("pcPriClassBase", ctypes.c_long),
            ("dwFlags", wintypes.DWORD),
            ("szExeFile", wintypes.WCHAR * 260),
        ]

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    kernel32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    kernel32.Process32FirstW.argtypes = [wintypes.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
    kernel32.Process32FirstW.restype = wintypes.BOOL
    kernel32.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
    kernel32.Process32NextW.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL

    snap = kernel32.CreateToolhelp32Snapshot(_TH32CS_SNAPPROCESS, 0)
    if not snap or snap == wintypes.HANDLE(-1).value:
        return {}
    results: dict[int, ProcessSnapshot] = {}
    try:
        entry = PROCESSENTRY32W()
        entry.dwSize = ctypes.sizeof(PROCESSENTRY32W)
        ok = kernel32.Process32FirstW(snap, ctypes.byref(entry))
        while ok:
            name = str(entry.szExeFile).casefold()
            if name in {"weixin.exe", "wechat.exe"}:
                pid = int(entry.th32ProcessID)
                identity = query_process_identity(pid)
                if identity is not None:
                    results[pid] = ProcessSnapshot(
                        pid=pid,
                        executable=identity.executable,
                        creation_time=identity.creation_time,
                        parent_pid=int(entry.th32ParentProcessID),
                    )
                else:
                    results[pid] = ProcessSnapshot(
                        pid=pid,
                        executable=entry.szExeFile,
                        creation_time=0,
                        parent_pid=int(entry.th32ParentProcessID),
                    )
            ok = kernel32.Process32NextW(snap, ctypes.byref(entry))
    finally:
        kernel32.CloseHandle(snap)
    return results


def visible_main_windows_by_pid(candidate_pids: set[int]) -> dict[int, int]:
    """Return {pid: hwnd} for candidate PIDs owning a visible top-level main window."""
    if not _is_windows() or not candidate_pids:
        return {}

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    EnumWindowsProc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    user32.EnumWindows.argtypes = [EnumWindowsProc, wintypes.LPARAM]
    user32.EnumWindows.restype = wintypes.BOOL
    user32.IsWindowVisible.argtypes = [wintypes.HWND]
    user32.IsWindowVisible.restype = wintypes.BOOL
    user32.GetWindow.argtypes = [wintypes.HWND, wintypes.UINT]
    user32.GetWindow.restype = wintypes.HWND
    user32.GetWindowThreadProcessId.argtypes = [
        wintypes.HWND,
        ctypes.POINTER(wintypes.DWORD),
    ]
    user32.GetWindowThreadProcessId.restype = wintypes.DWORD
    user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
    user32.GetWindowRect.restype = wintypes.BOOL

    found: dict[int, int] = {}

    def callback(hwnd: int, _lparam: int) -> bool:
        pid = wintypes.DWORD(0)
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        pid_int = int(pid.value)
        if pid_int not in candidate_pids or pid_int in found:
            return True
        if not user32.IsWindowVisible(hwnd):
            return True
        if user32.GetWindow(hwnd, _GW_OWNER):
            return True
        rect = wintypes.RECT()
        if user32.GetWindowRect(hwnd, ctypes.byref(rect)):
            if (rect.right - rect.left) <= 0 or (rect.bottom - rect.top) <= 0:
                return True
        found[pid_int] = int(hwnd)
        return True

    proc = EnumWindowsProc(callback)
    user32.EnumWindows(proc, 0)
    return found


class _SystemHandleEntryEx(ctypes.Structure):
    _fields_ = [
        ("Object", ctypes.c_void_p),
        ("UniqueProcessId", ctypes.c_size_t),
        ("HandleValue", ctypes.c_size_t),
        ("GrantedAccess", wintypes.ULONG),
        ("CreatorBackTraceIndex", wintypes.USHORT),
        ("ObjectTypeIndex", wintypes.USHORT),
        ("HandleAttributes", wintypes.ULONG),
        ("Reserved", wintypes.ULONG),
    ]


class _UnicodeString(ctypes.Structure):
    _fields_ = [
        ("Length", wintypes.USHORT),
        ("MaximumLength", wintypes.USHORT),
        ("Buffer", ctypes.c_void_p),
    ]


def _query_system_extended_handles() -> list[tuple[int, int, int]]:
    """Return [(pid, handle_value, object_type_index), ...] across Windows."""
    ntdll = ctypes.WinDLL("ntdll")
    ntdll.NtQuerySystemInformation.argtypes = [
        wintypes.ULONG,
        ctypes.c_void_p,
        wintypes.ULONG,
        ctypes.POINTER(wintypes.ULONG),
    ]
    ntdll.NtQuerySystemInformation.restype = wintypes.ULONG

    size = 1024 * 1024
    for _ in range(8):
        buf = ctypes.create_string_buffer(size)
        ret_len = wintypes.ULONG(0)
        status = int(
            ntdll.NtQuerySystemInformation(
                _SYSTEM_EXTENDED_HANDLE_INFORMATION,
                buf,
                size,
                ctypes.byref(ret_len),
            )
        )
        if status == 0:
            header_size = ctypes.sizeof(ctypes.c_size_t) * 2
            count = ctypes.c_size_t.from_buffer(buf, 0).value
            entry_size = ctypes.sizeof(_SystemHandleEntryEx)
            max_entries = (len(buf) - header_size) // entry_size
            actual_count = min(int(count), int(max_entries))
            array_type = _SystemHandleEntryEx * actual_count
            entries = array_type.from_buffer(buf, header_size)
            return [
                (int(e.UniqueProcessId), int(e.HandleValue), int(e.ObjectTypeIndex))
                for e in entries
            ]
        if status == _STATUS_INFO_LENGTH_MISMATCH:
            size = max(size * 2, int(ret_len.value) + 256 * 1024)
            continue
        raise OSError(f"NtQuerySystemInformation failed with NTSTATUS 0x{status:08X}")
    raise OSError("NtQuerySystemInformation buffer growth limit exceeded")


def _query_handle_object_name(local_handle: int) -> str:
    ntdll = ctypes.WinDLL("ntdll")
    ntdll.NtQueryObject.argtypes = [
        wintypes.HANDLE,
        wintypes.ULONG,
        ctypes.c_void_p,
        wintypes.ULONG,
        ctypes.POINTER(wintypes.ULONG),
    ]
    ntdll.NtQueryObject.restype = wintypes.ULONG

    buf = ctypes.create_string_buffer(2048)
    ret_len = wintypes.ULONG(0)
    status = int(
        ntdll.NtQueryObject(
            wintypes.HANDLE(local_handle),
            _OBJECT_NAME_INFORMATION,
            buf,
            len(buf),
            ctypes.byref(ret_len),
        )
    )
    if status != 0:
        return ""
    ustr = _UnicodeString.from_buffer(buf, 0)
    if not ustr.Length or not ustr.Buffer:
        return ""
    try:
        return ctypes.wstring_at(ustr.Buffer, ustr.Length // 2)
    except (OSError, ValueError):
        return ""


def _discover_object_type_index(
    handles: Sequence[tuple[int, int, int]],
    probe_handle: int,
) -> int | None:
    my_pid = os.getpid()
    for pid, handle_value, type_index in handles:
        if pid == my_pid and handle_value == probe_handle:
            return type_index
    return None


def _discover_mutant_type_index(
    handles: Sequence[tuple[int, int, int]],
    probe_handle: int,
) -> int | None:
    return _discover_object_type_index(handles, probe_handle)


def has_logged_in_user_mutex(
    pid: int,
    *,
    mutex_suffix: str = WECHAT_USER_IDENTITY_MUTEX_SUFFIX,
) -> bool:
    """Return True if the target Weixin.exe holds a logged-in user identity mutex.

    WeChat 4.2.2.13 creates ``<user>_WeChat_Win_User_Identity_Mutex_Name`` only
    after the user completes login. Filtering strictly by the OS Mutant
    ObjectTypeIndex avoids ever calling NtQueryObject on pipes or sockets.
    """
    if not _is_windows() or int(pid) <= 0:
        return False

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR]
    kernel32.CreateMutexW.restype = wintypes.HANDLE
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.GetCurrentProcess.argtypes = []
    kernel32.GetCurrentProcess.restype = wintypes.HANDLE
    kernel32.DuplicateHandle.argtypes = [
        wintypes.HANDLE,
        wintypes.HANDLE,
        wintypes.HANDLE,
        ctypes.POINTER(wintypes.HANDLE),
        wintypes.DWORD,
        wintypes.BOOL,
        wintypes.DWORD,
    ]
    kernel32.DuplicateHandle.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL

    probe = kernel32.CreateMutexW(None, False, None)
    if not probe:
        return False
    try:
        handles = _query_system_extended_handles()
        mutant_type_index = _discover_object_type_index(handles, int(probe))
    except OSError:
        logger.debug("failed to query handles for user login mutex check", exc_info=True)
        return False
    finally:
        kernel32.CloseHandle(probe)

    if mutant_type_index is None:
        return False

    target_pid = int(pid)
    remote_handles = [
        handle_value
        for h_pid, handle_value, type_index in handles
        if h_pid == target_pid and type_index == mutant_type_index
    ]
    if not remote_handles:
        return False

    remote_proc = kernel32.OpenProcess(_PROCESS_DUP_HANDLE, False, target_pid)
    if not remote_proc:
        return False

    current_proc = kernel32.GetCurrentProcess()
    suffix_folded = mutex_suffix.casefold()
    try:
        for handle_value in remote_handles:
            dup = wintypes.HANDLE()
            if not kernel32.DuplicateHandle(
                remote_proc,
                wintypes.HANDLE(handle_value),
                current_proc,
                ctypes.byref(dup),
                0,
                False,
                _DUPLICATE_SAME_ACCESS,
            ):
                continue
            try:
                name = _query_handle_object_name(int(dup.value))
            finally:
                kernel32.CloseHandle(dup)
            leaf = name.rsplit("\\", 1)[-1].casefold()
            if leaf.endswith(suffix_folded) and len(leaf) > len(suffix_folded):
                return True
    finally:
        kernel32.CloseHandle(remote_proc)
    return False


def has_open_db_storage(pid: int) -> bool:
    """Return True if the target Weixin.exe has opened any disk file in ``db_storage``.

    Uses ``GetFileType(dup) == FILE_TYPE_DISK`` before calling
    ``GetFinalPathNameByHandleW`` so named pipes/devices are never queried and
    cannot block.
    """
    if not _is_windows() or int(pid) <= 0:
        return False

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateFileW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.c_void_p,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.HANDLE,
    ]
    kernel32.CreateFileW.restype = wintypes.HANDLE
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.GetCurrentProcess.argtypes = []
    kernel32.GetCurrentProcess.restype = wintypes.HANDLE
    kernel32.DuplicateHandle.argtypes = [
        wintypes.HANDLE,
        wintypes.HANDLE,
        wintypes.HANDLE,
        ctypes.POINTER(wintypes.HANDLE),
        wintypes.DWORD,
        wintypes.BOOL,
        wintypes.DWORD,
    ]
    kernel32.DuplicateHandle.restype = wintypes.BOOL
    kernel32.GetFileType.argtypes = [wintypes.HANDLE]
    kernel32.GetFileType.restype = wintypes.DWORD
    kernel32.GetFinalPathNameByHandleW.argtypes = [
        wintypes.HANDLE,
        wintypes.LPWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
    ]
    kernel32.GetFinalPathNameByHandleW.restype = wintypes.DWORD
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL

    probe = kernel32.CreateFileW(
        "\\\\.\\NUL",
        _GENERIC_READ,
        _FILE_SHARE_ALL,
        None,
        _OPEN_EXISTING,
        0,
        None,
    )
    if not probe or probe == _INVALID_HANDLE_VALUE:
        return False
    try:
        handles = _query_system_extended_handles()
        file_type_index = _discover_object_type_index(handles, int(probe))
    except OSError:
        logger.debug("failed to query handles for db_storage check", exc_info=True)
        return False
    finally:
        kernel32.CloseHandle(probe)

    if file_type_index is None:
        return False

    target_pid = int(pid)
    remote_handles = [
        handle_value
        for h_pid, handle_value, type_index in handles
        if h_pid == target_pid and type_index == file_type_index
    ]
    if not remote_handles:
        return False

    remote_proc = kernel32.OpenProcess(_PROCESS_DUP_HANDLE, False, target_pid)
    if not remote_proc:
        return False

    current_proc = kernel32.GetCurrentProcess()
    path_buf = ctypes.create_unicode_buffer(1024)
    try:
        for handle_value in remote_handles:
            dup = wintypes.HANDLE()
            if not kernel32.DuplicateHandle(
                remote_proc,
                wintypes.HANDLE(handle_value),
                current_proc,
                ctypes.byref(dup),
                0,
                False,
                _DUPLICATE_SAME_ACCESS,
            ):
                continue
            try:
                if int(kernel32.GetFileType(dup)) != _FILE_TYPE_DISK:
                    continue
                length = int(
                    kernel32.GetFinalPathNameByHandleW(dup, path_buf, len(path_buf), 0)
                )
                if 0 < length < len(path_buf):
                    folded = path_buf.value.casefold()
                    if "\\db_storage\\" in folded and folded.endswith(
                        (".db", ".db-wal", ".db-shm")
                    ):
                        return True
            finally:
                kernel32.CloseHandle(dup)
    finally:
        kernel32.CloseHandle(remote_proc)
    return False


async def wait_until_wechat_logged_in(
    wechat: LaunchedWechat,
    *,
    poll_interval_seconds: float = 0.4,
    settle_after_db_seconds: float = 2.0,
    db_wait_timeout_seconds: float = 10.0,
    alive_fn: Callable[[int, int], bool] = is_process_alive,
    user_mutex_fn: Callable[[int], bool] = has_logged_in_user_mutex,
    db_storage_fn: Callable[[int], bool] = has_open_db_storage,
) -> None:
    """Wait until the dedicated Weixin 4.2.2.13 process has logged in and opened db_storage.

    Attaching vxapi.dll before WeChat logs in leaves its internal CDN
    credential provider and account seed uninitialized (``deps_uin=0``, empty
    ``self_wxid``), breaking 10410 uploads, 10571 XML sends, and 10576 quote
    replies for the entire session. Polling both ``db_storage`` SQLite handles
    and the user identity mutex independently ensures we never deadlock if one
    signal behaves differently while still waiting for database initialization.
    """
    loop = asyncio.get_running_loop()
    poll_interval = max(0.05, float(poll_interval_seconds))
    db_timeout = max(0.0, float(db_wait_timeout_seconds))
    settle = max(0.0, float(settle_after_db_seconds))
    mutex_seen_at: float | None = None

    while True:
        if not await asyncio.to_thread(alive_fn, wechat.pid, wechat.creation_time):
            raise VxApiLaunchError(
                f"独立机器人微信进程在登录完成前已退出（pid={wechat.pid}）"
            )

        db_ready = await asyncio.to_thread(db_storage_fn, wechat.pid)
        if db_ready:
            logger.info(
                "Weixin 4.2.2.13 post-login readiness reached: pid=%s "
                "db_storage=True mutex_seen=%s settle=%.2fs",
                wechat.pid,
                mutex_seen_at is not None,
                settle,
            )
            if settle > 0:
                await asyncio.sleep(settle)
            if not await asyncio.to_thread(
                alive_fn, wechat.pid, wechat.creation_time
            ):
                raise VxApiLaunchError(
                    f"独立机器人微信进程在附着前已退出（pid={wechat.pid}）"
                )
            return

        if mutex_seen_at is None:
            if await asyncio.to_thread(user_mutex_fn, wechat.pid):
                mutex_seen_at = loop.time()
                logger.info(
                    "Weixin 4.2.2.13 user login detected (identity mutex present): "
                    "pid=%s; waiting for db_storage before VX_AttachByPid",
                    wechat.pid,
                )
        elif (loop.time() - mutex_seen_at) >= db_timeout:
            logger.info(
                "Weixin 4.2.2.13 post-login readiness reached via mutex timeout: "
                "pid=%s db_storage=False settle=%.2fs",
                wechat.pid,
                settle,
            )
            if settle > 0:
                await asyncio.sleep(settle)
            if not await asyncio.to_thread(
                alive_fn, wechat.pid, wechat.creation_time
            ):
                raise VxApiLaunchError(
                    f"独立机器人微信进程在附着前已退出（pid={wechat.pid}）"
                )
            return

        await asyncio.sleep(poll_interval)


def release_wechat_instance_mutexes(
    target_pids: Sequence[int],
    *,
    mutex_names: Sequence[str] = WECHAT_INSTANCE_MUTEX_NAMES,
) -> MutexReleaseReport:
    """Close WeChat single-instance mutex handles held by existing Weixin.exe processes.

    Filters strictly by the OS Mutant ObjectTypeIndex (discovered via a local
    probe mutex) so NtQueryObject never touches blocking pipe/file handles.
    """
    unique_pids = tuple(sorted({int(pid) for pid in target_pids if int(pid) > 0}))
    if not _is_windows() or not unique_pids:
        return MutexReleaseReport(scanned_pids=unique_pids)

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR]
    kernel32.CreateMutexW.restype = wintypes.HANDLE
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.GetCurrentProcess.argtypes = []
    kernel32.GetCurrentProcess.restype = wintypes.HANDLE
    kernel32.DuplicateHandle.argtypes = [
        wintypes.HANDLE,
        wintypes.HANDLE,
        wintypes.HANDLE,
        ctypes.POINTER(wintypes.HANDLE),
        wintypes.DWORD,
        wintypes.BOOL,
        wintypes.DWORD,
    ]
    kernel32.DuplicateHandle.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL

    probe = kernel32.CreateMutexW(None, False, None)
    if not probe:
        return MutexReleaseReport(scanned_pids=unique_pids)
    try:
        handles = _query_system_extended_handles()
        mutant_type_index = _discover_mutant_type_index(handles, int(probe))
    except OSError:
        logger.warning("failed to enumerate Windows handles for multi-instance mutex check", exc_info=True)
        return MutexReleaseReport(scanned_pids=unique_pids)
    finally:
        kernel32.CloseHandle(probe)

    if mutant_type_index is None:
        return MutexReleaseReport(scanned_pids=unique_pids)

    pid_set = set(unique_pids)
    candidates_by_pid: dict[int, list[int]] = {}
    for pid, handle_value, type_index in handles:
        if pid in pid_set and type_index == mutant_type_index:
            candidates_by_pid.setdefault(pid, []).append(handle_value)

    current_proc = kernel32.GetCurrentProcess()
    target_suffixes = tuple(name.casefold() for name in mutex_names)
    closed_count = 0
    access_denied: list[int] = []

    for pid in unique_pids:
        remote_handles = candidates_by_pid.get(pid)
        if not remote_handles:
            continue
        remote_proc = kernel32.OpenProcess(_PROCESS_DUP_HANDLE, False, pid)
        if not remote_proc:
            access_denied.append(pid)
            continue
        try:
            for handle_value in remote_handles:
                dup = wintypes.HANDLE()
                if not kernel32.DuplicateHandle(
                    remote_proc,
                    wintypes.HANDLE(handle_value),
                    current_proc,
                    ctypes.byref(dup),
                    0,
                    False,
                    _DUPLICATE_SAME_ACCESS,
                ):
                    continue
                try:
                    name = _query_handle_object_name(int(dup.value))
                finally:
                    kernel32.CloseHandle(dup)
                folded = name.casefold()
                if any(folded.endswith(suffix) for suffix in target_suffixes):
                    closed_dup = wintypes.HANDLE()
                    if kernel32.DuplicateHandle(
                        remote_proc,
                        wintypes.HANDLE(handle_value),
                        current_proc,
                        ctypes.byref(closed_dup),
                        0,
                        False,
                        _DUPLICATE_CLOSE_SOURCE,
                    ):
                        kernel32.CloseHandle(closed_dup)
                        closed_count += 1
                        logger.info(
                            "released WeChat single-instance mutex pid=%s name=%s",
                            pid,
                            name,
                        )
        finally:
            kernel32.CloseHandle(remote_proc)

    return MutexReleaseReport(
        closed_count=closed_count,
        access_denied_pids=tuple(access_denied),
        scanned_pids=unique_pids,
    )


def _matches_wechat_install(candidate_exe: str, configured_exe: Path) -> bool:
    if not candidate_exe:
        return False
    candidate_norm = _normalized_path(candidate_exe)
    configured_norm = _normalized_path(configured_exe)
    if candidate_norm == configured_norm:
        return True
    # Weixin 4.x launcher (Weixin.exe) spawns <install_dir>/<version>/Weixin.exe.
    candidate_path = Path(candidate_norm)
    configured_dir = Path(configured_norm).parent
    return (
        candidate_path.name.casefold() == "weixin.exe"
        and configured_dir in candidate_path.parents
    )


def _spawn_wechat(wechat_exe_path: Path) -> subprocess.Popen[bytes]:
    flags = 0
    if _is_windows():
        flags = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(
            subprocess, "CREATE_NEW_PROCESS_GROUP", 0
        )
    return subprocess.Popen(
        [str(wechat_exe_path)],
        cwd=wechat_exe_path.parent,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        shell=False,
        creationflags=flags,
        close_fds=True,
    )


async def launch_dedicated_wechat(
    wechat_exe_path: Path,
    *,
    timeout_seconds: float = 30.0,
    poll_interval_seconds: float = 0.25,
    snapshot_fn: Callable[[], dict[int, ProcessSnapshot]] = snapshot_weixin_processes,
    release_mutex_fn: Callable[[Sequence[int]], MutexReleaseReport] = release_wechat_instance_mutexes,
    window_probe_fn: Callable[[set[int]], dict[int, int]] = visible_main_windows_by_pid,
    spawn_fn: Callable[[Path], Any] = _spawn_wechat,
) -> LaunchedWechat:
    """Force-launch a brand new Weixin.exe instance and wait for its main window PID.

    NEVER returns a PID that was already running before launch.
    """
    resolved = wechat_exe_path.expanduser().resolve()
    if not resolved.is_file():
        raise VxApiLaunchError(f"微信主程序不存在：{resolved}")

    before = await asyncio.to_thread(snapshot_fn)
    before_pids = set(before)
    mutex_report = MutexReleaseReport()
    if before_pids:
        mutex_report = await asyncio.to_thread(release_mutex_fn, tuple(sorted(before_pids)))
        logger.info(
            "existing WeChat instance(s) detected before multi-instance launch: "
            "count=%s closed_mutexes=%s access_denied=%s",
            len(before_pids),
            mutex_report.closed_count,
            list(mutex_report.access_denied_pids),
        )

    try:
        proc = await asyncio.to_thread(spawn_fn, resolved)
    except OSError as exc:
        raise VxApiLaunchError(f"无法启动微信主程序 {resolved}：{exc}") from exc

    spawned_pid = int(getattr(proc, "pid", 0) or 0)
    deadline = asyncio.get_running_loop().time() + max(1.0, float(timeout_seconds))

    while asyncio.get_running_loop().time() < deadline:
        current = await asyncio.to_thread(snapshot_fn)
        new_candidates = {
            pid: snap
            for pid, snap in current.items()
            if pid not in before_pids
            and _matches_wechat_install(snap.executable, resolved)
        }
        if new_candidates:
            windows = await asyncio.to_thread(window_probe_fn, set(new_candidates))
            if windows:
                # Prefer the directly spawned root or lowest creation_time main window.
                chosen_pid = (
                    spawned_pid
                    if spawned_pid in windows
                    else sorted(
                        windows,
                        key=lambda p: (
                            new_candidates[p].creation_time or 0,
                            p,
                        ),
                    )[0]
                )
                snap = new_candidates[chosen_pid]
                if window_probe_fn is visible_main_windows_by_pid:
                    # Allow Weixin.dll/Qt UI initialization to settle before VX_AttachByPid.
                    await asyncio.sleep(0.5)
                logger.info(
                    "dedicated Weixin 4.2.2.13 instance ready: pid=%s hwnd=0x%X",
                    chosen_pid,
                    windows[chosen_pid],
                )
                return LaunchedWechat(
                    pid=chosen_pid,
                    creation_time=snap.creation_time,
                    executable=snap.executable or str(resolved),
                    hwnd=windows[chosen_pid],
                )
        await asyncio.sleep(poll_interval_seconds)

    if mutex_report.access_denied_pids:
        raise VxApiLaunchError(
            "未能启动独立机器人微信实例：检测到已有微信进程权限高于当前程序"
            f"（PID {list(mutex_report.access_denied_pids)}），无法释放多开互斥锁。"
            "为保护您的个人微信账号，已拒绝附着现有微信；请以一致权限运行或先退出高权限微信后重试。"
        )
    if before_pids:
        raise VxApiLaunchError(
            "未能在限定时间内拉起新的独立机器人微信窗口（已有微信可能阻止了多开）。"
            "为保护您的个人微信账号，已拒绝附着现有微信。"
        )
    raise VxApiLaunchError(
        f"微信主程序在 {timeout_seconds:g}s 内未出现可用主窗口，请检查微信 4.2.2.13 安装是否正常。"
    )


def attached_wechat_record_path(project_root: Path) -> Path:
    return project_root.expanduser().resolve() / "var" / ATTACHED_WECHAT_FILENAME


def write_attached_wechat_record(
    project_root: Path,
    launched: LaunchedWechat,
    *,
    client_id: int,
) -> Path:
    path = attached_wechat_record_path(project_root)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "schema_version": 1,
        "backend": "vxapi_42213",
        "pid": int(launched.pid),
        "creation_time": int(launched.creation_time),
        "executable": str(launched.executable),
        "client_id": int(client_id),
        "bridge_pid": os.getpid(),
        "recorded_at": int(time.time()),
    }
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)
    return path


def clear_attached_wechat_record(project_root: Path) -> None:
    try:
        attached_wechat_record_path(project_root).unlink(missing_ok=True)
    except OSError:
        logger.debug("could not remove attached-wechat.json", exc_info=True)
