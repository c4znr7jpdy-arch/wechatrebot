"""Build content-addressed layered A/B releases with optional fixed-shell reuse."""
from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
import shutil
import subprocess
import sys
import zipfile

from packaging.version import Version

import build_application_release as app_release
import build_distribution
import build_manager
import build_staging
import build_update_release
import publish_full_update as full
from wechatrebot_manager.ab_layers import (
    LAYER_MANIFEST_FILE,
    LAYER_NAMES,
    classify_application_path,
    layer_content_id,
)
from wechatrebot_manager.json_io import write_json_atomic
from wechatrebot_manager.payload import PAYLOAD_MANIFEST, sha256_file, verify_payload
from wechatrebot_manager.runtime_manifest import ENGINE_PATH, ENVIRONMENT_MANIFEST
from wechatrebot_manager.updates import PRODUCT_ID, manifest_package_releases, parse_update_manifest
from wechatrebot_manager.version_slots import SHELL_EXECUTABLE_NAME


def _select_build_python(root: Path) -> Path | None:
    try:
        from build_local_package import select_build_python

        return select_build_python(root)
    except Exception:
        return None


def _is_valid_package_dict(package: object) -> bool:
    return (
        isinstance(package, dict)
        and isinstance(package.get("url"), str)
        and bool(package["url"].strip())
        and type(package.get("size")) is int
        and int(package["size"]) > 0
        and isinstance(package.get("sha256"), str)
        and len(str(package["sha256"])) == 64
    )


def _write_layer_zip(
    source_root: Path,
    files: list[dict[str, object]],
    archive_path: Path,
    *,
    layer_name: str,
    layer_id: str,
    extra_manifest_fields: dict[str, object] | None = None,
) -> int:
    archive_path.parent.mkdir(parents=True, exist_ok=True)
    layer_manifest: dict[str, object] = {
        "schema_version": 1,
        "layer": layer_name,
        "id": layer_id,
        "files": files,
    }
    if extra_manifest_fields:
        layer_manifest.update(extra_manifest_fields)
    manifest_bytes = (
        json.dumps(layer_manifest, ensure_ascii=False, indent=2) + "\n"
    ).encode("utf-8")
    total_uncompressed = len(manifest_bytes)
    with zipfile.ZipFile(
        archive_path,
        "x",
        compression=zipfile.ZIP_DEFLATED,
        compresslevel=6,
        allowZip64=True,
    ) as bundle:
        bundle.writestr(LAYER_MANIFEST_FILE, manifest_bytes)
        for entry in files:
            rel_posix = str(entry["path"])
            src = source_root / Path(rel_posix)
            bundle.write(src, rel_posix)
            total_uncompressed += int(entry["size"])
    return total_uncompressed


def build_shell_layer(
    root: Path,
    output: Path,
    *,
    prefix: str,
    previous_shell: dict[str, object] | None = None,
    shell_build: Path | None = None,
    refresh_shell: bool = False,
) -> tuple[dict[str, object], list[Path]]:
    """Build or reuse the fixed --onedir WeChatReBotShell package."""
    inputs_sha = build_manager.compute_shell_inputs_hash(root)
    explicit_build = shell_build.expanduser().resolve() if shell_build is not None else None

    if (
        explicit_build is None
        and not refresh_shell
        and isinstance(previous_shell, dict)
        and str(previous_shell.get("inputs_sha256") or "").upper() == inputs_sha
        and isinstance(previous_shell.get("shell_id"), str)
        and isinstance(previous_shell.get("id"), str)
        and _is_valid_package_dict(previous_shell.get("package"))
    ):
        return dict(previous_shell), []

    if explicit_build is None:
        shell_build_dir = output / "shell-build"
        command = [
            sys.executable,
            str(root / "scripts" / "build_manager.py"),
            "--mode",
            "shell",
            "--output",
            str(shell_build_dir),
            "--host-python",
            sys.executable,
        ]
        cached_python = _select_build_python(root)
        if cached_python is not None:
            command.extend(["--build-python", str(cached_python)])
        subprocess.run(command, cwd=root, check=True)
    else:
        shell_build_dir = explicit_build

    manifest_path = shell_build_dir / "shell-build-manifest.json"
    if not manifest_path.is_file():
        raise ValueError(f"运行壳构建缺少清单：{manifest_path}")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8-sig"))
    shell_dir = Path(str(manifest.get("shell_dir") or shell_build_dir / "dist" / "WeChatReBotShell")).resolve()
    if not (shell_dir / SHELL_EXECUTABLE_NAME).is_file():
        raise ValueError(f"运行壳目录缺少 {SHELL_EXECUTABLE_NAME}：{shell_dir}")

    files = [
        {
            "path": path.relative_to(shell_dir).as_posix(),
            "sha256": sha256_file(path),
            "size": path.stat().st_size,
        }
        for path in sorted(shell_dir.rglob("*"))
        if path.is_file()
    ]
    content_id = layer_content_id(files)
    shell_id = str(manifest.get("shell_id") or f"shell-{content_id[:16].lower()}")
    if str(manifest.get("id") or content_id).upper() != content_id:
        raise ValueError("运行壳清单内容指纹与磁盘文件不一致")

    archive = output / "layers" / f"wechatrebot-{shell_id}.zip"
    uncompressed = _write_layer_zip(
        shell_dir,
        files,
        archive,
        layer_name="shell",
        layer_id=content_id,
        extra_manifest_fields={"shell_id": shell_id},
    )
    shell_entry: dict[str, object] = {
        "shell_id": shell_id,
        "id": content_id,
        "inputs_sha256": str(manifest.get("inputs_sha256") or inputs_sha).upper(),
        "package": {
            "url": f"{prefix.rstrip('/')}/{archive.name}",
            "format": "zip",
            "size": archive.stat().st_size,
            "sha256": sha256_file(archive),
            "uncompressed_size": uncompressed,
        },
    }
    return shell_entry, [archive]


def resolve_shell_directory(
    root: Path,
    output: Path,
    *,
    shell_entry: dict[str, object] | None = None,
    shell_build: Path | None = None,
) -> tuple[Path, str]:
    """Return a validated local --onedir WeChatReBotShell directory and shell_id."""
    expected_id = str((shell_entry or {}).get("id") or "").upper()
    expected_shell_id = str((shell_entry or {}).get("shell_id") or "").strip()

    candidates: list[Path] = []
    if shell_build is not None:
        candidates.append(shell_build.expanduser().resolve())
    candidates.append(output / "shell-build")
    if expected_shell_id:
        candidates.append(root / "artifacts" / "layered-release" / "shells" / expected_shell_id)

    for candidate in candidates:
        manifest_path = candidate / "shell-build-manifest.json"
        if manifest_path.is_file():
            try:
                manifest = json.loads(manifest_path.read_text(encoding="utf-8-sig"))
                shell_dir = Path(str(manifest.get("shell_dir") or candidate / "dist" / "WeChatReBotShell")).resolve()
                if (shell_dir / SHELL_EXECUTABLE_NAME).is_file():
                    cid = str(manifest.get("id") or "").upper()
                    sid = str(manifest.get("shell_id") or expected_shell_id)
                    if not expected_id or cid == expected_id:
                        return shell_dir, sid
            except (OSError, UnicodeError, json.JSONDecodeError):
                pass
        elif (candidate / SHELL_EXECUTABLE_NAME).is_file():
            layer_manifest = candidate / LAYER_MANIFEST_FILE
            if layer_manifest.is_file():
                try:
                    manifest = json.loads(layer_manifest.read_text(encoding="utf-8-sig"))
                    cid = str(manifest.get("id") or "").upper()
                    sid = str(manifest.get("shell_id") or expected_shell_id or candidate.name)
                    if not expected_id or cid == expected_id:
                        return candidate.resolve(), sid
                except (OSError, UnicodeError, json.JSONDecodeError):
                    pass

    build_dir = output / "installer-shell-build"
    command = [
        sys.executable,
        str(root / "scripts" / "build_manager.py"),
        "--mode",
        "shell",
        "--output",
        str(build_dir),
        "--host-python",
        sys.executable,
    ]
    cached_python = _select_build_python(root)
    if cached_python is not None:
        command.extend(["--build-python", str(cached_python)])
    subprocess.run(command, cwd=root, check=True)
    manifest = json.loads((build_dir / "shell-build-manifest.json").read_text(encoding="utf-8-sig"))
    shell_dir = Path(str(manifest.get("shell_dir") or build_dir / "dist" / "WeChatReBotShell")).resolve()
    sid = str(manifest.get("shell_id") or expected_shell_id)
    return shell_dir, sid


def build_application_layers(
    staging: Path,
    output: Path,
    *,
    version: str,
    prefix: str,
    previous_layers: dict[str, object] | None = None,
) -> tuple[dict[str, dict[str, object]], list[Path]]:
    """Package staged files into code/assets/native zips, reusing unchanged assets/native."""
    grouped: dict[str, list[dict[str, object]]] = {name: [] for name in LAYER_NAMES}
    for path in sorted(staging.rglob("*")):
        if not path.is_file():
            continue
        rel_posix = path.relative_to(staging).as_posix()
        size = path.stat().st_size
        layer = classify_application_path(rel_posix, size=size)
        if layer is None:
            continue
        grouped[layer].append({
            "path": rel_posix,
            "sha256": sha256_file(path),
            "size": size,
        })

    if not grouped["code"]:
        raise ValueError("分层打包失败：staging 缺少 code 层文件")

    layers_manifest: dict[str, dict[str, object]] = {}
    new_assets: list[Path] = []
    for name in LAYER_NAMES:
        entries = sorted(grouped[name], key=lambda item: str(item["path"]).casefold())
        if not entries:
            continue
        layer_id = layer_content_id(entries)
        reusable = (
            name in {"assets", "native"}
            and isinstance(previous_layers, dict)
            and isinstance(previous_layers.get(name), dict)
            and str(previous_layers[name].get("id") or "").upper() == layer_id
            and _is_valid_package_dict(previous_layers[name].get("package"))
        )
        if reusable:
            prev_entry = dict(previous_layers[name])
            prev_entry["file_count"] = int(prev_entry.get("file_count") or len(entries))
            layers_manifest[name] = prev_entry
            continue

        archive = output / "layers" / f"wechatrebot-{version}-{name}-{layer_id[:12].lower()}.zip"
        uncompressed = _write_layer_zip(
            staging,
            entries,
            archive,
            layer_name=name,
            layer_id=layer_id,
        )
        layers_manifest[name] = {
            "id": layer_id,
            "file_count": len(entries),
            "package": {
                "url": f"{prefix.rstrip('/')}/{archive.name}",
                "format": "zip",
                "size": archive.stat().st_size,
                "sha256": sha256_file(archive),
                "uncompressed_size": uncompressed,
            },
        }
        new_assets.append(archive)
    return layers_manifest, new_assets


def _read_previous_layered_state(args, *, root: Path) -> dict[str, object] | None:
    state_arg = getattr(args, "layered_state", None)
    state_path = (
        state_arg.expanduser().resolve()
        if state_arg is not None
        else root / "artifacts" / "layered-release" / "latest.json"
    )
    if state_arg is not None and not state_path.is_file():
        raise ValueError(f"指定的分层状态文件不存在：{state_path}")
    if not state_path.is_file():
        return None
    payload = json.loads(state_path.read_text(encoding="utf-8-sig"))
    if not isinstance(payload, dict) or payload.get("schema_version") != 1:
        return None
    return payload


def _resolve_environment(args, *, root: Path, output: Path, channel, prefix: str):
    private = build_update_release._signing_key(args.private_key)
    previous_path = args.environment_manifest or root / "artifacts/runtime-environment/latest.json"
    previous = app_release.read_environment(previous_path, channel) if previous_path.is_file() else None
    assets: list[Path] = []
    runtime_root = args.runtime_root
    if args.refresh_environment:
        runtime_root = output / "runtime-build"
        command = [sys.executable, str(root / "scripts/build_runtime.py"), "--output", str(runtime_root)]
        if args.wheelhouse:
            command.extend(["--wheelhouse", str(args.wheelhouse)])
        if args.offline:
            command.append("--offline")
        subprocess.run(command, check=True, cwd=root)
    if runtime_root:
        runtime_root = runtime_root.expanduser().resolve()
        metadata = app_release._runtime_metadata(root, runtime_root)
        abi = "cp" + "".join(metadata["python"]["version"].split(".")[:2])
        environment, env_assets = app_release.build_environment(
            runtime_root,
            output / "environment",
            channel=channel,
            private_key=private,
            prefix=prefix,
            python_abi=abi,
            metadata=metadata,
            previous=previous,
        )
        assets.extend(env_assets)
    else:
        if previous is None:
            raise ValueError("首次拆分请指定已验证的 runtime-root；日常更新复用 runtime-environment.json。")
        environment = app_release.read_environment(previous_path, channel, root)
    environment_path = output / "runtime-environment.json"
    write_json_atomic(environment_path, environment.manifest)
    assets.append(environment_path)
    return private, environment, environment_path, assets


def build_layered_application(
    args,
    *,
    root: Path,
    output: Path,
    version: str,
    channel,
    prefix: str,
    live_version: str,
    dual_protocol: bool = False,
) -> tuple[full.BuiltFullUpdate, list[Path]]:
    """Build a pure layered A/B release or a dual-protocol migration release."""
    output.mkdir(parents=True, exist_ok=True)
    private, environment, environment_path, assets = _resolve_environment(
        args, root=root, output=output, channel=channel, prefix=prefix
    )
    previous_state = _read_previous_layered_state(args, root=root)
    shell_entry, shell_assets = build_shell_layer(
        root,
        output,
        prefix=prefix,
        previous_shell=(previous_state or {}).get("shell"),
        shell_build=getattr(args, "shell_build", None),
        refresh_shell=bool(getattr(args, "refresh_shell", False)),
    )
    assets.extend(shell_assets)

    staging = output / "staging"
    manager_exe: Path | None = None
    staging_cmd = [
        "--source-root",
        str(args.source_root),
        "--output",
        str(staging),
    ]
    if dual_protocol:
        manager_exe = app_release._manager_executable(
            root, output, version, getattr(args, "manager_build", None)
        )
        staging_cmd.extend(["--manager-exe", str(manager_exe)])

    build_staging.main(staging_cmd)
    app_release.build_engine(
        root,
        staging / ENGINE_PATH,
        environment,
        wheelhouse=args.wheelhouse,
        offline=args.offline,
    )
    (staging / ENVIRONMENT_MANIFEST).parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(environment_path, staging / ENVIRONMENT_MANIFEST)
    manifest = json.loads((staging / PAYLOAD_MANIFEST).read_text(encoding="utf-8"))
    manifest["application_package"] = 1
    manifest["release_version"] = version
    if args.build is not None:
        manifest["release_build"] = args.build
    manifest["files"] = [
        {"path": path.relative_to(staging).as_posix(), "sha256": sha256_file(path)}
        for path in sorted(staging.rglob("*"))
        if path.is_file() and path != staging / PAYLOAD_MANIFEST
    ]
    write_json_atomic(staging / PAYLOAD_MANIFEST, manifest)
    verify_payload(staging)
    from release_guard import scan_release

    findings = scan_release(staging)
    if findings:
        raise ValueError(f"应用发布检查失败：{findings[:5]}")

    layers_manifest, layer_assets = build_application_layers(
        staging,
        output,
        version=version,
        prefix=prefix,
        previous_layers=(previous_state or {}).get("layers"),
    )
    assets.extend(layer_assets)

    ab_release_dict: dict[str, object] = {
        "protocol": 1,
        "shell": shell_entry,
        "layers": layers_manifest,
        "runtime_environment_id": environment.identity,
    }
    runtime_env_ref = {
        "url": f"{prefix}/{environment_path.name}",
        "size": environment_path.stat().st_size,
        "sha256": sha256_file(environment_path),
    }

    update = output / "update"
    if dual_protocol:
        assert manager_exe is not None
        cmd = [
            "--payload",
            str(staging),
            "--output",
            str(update),
            "--private-key",
            str(args.private_key),
            "--package-url",
            f"{prefix}/wechatrebot-{version}-update.zip",
            "--title",
            args.title,
            "--minimum-supported-version",
            args.minimum_supported_version,
        ]
        if args.build is not None:
            cmd.extend(["--build", str(args.build)])
        if args.mandatory:
            cmd.append("--mandatory")
        for note in args.note:
            cmd.extend(["--note", note])
        build_update_release.main(cmd)
        stable = json.loads((update / "stable.json").read_text(encoding="utf-8"))
        stable["environment_size"] = sum(package.size for package in environment.packages)
        stable["runtime_environment"] = runtime_env_ref
        stable["ab_release"] = ab_release_dict
        stable.pop("signature", None)
        build_update_release._sign_manifest(stable, private)
        write_json_atomic(update / "stable.json", stable)
        release = full._release_from_output(
            update, version=version, channel=channel, previous_version=live_version
        )
        customer_root = output / "customer"
        customer_root.mkdir(parents=True, exist_ok=True)
        build_distribution._write_payload_archive(staging, customer_root / "payload.wrb")
        installer_prefix = (getattr(args, "installer_asset_prefix", None) or prefix).rstrip("/")
        installer_shell_dir, installer_shell_id = resolve_shell_directory(
            root,
            output,
            shell_entry=shell_entry,
            shell_build=getattr(args, "shell_build", None),
        )
        customer = full._native_customer_package_from_output(
            customer_root,
            version=version,
            asset_prefix=installer_prefix,
            manager_exe=manager_exe,
            shell_dir=installer_shell_dir,
            shell_id=installer_shell_id,
            output_root=output,
            build_installer=True,
        )
        assets.extend([
            release.archive_path,
            customer.archive_path,
            customer.checksum_path,
            customer.payload_path,
        ])
    else:
        update.mkdir(parents=True, exist_ok=True)
        stable = {
            "schema_version": 1,
            "product": PRODUCT_ID,
            "channel": channel.channel,
            "version": version,
            "minimum_supported_version": str(Version(args.minimum_supported_version)),
            "published_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "title": args.title.strip()[:100] or f"版本 {version}",
            "notes": [note.strip()[:500] for note in args.note if note.strip()][:20],
            "mandatory": bool(args.mandatory),
            "environment_size": sum(package.size for package in environment.packages),
            "runtime_environment": runtime_env_ref,
            "ab_release": ab_release_dict,
        }
        if args.build is not None:
            stable["build"] = args.build
        build_update_release._sign_manifest(stable, private)
        stable_path = update / "stable.json"
        write_json_atomic(stable_path, stable)

        parsed = parse_update_manifest(stable, channel, current_version=live_version)
        if parsed is None or parsed.version != version or parsed.ab_release is None:
            raise ValueError("分层发布清单解析或签名验证失败")
        code_archive_name = str(layers_manifest["code"]["package"]["url"]).rsplit("/", 1)[-1]
        code_archive = next(
            (path for path in layer_assets if path.name == code_archive_name),
            None,
        )
        representative_archive = (
            code_archive
            or next((path for path in assets if path.is_file() and path.suffix == ".zip"), None)
            or stable_path
        )
        release = full.BuiltFullUpdate(
            version=version,
            archive_path=representative_archive,
            manifest_path=stable_path,
            package_url=parsed.package_url,
            package_size=parsed.package_size,
            package_sha256=parsed.package_sha256,
        )

    manifest_package_releases(json.loads(release.manifest_path.read_text(encoding="utf-8")), channel)
    write_json_atomic(
        output / "layered-state.json",
        {
            "schema_version": 1,
            "version": version,
            "build": args.build or 0,
            "shell": shell_entry,
            "layers": layers_manifest,
            "runtime_environment_id": environment.identity,
        },
    )

    unique_assets: list[Path] = []
    seen_names: set[str] = set()
    for path in assets:
        if path is not None and path.name not in seen_names:
            seen_names.add(path.name)
            unique_assets.append(path)
    return release, unique_assets


__all__ = [
    "build_application_layers",
    "build_layered_application",
    "build_shell_layer",
    "resolve_shell_directory",
]
