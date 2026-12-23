"""Sync signed GitHub Release assets and stable manifests to an Alibaba Cloud OSS mirror.

Uses only the Python standard library (OSS V1 HMAC-SHA1 signing + concurrent multipart upload).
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
from xml.sax.saxutils import escape as escape_xml


GITHUB_RELEASE_RE = re.compile(
    r"^https://github\.com/(?P<repo>[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)/releases/download/"
    r"(?P<tag>[^/?#]+)/(?P<name>[^/?#]+)$"
)
ONLINE_INSTALLER_ZIP_RE = re.compile(r"^WeChatReBot-[^-]+-Windows-x64-online-[0-9A-Fa-f]+\.zip$")
SINGLE_PUT_LIMIT = 8 * 1024 * 1024
DEFAULT_PART_SIZE = 2 * 1024 * 1024
PART_SIZE = DEFAULT_PART_SIZE
MIN_PART_SIZE = 100 * 1024
DEFAULT_PART_WORKERS = 4
DEFAULT_TIMEOUT = 60
DEFAULT_RETRIES = 5
TRANSIENT_HTTP_STATUSES = frozenset({408, 429, 500, 502, 503, 504})
DEFAULT_LATEST_INSTALLER_KEY = "latest/WeChatReBot-Setup-Windows-x64.zip"
USER_AGENT = "WeChatReBot-OSS-Mirror/2"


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
    def __init__(
        self,
        *,
        bucket: str,
        endpoint: str,
        access_key_id: str,
        access_key_secret: str,
        timeout: int = DEFAULT_TIMEOUT,
        part_size: int = DEFAULT_PART_SIZE,
        part_workers: int = DEFAULT_PART_WORKERS,
        max_retries: int = DEFAULT_RETRIES,
        single_put_limit: int = SINGLE_PUT_LIMIT,
        retry_base_delay: float = 1.0,
    ):
        if part_size < MIN_PART_SIZE:
            raise ValueError(f"part_size must be at least {MIN_PART_SIZE} bytes, got {part_size}")
        if part_workers < 1:
            raise ValueError(f"part_workers must be >= 1, got {part_workers}")
        if max_retries < 1:
            raise ValueError(f"max_retries must be >= 1, got {max_retries}")
        self.bucket = bucket.strip()
        self.endpoint = endpoint.strip().removeprefix("https://").removeprefix("http://").strip("/")
        self.host = f"{self.bucket}.{self.endpoint}"
        self.ak = access_key_id.strip()
        self.sk = access_key_secret.strip().encode("utf-8")
        self.timeout = timeout
        self.part_size = part_size
        self.part_workers = part_workers
        self.max_retries = max_retries
        self.single_put_limit = single_put_limit
        self.retry_base_delay = max(0.0, float(retry_base_delay))
        self.ssl_context = ssl.create_default_context()

    def _retry_sleep(self, attempt: int) -> None:
        if self.retry_base_delay <= 0:
            return
        time.sleep(min(self.retry_base_delay * (2 ** attempt), 15.0))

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

    def _request_with_retry(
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
        last_exc: Exception | None = None
        last_resp: tuple[int, dict[str, str], bytes] | None = None
        for attempt in range(self.max_retries):
            try:
                status, headers, data = self._request(
                    method,
                    key,
                    body=body,
                    content_md5=content_md5,
                    content_type=content_type,
                    extra_headers=extra_headers,
                    subresource=subresource,
                    query=query,
                )
            except (OSError, TimeoutError, http.client.HTTPException) as exc:
                last_exc = exc
                if attempt + 1 >= self.max_retries:
                    raise
                self._retry_sleep(attempt)
                continue
            last_resp = (status, headers, data)
            if status not in TRANSIENT_HTTP_STATUSES or attempt + 1 >= self.max_retries:
                return status, headers, data
            self._retry_sleep(attempt)
        if last_resp is not None:
            return last_resp
        assert last_exc is not None
        raise last_exc

    def head(self, key: str) -> dict[str, str] | None:
        status, headers, _ = self._request_with_retry("HEAD", key)
        if status == 404:
            return None
        if status != 200:
            raise RuntimeError(f"OSS HEAD {key} failed: HTTP {status}")
        return headers

    def put_file(self, key: str, path: Path, *, sha256: str) -> None:
        size = path.stat().st_size
        ctype = content_type_for(key)
        cache_control = cache_control_for(key)
        if size <= self.single_put_limit:
            data = path.read_bytes()
            status, _, resp = self._request_with_retry(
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
        size = path.stat().st_size
        part_specs: list[tuple[int, int, int]] = []
        offset = 0
        part_num = 1
        while offset < size:
            length = min(self.part_size, size - offset)
            part_specs.append((part_num, offset, length))
            offset += length
            part_num += 1

        status, _, init_body = self._request_with_retry(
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
        init_root = ET.fromstring(init_body)
        upload_id = init_root.findtext(".//{*}UploadId") or init_root.findtext(".//UploadId")
        if not upload_id:
            raise RuntimeError(f"OSS InitiateMultipartUpload {key} missing UploadId")

        def upload_part(spec: tuple[int, int, int]) -> tuple[int, str, int]:
            num, part_offset, length = spec
            with path.open("rb") as handle:
                handle.seek(part_offset)
                chunk = handle.read(length)
            sub = f"partNumber={num}&uploadId={upload_id}"
            st, hdrs, resp = self._request_with_retry(
                "PUT",
                key,
                body=chunk,
                content_md5=md5_b64(chunk),
                subresource=sub,
            )
            if st != 200 or "etag" not in hdrs:
                raise RuntimeError(f"OSS UploadPart {key}#{num} failed: HTTP {st} {resp[:300]!r}")
            return num, hdrs["etag"], length

        started = time.monotonic()
        total_parts = len(part_specs)
        progress_step = max(1, total_parts // 4)
        parts: list[tuple[int, str]] = []
        uploaded_bytes = 0
        try:
            max_workers = min(self.part_workers, total_parts)
            with ThreadPoolExecutor(max_workers=max_workers) as pool:
                futures = [pool.submit(upload_part, spec) for spec in part_specs]
                try:
                    for completed, future in enumerate(as_completed(futures), start=1):
                        num, etag, length = future.result()
                        parts.append((num, etag))
                        uploaded_bytes += length
                        if total_parts >= 4 and (completed % progress_step == 0 or completed == total_parts):
                            elapsed = max(time.monotonic() - started, 0.001)
                            rate = (uploaded_bytes / 1048576) / elapsed
                            print(
                                f"  [multipart] {key}: {completed}/{total_parts} parts "
                                f"({uploaded_bytes / 1048576:.1f}/{size / 1048576:.1f} MB, {rate:.2f} MB/s)",
                                flush=True,
                            )
                except Exception:
                    for pending in futures:
                        pending.cancel()
                    raise

            parts.sort(key=lambda item: item[0])
            xml_parts = "".join(
                f"<Part><PartNumber>{num}</PartNumber><ETag>{escape_xml(etag)}</ETag></Part>"
                for num, etag in parts
            )
            complete_body = f"<CompleteMultipartUpload>{xml_parts}</CompleteMultipartUpload>".encode("utf-8")
            st, _, resp = self._request_with_retry(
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
                self._request_with_retry("DELETE", key, subresource=f"uploadId={upload_id}")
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


def _object_matches(existing: dict[str, str] | None, *, expected_size: int, expected_sha256: str) -> bool:
    return (
        existing is not None
        and int(existing.get("content-length") or -1) == expected_size
        and (existing.get("x-oss-meta-sha256") or "").upper() == expected_sha256.upper()
    )


def collect_release_dir_plan(
    release_dir: Path,
    *,
    prefix: str = "releases",
    latest_installer_key: str = DEFAULT_LATEST_INSTALLER_KEY,
) -> dict:
    """Discover signed manifests, versioned assets, and latest installer from a publish output directory."""
    root = release_dir.expanduser().resolve()
    candidate_path = root / "publish-candidate.json"
    if not candidate_path.is_file():
        raise FileNotFoundError(f"Release directory missing publish-candidate.json: {candidate_path}")
    candidate = json.loads(candidate_path.read_text(encoding="utf-8-sig"))
    version = str(candidate.get("version") or "").strip()
    if not version:
        raise ValueError(f"publish-candidate.json missing version: {candidate_path}")

    tag = f"v{version}"
    receipt_path = root / "publication-receipt.json"
    if receipt_path.is_file():
        receipt = json.loads(receipt_path.read_text(encoding="utf-8-sig"))
        receipt_tag = str(receipt.get("tag") or "").strip()
        if receipt_tag:
            tag = receipt_tag

    clean_prefix = prefix.strip("/")
    tag_prefix = f"{clean_prefix}/{tag}" if clean_prefix else tag

    manifest_info = candidate.get("manifest") or {}
    manifest_rel = str(manifest_info.get("path") or "").strip()
    if not manifest_rel:
        raise ValueError(f"publish-candidate.json missing manifest.path: {candidate_path}")
    stable_manifest = (root / manifest_rel).resolve()
    if not stable_manifest.is_file():
        raise FileNotFoundError(f"Release stable manifest not found: {stable_manifest}")
    stable_sha = sha256_file(stable_manifest)
    expected_manifest_sha = str(manifest_info.get("sha256") or "").strip().upper()
    if expected_manifest_sha and stable_sha != expected_manifest_sha:
        raise ValueError(
            f"Stable manifest SHA-256 mismatch for {stable_manifest}: got {stable_sha}, expected {expected_manifest_sha}"
        )

    runtime_manifest: Path | None = None
    extra_files: list[dict] = []
    asset_by_name: dict[str, tuple[Path, int, str]] = {}

    for entry in candidate.get("assets") or []:
        rel = str(entry.get("path") or "").strip()
        if not rel:
            continue
        local_path = (root / rel).resolve()
        if not local_path.is_file():
            raise FileNotFoundError(f"Release asset not found: {local_path}")
        actual_size = local_path.stat().st_size
        expected_size = int(entry.get("size") or actual_size)
        if actual_size != expected_size:
            raise ValueError(f"Release asset size mismatch for {local_path}: got {actual_size}, expected {expected_size}")
        actual_sha = sha256_file(local_path)
        expected_sha = str(entry.get("sha256") or "").strip().upper()
        if expected_sha and actual_sha != expected_sha:
            raise ValueError(f"Release asset SHA-256 mismatch for {local_path}: got {actual_sha}, expected {expected_sha}")
        asset_by_name[local_path.name] = (local_path, actual_size, actual_sha)
        if local_path.name == "runtime-environment.json":
            runtime_manifest = local_path
        extra_files.append(
            {
                "key": f"{tag_prefix}/{local_path.name}",
                "path": local_path,
                "size": actual_size,
                "sha256": actual_sha,
            }
        )

    if runtime_manifest is None:
        fallback_rt = root / "runtime-environment.json"
        if fallback_rt.is_file():
            runtime_manifest = fallback_rt.resolve()

    clean_latest_key = latest_installer_key.strip().lstrip("/")
    if clean_latest_key:
        for name, (local_path, actual_size, actual_sha) in asset_by_name.items():
            if not ONLINE_INSTALLER_ZIP_RE.fullmatch(name):
                continue
            extra_files.append(
                {
                    "key": clean_latest_key,
                    "path": local_path,
                    "size": actual_size,
                    "sha256": actual_sha,
                }
            )
            sha_name = f"{name}.sha256"
            if sha_name in asset_by_name:
                sha_path, sha_size, sha_digest = asset_by_name[sha_name]
            else:
                sha_path = local_path.with_name(sha_name)
                if sha_path.is_file():
                    sha_size = sha_path.stat().st_size
                    sha_digest = sha256_file(sha_path)
                else:
                    sha_path = None
                    sha_size = 0
                    sha_digest = ""
            if sha_path is not None:
                extra_files.append(
                    {
                        "key": f"{clean_latest_key}.sha256",
                        "path": sha_path,
                        "size": sha_size,
                        "sha256": sha_digest,
                    }
                )
            break

    extra_files.append(
        {
            "key": f"{tag_prefix}/stable-{version}.json",
            "path": stable_manifest,
            "size": stable_manifest.stat().st_size,
            "sha256": stable_sha,
        }
    )

    return {
        "version": version,
        "tag": tag,
        "stable_manifest": stable_manifest,
        "runtime_manifest": runtime_manifest,
        "extra_files": extra_files,
    }


def sync_one(
    client: OSSClient,
    item: dict,
    *,
    by_name: dict[str, Path],
    by_sha: dict[str, Path],
    temp_dir: Path,
    dry_run: bool = False,
) -> tuple[str, str]:
    key = item["key"]
    expected_size = item["size"]
    expected_sha = item["sha256"].upper()

    existing = client.head(key)
    if _object_matches(existing, expected_size=expected_size, expected_sha256=expected_sha):
        return key, "skipped"

    filename = key.rsplit("/", 1)[-1]
    local: Path | None = None
    for candidate in (by_sha.get(expected_sha), by_name.get(filename)):
        if candidate is not None and candidate.is_file() and candidate.stat().st_size == expected_size:
            if sha256_file(candidate) == expected_sha:
                local = candidate
                break

    if dry_run:
        source = "cached" if local is not None else "download"
        return key, f"would-upload({source})"

    if local is None:
        local = temp_dir / f"{expected_sha}-{filename}"
        download_verified(item["url"], local, expected_size=expected_size, expected_sha256=expected_sha)
        source = "downloaded"
    else:
        source = "cached"

    client.put_file(key, local, sha256=expected_sha)
    return key, f"uploaded({source})"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Sync signed GitHub Release artifacts to Alibaba Cloud OSS mirror.")
    parser.add_argument("--config", type=Path, required=True, help="Private OSS JSON config (bucket, endpoint, AK/SK)")
    parser.add_argument(
        "--release-dir",
        type=Path,
        help="Publish output directory containing publish-candidate.json (auto-discovers manifests, assets & latest installer)",
    )
    parser.add_argument("--stable-manifest", type=Path, help="Local signed stable.json to sync & publish LAST")
    parser.add_argument("--runtime-manifest", type=Path, help="Local signed runtime-environment.json")
    parser.add_argument("--cache-dir", type=Path, action="append", default=[], help="Local artifact/cache dirs")
    parser.add_argument(
        "--extra",
        action="append",
        default=[],
        help="Additional file mapping as oss_key=local_path (e.g. latest/WeChatReBot-Setup-Windows-x64.zip=...)",
    )
    parser.add_argument(
        "--latest-installer-key",
        default=DEFAULT_LATEST_INSTALLER_KEY,
        help=f"Fixed OSS key for latest online installer when using --release-dir (default: {DEFAULT_LATEST_INSTALLER_KEY}; empty to skip)",
    )
    parser.add_argument("--workers", type=int, default=8, help="Concurrent object sync workers (default: 8)")
    parser.add_argument(
        "--part-size-mb",
        type=float,
        default=DEFAULT_PART_SIZE / (1024 * 1024),
        help="Multipart chunk size in MiB for files > 8 MiB (default: 2)",
    )
    parser.add_argument(
        "--part-workers",
        type=int,
        default=DEFAULT_PART_WORKERS,
        help=f"Concurrent part upload threads per large file (default: {DEFAULT_PART_WORKERS})",
    )
    parser.add_argument("--timeout", type=int, default=DEFAULT_TIMEOUT, help=f"Per-request timeout in seconds (default: {DEFAULT_TIMEOUT})")
    parser.add_argument("--retries", type=int, default=DEFAULT_RETRIES, help=f"Per-request/part retry attempts (default: {DEFAULT_RETRIES})")
    parser.add_argument("--dry-run", action="store_true", help="Only run HEAD checks and report what would upload without writing to OSS")
    args = parser.parse_args(argv)

    part_size = max(MIN_PART_SIZE, int(round(args.part_size_mb * 1024 * 1024)))
    cfg = json.loads(args.config.expanduser().resolve().read_text(encoding="utf-8-sig"))
    client = OSSClient(
        bucket=cfg["bucket"],
        endpoint=cfg["endpoint"],
        access_key_id=cfg["access_key_id"],
        access_key_secret=cfg["access_key_secret"],
        timeout=args.timeout,
        part_size=part_size,
        part_workers=args.part_workers,
        max_retries=args.retries,
    )

    stable_manifest = args.stable_manifest
    runtime_manifest = args.runtime_manifest
    cache_dirs = list(args.cache_dir)
    planned_extras: dict[str, dict] = {}

    if args.release_dir is not None:
        plan = collect_release_dir_plan(args.release_dir, latest_installer_key=args.latest_installer_key)
        if stable_manifest is None:
            stable_manifest = plan["stable_manifest"]
        if runtime_manifest is None:
            runtime_manifest = plan["runtime_manifest"]
        cache_dirs.append(args.release_dir.expanduser().resolve())
        for entry in plan["extra_files"]:
            planned_extras[entry["key"]] = entry

    items = collect_release_items(stable_manifest, runtime_manifest)
    referenced_keys = {item["key"] for item in items}

    for spec in args.extra:
        if "=" not in spec:
            raise ValueError(f"--extra must be oss_key=local_path, got: {spec}")
        oss_key, raw_path = spec.split("=", 1)
        oss_key = oss_key.strip().lstrip("/")
        local_path = Path(raw_path).expanduser().resolve()
        if not local_path.is_file():
            raise FileNotFoundError(f"Extra file not found: {local_path}")
        planned_extras[oss_key] = {
            "key": oss_key,
            "path": local_path,
            "size": local_path.stat().st_size,
            "sha256": sha256_file(local_path),
        }

    for manifest_file in (stable_manifest, runtime_manifest):
        if manifest_file and manifest_file.is_file():
            cache_dirs.append(manifest_file.parent)
    by_name, by_sha = index_local_caches(cache_dirs)

    stats: dict[str, int] = {"skipped": 0, "uploaded(cached)": 0, "uploaded(downloaded)": 0}
    total = len(items)
    mode_tag = " [DRY-RUN]" if args.dry_run else ""
    print(
        f"Syncing {total} referenced release objects to oss://{client.bucket}{mode_tag} "
        f"(part={part_size / 1048576:.1f} MiB, part_workers={args.part_workers}) ...",
        flush=True,
    )
    with tempfile.TemporaryDirectory(prefix="wrb-oss-sync-") as tmp:
        temp_dir = Path(tmp)
        with ThreadPoolExecutor(max_workers=max(1, args.workers)) as pool:
            futures = {
                pool.submit(
                    sync_one,
                    client,
                    item,
                    by_name=by_name,
                    by_sha=by_sha,
                    temp_dir=temp_dir,
                    dry_run=args.dry_run,
                ): item
                for item in items
            }
            done = 0
            for future in as_completed(futures):
                key, outcome = future.result()
                stats[outcome] = stats.get(outcome, 0) + 1
                done += 1
                if done == total or done % 25 == 0 or not outcome.startswith("skipped"):
                    if done == total or done % 25 == 0 or total <= 20 or not outcome.startswith("skipped"):
                        print(f"  [{done}/{total}] {outcome}: {key}", flush=True)

    # Sync extra files (release assets not referenced by manifests, latest/ fixed link, stable-<ver>.json)
    extra_stats = {"skipped": 0, "uploaded": 0, "would-upload": 0}
    for oss_key, entry in planned_extras.items():
        if oss_key in referenced_keys:
            continue
        local_path = entry["path"]
        digest = entry["sha256"]
        size = entry["size"]
        existing = client.head(oss_key)
        if _object_matches(existing, expected_size=size, expected_sha256=digest):
            extra_stats["skipped"] += 1
            print(f"  [extra] skipped: {oss_key}", flush=True)
        elif args.dry_run:
            extra_stats["would-upload"] += 1
            print(f"  [extra] would-upload ({size / 1048576:.2f} MB): {oss_key}", flush=True)
        else:
            client.put_file(oss_key, local_path, sha256=digest)
            extra_stats["uploaded"] += 1
            print(f"  [extra] uploaded ({size / 1048576:.2f} MB): {oss_key}", flush=True)

    # Publish stable/stable.json LAST so clients never observe a manifest referencing missing objects.
    stable_outcome = "none"
    if stable_manifest and stable_manifest.is_file():
        stable_sha = sha256_file(stable_manifest)
        stable_size = stable_manifest.stat().st_size
        existing_stable = client.head("releases/stable/stable.json")
        if _object_matches(existing_stable, expected_size=stable_size, expected_sha256=stable_sha):
            stable_outcome = "skipped"
            print(f"  [stable] skipped: releases/stable/stable.json ({stable_sha[:16]}...)", flush=True)
        elif args.dry_run:
            stable_outcome = "would-upload"
            print(f"  [stable] would-upload: releases/stable/stable.json ({stable_sha[:16]}...)", flush=True)
        else:
            client.put_file("releases/stable/stable.json", stable_manifest, sha256=stable_sha)
            stable_outcome = "uploaded"
            print(f"  [stable] uploaded: releases/stable/stable.json ({stable_sha[:16]}...)", flush=True)

    print(
        json.dumps(
            {
                "ok": True,
                "dry_run": args.dry_run,
                "bucket": client.bucket,
                "total_referenced": total,
                "stats": stats,
                "extra_stats": extra_stats,
                "stable": stable_outcome,
            },
            ensure_ascii=False,
        )
    )
    return 0


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
    raise SystemExit(main())
