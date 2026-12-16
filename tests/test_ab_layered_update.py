from __future__ import annotations

import base64
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace
import zipfile

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from wechatrebot_manager import app_shell, update_api, update_download, updates
from wechatrebot_manager.ab_layers import (
    LAYER_MANIFEST_FILE,
    classify_application_path,
    extract_verified_layer,
    layer_content_id,
)
from wechatrebot_manager.ab_update import (
    PreparedABUpdate,
    apply_ab_update,
    estimate_ab_download_size,
    prepare_ab_update,
)
from wechatrebot_manager.payload import PayloadError, sha256_file
from wechatrebot_manager.runtime_manifest import (
    ENVIRONMENT_MANIFEST,
    ENVIRONMENT_RECEIPT,
    RuntimeFile,
    content_id as runtime_content_id,
    environment_id as calc_environment_id,
)
from wechatrebot_manager.update_errors import UpdateFailure
from wechatrebot_manager.updates import (
    PRODUCT_ID,
    UpdateChannel,
    UpdateError,
    canonical_manifest_bytes,
    manifest_package_releases,
    parse_update_manifest,
)
from wechatrebot_manager.version_slots import (
    SHELL_EXECUTABLE_NAME,
    VERSION_MANIFEST_FILE,
    read_current_slot,
)


def _channel_and_key() -> tuple[UpdateChannel, Ed25519PrivateKey]:
    private = Ed25519PrivateKey.generate()
    public = private.public_key().public_bytes(
        serialization.Encoding.Raw,
        serialization.PublicFormat.Raw,
    )
    key_id = hashlib.sha256(public).hexdigest().upper()[:16]
    return (
        UpdateChannel(
            manifest_url="https://updates.example.test/stable.json",
            channel="stable",
            key_id=key_id,
            public_key=public,
        ),
        private,
    )


def _sign(payload: dict[str, object], channel: UpdateChannel, private: Ed25519PrivateKey) -> dict[str, object]:
    unsigned = dict(payload)
    unsigned.pop("signature", None)
    sig = private.sign(canonical_manifest_bytes(unsigned))
    unsigned["signature"] = {
        "algorithm": "ed25519",
        "key_id": channel.key_id,
        "value": base64.b64encode(sig).decode("ascii"),
    }
    return unsigned


def _build_layer_zip(
    path: Path,
    layer_name: str,
    file_map: dict[str, bytes],
    *,
    shell_id: str = "",
) -> dict[str, object]:
    entries = [
        {
            "path": rel,
            "sha256": hashlib.sha256(content).hexdigest().upper(),
            "size": len(content),
        }
        for rel, content in sorted(file_map.items())
    ]
    layer_id = layer_content_id(entries)
    manifest: dict[str, object] = {
        "schema_version": 1,
        "layer": layer_name,
        "id": layer_id,
        "files": entries,
    }
    if shell_id:
        manifest["shell_id"] = shell_id
    manifest_bytes = json.dumps(manifest).encode("utf-8")
    uncompressed = len(manifest_bytes) + sum(len(content) for content in file_map.values())
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as bundle:
        bundle.writestr(LAYER_MANIFEST_FILE, manifest_bytes)
        for rel, content in file_map.items():
            bundle.writestr(rel, content)
    return {
        "id": layer_id,
        "file_count": len(entries),
        "archive": path,
        "size": path.stat().st_size,
        "sha256": sha256_file(path),
        "uncompressed_size": uncompressed,
    }


def _signed_env_json(channel: UpdateChannel, private: Ed25519PrivateKey) -> tuple[bytes, str, str]:
    files = (
        RuntimeFile("runtime/python/python.exe", "9" * 64, 10),
        RuntimeFile("runtime/ffmpeg/bin/ffmpeg.exe", "8" * 64, 10),
        RuntimeFile("runtime/ffmpeg/bin/ffprobe.exe", "7" * 64, 10),
    )
    pkg_id = runtime_content_id(files)
    env_id = calc_environment_id("cp313", files)
    doc: dict[str, object] = {
        "schema_version": 1,
        "product": "wechatrebot-runtime",
        "platform": "windows-x64",
        "channel": channel.channel,
        "python_abi": "cp313",
        "id": env_id,
        "packages": [
            {
                "id": pkg_id,
                "package": {
                    "url": "https://updates.example.test/runtime-pkg.zip",
                    "format": "zip",
                    "size": 10,
                    "sha256": "F" * 64,
                    "uncompressed_size": 30,
                },
                "files": [item.as_dict() for item in files],
            }
        ],
    }
    signed = _sign(doc, channel, private)
    raw = json.dumps(signed).encode("utf-8")
    return raw, hashlib.sha256(raw).hexdigest().upper(), env_id


def _make_ab_release_bundle(
    tmp_path: Path,
    channel: UpdateChannel,
    private: Ed25519PrivateKey,
    *,
    version: str,
    build: int = 0,
    code_files: dict[str, bytes] | None = None,
    assets_files: dict[str, bytes] | None = None,
    native_files: dict[str, bytes] | None = None,
    shell_files: dict[str, bytes] | None = None,
    shell_id: str = "shell-1111111111111111",
    env_bundle: tuple[bytes, str, str] | None = None,
    include_legacy_package: bool = False,
) -> tuple[dict[str, object], dict[str, bytes]]:
    repo_dir = tmp_path / f"remote-{version}-{build}"
    blobs: dict[str, bytes] = {}
    code_map = code_files or {
        "manager/src/wechatrebot_manager/__init__.py": f'__version__ = "{version}"\n'.encode("utf-8"),
        "app/engine/python/astrbot/main.py": b"engine",
        "app/astrbot/data/config/plugin_default_config.json": b'{"default":true}',
    }
    assets_map = assets_files or {
        "app/astrbot/data/plugins/meme/font.woff2": b"woff2-font-data",
        "app/astrbot/data/plugins/office/node_modules/pkg/index.js": b"js-lib",
    }
    native_map = native_files or {
        "app/bridge/vendor/hook/libGLESv1-c2c-video-v2.dll": b"hook-dll",
    }
    shell_map = shell_files or {
        SHELL_EXECUTABLE_NAME: b"MZ-shell",
        "_internal/python313.dll": b"py-dll",
    }

    shell_info = _build_layer_zip(repo_dir / "shell.zip", "shell", shell_map, shell_id=shell_id)
    code_info = _build_layer_zip(repo_dir / "code.zip", "code", code_map)
    assets_info = _build_layer_zip(repo_dir / "assets.zip", "assets", assets_map)
    native_info = _build_layer_zip(repo_dir / "native.zip", "native", native_map)

    base = f"https://updates.example.test/{version}"
    for key, info in (
        (f"{base}/{shell_id}.zip", shell_info),
        (f"{base}/code.zip", code_info),
        (f"{base}/assets.zip", assets_info),
        (f"{base}/native.zip", native_info),
    ):
        blobs[key] = info["archive"].read_bytes()

    if env_bundle is None:
        env_raw, env_sha, env_id = _signed_env_json(channel, private)
    else:
        env_raw, env_sha, env_id = env_bundle
    env_url = f"{base}/runtime-environment.json"
    blobs[env_url] = env_raw

    manifest: dict[str, object] = {
        "schema_version": 1,
        "product": PRODUCT_ID,
        "channel": channel.channel,
        "version": version,
        "minimum_supported_version": "0.7.0",
        "published_at": "2026-12-08T00:00:00+00:00",
        "title": f"版本 {version}",
        "notes": ["极速更新"],
        "mandatory": False,
        "environment_size": 10,
        "runtime_environment": {
            "url": env_url,
            "size": len(env_raw),
            "sha256": env_sha,
        },
        "ab_release": {
            "protocol": 1,
            "runtime_environment_id": env_id,
            "shell": {
                "shell_id": shell_id,
                "id": shell_info["id"],
                "inputs_sha256": "1" * 64,
                "package": {
                    "url": f"{base}/{shell_id}.zip",
                    "format": "zip",
                    "size": shell_info["size"],
                    "sha256": shell_info["sha256"],
                    "uncompressed_size": shell_info["uncompressed_size"],
                },
            },
            "layers": {
                "code": {
                    "id": code_info["id"],
                    "file_count": code_info["file_count"],
                    "package": {
                        "url": f"{base}/code.zip",
                        "format": "zip",
                        "size": code_info["size"],
                        "sha256": code_info["sha256"],
                        "uncompressed_size": code_info["uncompressed_size"],
                    },
                },
                "assets": {
                    "id": assets_info["id"],
                    "file_count": assets_info["file_count"],
                    "package": {
                        "url": f"{base}/assets.zip",
                        "format": "zip",
                        "size": assets_info["size"],
                        "sha256": assets_info["sha256"],
                        "uncompressed_size": assets_info["uncompressed_size"],
                    },
                },
                "native": {
                    "id": native_info["id"],
                    "file_count": native_info["file_count"],
                    "package": {
                        "url": f"{base}/native.zip",
                        "format": "zip",
                        "size": native_info["size"],
                        "sha256": native_info["sha256"],
                        "uncompressed_size": native_info["uncompressed_size"],
                    },
                },
            },
        },
    }
    if build:
        manifest["build"] = build
    if include_legacy_package:
        legacy_url = f"{base}/legacy.zip"
        blobs[legacy_url] = b"legacy-zip"
        manifest["package"] = {
            "url": legacy_url,
            "format": "zip",
            "size": len(b"legacy-zip"),
            "sha256": hashlib.sha256(b"legacy-zip").hexdigest().upper(),
            "uncompressed_size": 100,
        }
    return _sign(manifest, channel, private), blobs


def test_classify_application_path_and_extract_guards(tmp_path: Path) -> None:
    assert classify_application_path("manager/src/wechatrebot_manager/cli.py") == "code"
    assert classify_application_path("app/astrbot/data/config/foo_config.json") == "code"
    assert classify_application_path("app/astrbot/data/plugins/p/font.woff2") == "assets"
    assert classify_application_path("app/astrbot/data/plugins/p/node_modules/a/index.js") == "assets"
    assert classify_application_path("app/engine/python/astrbot/dashboard/dist/app.js") == "assets"
    assert classify_application_path("app/astrbot/data/plugins/p/big.json", size=600_000) == "assets"
    assert classify_application_path("app/bridge/vendor/hook/x.dll") == "native"
    assert classify_application_path("app/astrbot/data/cmd_config.json") is None
    assert classify_application_path("runtime/python/python.exe") is None
    assert classify_application_path("manager/WeChatReBot.exe") is None
    assert classify_application_path("legal/runtime-environment.json") is None

    # Tampered layer id fails single-pass extraction.
    bad_zip = tmp_path / "layer.zip"
    info = _build_layer_zip(bad_zip, "code", {"manager/src/a.py": b"hello"})
    with pytest.raises(PayloadError, match="不匹配|不一致|校验"):
        extract_verified_layer(bad_zip, tmp_path / "out", expected_layer="code", expected_id="0" * 64)

    # Extra unlisted file fails extraction.
    with zipfile.ZipFile(bad_zip, "a") as zf:
        zf.writestr("manager/src/extra.py", b"sneaky")
    with pytest.raises(PayloadError, match="未登记"):
        extract_verified_layer(bad_zip, tmp_path / "out2", expected_layer="code", expected_id=info["id"])


def test_download_verified_mirror_fallback_and_validation(monkeypatch, tmp_path: Path) -> None:
    channel, _ = _channel_and_key()
    body = b"verified-mirror-bytes"
    sha = hashlib.sha256(body).hexdigest().upper()
    primary = "https://primary.example.test/file.zip"
    mirror1 = "https://mirror1.example.test/file.zip"
    mirror2 = "https://mirror2.example.test/file.zip"
    tried: list[str] = []

    class _FakeResp:
        def __init__(self, url: str, payload: bytes) -> None:
            self._url = url
            self._data = payload
            self._offset = 0
            self.headers = {"Content-Length": str(len(payload))}

        def geturl(self) -> str:
            return self._url

        def read(self, n: int = -1) -> bytes:
            chunk = self._data[self._offset: self._offset + n] if n >= 0 else self._data[self._offset:]
            self._offset += len(chunk)
            return chunk

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return None

    def fake_urlopen(req, timeout=20):
        url = req.full_url
        tried.append(url)
        if url == primary:
            raise OSError("primary timeout")
        if url == mirror1:
            return _FakeResp(url, b"wrong-digest-same-sz!")
        return _FakeResp(url, body)

    monkeypatch.setattr(update_download.urllib.request, "urlopen", fake_urlopen)
    target = tmp_path / "out.zip"
    update_download.download_verified(
        primary, target, size=len(body), sha256=sha, channel=channel, mirrors=(mirror1, mirror2),
    )
    assert tried == [primary, mirror1, mirror2]
    assert target.read_bytes() == body

    # Non-HTTPS mirror URL is rejected immediately.
    with pytest.raises(UpdateError, match="HTTPS"):
        update_download.download_verified(
            primary, tmp_path / "x.zip", size=len(body), sha256=sha,
            channel=channel, mirrors=("http://insecure.test/f.zip",),
        )


def test_ab_update_prepare_incremental_reuse_and_apply_flow(monkeypatch, tmp_path: Path) -> None:
    channel, private = _channel_and_key()
    root = tmp_path / "install"
    (root / "app/astrbot/data/config").mkdir(parents=True)
    # Existing customer plugin config must never be overwritten on update.
    user_cfg = root / "app/astrbot/data/config/plugin_default_config.json"
    user_cfg.write_text('{"customer_customized":true}', encoding="utf-8")

    assets_shared = {"app/astrbot/data/plugins/meme/font.woff2": b"woff2-font-data"}
    native_shared = {"app/bridge/vendor/hook/libGLESv1-c2c-video-v2.dll": b"hook-dll"}
    shell_shared = {SHELL_EXECUTABLE_NAME: b"MZ-shell", "_internal/base.dll": b"dll"}
    env_raw, env_sha, env_id = _signed_env_json(channel, private)

    manifest_34, blobs_34 = _make_ab_release_bundle(
        tmp_path,
        channel,
        private,
        version="1.0.34",
        assets_files=assets_shared,
        native_files=native_shared,
        shell_files=shell_shared,
        env_bundle=(env_raw, env_sha, env_id),
        include_legacy_package=True,
    )
    manifest_35, blobs_35 = _make_ab_release_bundle(
        tmp_path,
        channel,
        private,
        version="1.0.35",
        code_files={
            "manager/src/wechatrebot_manager/__init__.py": b'__version__ = "1.0.35"\n',
            "app/astrbot/data/config/plugin_new_config.json": b'{"new_template":1}',
        },
        assets_files=assets_shared,
        native_files=native_shared,
        shell_files=shell_shared,
        env_bundle=(env_raw, env_sha, env_id),
        include_legacy_package=False,
    )

    all_blobs = {**blobs_34, **blobs_35}
    downloaded_urls: list[str] = []

    def fake_download(url, target, *, size, sha256, channel, progress_callback=None, mirrors=()):
        downloaded_urls.append(url)
        data = all_blobs[url]
        assert len(data) == size
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        if progress_callback:
            progress_callback("download", size, size)

    monkeypatch.setattr("wechatrebot_manager.ab_update.download_verified", fake_download)
    # Mark runtime environment receipt as already matching env_id to test 0ms runtime skip.
    (root / "config").mkdir(parents=True, exist_ok=True)
    (root / ENVIRONMENT_RECEIPT).parent.mkdir(parents=True, exist_ok=True)
    (root / ENVIRONMENT_RECEIPT).write_text(json.dumps({"schema_version": 1, "id": env_id}), encoding="utf-8")
    for required_file in (
        "runtime/python/python.exe",
        "runtime/ffmpeg/bin/ffmpeg.exe",
        "runtime/ffmpeg/bin/ffprobe.exe",
    ):
        req_path = root / required_file
        req_path.parent.mkdir(parents=True, exist_ok=True)
        req_path.write_bytes(b"ok")

    # 1. Dual-protocol manifest parses as ab_layered when install_root is passed.
    rel_34 = parse_update_manifest(manifest_34, channel, current_version="1.0.33", install_root=root)
    assert rel_34 is not None and rel_34.package_kind == "ab_layered"
    assert rel_34.environment_size == 0

    prep_34 = prepare_ab_update(rel_34, channel, root)
    applied_34 = apply_ab_update(prep_34, root, current_version="1.0.33", launch=False)
    assert applied_34.version_root == (root / "versions" / "1.0.34").resolve()
    assert user_cfg.read_text(encoding="utf-8") == '{"customer_customized":true}'
    assert read_current_slot(root)["active"] == "1.0.34"

    # 2. Next update to 1.0.35 estimates ONLY changed code layer size, reuses shell/assets/native!
    downloaded_urls.clear()
    rel_35 = parse_update_manifest(manifest_35, channel, current_version="1.0.34", install_root=root)
    assert rel_35 is not None and rel_35.package_kind == "ab_layered"
    expected_code_size = manifest_35["ab_release"]["layers"]["code"]["package"]["size"]
    assert rel_35.package_size == expected_code_size
    assert estimate_ab_download_size(rel_35.ab_release, root) == expected_code_size

    prep_35 = prepare_ab_update(rel_35, channel, root)
    assert downloaded_urls == ["https://updates.example.test/1.0.35/code.zip"]
    # Unchanged asset & native files should be linked into 1.0.35!
    assert (prep_35.version_root / "app/astrbot/data/plugins/meme/font.woff2").read_bytes() == b"woff2-font-data"
    assert (prep_35.version_root / "app/bridge/vendor/hook/libGLESv1-c2c-video-v2.dll").read_bytes() == b"hook-dll"

    launches: list[tuple[list[str], dict[str, str]]] = []
    monkeypatch.setattr(
        "wechatrebot_manager.ab_update.subprocess.Popen",
        lambda argv, **kw: launches.append((list(argv), dict(kw["env"]))) or SimpleNamespace(poll=lambda: None),
    )
    applied_35 = apply_ab_update(prep_35, root, current_version="1.0.34", parent_pid=4321, launch=True)
    # Shared defaults are committed only after the new shell reports a
    # successful startup. A failed first start must leave the old slot intact.
    from wechatrebot_manager.version_slots import confirm_slot_startup
    assert not (root / "app/astrbot/data/config/plugin_new_config.json").exists()
    assert confirm_slot_startup(root, applied_35.update_id)
    assert (root / "app/astrbot/data/config/plugin_new_config.json").read_bytes() == b'{"new_template":1}'
    assert user_cfg.read_text(encoding="utf-8") == '{"customer_customized":true}'
    assert len(launches) == 1
    assert launches[0][1]["WECHATREBOT_WAIT_PID"] == "4321"
    assert launches[0][1]["WECHATREBOT_UPDATE_ID"] == applied_35.update_id


def test_update_api_ab_download_install_and_confirm(monkeypatch, tmp_path: Path) -> None:
    from test_app_shell import _api, _wait_update_worker

    channel, private = _channel_and_key()
    root = tmp_path / "install"
    root.mkdir()
    target_version = "9.9.9"
    manifest_35, _ = _make_ab_release_bundle(tmp_path, channel, private, version=target_version)
    rel_35 = manifest_package_releases(manifest_35, channel)[0]

    api = _api(root)
    api._available_update = rel_35
    api._update_channel = channel
    api._lifecycle.force_stop_for_update = lambda: None
    api._window = SimpleNamespace(destroy=lambda: None)

    v35 = root / "versions" / target_version
    v35.mkdir(parents=True)
    (v35 / VERSION_MANIFEST_FILE).write_text("{}", encoding="utf-8")
    shell_exe = root / "shells" / "shell-1111111111111111" / SHELL_EXECUTABLE_NAME
    shell_exe.parent.mkdir(parents=True)
    shell_exe.write_bytes(b"shell")

    shell_exited = {"code": None}
    fake_proc = SimpleNamespace(poll=lambda: shell_exited["code"], args=[str(shell_exe)])
    monkeypatch.setenv("WECHATREBOT_FROZEN_SHELL", "1")
    monkeypatch.setattr(update_api.sys, "frozen", False, raising=False)
    monkeypatch.setattr(
        update_api,
        "prepare_ab_update",
        lambda r, c, rt, progress_callback=None: PreparedABUpdate(
            release=r,
            slot_name=target_version,
            shell_id="shell-1111111111111111",
            version_root=v35,
            shell_executable=shell_exe,
            working_root=root / "cache/layers",
        ),
    )
    monkeypatch.setattr(
        update_api,
        "apply_ab_update",
        lambda prepared, rt, current_version="": SimpleNamespace(
            update_id="e" * 32,
            process=fake_proc,
            version_root=v35,
            shell_executable=shell_exe,
        ),
    )
    monkeypatch.setattr(
        "wechatrebot_manager.windows_file_holders.file_holders",
        lambda _f: (_ for _ in ()).throw(AssertionError("AB mode must not check legacy EXE holders")),
    )

    assert api.download_update(target_version)["data"]["accepted"] is True
    ready = _wait_update_worker(api)
    assert ready["state"] == "ready"

    assert api.install_update(target_version, ready["confirmation_token"])["data"]["accepted"] is True
    done = _wait_update_worker(api)
    assert done["state"] == "restarting"
    assert getattr(api, "_update_is_ab") is True

    # If the spawned shell exits before the old window closes, AB mode resets without legacy file_holders scan.
    shell_exited["code"] = 1
    after_exit = api.get_update_status()["data"]
    assert after_exit["state"] == "failed"
    assert getattr(api, "_update_is_ab") is False

    # Confirm startup commits A/B slot without writing legacy startup-success flag or reading update-journal.
    monkeypatch.setattr(update_api, "confirm_slot_startup", lambda rt, update_id="": {
        "active": target_version, "active_version": target_version, "previous_version": "1.0.34", "pending_update_id": "",
    })
    cleaned = []
    monkeypatch.setattr(update_api, "cleanup_old_version_slots", lambda rt: cleaned.append(rt) or ())
    monkeypatch.setattr(
        update_api.threading,
        "Thread",
        lambda *, target, args=(), **_k: SimpleNamespace(start=lambda: target(*args)),
    )
    api._startup_update_id = "e" * 32
    api._startup_update_from = "1.0.34"
    api._startup_update_to = target_version
    api.confirm_update_startup()
    assert cleaned == [root.resolve()]
    assert not (root / "updates" / f"startup-success-{'e' * 32}.json").exists()
    assert api._update_result["ok"] is True and api._update_result["version"] == target_version


def test_ab_manifest_rejects_invalid_structures() -> None:
    channel, private = _channel_and_key()
    bad = _sign(
        {
            "schema_version": 1,
            "product": PRODUCT_ID,
            "channel": "stable",
            "version": "1.0.35",
            "ab_release": {"protocol": 2},
        },
        channel,
        private,
    )
    with pytest.raises(UpdateError, match="协议"):
        manifest_package_releases(bad, channel)


def test_ab_layered_extract_and_link_handles_windows_long_paths(tmp_path: Path) -> None:
    import shutil
    from wechatrebot_manager.install_paths import extended_windows_path

    # Create a deeply nested destination so target path exceeds Windows 260-char MAX_PATH.
    base = tmp_path / ("deep_" + "x" * 60) / ("nest_" + "y" * 60)
    deep_rel = (
        "app/astrbot/data/plugins/astrbot_plugin_office_assistant/"
        "word_renderer_js/dist/renderers/structured/"
        + ("subdir_" + "z" * 35 + "/")
        + "header-footer-content.js"
    )
    archive_info = _build_layer_zip(
        tmp_path / "long-code.zip",
        "code",
        {deep_rel: b"console.log('long-path-ok');"},
    )
    dest = base / "versions" / ".staging-12345678"
    assert len(str(dest / deep_rel)) > 270
    try:
        extended_windows_path(dest).mkdir(parents=True, exist_ok=True)
        records = extract_verified_layer(
            archive_info["archive"],
            dest,
            expected_layer="code",
            expected_id=archive_info["id"],
        )
        assert len(records) == 1
        fs_extracted = extended_windows_path(dest / deep_rel)
        assert fs_extracted.read_bytes() == b"console.log('long-path-ok');"
        assert sha256_file(dest / deep_rel) == records[0]["sha256"]
    finally:
        shutil.rmtree(extended_windows_path(base), ignore_errors=True)


def test_ab_prepare_and_apply_installs_missing_runtime_on_fresh_root(monkeypatch, tmp_path: Path) -> None:
    """Fresh or upgraded A/B roots without top-level legal/runtime-environment.json must stage runtime cleanly."""
    channel, private = _channel_and_key()
    rt_files = {
        "runtime/python/python.exe": b"MZ-python-313",
        "runtime/ffmpeg/bin/ffmpeg.exe": b"MZ-ffmpeg",
        "runtime/ffmpeg/bin/ffprobe.exe": b"MZ-ffprobe",
    }
    pkg_zip = tmp_path / "rt-pkg.zip"
    manifest_files = []
    runtime_entries = []
    with zipfile.ZipFile(pkg_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for rel, content in sorted(rt_files.items()):
            digest = hashlib.sha256(content).hexdigest().upper()
            zf.writestr(f"payload/{rel}", content)
            manifest_files.append({"path": rel, "sha256": digest})
            runtime_entries.append(RuntimeFile(rel, digest, len(content)))
        zf.writestr(
            "payload/release-manifest.json",
            manifest_raw := json.dumps(
                {"schema_version": 1, "status": "ready", "files": manifest_files}
            ).encode("utf-8"),
        )
    pkg_bytes = pkg_zip.read_bytes()
    pkg_sha = hashlib.sha256(pkg_bytes).hexdigest().upper()
    pkg_url = "https://updates.example.test/runtime-real-pkg.zip"
    rt_tuple = tuple(runtime_entries)
    pkg_id = runtime_content_id(rt_tuple)
    env_id = calc_environment_id("cp313", rt_tuple)
    env_doc = _sign(
        {
            "schema_version": 1,
            "product": "wechatrebot-runtime",
            "platform": "windows-x64",
            "channel": channel.channel,
            "python_abi": "cp313",
            "id": env_id,
            "packages": [
                {
                    "id": pkg_id,
                    "package": {
                        "url": pkg_url,
                        "format": "zip",
                        "size": len(pkg_bytes),
                        "sha256": pkg_sha,
                        "uncompressed_size": sum(len(v) for v in rt_files.values()) + len(manifest_raw),
                    },
                    "files": [item.as_dict() for item in rt_tuple],
                }
            ],
        },
        channel,
        private,
    )
    env_raw = json.dumps(env_doc).encode("utf-8")
    env_bundle = (env_raw, hashlib.sha256(env_raw).hexdigest().upper(), env_id)

    manifest, blobs = _make_ab_release_bundle(
        tmp_path,
        channel,
        private,
        version="1.0.34",
        env_bundle=env_bundle,
    )
    blobs[pkg_url] = pkg_bytes

    def fake_download(url, target, *, size, sha256, channel, progress_callback=None, mirrors=()):
        data = blobs[url]
        assert len(data) == size
        assert hashlib.sha256(data).hexdigest().upper() == sha256
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)

    monkeypatch.setattr("wechatrebot_manager.ab_update.download_verified", fake_download)
    monkeypatch.setattr("wechatrebot_manager.runtime_deployment.download_verified", fake_download)

    fresh_root = tmp_path / "fresh-ab-root"
    parsed = parse_update_manifest(manifest, channel, current_version="0.0.0")
    assert parsed is not None
    prepared = prepare_ab_update(parsed, channel, fresh_root)
    assert prepared.runtime_staging is not None
    applied = apply_ab_update(prepared, fresh_root, current_version="0.0.0", launch=False)
    assert (fresh_root / "runtime/python/python.exe").read_bytes() == b"MZ-python-313"
    assert (fresh_root / ENVIRONMENT_RECEIPT).is_file()
    assert applied.shell_executable.is_file()
