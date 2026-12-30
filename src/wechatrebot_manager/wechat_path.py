from __future__ import annotations

import ctypes
import os
from dataclasses import dataclass
from pathlib import Path
import re
import struct


SUPPORTED_WECHAT_VERSIONS = ("4.2.2.13", "4.1.8.27")
HOOK_BACKEND_LEGACY_41827 = "legacy_41827"
HOOK_BACKEND_VXAPI_42213 = "vxapi_42213"
_VERSION_TO_HOOK_BACKEND = {
    "4.2.2.13": HOOK_BACKEND_VXAPI_42213,
    "4.1.8.27": HOOK_BACKEND_LEGACY_41827,
}


def hook_backend_for_version(version: str | None) -> str:
    """Select the HOOK backend matching a detected WeChat version."""
    normalized = str(version or "").strip()
    return _VERSION_TO_HOOK_BACKEND.get(normalized, HOOK_BACKEND_LEGACY_41827)


def hook_dll_relative_path_for_backend(backend: str) -> str:
    """Return the bridge-relative HOOK DLL path for one backend."""
    if backend == HOOK_BACKEND_VXAPI_42213:
        return "vendor/hook/vxapi.dll"
    return "vendor/hook/libGLESv1-c2c-video-v2.dll"
_SHLLINK_HEADER_SIZE = 0x4C
_SHLLINK_CLSID = bytes.fromhex("0114020000000000c000000000000046")
_MAX_SHORTCUT_BYTES = 1024 * 1024
_EXCLUDED_WECHAT_KEYWORDS = (
    "企业微信",
    "wecom",
    "wechat work",
    "wxwork",
    "开发者",
    "devtools",
    "读书",
    "weread",
    "输入法",
    "wetype",
    "wechatrebot",
    "wechat rebot",
    "rebot",
    "robot",
    "机器人",
)
_WECHAT_WORD_RE = re.compile(r"(?:^|[\s\-_()/\\])(?:weixin|wechat)(?:$|[\s\-_()/\\0-9.])", re.IGNORECASE)
_COMMON_DRIVE_RELATIVE_DIRS = (
    Path("Program Files") / "Tencent" / "Weixin",
    Path("Program Files (x86)") / "Tencent" / "Weixin",
    Path("Program Files") / "Tencent" / "WeChat",
    Path("Program Files (x86)") / "Tencent" / "WeChat",
    Path("Tencent") / "Weixin",
    Path("Tencent") / "WeChat",
    Path("Weixin"),
    Path("WeChat"),
    Path("Software") / "Tencent" / "Weixin",
    Path("Software") / "Weixin",
    Path("Soft") / "Tencent" / "Weixin",
    Path("Soft") / "Weixin",
    Path("Apps") / "Tencent" / "Weixin",
    Path("Apps") / "Weixin",
    Path("Programs") / "Tencent" / "Weixin",
    Path("Programs") / "Weixin",
    Path("微信"),
)
_SHORTCUT_SUBDIR_NAMES = frozenset({"tencent", "weixin", "wechat", "微信", "腾讯软件"})


@dataclass(frozen=True)
class WechatExecutable:
    path: Path
    version: str | None
    source: str
    errors: tuple[str, ...]

    @property
    def supported(self) -> bool:
        return not self.errors


class _VSFixedFileInfo(ctypes.Structure):
    _fields_ = [
        ("dwSignature", ctypes.c_uint32),
        ("dwStrucVersion", ctypes.c_uint32),
        ("dwFileVersionMS", ctypes.c_uint32),
        ("dwFileVersionLS", ctypes.c_uint32),
        ("dwProductVersionMS", ctypes.c_uint32),
        ("dwProductVersionLS", ctypes.c_uint32),
        ("dwFileFlagsMask", ctypes.c_uint32),
        ("dwFileFlags", ctypes.c_uint32),
        ("dwFileOS", ctypes.c_uint32),
        ("dwFileType", ctypes.c_uint32),
        ("dwFileSubtype", ctypes.c_uint32),
        ("dwFileDateMS", ctypes.c_uint32),
        ("dwFileDateLS", ctypes.c_uint32),
    ]


def read_file_version(path: Path) -> str | None:
    if os.name != "nt" or not path.is_file():
        return None
    from ctypes import wintypes

    version_dll = ctypes.WinDLL("version", use_last_error=True)
    version_dll.GetFileVersionInfoSizeW.argtypes = (
        wintypes.LPCWSTR,
        ctypes.POINTER(wintypes.DWORD),
    )
    version_dll.GetFileVersionInfoSizeW.restype = wintypes.DWORD
    version_dll.GetFileVersionInfoW.argtypes = (
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.LPVOID,
    )
    version_dll.GetFileVersionInfoW.restype = wintypes.BOOL
    version_dll.VerQueryValueW.argtypes = (
        wintypes.LPCVOID,
        wintypes.LPCWSTR,
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(wintypes.UINT),
    )
    version_dll.VerQueryValueW.restype = wintypes.BOOL
    size = version_dll.GetFileVersionInfoSizeW(str(path), None)
    if not size:
        return None
    buffer = ctypes.create_string_buffer(size)
    if not version_dll.GetFileVersionInfoW(str(path), 0, size, buffer):
        return None
    value = ctypes.c_void_p()
    length = wintypes.UINT()
    if (
        not version_dll.VerQueryValueW(buffer, "\\", ctypes.byref(value), ctypes.byref(length))
        or not value.value
        or length.value < ctypes.sizeof(_VSFixedFileInfo)
    ):
        return None
    info = ctypes.cast(value, ctypes.POINTER(_VSFixedFileInfo)).contents
    return ".".join(
        str(part)
        for part in (
            info.dwFileVersionMS >> 16,
            info.dwFileVersionMS & 0xFFFF,
            info.dwFileVersionLS >> 16,
            info.dwFileVersionLS & 0xFFFF,
        )
    )


def read_pe_machine(path: Path) -> int | None:
    try:
        with path.open("rb") as handle:
            if handle.read(2) != b"MZ":
                return None
            handle.seek(0x3C)
            offset_bytes = handle.read(4)
            if len(offset_bytes) != 4:
                return None
            handle.seek(struct.unpack("<I", offset_bytes)[0])
            if handle.read(4) != b"PE\x00\x00":
                return None
            machine_bytes = handle.read(2)
            return struct.unpack("<H", machine_bytes)[0] if len(machine_bytes) == 2 else None
    except OSError:
        return None


def validate_wechat_executable(
    value: str | Path,
    *,
    source: str = "manual",
    supported_versions: tuple[str, ...] = SUPPORTED_WECHAT_VERSIONS,
) -> WechatExecutable:
    raw_path = Path(os.path.expandvars(os.path.expanduser(str(value).strip())))
    errors: list[str] = []
    if not raw_path.is_absolute():
        errors.append("微信路径必须是绝对路径。")
    path = Path(os.path.abspath(raw_path))
    if not path.is_file():
        errors.append("所选微信程序不存在。")
    if path.name.lower() != "weixin.exe":
        errors.append("请选择微信主程序 Weixin.exe。")
    machine = read_pe_machine(path) if path.is_file() else None
    if path.is_file() and machine != 0x8664:
        actual = "无法识别" if machine is None else f"0x{machine:04X}"
        errors.append(f"微信程序必须是 x64 架构，当前 PE 架构：{actual}。")
    version = read_file_version(path)
    if path.is_file() and version is None:
        errors.append("无法读取微信文件版本。")
    elif version is not None and version not in supported_versions:
        errors.append(
            f"微信版本 {version} 不受支持，当前支持：{', '.join(supported_versions)}。"
        )
    return WechatExecutable(path, version, source, tuple(errors))


def _is_wechat_display_name(name: str) -> bool:
    cleaned = name.strip()
    if not cleaned:
        return False
    lowered = cleaned.casefold()
    if any(keyword in lowered for keyword in _EXCLUDED_WECHAT_KEYWORDS):
        return False
    if cleaned in {"微信", "Weixin", "WeChat"} or lowered in {"weixin", "wechat"}:
        return True
    if cleaned.startswith("微信"):
        return True
    return bool(_WECHAT_WORD_RE.search(cleaned))


def _extract_path_from_command(raw: str) -> str:
    text = raw.strip()
    if not text:
        return ""
    if text.startswith('"'):
        end = text.find('"', 1)
        if end > 1:
            return text[1:end].strip()
    # Strip trailing ",0" / ",-101" icon index from DisplayIcon values.
    head, sep, tail = text.rpartition(",")
    if sep and tail.strip().lstrip("+-").isdigit():
        text = head.strip().strip('"')
    # Strip command-line arguments appended after an unquoted .exe path.
    exe_match = re.search(r"(?i)\.exe(?=\s|$)", text)
    if exe_match:
        return text[: exe_match.end()].strip().strip('"')
    return text.strip('"')


def _expand_wechat_candidate(raw: str | Path) -> list[Path]:
    text = _extract_path_from_command(str(raw))
    if not text:
        return []
    expanded = os.path.expandvars(os.path.expanduser(text)).strip().strip('"')
    if not expanded:
        return []
    candidate = Path(expanded)
    if not candidate.is_absolute():
        return []
    suffix = candidate.suffix.casefold()
    if suffix == ".exe":
        if candidate.name.casefold() == "weixin.exe":
            results = [candidate]
            if candidate.parent.parent != candidate.parent:
                results.append(candidate.parent.parent / "Weixin.exe")
            return results
        return [candidate.parent / "Weixin.exe"]
    return [candidate / "Weixin.exe"]


def _running_process_candidates() -> list[Path]:
    if os.name != "nt":
        return []
    from ctypes import wintypes

    class PROCESSENTRY32W(ctypes.Structure):
        _fields_ = (
            ("dwSize", wintypes.DWORD),
            ("cntUsage", wintypes.DWORD),
            ("th32ProcessID", wintypes.DWORD),
            ("th32DefaultHeapID", ctypes.c_size_t),
            ("th32ModuleID", wintypes.DWORD),
            ("cntThreads", wintypes.DWORD),
            ("th32ParentProcessID", wintypes.DWORD),
            ("pcPriClassBase", wintypes.LONG),
            ("dwFlags", wintypes.DWORD),
            ("szExeFile", wintypes.WCHAR * 260),
        )

    try:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CreateToolhelp32Snapshot.argtypes = (wintypes.DWORD, wintypes.DWORD)
        kernel32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
        kernel32.Process32FirstW.argtypes = (
            wintypes.HANDLE,
            ctypes.POINTER(PROCESSENTRY32W),
        )
        kernel32.Process32FirstW.restype = wintypes.BOOL
        kernel32.Process32NextW.argtypes = (
            wintypes.HANDLE,
            ctypes.POINTER(PROCESSENTRY32W),
        )
        kernel32.Process32NextW.restype = wintypes.BOOL
        kernel32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.QueryFullProcessImageNameW.argtypes = (
            wintypes.HANDLE,
            wintypes.DWORD,
            wintypes.LPWSTR,
            ctypes.POINTER(wintypes.DWORD),
        )
        kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL
        kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
        kernel32.CloseHandle.restype = wintypes.BOOL
    except (OSError, AttributeError):
        return []

    invalid_handle = ctypes.c_void_p(-1).value
    snapshot = kernel32.CreateToolhelp32Snapshot(0x00000002, 0)
    if not snapshot or snapshot == invalid_handle:
        return []

    pids: list[int] = []
    entry = PROCESSENTRY32W()
    entry.dwSize = ctypes.sizeof(entry)
    try:
        if kernel32.Process32FirstW(snapshot, ctypes.byref(entry)):
            while True:
                if entry.szExeFile.casefold() == "weixin.exe":
                    pids.append(int(entry.th32ProcessID))
                if not kernel32.Process32NextW(snapshot, ctypes.byref(entry)):
                    break
    finally:
        kernel32.CloseHandle(snapshot)

    results: list[Path] = []
    for pid in pids:
        handle = kernel32.OpenProcess(0x1000, False, pid)
        if not handle:
            continue
        try:
            size = wintypes.DWORD(32768)
            buffer = ctypes.create_unicode_buffer(size.value)
            if kernel32.QueryFullProcessImageNameW(handle, 0, buffer, ctypes.byref(size)):
                results.extend(_expand_wechat_candidate(buffer.value))
        finally:
            kernel32.CloseHandle(handle)
    return results


def _registry_candidates() -> list[Path]:
    if os.name != "nt":
        return []
    import winreg

    results: list[Path] = []
    roots = (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE)
    views = (winreg.KEY_WOW64_64KEY, winreg.KEY_WOW64_32KEY)

    tencent_keys = (
        r"Software\Tencent\Weixin",
        r"Software\Tencent\WeChat",
    )
    for root in roots:
        for view in views:
            for sub_key in tencent_keys:
                try:
                    with winreg.OpenKey(root, sub_key, 0, winreg.KEY_READ | view) as key:
                        for value_name in ("InstallPath", "InstallDir", "Path", ""):
                            try:
                                raw_val = winreg.QueryValueEx(key, value_name)[0]
                            except OSError:
                                continue
                            if isinstance(raw_val, str) and raw_val.strip():
                                results.extend(_expand_wechat_candidate(raw_val))
                except OSError:
                    continue

    app_paths = (
        r"Software\Microsoft\Windows\CurrentVersion\App Paths\Weixin.exe",
        r"Software\Microsoft\Windows\CurrentVersion\App Paths\WeChat.exe",
    )
    for root in roots:
        for view in views:
            for sub_key in app_paths:
                try:
                    with winreg.OpenKey(root, sub_key, 0, winreg.KEY_READ | view) as key:
                        for value_name in ("", "Path"):
                            try:
                                raw_val = winreg.QueryValueEx(key, value_name)[0]
                            except OSError:
                                continue
                            if isinstance(raw_val, str) and raw_val.strip():
                                results.extend(_expand_wechat_candidate(raw_val))
                except OSError:
                    continue

    uninstall = r"Software\Microsoft\Windows\CurrentVersion\Uninstall"
    for root in roots:
        for view in views:
            try:
                key = winreg.OpenKey(root, uninstall, 0, winreg.KEY_READ | view)
            except OSError:
                continue
            with key:
                index = 0
                while True:
                    try:
                        sub_name = winreg.EnumKey(key, index)
                    except OSError:
                        break
                    index += 1
                    try:
                        with winreg.OpenKey(key, sub_name) as sub:
                            display_name = str(winreg.QueryValueEx(sub, "DisplayName")[0])
                            if not _is_wechat_display_name(display_name):
                                continue
                            for value_name in ("InstallLocation", "DisplayIcon", "UninstallString"):
                                try:
                                    raw_val = winreg.QueryValueEx(sub, value_name)[0]
                                except OSError:
                                    continue
                                if isinstance(raw_val, str) and raw_val.strip():
                                    results.extend(_expand_wechat_candidate(raw_val))
                    except OSError:
                        continue
    return results


def _read_c_string(data: bytes, offset: int, *, unicode: bool) -> str:
    if offset < 0 or offset >= len(data):
        return ""
    if unicode:
        end = offset
        while end + 1 < len(data):
            if data[end] == 0 and data[end + 1] == 0:
                break
            end += 2
        return data[offset:end].decode("utf-16-le", errors="ignore")
    end = data.find(b"\x00", offset)
    if end < 0:
        end = len(data)
    raw = data[offset:end]
    for encoding in ("mbcs", "gbk", "utf-8"):
        try:
            return raw.decode(encoding)
        except (LookupError, UnicodeDecodeError):
            continue
    return raw.decode("latin-1", errors="ignore")


def _parse_windows_shortcut(path: Path) -> list[Path]:
    try:
        if not path.is_file() or path.stat().st_size > _MAX_SHORTCUT_BYTES:
            return []
        data = path.read_bytes()
    except OSError:
        return []
    if len(data) < _SHLLINK_HEADER_SIZE:
        return []
    header_size = struct.unpack_from("<I", data, 0)[0]
    if header_size != _SHLLINK_HEADER_SIZE or data[4:20] != _SHLLINK_CLSID:
        return []

    flags = struct.unpack_from("<I", data, 20)[0]
    is_unicode = bool(flags & 0x00000080)
    offset = _SHLLINK_HEADER_SIZE
    raw_targets: list[str] = []

    if flags & 0x00000001:  # HasLinkTargetIDList
        if offset + 2 > len(data):
            return []
        id_list_size = struct.unpack_from("<H", data, offset)[0]
        offset += 2 + id_list_size

    if flags & 0x00000002:  # HasLinkInfo
        if offset + 28 <= len(data):
            info_start = offset
            info_size, info_header_size, info_flags = struct.unpack_from("<III", data, offset)
            if info_size >= 28 and info_start + info_size <= len(data):
                local_base_off = struct.unpack_from("<I", data, offset + 16)[0]
                common_suffix_off = struct.unpack_from("<I", data, offset + 24)[0]
                base_text = ""
                suffix_text = ""
                if info_header_size >= 0x24 and offset + 36 <= info_start + info_size:
                    local_uni_off, suffix_uni_off = struct.unpack_from("<II", data, offset + 28)
                    if local_uni_off:
                        base_text = _read_c_string(data, info_start + local_uni_off, unicode=True)
                    if suffix_uni_off:
                        suffix_text = _read_c_string(data, info_start + suffix_uni_off, unicode=True)
                if not base_text and (info_flags & 0x01) and local_base_off:
                    base_text = _read_c_string(data, info_start + local_base_off, unicode=False)
                    if common_suffix_off:
                        suffix_text = _read_c_string(data, info_start + common_suffix_off, unicode=False)
                if base_text:
                    raw_targets.append(base_text + suffix_text)
                offset = info_start + info_size
            else:
                offset = len(data)

    for bit, keep in (
        (0x00000004, False),  # HasName
        (0x00000008, False),  # HasRelativePath
        (0x00000010, True),   # HasWorkingDir
        (0x00000020, False),  # HasArguments
        (0x00000040, True),   # HasIconLocation
    ):
        if not (flags & bit):
            continue
        if offset + 2 > len(data):
            break
        char_count = struct.unpack_from("<H", data, offset)[0]
        offset += 2
        byte_len = char_count * 2 if is_unicode else char_count
        if offset + byte_len > len(data):
            break
        if keep and byte_len > 0:
            chunk = data[offset : offset + byte_len]
            if is_unicode:
                raw_targets.append(chunk.decode("utf-16-le", errors="ignore"))
            else:
                raw_targets.append(_read_c_string(chunk, 0, unicode=False))
        offset += byte_len

    # ExtraData: EnvironmentVariableDataBlock (signature 0xA0000001)
    while offset + 4 <= len(data):
        block_size = struct.unpack_from("<I", data, offset)[0]
        if block_size < 4 or offset + block_size > len(data):
            break
        if block_size >= 8:
            signature = struct.unpack_from("<I", data, offset + 4)[0]
            if signature == 0xA0000001 and block_size >= 788:
                uni_target = _read_c_string(data, offset + 268, unicode=True)
                if uni_target:
                    raw_targets.append(uni_target)
                else:
                    ansi_target = _read_c_string(data, offset + 8, unicode=False)
                    if ansi_target:
                        raw_targets.append(ansi_target)
        offset += block_size

    results: list[Path] = []
    for target in raw_targets:
        results.extend(_expand_wechat_candidate(target))
    return results


def _shortcut_directories() -> list[Path]:
    directories: list[Path] = []
    user_profile = os.environ.get("USERPROFILE")
    public_profile = os.environ.get("PUBLIC")
    app_data = os.environ.get("APPDATA")
    program_data = os.environ.get("ProgramData")
    if user_profile:
        directories.append(Path(user_profile) / "Desktop")
    if public_profile:
        directories.append(Path(public_profile) / "Desktop")
    if app_data:
        directories.append(Path(app_data) / "Microsoft" / "Windows" / "Start Menu" / "Programs")
        directories.append(
            Path(app_data)
            / "Microsoft"
            / "Internet Explorer"
            / "Quick Launch"
            / "User Pinned"
            / "TaskBar"
        )
    if program_data:
        directories.append(Path(program_data) / "Microsoft" / "Windows" / "Start Menu" / "Programs")
    return directories


def _shortcut_candidates() -> list[Path]:
    if os.name != "nt":
        return []
    results: list[Path] = []
    visited: set[str] = set()
    for directory in _shortcut_directories():
        if not directory.is_dir():
            continue
        scan_dirs = [directory]
        try:
            for child in directory.iterdir():
                if child.is_dir() and child.name.casefold() in _SHORTCUT_SUBDIR_NAMES:
                    scan_dirs.append(child)
        except OSError:
            pass
        for folder in scan_dirs:
            try:
                entries = list(folder.iterdir())
            except OSError:
                continue
            for entry in entries:
                if entry.suffix.casefold() != ".lnk" or not entry.is_file():
                    continue
                if not _is_wechat_display_name(entry.stem):
                    continue
                key = str(entry).casefold()
                if key in visited:
                    continue
                visited.add(key)
                results.extend(_parse_windows_shortcut(entry))
    return results


def _fixed_drive_roots() -> tuple[Path, ...]:
    if os.name != "nt":
        return ()
    from ctypes import wintypes

    try:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.GetLogicalDrives.argtypes = ()
        kernel32.GetLogicalDrives.restype = wintypes.DWORD
        kernel32.GetDriveTypeW.argtypes = (wintypes.LPCWSTR,)
        kernel32.GetDriveTypeW.restype = wintypes.UINT
        mask = int(kernel32.GetLogicalDrives())
    except (OSError, AttributeError):
        return ()

    roots: list[Path] = []
    for index in range(26):
        if not (mask & (1 << index)):
            continue
        drive = f"{chr(ord('A') + index)}:\\"
        try:
            if int(kernel32.GetDriveTypeW(drive)) == 3:  # DRIVE_FIXED
                roots.append(Path(drive))
        except OSError:
            continue
    return tuple(roots)


def _filesystem_candidates() -> list[Path]:
    candidates: list[Path] = []
    for env_name in ("ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA"):
        base = os.environ.get(env_name)
        if base:
            base_path = Path(base)
            candidates.extend(
                (
                    base_path / "Tencent" / "Weixin" / "Weixin.exe",
                    base_path / "Tencent" / "WeChat" / "Weixin.exe",
                    base_path / "Weixin" / "Weixin.exe",
                )
            )
    for drive in _fixed_drive_roots():
        for relative in _COMMON_DRIVE_RELATIVE_DIRS:
            candidates.append(drive / relative / "Weixin.exe")
    return candidates


def discover_wechat_executables() -> tuple[WechatExecutable, ...]:
    candidates: list[Path] = []
    for collector in (
        _running_process_candidates,
        _registry_candidates,
        _shortcut_candidates,
        _filesystem_candidates,
    ):
        try:
            candidates.extend(collector())
        except OSError:
            continue

    unique: dict[str, Path] = {}
    for candidate in candidates:
        try:
            normalized = Path(os.path.abspath(candidate))
            if normalized.is_file():
                unique.setdefault(str(normalized).casefold(), normalized)
        except OSError:
            continue
    return tuple(
        validate_wechat_executable(candidate, source="auto")
        for candidate in unique.values()
    )
