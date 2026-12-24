from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import zipfile

import pytest

from scripts import build_native_installer


def _manager(path: Path) -> Path:
    path.write_bytes(b"MZ" + b"\0" * 32)
    return path


def test_online_installer_command_contains_pinned_https_payload(tmp_path: Path) -> None:
    manager = _manager(tmp_path / "manager.exe")
    output = build_native_installer.ROOT / "artifacts" / "native-test-online"
    args = argparse.Namespace(
        manager_exe=manager,
        payload=None,
        payload_url="https://example.invalid/payload.wrb",
        payload_sha256="A" * 64,
        output=output,
        iscc=None,
    )

    command, result = build_native_installer.command_for(args, require_compiler=False)

    assert result["mode"] == "online"
    assert "/DPayloadSHA256=" + "A" * 64 in command
    assert "/DPayloadUrl=https://example.invalid/payload.wrb" in command


def test_offline_installer_records_payload_digest(tmp_path: Path) -> None:
    manager = _manager(tmp_path / "manager.exe")
    payload = tmp_path / "payload.wrb"
    with zipfile.ZipFile(payload, "w") as archive:
        archive.writestr("manager/WeChatReBot.exe", manager.read_bytes())
        archive.writestr(
            "release-manifest.json",
            json.dumps({"files": [{
                "path": "manager/WeChatReBot.exe",
                "sha256": hashlib.sha256(manager.read_bytes()).hexdigest(),
            }]}),
        )
    output = build_native_installer.ROOT / "artifacts" / "native-test-offline"
    args = argparse.Namespace(
        manager_exe=manager,
        payload=payload,
        payload_url=None,
        payload_sha256=None,
        output=output,
        iscc=None,
    )

    command, result = build_native_installer.command_for(args, require_compiler=False)

    assert result["mode"] == "offline"
    assert result["payload_size"] == payload.stat().st_size
    assert any(item.startswith("/DPayloadArchive=") for item in command)


def test_offline_installer_rejects_stale_embedded_manager(tmp_path: Path) -> None:
    manager = _manager(tmp_path / "manager.exe")
    payload = tmp_path / "payload.wrb"
    with zipfile.ZipFile(payload, "w") as archive:
        archive.writestr("manager/WeChatReBot.exe", b"MZold")
        archive.writestr(
            "release-manifest.json",
            json.dumps({"files": [{
                "path": "manager/WeChatReBot.exe",
                "sha256": hashlib.sha256(b"MZold").hexdigest(),
            }]}),
        )
    args = argparse.Namespace(
        manager_exe=manager,
        payload=payload,
        payload_url=None,
        payload_sha256=None,
        output=build_native_installer.ROOT / "artifacts" / "native-stale-test",
        iscc=None,
    )
    with pytest.raises(ValueError, match="不一致"):
        build_native_installer.command_for(args, require_compiler=False)


def test_online_installer_rejects_unpinned_or_non_https_payload(tmp_path: Path) -> None:
    manager = _manager(tmp_path / "manager.exe")
    output = build_native_installer.ROOT / "artifacts" / "native-test-invalid"
    args = argparse.Namespace(
        manager_exe=manager,
        payload=None,
        payload_url="http://example.invalid/payload.wrb",
        payload_sha256="bad",
        output=output,
        iscc=None,
    )

    with pytest.raises(ValueError):
        build_native_installer.command_for(args, require_compiler=False)


def test_installer_update_link_points_at_github_releases() -> None:
    script = (Path(__file__).parents[1] / "installer" / "WeChatReBot.iss").read_text(encoding="utf-8")
    assert "AppUpdatesURL=https://github.com/c4znr7jpdy-arch/wechatrebot/releases" in script
    assert "wechatrebot-updates" not in script


def _shell_dir(path: Path) -> Path:
    (path / "_internal").mkdir(parents=True, exist_ok=True)
    (path / "WeChatReBotShell.exe").write_bytes(b"MZ" + b"\0" * 32)
    (path / "_internal" / "python313.dll").write_bytes(b"dll-bytes")
    return path


def test_onedir_shell_online_installer_emits_shell_defines(tmp_path: Path) -> None:
    shell = _shell_dir(tmp_path / "WeChatReBotShell")
    output = build_native_installer.ROOT / "artifacts" / "native-test-shell-online"
    args = argparse.Namespace(
        shell_dir=shell,
        shell_id=None,
        manager_exe=None,
        payload=None,
        payload_url="https://example.invalid/payload.wrb",
        payload_sha256="B" * 64,
        output=output,
        iscc=None,
    )

    command, result = build_native_installer.command_for(args, require_compiler=False)

    assert result["mode"] == "online"
    assert result["bootstrap"] == "onedir-shell"
    assert str(result["shell_id"]).startswith("shell-")
    assert f"/DShellDir={shell.resolve()}" in command
    assert f"/DShellId={result['shell_id']}" in command
    assert not any(item.startswith("/DManagerExe=") for item in command)


def test_onedir_shell_offline_installer_verifies_manager_source(tmp_path: Path) -> None:
    shell = _shell_dir(tmp_path / "WeChatReBotShell")
    payload = tmp_path / "payload.wrb"
    init_bytes = b'__version__ = "1.0.54"\n'
    with zipfile.ZipFile(payload, "w") as archive:
        archive.writestr("manager/src/wechatrebot_manager/__init__.py", init_bytes)
        archive.writestr(
            "release-manifest.json",
            json.dumps({"files": [{
                "path": "manager/src/wechatrebot_manager/__init__.py",
                "sha256": hashlib.sha256(init_bytes).hexdigest(),
            }]}),
        )
    args = argparse.Namespace(
        shell_dir=shell,
        shell_id="shell-custom1234",
        manager_exe=None,
        payload=payload,
        payload_url=None,
        payload_sha256=None,
        output=build_native_installer.ROOT / "artifacts" / "native-test-shell-offline",
        iscc=None,
    )

    command, result = build_native_installer.command_for(args, require_compiler=False)

    assert result["mode"] == "offline"
    assert result["bootstrap"] == "onedir-shell"
    assert result["shell_id"] == "shell-custom1234"
    assert "/DShellId=shell-custom1234" in command
    assert any(item.startswith("/DPayloadArchive=") for item in command)


def test_onedir_shell_installer_rejects_missing_shell_executable(tmp_path: Path) -> None:
    empty = tmp_path / "broken-shell"
    empty.mkdir()
    args = argparse.Namespace(
        shell_dir=empty,
        shell_id=None,
        manager_exe=None,
        payload=None,
        payload_url="https://example.invalid/payload.wrb",
        payload_sha256="C" * 64,
        output=build_native_installer.ROOT / "artifacts" / "native-test-shell-broken",
        iscc=None,
    )
    with pytest.raises(FileNotFoundError, match="WeChatReBotShell.exe"):
        build_native_installer.command_for(args, require_compiler=False)
