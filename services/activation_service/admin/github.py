"""Read public, signed releases and switch stable without access to signing keys."""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import hashlib
import json
from pathlib import Path
import re
import secrets
import urllib.parse
from dataclasses import replace

import aiohttp
from packaging.version import InvalidVersion, Version

from wechatrebot_manager.updates import (
    MAX_MANIFEST_BYTES, UpdateChannel, UpdateError, fresh_stable_manifest_url, load_update_channel,
)
from wechatrebot_manager.update_message import (
    MAX_MESSAGE_BYTES, UpdateMessageError, message_asset_name, message_asset_url, parse_update_message,
)
from .auth import TOKEN_FILE, private_json, read_private_json

_PUBLIC_HOSTS = {"github.com", "release-assets.githubusercontent.com", "objects.githubusercontent.com"}
_RECOVERY_FILE = "admin-release-recovery.json"


class GitHubError(RuntimeError):
    """Safe operator-facing errors; never include tokens, response bodies or URLs with queries."""


class GitHubReleases:
    def __init__(self, data_dir: Path, *, channel: UpdateChannel | None = None):
        self.directory = data_dir
        self.channel = channel or load_update_channel()
        parsed = urllib.parse.urlsplit(self.channel.manifest_url)
        match = re.fullmatch(r"/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)/releases/download/stable/stable.json", parsed.path)
        if parsed.scheme != "https" or parsed.netloc != "github.com" or not match or parsed.query:
            raise ValueError("The embedded update channel must point to GitHub stable")
        self.repo = match.group(1)
        self.api = f"https://api.github.com/repos/{self.repo}"
        self.lock = asyncio.Lock()

    def _token(self) -> str:
        try:
            token = read_private_json(self.directory / TOKEN_FILE).get("token", "")
        except FileNotFoundError:
            return ""
        if not isinstance(token, str) or not re.fullmatch(r"github_pat_[A-Za-z0-9_]{20,250}", token):
            raise GitHubError("GitHub 令牌配置无效，请在服务器本机重新设置。")
        return token

    async def _api(self, method: str, path: str, *, payload=None, content: bytes | None = None,
                   file_path: Path | None = None, missing_ok: bool = False, public: bool = False):
        token = "" if public else self._token()
        if method != "GET" and not token:
            raise GitHubError("尚未配置 GitHub 写入令牌，请在服务器本机设置。")
        url = self.api + path
        if content is not None or file_path is not None:
            url = url.replace("https://api.github.com/", "https://uploads.github.com/", 1)
        headers = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28",
                   "User-Agent": "WeChatReBot-Admin"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        if content is not None:
            headers["Content-Type"] = "application/json"
        if file_path is not None:
            headers.update({"Content-Type": "application/zip", "Content-Length": str(file_path.stat().st_size)})

        async def file_chunks():
            with file_path.open("rb") as handle:
                while chunk := await asyncio.to_thread(handle.read, 64 * 1024):
                    yield chunk

        try:
            timeout = aiohttp.ClientTimeout(total=3600 if file_path else 45, sock_connect=30, sock_read=60)
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.request(method, url, headers=headers, json=payload,
                                           data=file_chunks() if file_path is not None else content,
                                           allow_redirects=False) as response:
                    if response.status == 404 and missing_ok:
                        return None
                    if response.status not in {200, 201, 204}:
                        raise GitHubError(f"GitHub 请求失败（HTTP {response.status}），请检查网络和令牌权限。")
                    chunks, size = [], 0
                    async for chunk in response.content.iter_chunked(64 * 1024):
                        size += len(chunk)
                        if size > 4 * 1024 * 1024:
                            raise GitHubError("GitHub 返回的数据过大。")
                        chunks.append(chunk)
                    raw = b"".join(chunks)
                    return json.loads(raw) if raw else None
        except (aiohttp.ClientError, TimeoutError, ValueError):
            raise GitHubError("GitHub 暂不可用，请稍后重试。") from None

    @staticmethod
    def _public_url(url: str) -> None:
        parsed = urllib.parse.urlsplit(url)
        if (parsed.scheme != "https" or parsed.hostname not in _PUBLIC_HOSTS or parsed.port not in {None, 443}
                or parsed.username or parsed.password or parsed.fragment):
            raise GitHubError("下载地址不在 GitHub 的 HTTPS 资产范围内。")

    @asynccontextmanager
    async def _public_response(self, session, method: str, url: str):
        for _ in range(6):
            self._public_url(url)
            async with session.request(method, url, allow_redirects=False, headers={
                "User-Agent": "WeChatReBot-Admin", "Cache-Control": "no-cache",
            }) as response:
                if response.status in {301, 302, 303, 307, 308}:
                    url = urllib.parse.urljoin(url, response.headers.get("Location", ""))
                    continue
                if response.status != 200:
                    raise GitHubError(f"GitHub 公网资产读取失败（HTTP {response.status}）。")
                yield response
                return
        raise GitHubError("GitHub 下载重定向次数过多。")

    async def _download(self, url: str, *, maximum: int, expected_size: int = 0,
                        expected_sha256: str = "") -> bytes:
        """Stream large packages without retaining them in the service's memory."""
        url = fresh_stable_manifest_url(url)
        try:
            timeout = aiohttp.ClientTimeout(total=1800 if expected_size else 45, sock_read=30)
            async with aiohttp.ClientSession(timeout=timeout) as session:
                if expected_size:
                    async with self._public_response(session, "HEAD", url) as response:
                        if response.headers.get("Content-Length") != str(expected_size):
                            raise GitHubError("公网 HEAD 大小与签名清单不一致。")
                async with self._public_response(session, "GET", url) as response:
                    digest, count, chunks = hashlib.sha256(), 0, []
                    async for chunk in response.content.iter_chunked(1024 * 1024):
                        count += len(chunk)
                        if count > maximum:
                            raise GitHubError("GitHub 资产超过约定大小，已停止读取。")
                        digest.update(chunk)
                        if not expected_size:
                            chunks.append(chunk)
                    if expected_size and (count != expected_size or digest.hexdigest().lower() != expected_sha256.lower()):
                        raise GitHubError("更新包大小或 SHA-256 与签名清单不一致。")
                    return b"".join(chunks)
        except (aiohttp.ClientError, TimeoutError):
            raise GitHubError("GitHub 下载中断，请稍后重试。") from None

    def _manifest(self, raw: bytes, version: str = ""):
        try:
            value = json.loads(raw)
            if not isinstance(value, dict):
                raise ValueError("Manifest is not an object")
            packages = self.manifest_packages(value)
            release = packages[0]
            if release is None or (version and release.version != str(Version(version))):
                raise ValueError("Version mismatch")
            return value, release
        except (UpdateError, ValueError, TypeError, KeyError):
            raise GitHubError("清单验签失败、版本不符或更新包不属于本仓库。") from None

    def manifest_packages(self, payload: dict):
        # Shared protocol owns signature validation and the complete default/incremental set.
        from wechatrebot_manager.updates import manifest_package_releases

        packages = manifest_package_releases(payload, self.channel)
        if not packages:
            raise ValueError("Manifest has no packages")
        for release in packages:
            prefix = f"https://github.com/{self.repo}/releases/download/v{release.version}/"
            if not release.package_url.startswith(prefix):
                raise ValueError("Package belongs to another release")
            if not re.fullmatch(r"[A-Za-z0-9_.-]+\.zip", release.package_url[len(prefix):]):
                raise ValueError("Unsafe update asset name")
        return packages

    def release_assets(self, payload: dict):
        """Map signed offers to actual downloadable files, never aggregate sizes."""
        base = f"https://github.com/{self.repo}/releases/download/v"
        for release in self.manifest_packages(payload):
            if release.package_kind != "ab_layered":
                yield release
            ab = release.ab_release
            if ab is None:
                continue
            assets = ab.layer_packages
            if ab.runtime_environment is not None:
                assets += (ab.runtime_environment,)
            for asset in assets:
                # Reused files may point at an earlier tag in the same repository.
                tag, _, name = asset.url.removeprefix(base).partition("/")
                suffix = "json" if asset is ab.runtime_environment else "zip"
                if (not asset.url.startswith(base) or not re.fullmatch(r"\d+\.\d+\.\d+", tag)
                        or Version(tag) > Version(release.version)
                        or not re.fullmatch(rf"[A-Za-z0-9_.-]+\.{suffix}", name)):
                    raise GitHubError("分层资产的仓库、版本或文件名无效。")
                yield replace(release, package_url=asset.url, package_size=asset.size,
                              package_sha256=asset.sha256, uncompressed_size=asset.uncompressed_size)

    async def upload_candidate(self, candidate: dict, manifest_raw: bytes, package_paths: dict[str, Path]) -> dict:
        from .upload import publish_candidate

        return await publish_candidate(self, candidate, manifest_raw, package_paths)

    async def stable(self) -> dict:
        raw = await self._download(self.channel.manifest_url, maximum=MAX_MANIFEST_BYTES)
        _, release = self._manifest(raw)
        return {"version": release.version, "verified": True, "digest": hashlib.sha256(raw).hexdigest()}

    async def candidate(self, version: str) -> tuple[bytes, object]:
        try:
            version = str(Version(version))
        except InvalidVersion:
            raise GitHubError("版本号无效。") from None
        item = await self._api("GET", f"/releases/tags/v{version}")
        return await self._candidate_manifest(item, version)

    async def _candidate_manifest(self, item: dict, version: str) -> tuple[bytes, object]:
        if not isinstance(item, dict) or item.get("draft") or item.get("prerelease") or item.get("tag_name") != f"v{version}":
            raise GitHubError("只能选择已经公开发布的正式版本。")
        name = f"stable-{version}.json"
        assets = item.get("assets", [])
        if not isinstance(assets, list) or not any(isinstance(asset, dict) and asset.get("name") == name for asset in assets):
            raise GitHubError("该版本缺少签名清单。")
        raw = await self._download(f"https://github.com/{self.repo}/releases/download/v{version}/{name}", maximum=MAX_MANIFEST_BYTES)
        _, release = self._manifest(raw, version)
        return raw, release

    async def listing(self) -> list[dict]:
        """List metadata only; selecting a candidate verifies its current signed manifest."""
        values = await self._api("GET", "/releases?per_page=100")
        if not isinstance(values, list):
            raise GitHubError("GitHub 发布列表格式无效。")
        results = []
        for item in values:
            if not isinstance(item, dict):
                continue
            tag = item.get("tag_name", "")
            if not isinstance(tag, str) or not tag.startswith("v") or item.get("draft") or item.get("prerelease"):
                continue
            assets = item.get("assets", [])
            result = {"version": tag[1:], "published_at": item.get("published_at", ""),
                      "assets": [{"name": a.get("name", ""), "size": a.get("size", 0)}
                                 for a in assets if isinstance(a, dict)] if isinstance(assets, list) else [],
                      "verified": False, "available": False, "error": ""}
            try:
                version = str(Version(tag[1:]))
                if tag != f"v{version}":
                    raise GitHubError("版本标签格式无效。")
                if not any(asset["name"] == f"stable-{version}.json" for asset in result["assets"]):
                    raise GitHubError("该版本缺少签名清单。")
                result["available"] = True
            except InvalidVersion:
                result["error"] = "版本号无效。"
            except GitHubError as exc:
                result["error"] = str(exc)
            results.append(result)
        return results

    async def _readback(self, expected: bytes, *, attempts: int = 10) -> None:
        failure = None
        for attempt in range(attempts):
            try:
                raw = await self._download(self.channel.manifest_url, maximum=MAX_MANIFEST_BYTES)
                self._manifest(raw)
                if raw == expected:
                    return
                failure = GitHubError("公网稳定清单尚未与目标一致。")
            except GitHubError as exc:
                failure = exc
            if attempt + 1 < attempts:
                await asyncio.sleep(3)
        raise failure or GitHubError("公网稳定清单校验失败。")

    async def _restore(self, recovery: dict) -> None:
        current = await self._api("GET", "/releases/tags/stable")
        old_id, new_id = recovery["old_id"], recovery["new_id"]
        assets = {item["name"]: item for item in current["assets"]}
        stable = assets.get("stable.json")
        if stable and stable["id"] not in {old_id, new_id}:
            raise GitHubError("稳定清单已被其他发布者修改，已停止自动恢复，请人工核对。")
        if stable and stable["id"] == new_id:
            await self._api("PATCH", f"/releases/assets/{new_id}", payload={"name": recovery["staged_name"]})
        await self._api("PATCH", f"/releases/assets/{old_id}", payload={"name": "stable.json"})
        await self._readback(recovery["previous"].encode("utf-8"))
        if any(item["id"] == new_id for item in current["assets"]):
            await self._api("DELETE", f"/releases/assets/{new_id}")
        (self.directory / _RECOVERY_FILE).unlink(missing_ok=True)

    async def _publish_message(self, version: str, manifest_digest: str, message: dict) -> None:
        """An immutable message is bound to one exact, already verified signed manifest."""
        try:
            message = parse_update_message(message, version=version, manifest_sha256=manifest_digest)
        except UpdateMessageError as exc:
            raise GitHubError(str(exc)) from None
        raw = json.dumps(message, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
        digest, name = hashlib.sha256(raw).hexdigest(), message_asset_name(manifest_digest)
        item = await self._api("GET", f"/releases/tags/v{version}")
        if (not isinstance(item, dict) or item.get("draft") or item.get("prerelease")
                or item.get("tag_name") != f"v{version}"):
            raise GitHubError("候选版本状态已变化，尚未发布更新说明。请刷新后重试。")
        listed = item.get("assets", [])
        if not isinstance(listed, list) or type(item.get("id")) is not int:
            raise GitHubError("候选资产信息无效，稳定版本未改变。请刷新后重试。")
        assets = [asset for asset in listed if isinstance(asset, dict) and asset.get("name") == name]
        if len(assets) > 1:
            raise GitHubError("候选更新说明资产重复，稳定版本未改变。请先核对候选。")
        if assets:
            uploaded = assets[0]
        else:
            uploaded = await self._api("POST", f"/releases/{int(item['id'])}/assets?name={name}", content=raw)
        if (not isinstance(uploaded, dict) or uploaded.get("size") != len(raw)
                or not isinstance(uploaded.get("digest"), str)
                or uploaded["digest"].lower() != "sha256:" + digest):
            raise GitHubError("当前候选文案已锁定或上传校验未通过，稳定版本未改变。请恢复同一文案重试，或准备新候选。")
        public = await self._download(message_asset_url(self.channel, version, manifest_digest), maximum=MAX_MESSAGE_BYTES)
        if public != raw:
            raise GitHubError("更新说明未通过公网读回校验，稳定版本未改变。请保留同一文案重试。")

    async def switch(self, version: str, expected_digest: str, *, message: dict | None = None,
                     expected_candidate_digest: str = "") -> dict:
        """One operator at a time; retain old asset until public verification succeeds."""
        async with self.lock:
            recovery_path = self.directory / _RECOVERY_FILE
            if recovery_path.exists():
                # An interrupted previous operation is recovered before any new promotion.
                await self._restore(read_private_json(recovery_path, maximum=2 * MAX_MANIFEST_BYTES + 4096))
            raw, release = await self.candidate(version)
            candidate_digest = hashlib.sha256(raw).hexdigest()
            if expected_candidate_digest and candidate_digest != expected_candidate_digest:
                raise GitHubError("候选签名清单已变化，请刷新后重新预览确认。")
            if message is not None:
                from .upload import _source_ready, _tag_matches

                commit = await self._api("GET", f"/commits/v{release.version}")
                target = commit.get("sha", "") if isinstance(commit, dict) else ""
                if not re.fullmatch(r"[0-9a-f]{40}", target):
                    raise GitHubError("候选版本标签缺少有效源提交，稳定版本未改变。")
                await _source_ready(self, target)
                await _tag_matches(self, release.version, target, missing_ok=False)
            for package in self.release_assets(json.loads(raw)):
                await self._download(package.package_url, maximum=package.package_size,
                                     expected_size=package.package_size, expected_sha256=package.package_sha256)
            previous = await self._download(self.channel.manifest_url, maximum=MAX_MANIFEST_BYTES)
            _, old_release = self._manifest(previous)
            if hashlib.sha256(previous).hexdigest() != expected_digest:
                raise GitHubError("稳定版本已变化，请刷新发布页后重试。")
            if previous == raw:
                if message is not None:
                    await _tag_matches(self, release.version, target, missing_ok=False)
                    await self._publish_message(release.version, candidate_digest, message)
                return {"version": release.version, "previous_version": old_release.version, "changed": False}
            stable = await self._api("GET", "/releases/tags/stable")
            if stable.get("draft") or stable.get("prerelease"):
                raise GitHubError("stable Release 尚未公开，请先用发布入口修复。")
            old = next((a for a in stable["assets"] if a["name"] == "stable.json"), None)
            if old is None:
                raise GitHubError("stable Release 缺少当前清单。")
            if old.get("digest") != "sha256:" + hashlib.sha256(previous).hexdigest():
                raise GitHubError("GitHub 资产摘要与公网稳定清单不符，请等待缓存刷新后重试。")
            if message is not None:
                await _tag_matches(self, release.version, target, missing_ok=False)
                await self._publish_message(release.version, candidate_digest, message)
            staged_name = f"stable-pending-{secrets.token_hex(12)}.json"
            new = await self._api("POST", f"/releases/{int(stable['id'])}/assets?name={staged_name}", content=raw)
            if new.get("digest") != "sha256:" + hashlib.sha256(raw).hexdigest() or new.get("size") != len(raw):
                raise GitHubError("暂存清单的 GitHub 摘要不符，稳定版本未改变。")
            recovery = {"old_id": int(old["id"]), "new_id": int(new["id"]), "previous": previous.decode("utf-8"),
                        "staged_name": staged_name}
            private_json(recovery_path, recovery, replace=True)
            try:
                # Check again after uploading, before changing the public pointer.
                current = await self._api("GET", "/releases/tags/stable")
                current_id = next((a["id"] for a in current["assets"] if a["name"] == "stable.json"), None)
                if current_id != old["id"]:
                    raise GitHubError("稳定清单已被其他发布者修改。")
                await self._api("PATCH", f"/releases/assets/{old['id']}", payload={"name": f"stable-previous-{old['id']}.json"})
                await self._api("PATCH", f"/releases/assets/{new['id']}", payload={"name": "stable.json"})
                await self._readback(raw)
            except Exception:
                try:
                    await self._restore(recovery)
                except Exception:
                    raise GitHubError("切换失败且自动恢复未完成。已保留恢复记录，请修复网络或令牌后重试；暂停其他发布。") from None
                raise GitHubError("切换未通过公网校验，已恢复原稳定清单。") from None
            # Keep recovery information until success is known; old asset is harmless evidence.
            recovery_path.unlink(missing_ok=True)
            return {"version": release.version, "previous_version": old_release.version, "changed": True}
