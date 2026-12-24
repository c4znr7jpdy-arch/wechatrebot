import os
from pathlib import Path
import struct
import subprocess

import pytest

from wechatrebot_manager import wechat_path
from wechatrebot_manager.wechat_path import (
    discover_wechat_executables,
    validate_wechat_executable,
)


def test_wrong_filename_is_rejected(tmp_path: Path) -> None:
    executable = tmp_path / "Other.exe"
    executable.write_bytes(b"not-a-real-exe")
    result = validate_wechat_executable(executable)
    assert not result.supported
    assert "Weixin.exe" in " ".join(result.errors)


def test_missing_wechat_is_rejected(tmp_path: Path) -> None:
    result = validate_wechat_executable(tmp_path / "Weixin.exe")
    assert not result.supported
    assert "不存在" in " ".join(result.errors)


def test_relative_wechat_path_is_rejected() -> None:
    result = validate_wechat_executable("Weixin.exe")
    assert not result.supported
    assert "绝对路径" in " ".join(result.errors)


def _wechat_pe(path: Path, machine: int) -> None:
    payload = bytearray(256)
    payload[:2] = b"MZ"
    struct.pack_into("<I", payload, 0x3C, 0x80)
    payload[0x80:0x84] = b"PE\x00\x00"
    struct.pack_into("<H", payload, 0x84, machine)
    path.write_bytes(payload)


def test_wechat_must_be_x64(tmp_path: Path, monkeypatch) -> None:
    executable = tmp_path / "Weixin.exe"
    _wechat_pe(executable, 0x014C)
    monkeypatch.setattr("wechatrebot_manager.wechat_path.read_file_version", lambda path: "4.1.8.27")

    result = validate_wechat_executable(executable)

    assert not result.supported
    assert "x64" in " ".join(result.errors)


def test_supported_x64_wechat_is_accepted(tmp_path: Path, monkeypatch) -> None:
    executable = tmp_path / "Weixin.exe"
    _wechat_pe(executable, 0x8664)
    monkeypatch.setattr("wechatrebot_manager.wechat_path.read_file_version", lambda path: "4.1.8.27")

    result = validate_wechat_executable(executable)

    assert result.supported


def test_wechat_display_name_matching_filters_unrelated_apps() -> None:
    for accepted in ("微信", "微信 (64位)", "微信 4.1", "Weixin", "Tencent Weixin", "WeChat"):
        assert wechat_path._is_wechat_display_name(accepted) is True
    for rejected in (
        "",
        "企业微信",
        "WeCom",
        "微信开发者工具",
        "微信读书",
        "微信输入法",
        "WeChat ReBot",
        "微信机器人",
    ):
        assert wechat_path._is_wechat_display_name(rejected) is False


def test_expand_wechat_candidate_handles_dirs_icons_uninstall_and_version_subdirs(
    tmp_path: Path,
) -> None:
    install_dir = tmp_path / "Weixin"
    version_exe = install_dir / "4.1.8.27" / "Weixin.exe"
    assert wechat_path._expand_wechat_candidate(str(install_dir)) == [install_dir / "Weixin.exe"]
    assert wechat_path._expand_wechat_candidate(f'"{install_dir / "Weixin.exe"}",0') == [
        install_dir / "Weixin.exe",
        tmp_path / "Weixin.exe",
    ]
    assert wechat_path._expand_wechat_candidate(f'"{install_dir / "Uninstall.exe"}" /S') == [
        install_dir / "Weixin.exe"
    ]
    expanded_version = wechat_path._expand_wechat_candidate(str(version_exe))
    assert version_exe in expanded_version
    assert (install_dir / "Weixin.exe") in expanded_version


def _build_synthetic_lnk(
    *,
    local_base_unicode: str = "",
    working_dir: str = "",
) -> bytes:
    flags = 0x00000080  # IsUnicode
    body = bytearray()
    if local_base_unicode:
        flags |= 0x00000002  # HasLinkInfo
        header_size = 0x24
        vol_id = struct.pack("<IIII", 16, 3, 0, 16) + b"\x00"
        vol_offset = header_size
        ansi_base_offset = vol_offset + len(vol_id)
        ansi_base = b"\x00"
        ansi_suffix_offset = ansi_base_offset + len(ansi_base)
        ansi_suffix = b"\x00"
        uni_base_offset = ansi_suffix_offset + len(ansi_suffix)
        uni_base = local_base_unicode.encode("utf-16-le") + b"\x00\x00"
        uni_suffix_offset = uni_base_offset + len(uni_base)
        uni_suffix = b"\x00\x00"
        info_size = uni_suffix_offset + len(uni_suffix)
        link_info = (
            struct.pack(
                "<IIIIIIIII",
                info_size,
                header_size,
                0x01,
                vol_offset,
                ansi_base_offset,
                0,
                ansi_suffix_offset,
                uni_base_offset,
                uni_suffix_offset,
            )
            + vol_id
            + ansi_base
            + ansi_suffix
            + uni_base
            + uni_suffix
        )
        body.extend(link_info)
    if working_dir:
        flags |= 0x00000010  # HasWorkingDir
        body.extend(struct.pack("<H", len(working_dir)))
        body.extend(working_dir.encode("utf-16-le"))

    header = bytearray(0x4C)
    struct.pack_into("<I", header, 0, 0x4C)
    header[4:20] = wechat_path._SHLLINK_CLSID
    struct.pack_into("<I", header, 20, flags)
    return bytes(header + body)


def test_parse_windows_shortcut_reads_unicode_target_and_working_dir(tmp_path: Path) -> None:
    target_dir = tmp_path / "自定义微信目录"
    target_exe = target_dir / "Weixin.exe"
    lnk = tmp_path / "微信.lnk"
    lnk.write_bytes(
        _build_synthetic_lnk(
            local_base_unicode=str(target_exe),
            working_dir=str(target_dir),
        )
    )
    resolved = wechat_path._parse_windows_shortcut(lnk)
    assert target_exe in resolved


@pytest.mark.skipif(os.name != "nt", reason="Windows COM shortcut round-trip")
def test_parse_real_windows_shortcut_file(tmp_path: Path) -> None:
    from wechatrebot_manager import shortcuts

    target_dir = tmp_path / "WeixinDir"
    target_dir.mkdir()
    target_exe = target_dir / "Weixin.exe"
    target_exe.write_bytes(b"placeholder")
    lnk = tmp_path / "微信.lnk"
    env = os.environ.copy()
    env["TEST_LNK_PATH"] = str(lnk)
    env["TEST_LNK_TARGET"] = str(target_exe)
    env["TEST_LNK_WORKDIR"] = str(target_dir)
    script = (
        shortcuts._UNICODE_SHELL_SCRIPT
        + "\n$s = New-Object UnicodeShortcutFactory\n"
        + "$l = $s.CreateShortcut($env:TEST_LNK_PATH)\n"
        + "$l.TargetPath = $env:TEST_LNK_TARGET\n"
        + "$l.WorkingDirectory = $env:TEST_LNK_WORKDIR\n"
        + "$l.Save()\n"
    )
    completed = subprocess.run(
        [
            "powershell.exe",
            "-NoLogo",
            "-NoProfile",
            "-NonInteractive",
            "-ExecutionPolicy",
            "Bypass",
            "-Command",
            script,
        ],
        env=env,
        capture_output=True,
        check=False,
        timeout=60,
    )
    assert completed.returncode == 0, completed.stderr.decode("utf-8", errors="replace")
    resolved = wechat_path._parse_windows_shortcut(lnk)
    assert target_exe in resolved


def test_discover_wechat_combines_process_registry_shortcut_and_drives_with_dedup(
    tmp_path: Path, monkeypatch
) -> None:
    proc_exe = tmp_path / "running" / "Weixin.exe"
    drive_root = tmp_path / "drive_d"
    drive_exe = drive_root / "Tencent" / "Weixin" / "Weixin.exe"
    shortcut_exe = tmp_path / "custom_lnk" / "Weixin.exe"
    for exe in (proc_exe, drive_exe, shortcut_exe):
        exe.parent.mkdir(parents=True, exist_ok=True)
        _wechat_pe(exe, 0x8664)

    monkeypatch.setattr(wechat_path, "_running_process_candidates", lambda: [proc_exe])
    monkeypatch.setattr(wechat_path, "_registry_candidates", lambda: [proc_exe])
    monkeypatch.setattr(wechat_path, "_shortcut_candidates", lambda: [shortcut_exe])
    monkeypatch.setattr(wechat_path, "_fixed_drive_roots", lambda: (drive_root,))
    monkeypatch.setattr(wechat_path, "read_file_version", lambda _path: "4.1.8.27")
    for env_name in ("ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA"):
        monkeypatch.delenv(env_name, raising=False)

    items = discover_wechat_executables()
    found = [item.path for item in items]
    assert proc_exe.resolve() in found
    assert shortcut_exe.resolve() in found
    assert drive_exe.resolve() in found
    assert len(found) == 3
    assert all(item.supported and item.source == "auto" for item in items)


def test_discover_wechat_tolerates_collector_oserror(tmp_path: Path, monkeypatch) -> None:
    fallback_exe = tmp_path / "Weixin" / "Weixin.exe"
    fallback_exe.parent.mkdir(parents=True)
    _wechat_pe(fallback_exe, 0x8664)

    monkeypatch.setattr(
        wechat_path,
        "_running_process_candidates",
        lambda: (_ for _ in ()).throw(OSError("access denied")),
    )
    monkeypatch.setattr(wechat_path, "_registry_candidates", lambda: [])
    monkeypatch.setattr(wechat_path, "_shortcut_candidates", lambda: [])
    monkeypatch.setattr(wechat_path, "_filesystem_candidates", lambda: [fallback_exe])
    monkeypatch.setattr(wechat_path, "read_file_version", lambda _path: "4.1.8.27")

    items = discover_wechat_executables()
    assert [item.path for item in items] == [fallback_exe.resolve()]
    assert items[0].supported
