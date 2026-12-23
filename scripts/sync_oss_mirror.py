"""Sync signed GitHub Release assets and stable manifests to an Alibaba Cloud OSS mirror.

Uses only the Python standard library (OSS V1 HMAC-SHA1 signing + multipart upload for large files).
Never embeds credentials; reads bucket/endpoint/AK/SK from an external private JSON file.
"""
from __future__ import annotations

import argparse
import base64
from concurrent.futures import ThreadPoolExecutor, as_completed
import email.utils
import hashlib
import hmac
import http.client
import json
import mimetypes
import os
from pathlib import Path
import re
import ssl
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET


GITHUB_RELEASE_RE = re.compile(
    r"^https://github\.com/(?P<repo>[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)/releases/download/"
    r"(?P<tag>[^/?#]+)/(?P<name>[^/?#]+)$"
)
SINGLE_PUT_LIMIT = 64 * 1024 * 1024
PART_SIZE = 16 * 1024 * 1024
USER_AGENT = "WeChatReBot-OSS-Mirror/1"


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(4 * 1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest().upper()


def md5_b64(data: bytes) -> str:
    return base64.b64encode(hashlib.md5(data).digest()).decode("ascii")


def md5_file_b64(path: Path) -> str:
    digest = hashlib.md5()
    with path.open("rb") as handle:
        while chunk := handle.read(4 * 1024 * 1024):
            digest.update(chunk)
    return base64.b64encode(digest.digest()).decode("ascii")


def github_url_to_oss_key(url: str, *, prefix: str = "releases") -> str | None:
    match = GITHUB_RELEASE_RE.fullmatch(url.strip())
    if not match:
        return None
    clean_prefix = prefix.strip("/")
    tag, name = match.group("tag"), match.group("name")
    return f"{clean_prefix}/{tag}/{name}" if clean_prefix else f"{tag}/{name}"


def content_type_for(name: str) -> str:
    lower = name.lower()
    if lower.endswith(".json"):
        return "application/json; charset=utf-8"
    if lower.endswith(".sha256") or lower.endswith(".txt"):
        return "text/plain; charset=utf-8"
    if lower.endswith(".zip") or lower.endswith(".wrb"):
        return "application/octet-stream"
    guessed, _ = mimetypes.guess_type(name)
    return guessed or "application/octet-stream"


def cache_control_for(key: str) -> str:
    if key.endswith("/stable/stable.json") or key.startswith("latest/") or key.endswith("latest.json"):
        return "no-cache, max-age=0"
    return "public, max-age=31536000, immutable"


class OSSClient:
    def __init__(self, *, bucket: str, endpoint: str, access_key_id: str, access_key_secret: str, timeout: int = 120):
        self.bucket = bucket.strip()
        self.endpoint = endpoint.strip().removeprefix("https://").removeprefix("http://").strip("/")
        self.host = f"{self.bucket}.{self.endpoint}"
        self.ak = access_key_id.strip()
        self.sk = access_key_secret.strip().encode("utf-8")
        self.timeout = timeout
        self.ssl_context = ssl.create_default_context()

    def _sign(
        self,
        method: str,
        key: str,
        *,
        content_md5: str = "",
        content_type: str = "",
        date: str,
        oss_headers: dict[str, str] | None = None,
        subresource: str = "",
    ) -> str:
        canon_headers = ""
        if oss_headers:
            items = sorted((k.lower().strip(), v.strip()) for k, v in oss_headers.items())
            canon_headers = "".join(f"{k}:{v}\n" for k, v in items)
        canon_resource = f"/{self.bucket}/{key}" + (f"?{subresource}" if subresource else "")
        string_to_sign = f"{method}\n{content_md5}\n{content_type}\n{date}\n{canon_headers}{canon_resource}"
        signature = base64.b64encode(hmac.new(self.sk, string_to_sign.encode("utf-8"), hashlib.sha1).digest()).decode("ascii")
        return f"OSS {self.ak}:{signature}"

    def _request(
        self,
        method: str,
        key: str,
        *,
        body: bytes | None = None,
        content_md5: str = "",
        content_type: str = "",
        extra_headers: dict[str, str] | None = None,
        subresource: str = "",
        query: str = "",
    ) -> tuple[int, dict[str, str], bytes]:
        date = email.utils.formatdate(usegmt=True)
        extra = dict(extra_headers or {})
        oss_headers = {k: v for k, v in extra.items() if k.lower().startswith("x-oss-")}
        auth = self._sign(
            method,
            key,
            content_md5=content_md5,
            content_type=content_type,
            date=date,
            oss_headers=oss_headers,
            subresource=subresource,
        )
        headers = {
            "Host": self.host,
            "Date": date,
            "Authorization": auth,
            "User-Agent": USER_AGENT,
            **extra,
        }
        if content_md5:
            headers["Content-MD5"] = content_md5
        if content_type:
            headers["Content-Type"] = content_type
        if body is not None:
            headers["Content-Length"] = str(len(body))
        path = "/" + urllib.parse.quote(key, safe="/")
        qs = query or subresource
        if qs:
            path += "?" + qs
        conn = http.client.HTTPSConnection(self.host, timeout=self.timeout, context=self.ssl_context)
        try:
            conn.request(method, path, body=body, headers=headers)
            resp = conn.getresponse()
            data = resp.read()
            resp_headers = {k.lower(): v for k, v in resp.getheaders()}
            return resp.status, resp_headers, data
        finally:
            conn.close()

    def head(self, key: str) -> dict[str, str] | None:
        status, headers, _ = self._request("HEAD", key)
        if status == 404:
            return None
        if status != 200:
            raise RuntimeError(f"OSS HEAD {key} failed: HTTP {status}")
        return headers

    def put_file(self, key: str, path: Path, *, sha256: str) -> None:
        size = path.stat().st_size
        ctype = content_type_for(key)
        cache_control = cache_control_for(key)
        if size <= SINGLE_PUT_LIMIT:
            data = path.read_bytes()
            status, _, resp = self._request(
                "PUT",
                key,
                body=data,
                content_md5=md5_b64(data),
                content_type=ctype,
                extra_headers={
                    "Cache-Control": cache_control,
                    "x-oss-meta-sha256": sha256.upper(),
                },
            )
            if status not in {200, 201}:
                raise RuntimeError(f"OSS PUT {key} failed: HTTP {status} {resp[:300]!r}")
            return
        self._multipart_upload(key, path, sha256=sha256, content_type=ctype, cache_control=cache_control)

    def _multipart_upload(self, key: str, path: Path, *, sha256: str, content_type: str, cache_control: str) -> None:
        status, _, init_body = self._request(
            "POST",
            key,
            content_type=content_type,
            extra_headers={
                "Cache-Control": cache_control,
                "x-oss-meta-sha256": sha256.upper(),
            },
            subresource="uploads",
        )
        if status != 200:
            raise RuntimeError(f"OSS InitiateMultipartUpload {key} failed: HTTP {status} {init_body[:300]!r}")
        upload_id = ET.fromstring(init_body).findtext(".//{*}UploadId") or ET.fromstring(init_body).findtext(".//UploadId")
        if not upload_id:
            raise RuntimeError(f"OSS InitiateMultipartUpload {key} missing UploadId")
        parts: list[tuple[int, str]] = []
        try:
            with path.open("rb") as handle:
                part_num = 1
                while chunk := handle.read(PART_SIZE):
                    sub = f"partNumber={part_num}&uploadId={upload_id}"
                    st, hdrs, resp = self._request("PUT", key, body=chunk, content_md5=md5_b64(chunk), subresource=sub)
                    if st != 200 or "etag" not in hdrs:
                        raise RuntimeError(f"OSS UploadPart {key}#{part_num} failed: HTTP {st} {resp[:300]!r}")
                    parts.append((part_num, hdrs["etag"]))
                    part_num += 1
            xml_parts = "".join(
                f"<Part><PartNumber>{num}</PartNumber><ETag>{etag}</ETag></Part>" for num, etag in parts
            )
            complete_body = f"<CompleteMultipartUpload>{xml_parts}</CompleteMultipartUpload>".encode("utf-8")
            st, _, resp = self._request(
                "POST",
                key,
                body=complete_body,
                content_type="application/xml",
                subresource=f"uploadId={upload_id}",
            )
            if st != 200:
                raise RuntimeError(f"OSS CompleteMultipartUpload {key} failed: HTTP {st} {resp[:300]!r}")
        except Exception:
            try:
                self._request("DELETE", key, subresource=f"uploadId={upload_id}")
            except Exception:
                pass
            raise


def index_local_caches(cache_dirs: list[Path]) -> tuple[dict[str, Path], dict[str, Path]]:
    """Index local files by exact filename and by embedded 64-hex SHA-256."""
    by_name: dict[str, Path] = {}
    by_sha: dict[str, Path] = {}
    sha_re = re.compile(r"([0-9A-Fa-f]{64})")
    for root in cache_dirs:
        if not root.exists():
            continue
        for item in root.rglob("*"):
            if not item.is_file():
                continue
            by_name.setdefault(item.name, item)
            matched = sha_re.search(item.stem)
            if matched:
                by_sha.setdefault(matched.group(1).upper(), item)
    return by_name, by_sha


def collect_release_items(stable_path: Path | None, runtime_path: Path | None) -> list[dict]:
    """Collect unique (url, key, size, sha256) items referenced by manifests."""
    items: dict[str, dict] = {}

    def add_pkg(pkg: dict | None) -> None:
        if not isinstance(pkg, dict):
            return
        url = str(pkg.get("url") or "").strip()
        key = github_url_to_oss_key(url)
        if not key:
            return
        items[key] = {
            "url": url,
            "key": key,
            "size": int(pkg["size"]),
            "sha256": str(pkg["sha256"]).upper(),
        }

    if runtime_path and runtime_path.is_file():
        rt = json.loads(runtime_path.read_text(encoding="utf-8-sig"))
        for entry in rt.get("packages", []):
            add_pkg(entry.get("package"))

    if stable_path and stable_path.is_file():
        st = json.loads(stable_path.read_text(encoding="utf-8-sig"))
        add_pkg(st.get("package"))
        add_pkg(st.get("runtime_environment"))
        ab = st.get("ab_release") or {}
        if isinstance(ab, dict):
            shell = ab.get("shell") or {}
            add_pkg(shell.get("package"))
            for layer in (ab.get("layers") or {}).values():
                if isinstance(layer, dict):
                    add_pkg(layer.get("package"))
        for inc in st.get("incremental_packages") or []:
            add_pkg(inc)

    return list(items.values())


def download_verified(url: str, target: Path, *, expected_size: int, expected_sha256: str) -> None:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "*/*"})
    for attempt in range(4):
        try:
            digest = hashlib.sha256()
            received = 0
            with urllib.request.urlopen(req, timeout=120) as resp, target.open("wb") as out:
                while chunk := resp.read(2 * 1024 * 1024):
                    out.write(chunk)
                    digest.update(chunk)
                    received += len(chunk)
            if received != expected_size:
                raise RuntimeError(f"Size mismatch for {url}: got {received}, expected {expected_size}")
            actual = digest.hexdigest().upper()
            if actual != expected_sha256.upper():
                raise RuntimeError(f"SHA-256 mismatch for {url}: got {actual}, expected {expected_sha256}")
            return
        except Exception:
            target.unlink(missing_ok=True)
            if attempt == 3:
                raise
            time.sleep(2 * (attempt + 1))


def sync_one(
    client: OSSClient,
    item: dict,
    *,
    by_name: dict[str, Path],
    by_sha: dict[str, Path],
    temp_dir: Path,
) -> tuple[str, str]:
    key = item["key"]
    expected_size = item["size"]
    expected_sha = item["sha256"].upper()

    existing = client.head(key)
    if (
        existing is not None
        and int(existing.get("content-length") or -1) == expected_size
        and (existing.get("x-oss-meta-sha256") or "").upper() == expected_sha
    ):
        return key, "skipped"

    filename = key.rsplit("/", 1)[-1]
    local: Path | None = None
    for candidate in (by_sha.get(expected_sha), by_name.get(filename)):
        if candidate is not None and candidate.is_file() and candidate.stat().st_size == expected_size:
            if sha256_file(candidate) == expected_sha:
                local = candidate
                break

    if local is None:
        local = temp_dir / f"{expected_sha}-{filename}"
        download_verified(item["url"], local, expected_size=expected_size, expected_sha256=expected_sha)
        source = "downloaded"
    else:
        source = "cached"

    for attempt in range(3):
        try:
            client.put_file(key, local, sha256=expected_sha)
            return key, f"uploaded({source})"
        except Exception:
            if attempt == 2:
                raise
            time.sleep(2 * (attempt + 1))
    return key, "failed"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Sync signed GitHub Release artifacts to Alibaba Cloud OSS mirror.")
    parser.add_argument("--config", type=Path, required=True, help="Private OSS JSON config (bucket, endpoint, AK/SK)")
    parser.add_argument("--stable-manifest", type=Path, help="Local signed stable.json to sync & publish LAST")
    parser.add_argument("--runtime-manifest", type=Path, help="Local signed runtime-environment.json")
    parser.add_argument("--cache-dir", type=Path, action="append", default=[], help="Local artifact/cache dirs")
    parser.add_argument(
        "--extra",
        action="append",
        default=[],
        help="Additional file mapping as oss_key=local_path (e.g. latest/WeChatReBot-Setup-Windows-x64.zip=...)",
    )
    parser.add_argument("--workers", type=int, default=8)
    args = parser.parse_args(argv)

    cfg = json.loads(args.config.expanduser().resolve().read_text(encoding="utf-8-sig"))
    client = OSSClient(
        bucket=cfg["bucket"],
        endpoint=cfg["endpoint"],
        access_key_id=cfg["access_key_id"],
        access_key_secret=cfg["access_key_secret"],
    )

    items = collect_release_items(args.stable_manifest, args.runtime_manifest)
    cache_dirs = list(args.cache_dir)
    for manifest_file in (args.stable_manifest, args.runtime_manifest):
        if manifest_file and manifest_file.is_file():
            cache_dirs.append(manifest_file.parent)
    by_name, by_sha = index_local_caches(cache_dirs)

    stats = {"skipped": 0, "uploaded(cached)": 0, "uploaded(downloaded)": 0}
    total = len(items)
    print(f"Syncing {total} referenced release objects to oss://{client.bucket} ...", flush=True)
    with tempfile.TemporaryDirectory(prefix="wrb-oss-sync-") as tmp:
        temp_dir = Path(tmp)
        with ThreadPoolExecutor(max_workers=max(1, args.workers)) as pool:
            futures = {
                pool.submit(sync_one, client, item, by_name=by_name, by_sha=by_sha, temp_dir=temp_dir): item
                for item in items
            }
            done = 0
            for future in as_completed(futures):
                key, outcome = future.result()
                stats[outcome] = stats.get(outcome, 0) + 1
                done += 1
                if done == total or done % 25 == 0 or not outcome.startswith("skipped"):
                    if done == total or done % 25 == 0 or total <= 20:
                        print(f"  [{done}/{total}] {outcome}: {key}", flush=True)

    # Sync extra explicit files (e.g., payload.wrb, online installer ZIP, latest/ fixed link, stable-<ver>.json)
    for spec in args.extra:
        if "=" not in spec:
            raise ValueError(f"--extra must be oss_key=local_path, got: {spec}")
        oss_key, raw_path = spec.split("=", 1)
        oss_key = oss_key.strip().lstrip("/")
        local_path = Path(raw_path).expanduser().resolve()
        if not local_path.is_file():
            raise FileNotFoundError(f"Extra file not found: {local_path}")
        digest = sha256_file(local_path)
        size = local_path.stat().st_size
        existing = client.head(oss_key)
        if (
            existing is not None
            and int(existing.get("content-length") or -1) == size
            and (existing.get("x-oss-meta-sha256") or "").upper() == digest
        ):
            print(f"  [extra] skipped: {oss_key}", flush=True)
        else:
            client.put_file(oss_key, local_path, sha256=digest)
            print(f"  [extra] uploaded ({size / 1048576:.2f} MB): {oss_key}", flush=True)

    # Publish stable/stable.json LAST so clients never observe a manifest referencing missing objects.
    if args.stable_manifest and args.stable_manifest.is_file():
        stable_sha = sha256_file(args.stable_manifest)
        client.put_file("releases/stable/stable.json", args.stable_manifest, sha256=stable_sha)
        print(f"  [stable] uploaded: releases/stable/stable.json ({stable_sha[:16]}...)", flush=True)

    print(json.dumps({"ok": True, "bucket": client.bucket, "total_referenced": total, "stats": stats}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
    raise SystemExit(main())
