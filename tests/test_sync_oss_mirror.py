from __future__ import annotations

import hashlib
import importlib.util
import json
from pathlib import Path
import sys
import threading
import time
import xml.etree.ElementTree as ET

import pytest


def _sync_module():
    script = Path(__file__).parents[1] / "scripts" / "sync_oss_mirror.py"
    spec = importlib.util.spec_from_file_location("sync_oss_mirror", script)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _write_hashed(path: Path, data: bytes) -> tuple[int, str]:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return len(data), hashlib.sha256(data).hexdigest().upper()


def _client(mod, **overrides):
    kwargs = {
        "bucket": "test-bucket",
        "endpoint": "oss-cn-shanghai.aliyuncs.com",
        "access_key_id": "test-ak",
        "access_key_secret": "test-sk",
        "retry_base_delay": 0.0,
    }
    kwargs.update(overrides)
    return mod.OSSClient(**kwargs)


def test_multipart_upload_uses_2mb_defaults_and_concurrent_ordered_parts(tmp_path: Path):
    mod = _sync_module()
    default_client = _client(mod)
    assert default_client.part_size == 2 * 1024 * 1024
    assert default_client.single_put_limit == 8 * 1024 * 1024
    assert default_client.part_workers == 4
    assert default_client.max_retries == 5

    part_size = mod.MIN_PART_SIZE
    payload = bytes((idx % 251) for idx in range(part_size * 3 + part_size // 2))
    file_path = tmp_path / "payload.wrb"
    _, expected_sha = _write_hashed(file_path, payload)

    client = _client(mod, part_size=part_size, single_put_limit=part_size, part_workers=3)
    lock = threading.Lock()
    uploaded_parts: dict[int, tuple[bytes, str]] = {}
    complete_xml: list[bytes] = []
    init_headers: dict[str, str] = {}
    active_parts = 0
    max_concurrent_parts = 0

    def fake_request(method, key, *, body=None, content_md5="", content_type="", extra_headers=None, subresource="", query=""):
        nonlocal active_parts, max_concurrent_parts
        if method == "POST" and subresource == "uploads":
            init_headers.update(extra_headers or {})
            return 200, {}, b"<InitiateMultipartUploadResult><UploadId>up-123</UploadId></InitiateMultipartUploadResult>"
        if method == "PUT" and "partNumber=" in subresource:
            num = int(subresource.split("partNumber=")[1].split("&")[0])
            with lock:
                active_parts += 1
                max_concurrent_parts = max(max_concurrent_parts, active_parts)
            try:
                # Delay lower part numbers slightly so completion arrives out of order.
                time.sleep(0.015 * (5 - num))
                with lock:
                    uploaded_parts[num] = (body or b"", content_md5)
            finally:
                with lock:
                    active_parts -= 1
            return 200, {"etag": f'"etag-{num}"'}, b""
        if method == "POST" and subresource == "uploadId=up-123":
            complete_xml.append(body or b"")
            return 200, {}, b"<CompleteMultipartUploadResult/>"
        raise AssertionError(f"Unexpected request: {method} {key}?{subresource}")

    client._request = fake_request  # type: ignore[method-assign]
    client.put_file("releases/v1.0.53/payload.wrb", file_path, sha256=expected_sha)

    assert init_headers["x-oss-meta-sha256"] == expected_sha
    assert init_headers["Cache-Control"] == "public, max-age=31536000, immutable"
    assert max_concurrent_parts >= 2
    assert sorted(uploaded_parts.keys()) == [1, 2, 3, 4]

    reconstructed = b"".join(uploaded_parts[i][0] for i in [1, 2, 3, 4])
    assert reconstructed == payload
    for i in [1, 2, 3, 4]:
        assert uploaded_parts[i][1] == mod.md5_b64(uploaded_parts[i][0])

    assert len(complete_xml) == 1
    root = ET.fromstring(complete_xml[0])
    numbers = [int(node.findtext("PartNumber") or "0") for node in root.findall("Part")]
    etags = [node.findtext("ETag") for node in root.findall("Part")]
    assert numbers == [1, 2, 3, 4]
    assert etags == ['"etag-1"', '"etag-2"', '"etag-3"', '"etag-4"']


def test_multipart_upload_retries_transient_part_timeout_and_503(tmp_path: Path):
    mod = _sync_module()
    part_size = mod.MIN_PART_SIZE
    file_path = tmp_path / "installer.zip"
    _, expected_sha = _write_hashed(file_path, b"A" * (part_size * 2 + 123))

    client = _client(mod, part_size=part_size, single_put_limit=part_size, part_workers=2, max_retries=4)
    lock = threading.Lock()
    attempts: dict[int, int] = {}
    aborted: list[str] = []

    def fake_request(method, key, *, body=None, content_md5="", content_type="", extra_headers=None, subresource="", query=""):
        if method == "POST" and subresource == "uploads":
            return 200, {}, b"<InitiateMultipartUploadResult><UploadId>up-retry</UploadId></InitiateMultipartUploadResult>"
        if method == "PUT" and "partNumber=" in subresource:
            num = int(subresource.split("partNumber=")[1].split("&")[0])
            with lock:
                attempts[num] = attempts.get(num, 0) + 1
                cur = attempts[num]
            if num == 2 and cur == 1:
                raise TimeoutError("The write operation timed out")
            if num == 2 and cur == 2:
                return 503, {}, b"Service Unavailable"
            return 200, {"etag": f'"ok-{num}"'}, b""
        if method == "POST" and subresource == "uploadId=up-retry":
            return 200, {}, b"<CompleteMultipartUploadResult/>"
        if method == "DELETE":
            aborted.append(subresource)
            return 204, {}, b""
        raise AssertionError(f"Unexpected request: {method} {key}?{subresource}")

    client._request = fake_request  # type: ignore[method-assign]
    client.put_file("releases/v1.0.53/installer.zip", file_path, sha256=expected_sha)

    assert attempts[1] == 1
    assert attempts[2] == 3
    assert attempts[3] == 1
    assert aborted == []


def test_multipart_upload_aborts_on_unrecoverable_part_error(tmp_path: Path):
    mod = _sync_module()
    part_size = mod.MIN_PART_SIZE
    file_path = tmp_path / "broken.wrb"
    _, expected_sha = _write_hashed(file_path, b"B" * (part_size * 2 + 5))

    client = _client(mod, part_size=part_size, single_put_limit=part_size, part_workers=2, max_retries=3)
    aborted: list[str] = []

    def fake_request(method, key, *, body=None, content_md5="", content_type="", extra_headers=None, subresource="", query=""):
        if method == "POST" and subresource == "uploads":
            return 200, {}, b"<InitiateMultipartUploadResult><UploadId>up-abort</UploadId></InitiateMultipartUploadResult>"
        if method == "PUT" and "partNumber=2&" in subresource:
            return 403, {}, b"AccessDenied"
        if method == "PUT" and "partNumber=" in subresource:
            return 200, {"etag": '"ok"'}, b""
        if method == "DELETE":
            aborted.append(subresource)
            return 204, {}, b""
        raise AssertionError(f"Unexpected request: {method} {key}?{subresource}")

    client._request = fake_request  # type: ignore[method-assign]
    with pytest.raises(RuntimeError, match="OSS UploadPart .* failed: HTTP 403"):
        client.put_file("releases/v1.0.53/broken.wrb", file_path, sha256=expected_sha)

    assert aborted == ["uploadId=up-abort"]


def test_single_put_retries_transient_errors(tmp_path: Path):
    mod = _sync_module()
    file_path = tmp_path / "small.json"
    data = b'{"ok":true}'
    _, expected_sha = _write_hashed(file_path, data)

    client = _client(mod, max_retries=4)
    calls = 0
    seen_headers: dict[str, str] = {}

    def fake_request(method, key, *, body=None, content_md5="", content_type="", extra_headers=None, subresource="", query=""):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise ConnectionResetError("connection reset by peer")
        if calls == 2:
            return 502, {}, b"Bad Gateway"
        assert content_md5 == mod.md5_b64(data)
        assert body == data
        seen_headers.update(extra_headers or {})
        return 200, {}, b""

    client._request = fake_request  # type: ignore[method-assign]
    client.put_file("releases/stable/stable.json", file_path, sha256=expected_sha)

    assert calls == 3
    assert seen_headers["x-oss-meta-sha256"] == expected_sha
    assert seen_headers["Cache-Control"] == "no-cache, max-age=0"


def _make_release_dir(tmp_path: Path, *, include_online_installer: bool) -> Path:
    release_dir = tmp_path / "publish-github-1.0.53"
    rt_size, rt_sha = _write_hashed(
        release_dir / "runtime-environment.json",
        json.dumps(
            {
                "packages": [
                    {
                        "package": {
                            "url": "https://github.com/owner/repo/releases/download/v1.0.30/runtime-abc.zip",
                            "size": 100,
                            "sha256": "A" * 64,
                        }
                    }
                ]
            }
        ).encode("utf-8"),
    )
    code_size, code_sha = _write_hashed(release_dir / "layers" / "wechatrebot-1.0.53-code-111111111111.zip", b"code-zip")
    stable_payload = {
        "version": "1.0.53",
        "runtime_environment": {
            "url": "https://github.com/owner/repo/releases/download/v1.0.53/runtime-environment.json",
            "size": rt_size,
            "sha256": rt_sha,
        },
        "ab_release": {
            "layers": {
                "code": {
                    "package": {
                        "url": "https://github.com/owner/repo/releases/download/v1.0.53/wechatrebot-1.0.53-code-111111111111.zip",
                        "size": code_size,
                        "sha256": code_sha,
                    }
                }
            }
        },
    }
    stable_size, stable_sha = _write_hashed(
        release_dir / "update" / "stable.json",
        json.dumps(stable_payload).encode("utf-8"),
    )

    assets = [
        {"path": "runtime-environment.json", "size": rt_size, "sha256": rt_sha},
        {"path": "layers/wechatrebot-1.0.53-code-111111111111.zip", "size": code_size, "sha256": code_sha},
    ]
    if include_online_installer:
        inst_name = "WeChatReBot-1.0.53-Windows-x64-online-deadbeef0001.zip"
        inst_size, inst_sha = _write_hashed(release_dir / "distribution" / inst_name, b"online-installer-zip")
        sha_size, sha_sha = _write_hashed(
            release_dir / "distribution" / f"{inst_name}.sha256",
            f"{inst_sha}  {inst_name}\n".encode("utf-8"),
        )
        wrb_size, wrb_sha = _write_hashed(release_dir / "payloads" / "WeChatReBot-1.0.53-payload-feedface0001.wrb", b"payload-wrb")
        assets.extend(
            [
                {"path": f"distribution/{inst_name}", "size": inst_size, "sha256": inst_sha},
                {"path": f"distribution/{inst_name}.sha256", "size": sha_size, "sha256": sha_sha},
                {"path": "payloads/WeChatReBot-1.0.53-payload-feedface0001.wrb", "size": wrb_size, "sha256": wrb_sha},
            ]
        )

    candidate = {
        "version": "1.0.53",
        "manifest": {"path": "update/stable.json", "size": stable_size, "sha256": stable_sha},
        "assets": assets,
    }
    (release_dir / "publish-candidate.json").write_text(json.dumps(candidate), encoding="utf-8")
    (release_dir / "publication-receipt.json").write_text(json.dumps({"tag": "v1.0.53"}), encoding="utf-8")
    return release_dir


def test_collect_release_dir_plan_full_and_layered(tmp_path: Path):
    mod = _sync_module()

    full_dir = _make_release_dir(tmp_path / "full", include_online_installer=True)
    full_plan = mod.collect_release_dir_plan(full_dir)
    full_keys = [entry["key"] for entry in full_plan["extra_files"]]
    assert full_plan["tag"] == "v1.0.53"
    assert "releases/v1.0.53/WeChatReBot-1.0.53-payload-feedface0001.wrb" in full_keys
    assert "releases/v1.0.53/WeChatReBot-1.0.53-Windows-x64-online-deadbeef0001.zip" in full_keys
    assert "latest/WeChatReBot-Setup-Windows-x64.zip" in full_keys
    assert "latest/WeChatReBot-Setup-Windows-x64.zip.sha256" in full_keys
    assert "releases/v1.0.53/stable-1.0.53.json" in full_keys

    layered_dir = _make_release_dir(tmp_path / "layered", include_online_installer=False)
    layered_plan = mod.collect_release_dir_plan(layered_dir)
    layered_keys = [entry["key"] for entry in layered_plan["extra_files"]]
    assert "releases/v1.0.53/stable-1.0.53.json" in layered_keys
    assert not any(key.startswith("latest/") for key in layered_keys)


def test_main_release_dir_uploads_stable_last_and_supports_dry_run(tmp_path: Path, monkeypatch, capsys):
    mod = _sync_module()
    release_dir = _make_release_dir(tmp_path / "run", include_online_installer=True)
    cfg_path = tmp_path / "oss-config.json"
    cfg_path.write_text(
        json.dumps(
            {
                "bucket": "unit-bucket",
                "endpoint": "oss-cn-shanghai.aliyuncs.com",
                "access_key_id": "ak",
                "access_key_secret": "sk",
            }
        ),
        encoding="utf-8",
    )

    remote_objects: dict[str, tuple[int, str]] = {
        "releases/v1.0.30/runtime-abc.zip": (100, "A" * 64),
    }
    uploaded_order: list[str] = []
    lock = threading.Lock()

    def fake_request(self, method, key, *, body=None, content_md5="", content_type="", extra_headers=None, subresource="", query=""):
        if method == "HEAD":
            existing = remote_objects.get(key)
            if existing is None:
                return 404, {}, b""
            return 200, {"content-length": str(existing[0]), "x-oss-meta-sha256": existing[1]}, b""
        if method == "PUT":
            with lock:
                uploaded_order.append(key)
                remote_objects[key] = (len(body or b""), (extra_headers or {}).get("x-oss-meta-sha256", ""))
            return 200, {}, b""
        raise AssertionError(f"Unexpected request: {method} {key}")

    monkeypatch.setattr(mod.OSSClient, "_request", fake_request)

    rc_dry = mod.main(["--config", str(cfg_path), "--release-dir", str(release_dir), "--dry-run", "--workers", "2"])
    assert rc_dry == 0
    assert uploaded_order == []
    dry_summary = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert dry_summary["dry_run"] is True
    assert dry_summary["stats"]["skipped"] == 1
    assert dry_summary["stats"]["would-upload(cached)"] == 2
    assert dry_summary["extra_stats"]["would-upload"] == 6
    assert dry_summary["stable"] == "would-upload"

    rc_real = mod.main(["--config", str(cfg_path), "--release-dir", str(release_dir), "--workers", "2"])
    assert rc_real == 0
    real_summary = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert real_summary["ok"] is True
    assert real_summary["stats"]["skipped"] == 1
    assert real_summary["stats"]["uploaded(cached)"] == 2
    assert real_summary["extra_stats"]["uploaded"] == 6
    assert real_summary["stable"] == "uploaded"
    assert uploaded_order[-1] == "releases/stable/stable.json"
    assert "releases/v1.0.30/runtime-abc.zip" not in uploaded_order
    assert "latest/WeChatReBot-Setup-Windows-x64.zip" in uploaded_order
