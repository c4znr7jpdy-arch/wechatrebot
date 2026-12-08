from __future__ import annotations

import base64
import hashlib
import importlib.util
import json
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from wechatrebot_manager.ab_layers import layer_content_id
from wechatrebot_manager.ab_update import apply_ab_update, prepare_ab_update
from wechatrebot_manager.payload import PAYLOAD_MANIFEST, sha256_file
from wechatrebot_manager.runtime_manifest import (
    ENVIRONMENT_MANIFEST,
    ENVIRONMENT_RECEIPT,
    RuntimeFile,
    content_id as runtime_content_id,
    environment_id as calc_environment_id,
)
from wechatrebot_manager.updates import UpdateChannel, canonical_manifest_bytes, manifest_package_releases
from wechatrebot_manager.version_slots import SHELL_EXECUTABLE_NAME, read_current_slot


def _load_script(name: str):
    path = Path(__file__).parents[1] / "scripts" / name
    spec = importlib.util.spec_from_file_location(name.removesuffix(".py"), path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _channel_and_key() -> tuple[UpdateChannel, Ed25519PrivateKey]:
    private = Ed25519PrivateKey.generate()
    public = private.public_key().public_bytes(
        serialization.Encoding.Raw,
        serialization.PublicFormat.Raw,
    )
    key_id = hashlib.sha256(public).hexdigest().upper()[:16]
    return (
        UpdateChannel(
            manifest_url="https://github.com/o/r/releases/download/stable/stable.json",
            channel="stable",
            key_id=key_id,
            public_key=public,
        ),
        private,
    )


def _write_fake_shell_build(build_dir: Path, inputs_sha: str) -> None:
    shell_dir = build_dir / "dist" / "WeChatReBotShell"
    (shell_dir / "_internal").mkdir(parents=True, exist_ok=True)
    exe = shell_dir / SHELL_EXECUTABLE_NAME
    exe.write_bytes(b"MZ-shell")
    dll = shell_dir / "_internal" / "runtime.dll"
    dll.write_bytes(b"shell-dll")
    files = [
        {"path": SHELL_EXECUTABLE_NAME, "sha256": sha256_file(exe), "size": exe.stat().st_size},
        {"path": "_internal/runtime.dll", "sha256": sha256_file(dll), "size": dll.stat().st_size},
    ]
    cid = layer_content_id(files)
    (build_dir / "shell-build-manifest.json").write_text(
        json.dumps({
            "schema_version": 1,
            "mode": "shell",
            "id": cid,
            "shell_id": f"shell-{cid[:16].lower()}",
            "inputs_sha256": inputs_sha,
            "shell_dir": str(shell_dir),
            "files": files,
        }),
        encoding="utf-8",
    )


def _create_synthetic_staging(staging: Path, *, code_text: str, include_manager_exe: bool = False) -> None:
    files = {
        "manager/src/wechatrebot_manager/__init__.py": code_text.encode("utf-8"),
        "app/engine/python/astrbot/main.py": b"engine-code",
        "app/bridge/src/hook_bridge/config.py": b"bridge-code",
        "app/astrbot/data/plugins/meme/font.woff2": b"font-bytes",
        "app/bridge/vendor/hook/libGLESv1-c2c-video-v2.dll": b"hook-bytes",
    }
    if include_manager_exe:
        files["manager/WeChatReBot.exe"] = b"MZ-legacy-exe"
    manifest_entries = []
    for rel, content in sorted(files.items()):
        target = staging / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)
        manifest_entries.append({"path": rel, "sha256": hashlib.sha256(content).hexdigest().upper()})
    (staging / PAYLOAD_MANIFEST).write_text(
        json.dumps({"schema_version": 1, "files": manifest_entries}),
        encoding="utf-8",
    )


def test_build_shell_layer_reuses_matching_inputs_and_application_layers_reuse_unchanged(tmp_path: Path) -> None:
    builder = _load_script("build_layered_release.py")
    real_root = Path(__file__).parents[1]
    inputs_sha = builder.build_manager.compute_shell_inputs_hash(real_root)
    shell_build = tmp_path / "shell-build"
    _write_fake_shell_build(shell_build, inputs_sha)

    out1 = tmp_path / "rel1"
    shell1, shell_assets1 = builder.build_shell_layer(
        real_root, out1, prefix="https://github.com/o/r/releases/download/v1.0.34", shell_build=shell_build,
    )
    assert len(shell_assets1) == 1
    assert shell1["inputs_sha256"] == inputs_sha

    out2 = tmp_path / "rel2"
    shell2, shell_assets2 = builder.build_shell_layer(
        real_root, out2, prefix="https://github.com/o/r/releases/download/v1.0.35", previous_shell=shell1,
    )
    assert shell_assets2 == []
    assert shell2 == shell1

    staging1 = tmp_path / "staging1"
    _create_synthetic_staging(staging1, code_text='__version__ = "1.0.34"\n')
    layers1, assets1 = builder.build_application_layers(
        staging1, out1, version="1.0.34", prefix="https://github.com/o/r/releases/download/v1.0.34",
    )
    assert len(assets1) == 3

    staging2 = tmp_path / "staging2"
    _create_synthetic_staging(staging2, code_text='__version__ = "1.0.35"\n')
    layers2, assets2 = builder.build_application_layers(
        staging2, out2, version="1.0.35", prefix="https://github.com/o/r/releases/download/v1.0.35",
        previous_layers=layers1,
    )
    # Only code layer is newly packaged; assets and native reuse v1.0.34 URLs.
    assert len(assets2) == 1 and "-code-" in assets2[0].name
    assert layers2["assets"]["package"]["url"] == layers1["assets"]["package"]["url"]
    assert layers2["native"]["package"]["url"] == layers1["native"]["package"]["url"]


def _valid_env_manifest(
    channel: UpdateChannel,
    private: Ed25519PrivateKey,
    *,
    real_root: Path,
) -> tuple[dict[str, object], str]:
    from build_runtime_packages import environment_inputs

    files = (
        RuntimeFile("runtime/python/python.exe", "9" * 64, 10),
        RuntimeFile("runtime/ffmpeg/bin/ffmpeg.exe", "8" * 64, 10),
        RuntimeFile("runtime/ffmpeg/bin/ffprobe.exe", "7" * 64, 10),
    )
    pkg_id = runtime_content_id(files)
    env_id = calc_environment_id("cp313", files)
    env_doc: dict[str, object] = {
        "schema_version": 1,
        "product": "wechatrebot-runtime",
        "platform": "windows-x64",
        "channel": channel.channel,
        "python_abi": "cp313",
        "id": env_id,
        "inputs": environment_inputs(real_root),
        "packages": [
            {
                "id": pkg_id,
                "package": {
                    "url": "https://github.com/o/r/releases/download/v1.0.34/runtime-pkg.zip",
                    "format": "zip",
                    "size": 10,
                    "sha256": "F" * 64,
                    "uncompressed_size": 30,
                },
                "files": [item.as_dict() for item in files],
            }
        ],
    }
    env_sig = private.sign(canonical_manifest_bytes(env_doc))
    env_doc["signature"] = {
        "algorithm": "ed25519",
        "key_id": channel.key_id,
        "value": base64.b64encode(env_sig).decode("ascii"),
    }
    return env_doc, env_id


@pytest.mark.parametrize("dual_protocol", [False, True])
def test_build_layered_application_signs_and_roundtrips_install(
    monkeypatch, tmp_path: Path, dual_protocol: bool,
) -> None:
    builder = _load_script("build_layered_release.py")
    real_root = Path(__file__).parents[1]
    channel, private = _channel_and_key()
    key_pem = tmp_path / "priv.pem"
    key_pem.write_bytes(
        private.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    env_doc, env_id = _valid_env_manifest(channel, private, real_root=real_root)
    env_file = tmp_path / "latest-env.json"
    env_file.write_text(json.dumps(env_doc), encoding="utf-8")

    (tmp_path / "pyproject.toml").write_text('[project]\nversion = "1.0.34"\n', encoding="utf-8")
    (tmp_path / "artifacts").mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(builder.build_update_release, "COMMERCIAL_ROOT", tmp_path)

    inputs_sha = builder.build_manager.compute_shell_inputs_hash(real_root)
    shell_build = tmp_path / "shell-build"
    _write_fake_shell_build(shell_build, inputs_sha)

    def fake_staging(cmd):
        out = Path(cmd[cmd.index("--output") + 1])
        _create_synthetic_staging(
            out,
            code_text='__version__ = "1.0.34"\n',
            include_manager_exe="--manager-exe" in cmd,
        )
        return 0

    monkeypatch.setattr(builder.build_staging, "main", fake_staging)
    monkeypatch.setattr(builder.app_release, "build_engine", lambda *a, **k: None)
    monkeypatch.setattr("release_guard.scan_release", lambda _s: [])

    fake_legacy_exe = tmp_path / "WeChatReBot.exe"
    fake_legacy_exe.write_bytes(b"MZ-legacy")
    monkeypatch.setattr(builder.app_release, "_manager_executable", lambda *a, **k: fake_legacy_exe)
    if dual_protocol:
        def fake_native_pkg(_root, *, version, asset_prefix, output_root, **_k):
            cust = output_root / "cust.zip"
            cust.write_bytes(b"cust")
            chk = output_root / "cust.zip.sha256"
            chk.write_text("x", encoding="ascii")
            pl = output_root / "payload.wrb"
            pl.write_bytes(b"pl")
            return builder.full.BuiltCustomerPackage(
                version=version,
                archive_path=cust,
                checksum_path=chk,
                package_url=f"{asset_prefix}/{cust.name}",
                checksum_url=f"{asset_prefix}/{chk.name}",
                package_size=4,
                package_sha256=sha256_file(cust),
                payload_path=pl,
                payload_url=f"{asset_prefix}/{pl.name}",
            )

        monkeypatch.setattr(builder.full, "_native_customer_package_from_output", fake_native_pkg)

    out = tmp_path / "artifacts" / "out"
    args = SimpleNamespace(
        source_root=tmp_path,
        title="极速升级",
        note=["支持分层 A/B"],
        minimum_supported_version="0.7.0",
        build=1,
        mandatory=False,
        private_key=key_pem,
        wheelhouse=None,
        offline=False,
        runtime_root=None,
        refresh_environment=False,
        environment_manifest=env_file,
        shell_build=shell_build,
        refresh_shell=False,
        layered_state=None,
        manager_build=None,
    )
    release, assets = builder.build_layered_application(
        args,
        root=real_root,
        output=out,
        version="1.0.34",
        channel=channel,
        prefix="https://github.com/o/r/releases/download/v1.0.34",
        live_version="1.0.33",
        dual_protocol=dual_protocol,
    )
    manifest = json.loads(release.manifest_path.read_text(encoding="utf-8"))
    if dual_protocol:
        assert "package" in manifest and "ab_release" in manifest
    else:
        assert "package" not in manifest and "ab_release" in manifest
    parsed = manifest_package_releases(manifest, channel)[0]
    assert parsed.ab_release is not None
    assert (out / "layered-state.json").is_file()

    # Round-trip install from local built assets via prepare_ab_update + apply_ab_update.
    by_url = {f"https://github.com/o/r/releases/download/v1.0.34/{p.name}": p for p in assets}
    monkeypatch.setattr(
        "wechatrebot_manager.ab_update.download_verified",
        lambda url, target, *, size, sha256, channel, progress_callback=None, mirrors=(): (
            target.parent.mkdir(parents=True, exist_ok=True),
            target.write_bytes(by_url[url].read_bytes()),
        )[-1],
    )
    install_root = tmp_path / "client"
    (install_root / "config").mkdir(parents=True)
    (install_root / ENVIRONMENT_RECEIPT).parent.mkdir(parents=True, exist_ok=True)
    (install_root / ENVIRONMENT_RECEIPT).write_text(
        json.dumps({"schema_version": 1, "id": env_id}),
        encoding="utf-8",
    )
    for required_file in (
        "runtime/python/python.exe",
        "runtime/ffmpeg/bin/ffmpeg.exe",
        "runtime/ffmpeg/bin/ffprobe.exe",
    ):
        req_path = install_root / required_file
        req_path.parent.mkdir(parents=True, exist_ok=True)
        req_path.write_bytes(b"ok")
    prep = prepare_ab_update(parsed, channel, install_root)
    apply_ab_update(prep, install_root, current_version="1.0.33", launch=False)
    slot = read_current_slot(install_root)
    assert slot is not None and slot["active"] == "1.0.34-b1"
    assert slot["active_version"] == "1.0.34"
    assert (install_root / "versions" / "1.0.34-b1" / "app/bridge/vendor/hook/libGLESv1-c2c-video-v2.dll").is_file()


def test_publisher_layered_dry_run_and_candidate_resume(tmp_path: Path, monkeypatch) -> None:
    pub = _load_script("publish_github_release.py")
    builder = _load_script("build_layered_release.py")
    real_root = Path(__file__).parents[1]
    channel, private = _channel_and_key()
    root = tmp_path / "commercial"
    (root / "artifacts").mkdir(parents=True)
    (root / "config/local").mkdir(parents=True)
    key_pem = root / "config/local/update-signing-private.pem"
    key_pem.write_bytes(
        private.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    previous_manifest: dict[str, object] = {
        "schema_version": 1,
        "product": "wechatrebot-desktop",
        "channel": "stable",
        "version": "1.0.33",
        "minimum_supported_version": "0.7.0",
        "published_at": "2026-12-07T00:00:00+00:00",
        "title": "版本 1.0.33",
        "notes": [],
        "mandatory": False,
        "package": {
            "url": "https://github.com/o/r/releases/download/v1.0.33/wechatrebot-1.0.33-update.zip",
            "format": "zip",
            "size": 100,
            "sha256": "A" * 64,
        },
    }
    previous_manifest["signature"] = {
        "algorithm": "ed25519",
        "key_id": channel.key_id,
        "value": base64.b64encode(private.sign(canonical_manifest_bytes(previous_manifest))).decode("ascii"),
    }
    monkeypatch.setattr(pub, "COMMERCIAL_ROOT", root)
    monkeypatch.setattr(pub, "_project_version", lambda: "1.0.34")
    monkeypatch.setattr(pub, "load_update_channel", lambda: channel)
    monkeypatch.setattr(pub, "repo_name_with_owner", lambda: "o/r")
    monkeypatch.setattr(pub, "ensure_gh_ready", lambda _r: None)
    monkeypatch.setattr(pub, "fetch_stable_manifest", lambda _c: previous_manifest)
    monkeypatch.setattr(pub, "_git_head", lambda: "abc123")
    monkeypatch.setattr(pub, "verify_source_inputs", lambda _r, s: s)

    out = root / "artifacts" / "layered-cand"
    from tests.test_ab_layered_update import _build_layer_zip

    env_doc, env_id = _valid_env_manifest(channel, private, real_root=real_root)
    env_raw = json.dumps(env_doc).encode("utf-8")
    env_sha = hashlib.sha256(env_raw).hexdigest().upper()
    prefix = pub.asset_prefix("o/r", "v1.0.34")
    built_holder: dict[str, object] = {}

    def fake_build_layered(args, *, output, version, channel, prefix, live_version, dual_protocol=False, **_k):
        layer_dir = output / "layers"
        layer_dir.mkdir(parents=True, exist_ok=True)
        shell_info = _build_layer_zip(
            layer_dir / "wechatrebot-shell-1111111111111111.zip",
            "shell",
            {SHELL_EXECUTABLE_NAME: b"sh"},
            shell_id="shell-1111111111111111",
        )
        code_info = _build_layer_zip(
            layer_dir / "wechatrebot-1.0.34-code.zip",
            "code",
            {"manager/src/a.py": b"code"},
        )
        env_path = output / "runtime-environment.json"
        env_path.write_bytes(env_raw)
        manifest: dict[str, object] = {
            "schema_version": 1,
            "product": "wechatrebot-desktop",
            "channel": "stable",
            "version": version,
            "minimum_supported_version": "0.7.0",
            "published_at": "2026-12-08T00:00:00+00:00",
            "title": "t",
            "notes": [],
            "mandatory": False,
            "environment_size": 10,
            "runtime_environment": {
                "url": f"{prefix}/runtime-environment.json",
                "size": len(env_raw),
                "sha256": env_sha,
            },
            "ab_release": {
                "protocol": 1,
                "runtime_environment_id": env_id,
                "shell": {
                    "shell_id": "shell-1111111111111111",
                    "id": shell_info["id"],
                    "package": {
                        "url": f"{prefix}/{shell_info['archive'].name}",
                        "format": "zip",
                        "size": shell_info["size"],
                        "sha256": shell_info["sha256"],
                        "uncompressed_size": shell_info["uncompressed_size"],
                    },
                },
                "layers": {
                    "code": {
                        "id": code_info["id"],
                        "file_count": 1,
                        "package": {
                            "url": f"{prefix}/{code_info['archive'].name}",
                            "format": "zip",
                            "size": code_info["size"],
                            "sha256": code_info["sha256"],
                            "uncompressed_size": code_info["uncompressed_size"],
                        },
                    },
                },
            },
        }
        manifest["signature"] = {
            "algorithm": "ed25519",
            "key_id": channel.key_id,
            "value": base64.b64encode(private.sign(canonical_manifest_bytes(manifest))).decode("ascii"),
        }
        manifest_path = output / "update" / "stable.json"
        manifest_path.parent.mkdir(parents=True, exist_ok=True)
        manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
        (output / "layered-state.json").write_text(
            json.dumps({"schema_version": 1, "version": version}),
            encoding="utf-8",
        )
        built_release = pub.full.BuiltFullUpdate(
            version, code_info["archive"], manifest_path,
            f"{prefix}/{code_info['archive'].name}", code_info["size"], code_info["sha256"],
        )
        assets = [shell_info["archive"], code_info["archive"], env_path]
        built_holder.update(manifest=manifest, code_archive=code_info["archive"])
        return built_release, assets

    monkeypatch.setattr(builder, "build_layered_application", fake_build_layered)

    assert pub.main(["--layered", "--dry-run", "--output", str(out), "--yes"]) == 0
    candidate, recovered, rec_assets = pub._load_candidate(out, repo="o/r", version="1.0.34", channel=channel)
    assert recovered.version == "1.0.34"
    assert len(rec_assets) == 3

    # Remote historical verification checks historical shell URL while verifying local code asset.
    manifest_reused = json.loads(json.dumps(built_holder["manifest"]))
    manifest_reused["ab_release"]["shell"]["package"]["url"] = "https://github.com/o/r/releases/download/v1.0.33/old-shell.zip"
    manifest_reused.pop("signature", None)
    manifest_reused["signature"] = {
        "algorithm": "ed25519",
        "key_id": channel.key_id,
        "value": base64.b64encode(private.sign(canonical_manifest_bytes(manifest_reused))).decode("ascii"),
    }
    verified_urls: list[str] = []
    monkeypatch.setattr(pub, "verify_public_asset", lambda url, **k: verified_urls.append(url) or url)
    pub._verify_ab_release_assets(manifest_reused, [built_holder["code_archive"]], channel=channel, remote=True)
    assert verified_urls == ["https://github.com/o/r/releases/download/v1.0.33/old-shell.zip"]
