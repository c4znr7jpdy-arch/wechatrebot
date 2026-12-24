from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tomllib
from urllib.parse import urlsplit
import zipfile


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "installer" / "WeChatReBot.iss"
SHELL_EXECUTABLE_NAME = "WeChatReBotShell.exe"
_SLOT_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest().upper()


def _layer_content_id(files: list[dict[str, object]]) -> str:
    normalized = sorted(
        (
            {
                "path": str(item["path"]).casefold(),
                "sha256": str(item["sha256"]).upper(),
                "size": int(item["size"]),
            }
            for item in files
        ),
        key=lambda entry: str(entry["path"]),
    )
    canonical = json.dumps(normalized, ensure_ascii=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest().upper()


def _validate_shell_dir(shell_dir: Path, shell_id: str | None = None) -> tuple[Path, str]:
    resolved = shell_dir.expanduser().resolve()
    if not resolved.is_dir() or resolved.is_symlink():
        raise FileNotFoundError(f"运行壳目录不存在：{resolved}")
    executable = resolved / SHELL_EXECUTABLE_NAME
    if not executable.is_file() or executable.is_symlink():
        raise FileNotFoundError(f"运行壳目录缺少 {SHELL_EXECUTABLE_NAME}：{resolved}")
    with executable.open("rb") as handle:
        if handle.read(2) != b"MZ":
            raise ValueError(f"运行壳不是有效的 Windows EXE：{executable}")
    files = [
        {
            "path": path.relative_to(resolved).as_posix(),
            "sha256": _sha256(path),
            "size": path.stat().st_size,
        }
        for path in sorted(resolved.rglob("*"))
        if path.is_file() and path.relative_to(resolved).as_posix().casefold() != "layer-manifest.json"
    ]
    if not files:
        raise ValueError(f"运行壳目录为空：{resolved}")
    content_id = _layer_content_id(files)
    resolved_id = (shell_id or "").strip()
    if not resolved_id:
        layer_manifest = resolved / "layer-manifest.json"
        if layer_manifest.is_file():
            try:
                manifest = json.loads(layer_manifest.read_text(encoding="utf-8-sig"))
                if isinstance(manifest, dict) and str(manifest.get("id") or "").upper() == content_id:
                    resolved_id = str(manifest.get("shell_id") or "").strip()
            except (OSError, UnicodeError, json.JSONDecodeError):
                pass
    if not resolved_id:
        resolved_id = f"shell-{content_id[:16].lower()}"
    if ".." in resolved_id or not _SLOT_NAME_RE.fullmatch(resolved_id) or os.path.isreserved(resolved_id):
        raise ValueError(f"运行壳标识无效：{resolved_id}")
    return resolved, resolved_id


def _offline_payload_has_manager_source(payload: Path) -> bool:
    """Verify the payload contains manager source code for --onedir shell bootstrap."""
    target = "manager/src/wechatrebot_manager/__init__.py"
    try:
        with zipfile.ZipFile(payload) as archive:
            manifest = json.loads(archive.read("release-manifest.json"))
            declared = next(
                item["sha256"].upper() for item in manifest["files"]
                if item["path"] == target
            )
            digest = hashlib.sha256()
            with archive.open(target) as stream:
                for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                    digest.update(chunk)
    except (OSError, ValueError, KeyError, StopIteration, zipfile.BadZipFile) as exc:
        raise ValueError("离线载荷缺少有效的管理器源码或清单。") from exc
    return declared == digest.hexdigest().upper()


def _offline_manager_matches(payload: Path, manager: Path) -> bool:
    """Reject a valid archive whose installed manager lacks the new setup commands."""
    expected = _sha256(manager)
    try:
        with zipfile.ZipFile(payload) as archive:
            manifest = json.loads(archive.read("release-manifest.json"))
            declared = next(
                item["sha256"].upper() for item in manifest["files"]
                if item["path"] == "manager/WeChatReBot.exe"
            )
            digest = hashlib.sha256()
            with archive.open("manager/WeChatReBot.exe") as stream:
                for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                    digest.update(chunk)
    except (OSError, ValueError, KeyError, StopIteration, zipfile.BadZipFile) as exc:
        raise ValueError("离线载荷缺少有效的管理器或清单。") from exc
    return declared == expected and digest.hexdigest().upper() == expected


def _version() -> str:
    payload = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    return str(payload["project"]["version"])


def _iscc(candidate: Path | None) -> Path:
    if candidate is not None:
        resolved = candidate.expanduser().resolve()
        if resolved.is_file():
            return resolved
        raise FileNotFoundError(f"Inno Setup 编译器不存在：{resolved}")
    command = shutil.which("ISCC.exe") or shutil.which("ISCC")
    local_app_data = os.environ.get("LOCALAPPDATA")
    candidates = (
        Path(local_app_data) / "Programs" / "Inno Setup 7" / "ISCC.exe"
        if local_app_data else None,
        Path(r"C:\Program Files (x86)\Inno Setup 7\ISCC.exe"),
        Path(r"C:\Program Files\Inno Setup 7\ISCC.exe"),
        Path(command) if command else None,
    )
    for path in candidates:
        if path is not None and path.is_file():
            return path.resolve()
    raise FileNotFoundError(
        "未找到 Inno Setup 7 编译器 ISCC.exe；请安装 Inno Setup 7 后重试。"
    )


def _https_url(value: str) -> str:
    parsed = urlsplit(value.strip())
    if parsed.scheme != "https" or not parsed.netloc:
        raise ValueError("在线载荷地址必须是有效的 HTTPS URL。")
    return value.strip()


def _definition(name: str, value: str | Path) -> str:
    text = str(value)
    if any(char in text for char in ('\n', '\r', '"')):
        raise ValueError(f"{name} 包含不允许的字符。")
    return f"/D{name}={text}"


def build_update_ui(output: Path, *, root: Path = ROOT) -> Path:
    """Compile the display-only mode before freezing it into the manager."""
    output = output.resolve()
    if (root / "artifacts").resolve() not in output.parents:
        raise ValueError("更新窗口输出必须位于 artifacts 目录内。")
    output.mkdir(parents=True, exist_ok=True)
    version = str(tomllib.loads((root / "pyproject.toml").read_text("utf-8"))["project"]["version"])
    subprocess.run([
        str(_iscc(None)), _definition("AppVersion", version), "/DUpdateUI",
        f"/O{output}", str(root / "installer/WeChatReBot.iss"),
    ], cwd=root, check=True)
    executable = output / "WeChatReBot-UpdateUI.exe"
    if not executable.is_file():
        raise RuntimeError("Inno Setup 未生成自动更新窗口。")
    return executable


def command_for(args: argparse.Namespace, *, require_compiler: bool) -> tuple[list[str], dict[str, object]]:
    shell_arg = getattr(args, "shell_dir", None)
    manager_arg = getattr(args, "manager_exe", None)
    if shell_arg is not None and manager_arg is not None:
        raise ValueError("--shell-dir 与 --manager-exe 不能同时指定。")
    if shell_arg is None and manager_arg is None:
        raise ValueError("必须指定 --shell-dir 或 --manager-exe。")

    output = args.output.expanduser().resolve()
    artifacts = (ROOT / "artifacts").resolve()
    if output == artifacts or artifacts not in output.parents:
        raise ValueError("安装器输出目录必须位于当前工作树的 artifacts 目录内。")

    values: dict[str, object] = {
        "mode": "online" if args.payload_url else "offline",
        "version": _version(),
        "output": str(output),
    }
    definitions = [
        _definition("AppVersion", str(values["version"])),
    ]

    shell_dir: Path | None = None
    manager: Path | None = None
    if shell_arg is not None:
        shell_dir, resolved_shell_id = _validate_shell_dir(
            Path(shell_arg),
            getattr(args, "shell_id", None),
        )
        definitions.extend((
            _definition("ShellDir", shell_dir),
            _definition("ShellId", resolved_shell_id),
        ))
        values.update(
            bootstrap="onedir-shell",
            shell_dir=str(shell_dir),
            shell_id=resolved_shell_id,
        )
    else:
        manager = Path(manager_arg).expanduser().resolve()
        if not manager.is_file() or manager.suffix.casefold() != ".exe":
            raise FileNotFoundError(f"管理器 EXE 不存在：{manager}")
        with manager.open("rb") as handle:
            signature = handle.read(2)
        if signature != b"MZ":
            raise ValueError(f"管理器不是有效的 Windows EXE：{manager}")
        definitions.append(_definition("ManagerExe", manager))
        values.update(bootstrap="legacy-onefile", manager_exe=str(manager))

    if args.payload_url:
        digest = (args.payload_sha256 or "").strip().upper()
        if len(digest) != 64 or any(char not in "0123456789ABCDEF" for char in digest):
            raise ValueError("在线载荷必须提供64位十六进制 SHA-256。")
        url = _https_url(args.payload_url)
        definitions.extend(
            (_definition("PayloadUrl", url), _definition("PayloadSHA256", digest))
        )
        values.update(payload_url=url, payload_sha256=digest)
    else:
        if args.payload is None:
            raise ValueError("离线安装器必须提供 --payload。")
        payload = args.payload.expanduser().resolve()
        if not payload.is_file():
            raise FileNotFoundError(f"离线载荷不存在：{payload}")
        if shell_dir is not None:
            if not _offline_payload_has_manager_source(payload):
                raise ValueError("离线载荷中的管理器源码摘要校验失败。")
        else:
            assert manager is not None
            if not _offline_manager_matches(payload, manager):
                raise ValueError("离线载荷内的管理器与引导管理器不一致。")
        definitions.append(_definition("PayloadArchive", payload))
        values.update(
            payload=str(payload),
            payload_size=payload.stat().st_size,
            payload_sha256=_sha256(payload),
        )

    compiler = _iscc(args.iscc) if require_compiler else Path("ISCC.exe")
    command = [
        str(compiler),
        *definitions,
        f"/O{output}",
        str(SCRIPT),
    ]
    return command, values


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Build the standard Windows WeChat ReBot setup executable."
    )
    bootstrap = parser.add_mutually_exclusive_group(required=True)
    bootstrap.add_argument("--shell-dir", type=Path)
    bootstrap.add_argument("--manager-exe", type=Path)
    parser.add_argument("--shell-id")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--payload", type=Path)
    mode.add_argument("--payload-url")
    parser.add_argument("--payload-sha256")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--iscc", type=Path)
    parser.add_argument("--dry-run", action="store_true")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    command, result = command_for(args, require_compiler=not args.dry_run)
    if args.dry_run:
        result["command"] = command
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    output = args.output.expanduser().resolve()
    output.mkdir(parents=True, exist_ok=True)
    subprocess.run(command, cwd=ROOT, check=True)
    setup = output / f"WeChatReBot-Setup-{result['version']}.exe"
    if not setup.is_file():
        raise RuntimeError(f"Inno Setup 未生成预期文件：{setup}")
    result.update(
        setup=str(setup),
        setup_size=setup.stat().st_size,
        setup_sha256=_sha256(setup),
    )
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
