from __future__ import annotations

import argparse
import ast
import hashlib
import json
import os
from pathlib import Path
import platform
import re
import subprocess
import sys

_STDLIB_MODULE_NAMES = frozenset(sys.stdlib_module_names)


_IGNORED_IMPORT_ROOTS = frozenset({
    "__future__",
    "Microsoft",
    "System",
    "astrbot",
    "pip",
    "pytest",
    "setuptools",
    "wechatrebot_manager",
})
_UNIX_STDLIB_ROOTS = frozenset({
    "curses",
    "fcntl",
    "grp",
    "posix",
    "pty",
    "pwd",
    "readline",
    "resource",
    "syslog",
    "termios",
    "tty",
})
_SHELL_THIRD_PARTY_ROOTS = frozenset({
    "bottle",
    "cffi",
    "clr",
    "clr_loader",
    "cryptography",
    "packaging",
    "proxy_tools",
    "pycparser",
    "pythonnet",
    "typing_extensions",
    "tzdata",
    "webview",
})
_REQUIRED_SHELL_HIDDEN_IMPORTS = (
    "concurrent.futures",
    "cryptography.exceptions",
    "cryptography.hazmat.primitives.asymmetric.ed25519",
    "cryptography.hazmat.primitives.serialization",
    "ctypes.util",
    "ctypes.wintypes",
    "email.utils",
    "html.parser",
    "http.client",
    "http.server",
    "importlib.metadata",
    "importlib.resources",
    "logging.handlers",
    "packaging.version",
    "shlex",
    "sqlite3",
    "ssl",
    "tkinter",
    "tkinter.filedialog",
    "tkinter.messagebox",
    "tkinter.scrolledtext",
    "tkinter.ttk",
    "tomllib",
    "tzdata",
    "tzdata.zoneinfo",
    "urllib.error",
    "urllib.parse",
    "urllib.request",
    "webview.platforms.edgechromium",
    "webview.platforms.winforms",
    "winreg",
    "winsound",
    "xml.etree.ElementTree",
    "zoneinfo",
)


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


def collect_shell_hidden_imports(commercial_root: Path) -> tuple[str, ...]:
    """Collect third-party and stdlib modules imported by wechatrebot_manager via AST."""
    package_root = commercial_root / "src" / "wechatrebot_manager"
    discovered: set[str] = set(_REQUIRED_SHELL_HIDDEN_IMPORTS)
    if package_root.is_dir():
        for path in sorted(package_root.rglob("*.py")):
            tree = ast.parse(path.read_bytes(), filename=str(path))
            for node in ast.walk(tree):
                names: list[str] = []
                if isinstance(node, ast.Import):
                    names.extend(alias.name for alias in node.names)
                elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                    names.append(node.module)
                for name in names:
                    root_pkg = name.split(".", 1)[0]
                    if root_pkg in _IGNORED_IMPORT_ROOTS or root_pkg in _UNIX_STDLIB_ROOTS:
                        continue
                    if root_pkg in _STDLIB_MODULE_NAMES or root_pkg in _SHELL_THIRD_PARTY_ROOTS:
                        discovered.add(root_pkg)
                        if "." in name:
                            discovered.add(name)
    return tuple(sorted(discovered))


def _normalized_version_info_bytes(path: Path) -> bytes:
    """Keep static branding in shell hash while ignoring routine release version bumps."""
    text = path.read_text(encoding="utf-8")
    text = re.sub(r"((?:filevers|prodvers)\s*=\s*)\([^)]+\)", r"\1(0, 0, 0, 0)", text)
    text = re.sub(
        r"(StringStruct\(u'(?:FileVersion|ProductVersion)',\s*u')[^']*(')",
        r"\g<1>0.0.0\2",
        text,
    )
    return text.encode("utf-8")


def compute_shell_inputs_hash(commercial_root: Path) -> str:
    """Hash all build inputs that invalidate the fixed WeChatReBotShell binary."""
    hasher = hashlib.sha256()
    hasher.update(b"3.13-win-amd64\n")
    input_files = (
        commercial_root / "release" / "build-requirements.lock",
        commercial_root / "scripts" / "shell_entry.py",
        commercial_root / "src" / "wechatrebot_manager" / "app_webui" / "assets" / "app-icon.ico",
    )
    for path in input_files:
        hasher.update(path.relative_to(commercial_root).as_posix().encode("utf-8"))
        hasher.update(b"\0")
        hasher.update(path.read_bytes())
        hasher.update(b"\0")
    version_info = commercial_root / "release" / "windows-version-info.txt"
    hasher.update(b"release/windows-version-info.txt\0")
    hasher.update(_normalized_version_info_bytes(version_info))
    hasher.update(b"\0")
    hidden_json = json.dumps(collect_shell_hidden_imports(commercial_root), ensure_ascii=True)
    hasher.update(hidden_json.encode("utf-8"))
    return hasher.hexdigest().upper()


def _build_update_ui(output: Path, root: Path) -> Path:
    # Both direct script execution and test/package imports are supported.
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    try:
        from build_native_installer import build_update_ui
        return build_update_ui(output, root=root)
    finally:
        sys.path.pop(0)


def _run(argv: list[str], *, cwd: Path, timeout: int | None = None) -> None:
    subprocess.run(argv, cwd=cwd, check=True, timeout=timeout)


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest().upper()


def _build_legacy(args, *, build_python: Path, commercial_root: Path, output: Path) -> int:
    dist = output / "dist"
    update_ui = _build_update_ui(output / "native-update-ui", commercial_root)
    _run(
        [
            str(build_python),
            "-m",
            "PyInstaller",
            "--noconfirm",
            "--onefile",
            "--windowed",
            "--name",
            "WeChatReBot",
            "--icon",
            str(commercial_root / "src" / "wechatrebot_manager" / "app_webui" / "assets" / "app-icon.ico"),
            "--distpath",
            str(dist),
            "--workpath",
            str(output / "work"),
            "--specpath",
            str(output / "spec"),
            "--paths",
            str(commercial_root / "src"),
            "--add-data",
            f"{update_ui}{os.pathsep}wechatrebot_manager",
            "--add-data",
            f"{commercial_root / 'src' / 'wechatrebot_manager' / 'plugin_webui'}{os.pathsep}wechatrebot_manager/plugin_webui",
            "--add-data",
            f"{commercial_root / 'src' / 'wechatrebot_manager' / 'app_webui'}{os.pathsep}wechatrebot_manager/app_webui",
            "--add-data",
            f"{commercial_root / 'src' / 'wechatrebot_manager' / 'update-channel.json'}{os.pathsep}wechatrebot_manager",
            "--add-data",
            f"{commercial_root / 'src' / 'wechatrebot_manager' / 'licensing-channel.json'}{os.pathsep}wechatrebot_manager",
            "--add-data",
            f"{commercial_root / 'src' / 'wechatrebot_manager' / 'licensing-contact.json'}{os.pathsep}wechatrebot_manager",
            "--add-data",
            f"{commercial_root / 'src' / 'wechatrebot_manager' / 'error-codes.zh-CN.json'}{os.pathsep}wechatrebot_manager",
            "--collect-all",
            "webview",
            "--collect-all",
            "tzdata",
            "--hidden-import",
            "webview.platforms.edgechromium",
            "--version-file",
            str(commercial_root / "release" / "windows-version-info.txt"),
            str(commercial_root / "scripts" / "manager_entry.py"),
        ],
        cwd=commercial_root,
    )
    executable = dist / "WeChatReBot.exe"
    if not executable.is_file():
        raise RuntimeError("PyInstaller did not produce WeChatReBot.exe")
    self_test = output / "manager-self-test.json"
    _run(
        [str(executable), "self-test", "--output", str(self_test)],
        cwd=output,
        timeout=60,
    )
    result = json.loads(self_test.read_text(encoding="utf-8"))
    if (
        not result.get("ok") or not result.get("frozen")
        or result.get("architecture") != 64 or not result.get("timezone_data")
        or not result.get("native_update_ui")
    ):
        raise RuntimeError(f"frozen manager self-test failed: {result}")
    manifest = {
        "schema_version": 1,
        "manager_version": result["manager_version"],
        "filename": executable.name,
        "size": executable.stat().st_size,
        "sha256": _sha256(executable),
        "signed": False,
        "self_test": result,
    }
    (output / "manager-build-manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    print(json.dumps(manifest, ensure_ascii=False, indent=2))
    return 0


def _build_shell(*, build_python: Path, commercial_root: Path, output: Path) -> int:
    dist = output / "dist"
    hidden_imports = collect_shell_hidden_imports(commercial_root)
    pyinstaller_args = [
        str(build_python),
        "-m",
        "PyInstaller",
        "--noconfirm",
        "--onedir",
        "--windowed",
        "--name",
        "WeChatReBotShell",
        "--icon",
        str(commercial_root / "src" / "wechatrebot_manager" / "app_webui" / "assets" / "app-icon.ico"),
        "--distpath",
        str(dist),
        "--workpath",
        str(output / "work"),
        "--specpath",
        str(output / "spec"),
        "--exclude-module",
        "wechatrebot_manager",
        "--collect-all",
        "webview",
        "--collect-all",
        "tzdata",
        "--collect-all",
        "cryptography",
        "--collect-all",
        "packaging",
    ]
    for module in hidden_imports:
        pyinstaller_args.extend(["--hidden-import", module])
    pyinstaller_args.extend([
        "--version-file",
        str(commercial_root / "release" / "windows-version-info.txt"),
        str(commercial_root / "scripts" / "shell_entry.py"),
    ])
    _run(pyinstaller_args, cwd=commercial_root)

    shell_dir = dist / "WeChatReBotShell"
    executable = shell_dir / "WeChatReBotShell.exe"
    if not shell_dir.is_dir() or not executable.is_file():
        raise RuntimeError("PyInstaller did not produce dist/WeChatReBotShell/WeChatReBotShell.exe")
    self_test = output / "shell-self-test.json"
    _run(
        [str(executable), "self-test", "--output", str(self_test)],
        cwd=output,
        timeout=60,
    )
    result = json.loads(self_test.read_text(encoding="utf-8"))
    if (
        not result.get("ok")
        or not result.get("frozen")
        or result.get("architecture") != 64
        or not result.get("timezone_data")
        or not result.get("webview2_backend")
        or not result.get("cryptography")
        or not result.get("packaging")
        or not result.get("no_embedded_manager")
    ):
        raise RuntimeError(f"frozen shell self-test failed: {result}")
    files = [
        {
            "path": path.relative_to(shell_dir).as_posix(),
            "sha256": _sha256(path),
            "size": path.stat().st_size,
        }
        for path in sorted(shell_dir.rglob("*"))
        if path.is_file()
    ]
    content_id = _layer_content_id(files)
    shell_id = f"shell-{content_id[:16].lower()}"
    manifest = {
        "schema_version": 1,
        "mode": "shell",
        "id": content_id,
        "shell_id": shell_id,
        "inputs_sha256": compute_shell_inputs_hash(commercial_root),
        "executable": executable.name,
        "shell_dir": str(shell_dir),
        "file_count": len(files),
        "uncompressed_size": sum(int(item["size"]) for item in files),
        "files": files,
        "self_test": result,
    }
    (output / "shell-build-manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    print(json.dumps(manifest, ensure_ascii=False, indent=2))
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Build the frozen Windows manager.")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--mode", choices=("legacy", "shell"), default="legacy")
    parser.add_argument("--host-python", type=Path, default=Path(sys.executable))
    parser.add_argument(
        "--build-python", type=Path,
        help="reuse an existing Python 3.13 x64 build environment instead of reinstalling tools",
    )
    args = parser.parse_args(argv)

    commercial_root = Path(__file__).resolve().parents[1]
    artifacts_root = (commercial_root / "artifacts").resolve()
    output = args.output.expanduser().resolve()
    if output == artifacts_root or artifacts_root not in output.parents:
        parser.error("output must stay inside the commercial artifacts directory")
    if output.exists() and any(output.iterdir()):
        parser.error(f"output must not already contain files: {output}")
    output.mkdir(parents=True, exist_ok=True)

    host_python = args.host_python.expanduser().resolve()
    if sys.version_info[:2] != (3, 13) or platform.architecture()[0] != "64bit":
        parser.error("build_manager.py itself must run under Python 3.13 x64")
    _run(
        [
            str(host_python),
            "-c",
            "import platform,sys;"
            "assert sys.version_info[:2] == (3,13);"
            "assert platform.architecture()[0] == '64bit'",
        ],
        cwd=commercial_root,
    )

    if args.build_python is not None:
        build_python = args.build_python.expanduser().resolve()
        if not build_python.is_file():
            parser.error(f"build Python does not exist: {build_python}")
        _run(
            [
                str(build_python), "-c",
                "import platform,sys,PyInstaller;"
                "assert sys.version_info[:2] == (3,13);"
                "assert platform.architecture()[0] == '64bit';"
                "assert PyInstaller.__version__ == '6.22.2'",
            ],
            cwd=commercial_root,
        )
    else:
        build_venv = output / "build-venv"
        _run([str(host_python), "-m", "venv", str(build_venv)], cwd=commercial_root)
        build_python = build_venv / "Scripts" / "python.exe"
        requirements = commercial_root / "release" / "build-requirements.lock"
        _run(
            [
                str(build_python),
                "-m",
                "pip",
                "install",
                "--disable-pip-version-check",
                "--requirement",
                str(requirements),
            ],
            cwd=commercial_root,
        )

    if args.mode == "shell":
        return _build_shell(
            build_python=build_python,
            commercial_root=commercial_root,
            output=output,
        )
    return _build_legacy(
        args,
        build_python=build_python,
        commercial_root=commercial_root,
        output=output,
    )


if __name__ == "__main__":
    raise SystemExit(main())
