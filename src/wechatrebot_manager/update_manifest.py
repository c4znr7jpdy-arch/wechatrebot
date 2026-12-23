"""Signed update manifest types and validation rules, independent of update I/O."""
from __future__ import annotations

import base64
from dataclasses import dataclass
import json
import os
import re
import urllib.parse

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from packaging.version import InvalidVersion, Version

from .payload import _valid_digest


PRODUCT_ID = "wechatrebot-desktop"
MAX_UNCOMPRESSED_BYTES = 8 * 1024**3
MAX_INCREMENTAL_PACKAGES = 64
MAX_PACKAGE_MIRRORS = 8
LAYER_NAMES = ("code", "assets", "native")
_SHELL_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_GITHUB_RELEASE_URL_RE = re.compile(
    r"^https://github\.com/(?P<repo>[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)/releases/download/"
    r"(?P<tag>[^/?#]+)/(?P<name>[^/?#]+)$"
)


class UpdateError(RuntimeError):
    """Raised when remote update metadata or package data cannot be trusted."""


class MandatoryUpdateUnavailable(UpdateError):
    """Raised when the signed policy blocks this client but offers no newer build."""


@dataclass(frozen=True, slots=True)
class UpdateChannel:
    manifest_url: str
    channel: str
    key_id: str
    public_key: bytes
    check_interval_seconds: int = 600
    request_timeout_seconds: int = 20
    max_package_bytes: int = 2 * 1024**3
    mirror_base_urls: tuple[str, ...] = ()

    @property
    def enabled(self) -> bool:
        return bool(self.manifest_url)


@dataclass(frozen=True, slots=True)
class PackageSource:
    url: str
    size: int
    sha256: str
    uncompressed_size: int = 0
    format: str = "zip"
    mirrors: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class ABLayerSpec:
    name: str
    id: str
    file_count: int
    package: PackageSource


@dataclass(frozen=True, slots=True)
class ABShellSpec:
    shell_id: str
    id: str
    package: PackageSource
    inputs_sha256: str = ""


@dataclass(frozen=True, slots=True)
class ABReleaseSpec:
    protocol: int
    shell: ABShellSpec
    layers: tuple[ABLayerSpec, ...]
    runtime_environment: PackageSource | None = None
    runtime_environment_id: str = ""

    @property
    def layer_packages(self) -> tuple[PackageSource, ...]:
        """Individual archives, including reused layers from previous releases."""
        return (self.shell.package, *(layer.package for layer in self.layers))


@dataclass(frozen=True, slots=True)
class UpdateRelease:
    version: str
    title: str
    notes: tuple[str, ...]
    published_at: str
    package_url: str
    package_size: int
    package_sha256: str
    mandatory: bool
    build: int | None = None
    minimum_supported_version: str = ""
    uncompressed_size: int = 0
    package_kind: str = "default"
    base_fingerprint: str = ""
    environment_size: int = 0
    package_mirrors: tuple[str, ...] = ()
    ab_release: ABReleaseSpec | None = None


def _safe_https_url(value: object, *, allow_empty: bool = False) -> str:
    if allow_empty and (value is None or str(value).strip() == ""):
        return ""
    if not isinstance(value, str):
        raise UpdateError("更新地址格式错误。")
    url = value.strip()
    parsed = urllib.parse.urlsplit(url)
    if (
        parsed.scheme.casefold() != "https"
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.fragment
    ):
        raise UpdateError("更新地址必须是无账号信息的 HTTPS 地址。")
    return url


def canonical_manifest_bytes(payload: dict[str, object]) -> bytes:
    unsigned = dict(payload)
    unsigned.pop("signature", None)
    return json.dumps(
        unsigned,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")


def _verify_manifest_signature(
    payload: dict[str, object], channel: UpdateChannel
) -> None:
    signature = payload.get("signature")
    if not isinstance(signature, dict):
        raise UpdateError("更新清单缺少数字签名。")
    if (
        signature.get("algorithm") != "ed25519"
        or signature.get("key_id") != channel.key_id
    ):
        raise UpdateError("更新清单签名身份不匹配。")
    try:
        value = base64.b64decode(str(signature["value"]), validate=True)
        Ed25519PublicKey.from_public_bytes(channel.public_key).verify(
            value, canonical_manifest_bytes(payload)
        )
    except (KeyError, TypeError, ValueError, InvalidSignature) as exc:
        raise UpdateError("更新清单数字签名校验失败。") from exc


def _manifest_release_metadata(
    payload: dict[str, object], channel: UpdateChannel
) -> dict[str, object]:
    _verify_manifest_signature(payload, channel)
    if (
        payload.get("schema_version") != 1
        or payload.get("product") != PRODUCT_ID
        or payload.get("channel") != channel.channel
    ):
        raise UpdateError("更新清单与当前产品或更新通道不匹配。")
    notes_value = payload.get("notes", [])
    if not isinstance(notes_value, list):
        raise UpdateError("更新说明格式错误。")
    try:
        latest_text = str(payload["version"]).strip()
        latest = Version(latest_text)
        minimum_text = str(payload.get("minimum_supported_version") or "0.0.0")
        minimum = Version(minimum_text)
    except (KeyError, TypeError, ValueError, InvalidVersion) as exc:
        raise UpdateError("更新版本格式错误。") from exc
    if not latest_text or str(latest) != latest_text:
        raise UpdateError("更新版本必须使用规范版本号。")
    try:
        build_value = payload.get("build")
        build = int(build_value) if build_value is not None else None
    except (TypeError, ValueError) as exc:
        raise UpdateError("更新构建号格式错误。") from exc
    if build is not None and build < 0:
        raise UpdateError("更新构建号无效。")
    if not isinstance(payload.get("mandatory", False), bool):
        raise UpdateError("强制更新标记格式错误。")
    environment_size = payload.get("environment_size", 0)
    if type(environment_size) is not int or not 0 <= environment_size <= MAX_UNCOMPRESSED_BYTES:
        raise UpdateError("运行环境下载大小无效。")
    notes: list[str] = []
    for item in notes_value:
        if not isinstance(item, str):
            raise UpdateError("更新说明格式错误。")
        normalized = item.strip()
        if normalized:
            notes.append(normalized[:500])
    return {
        "version": latest_text,
        "title": str(payload.get("title") or f"版本 {latest_text}").strip()[:100],
        "notes": tuple(notes[:20]),
        "published_at": str(payload.get("published_at") or "").strip()[:64],
        "mandatory": payload.get("mandatory") is True,
        "build": build,
        "minimum_supported_version": str(minimum),
        "environment_size": environment_size,
    }


def _safe_mirrors(value: object) -> tuple[str, ...]:
    if value is None:
        return ()
    if not isinstance(value, list) or len(value) > MAX_PACKAGE_MIRRORS:
        raise UpdateError("更新镜像地址列表格式错误或数量超限。")
    mirrors: list[str] = []
    for item in value:
        validated = _safe_https_url(item)
        if validated not in mirrors:
            mirrors.append(validated)
    return tuple(mirrors)


def candidate_release_urls(
    url: str,
    channel: UpdateChannel,
    *,
    mirrors: tuple[str, ...] = (),
) -> tuple[str, ...]:
    """Build ordered HTTPS candidates, preferring configured domestic release mirrors when applicable."""
    primary = _safe_https_url(url)
    ordered: list[str] = []
    base_mirrors = getattr(channel, "mirror_base_urls", ()) or ()
    matched = _GITHUB_RELEASE_URL_RE.fullmatch(primary) if base_mirrors else None
    manifest_url = getattr(channel, "manifest_url", "") or ""
    if matched and manifest_url.startswith(f"https://github.com/{matched.group('repo')}/releases/download/"):
        tag, name = matched.group("tag"), matched.group("name")
        for base in base_mirrors:
            derived = _safe_https_url(f"{base.rstrip('/')}/{tag}/{name}")
            if derived not in ordered:
                ordered.append(derived)
    if primary not in ordered:
        ordered.append(primary)
    for item in mirrors:
        validated = _safe_https_url(item)
        if validated not in ordered:
            ordered.append(validated)
    return tuple(ordered)


def _safe_shell_id(value: object) -> str:
    if not isinstance(value, str):
        raise UpdateError("运行壳标识格式错误。")
    shell_id = value.strip()
    if (
        not shell_id
        or len(shell_id) > 64
        or ".." in shell_id
        or not _SHELL_ID_RE.fullmatch(shell_id)
        or os.path.isreserved(shell_id)
    ):
        raise UpdateError(f"运行壳标识无效：{value}")
    return shell_id


def _parse_package_source(
    package: object,
    channel: UpdateChannel,
    *,
    expected_format: str = "zip",
) -> PackageSource:
    if not isinstance(package, dict):
        raise UpdateError("更新清单缺少安装包信息。")
    fmt = package.get("format")
    if expected_format == "json":
        if fmt not in (None, "json"):
            raise UpdateError("环境清单格式不受支持。")
        resolved_format = "json"
    else:
        if fmt not in (None, "zip"):
            raise UpdateError("更新包格式不受支持。")
        resolved_format = "zip"
    if (
        type(package.get("size")) is not int
        or type(package.get("uncompressed_size", 0)) is not int
    ):
        raise UpdateError("更新安装包大小格式错误。")
    try:
        package_size = int(package["size"])
        package_sha256 = package["sha256"]
        uncompressed_size = int(package.get("uncompressed_size", 0))
    except (KeyError, TypeError, ValueError) as exc:
        raise UpdateError("更新安装包摘要格式错误。") from exc
    if not (0 < package_size <= channel.max_package_bytes):
        raise UpdateError("更新包大小超出允许范围。")
    if not _valid_digest(package_sha256):
        raise UpdateError("更新包 SHA-256 格式错误。")
    if not (0 <= uncompressed_size <= MAX_UNCOMPRESSED_BYTES):
        raise UpdateError("更新包展开体积无效。")
    return PackageSource(
        url=_safe_https_url(package.get("url")),
        size=package_size,
        sha256=package_sha256.upper(),
        uncompressed_size=uncompressed_size,
        format=resolved_format,
        mirrors=_safe_mirrors(package.get("mirrors")),
    )


def _manifest_package_fields(
    package: object, channel: UpdateChannel
) -> dict[str, object]:
    source = _parse_package_source(package, channel, expected_format="zip")
    return {
        "package_url": source.url,
        "package_size": source.size,
        "package_sha256": source.sha256,
        "uncompressed_size": source.uncompressed_size,
        "package_mirrors": source.mirrors,
    }


def _parse_ab_release(
    payload: dict[str, object], channel: UpdateChannel
) -> ABReleaseSpec | None:
    if "ab_release" not in payload or payload["ab_release"] is None:
        return None
    raw = payload["ab_release"]
    if not isinstance(raw, dict):
        raise UpdateError("分层更新清单格式错误。")
    protocol = raw.get("protocol")
    if type(protocol) is not int or protocol != 1:
        raise UpdateError("分层更新协议版本不受支持。")

    shell_raw = raw.get("shell")
    if not isinstance(shell_raw, dict):
        raise UpdateError("分层更新清单缺少运行壳信息。")
    shell_id = _safe_shell_id(shell_raw.get("shell_id"))
    shell_digest = shell_raw.get("id")
    if not _valid_digest(shell_digest):
        raise UpdateError("运行壳内容校验标识无效。")
    inputs_sha = shell_raw.get("inputs_sha256", "")
    if inputs_sha not in (None, "") and not _valid_digest(inputs_sha):
        raise UpdateError("运行壳输入指纹无效。")
    shell_package = _parse_package_source(
        shell_raw.get("package"), channel, expected_format="zip"
    )
    shell_spec = ABShellSpec(
        shell_id=shell_id,
        id=str(shell_digest).upper(),
        package=shell_package,
        inputs_sha256=str(inputs_sha or "").upper(),
    )

    layers_raw = raw.get("layers")
    if not isinstance(layers_raw, dict) or not layers_raw:
        raise UpdateError("分层更新清单缺少应用层定义。")
    unknown_layers = set(layers_raw) - set(LAYER_NAMES)
    if unknown_layers:
        raise UpdateError(f"分层更新清单包含未知层级：{', '.join(sorted(unknown_layers))}")
    if "code" not in layers_raw:
        raise UpdateError("分层更新清单缺少必需的 code 层。")
    layers: list[ABLayerSpec] = []
    for name in LAYER_NAMES:
        if name not in layers_raw:
            continue
        entry = layers_raw[name]
        if not isinstance(entry, dict):
            raise UpdateError(f"应用层定义格式错误：{name}")
        layer_id = entry.get("id")
        file_count = entry.get("file_count", 0)
        if not _valid_digest(layer_id):
            raise UpdateError(f"应用层内容标识无效：{name}")
        if type(file_count) is not int or file_count < 0:
            raise UpdateError(f"应用层文件数量无效：{name}")
        pkg = _parse_package_source(entry.get("package"), channel, expected_format="zip")
        layers.append(
            ABLayerSpec(
                name=name,
                id=str(layer_id).upper(),
                file_count=file_count,
                package=pkg,
            )
        )

    runtime_env_raw = raw.get("runtime_environment")
    if runtime_env_raw is None:
        runtime_env_raw = payload.get("runtime_environment")
    runtime_env = (
        _parse_package_source(runtime_env_raw, channel, expected_format="json")
        if runtime_env_raw is not None
        else None
    )
    runtime_env_id = raw.get("runtime_environment_id")
    if runtime_env_id in (None, ""):
        runtime_env_id = payload.get("runtime_environment_id", "")
    if runtime_env_id not in (None, "") and not _valid_digest(runtime_env_id):
        raise UpdateError("运行环境指纹格式错误。")

    return ABReleaseSpec(
        protocol=1,
        shell=shell_spec,
        layers=tuple(layers),
        runtime_environment=runtime_env,
        runtime_environment_id=str(runtime_env_id or "").upper(),
    )


def _manifest_package_releases(
    payload: dict[str, object], channel: UpdateChannel, metadata: dict[str, object]
) -> tuple[UpdateRelease, ...]:
    component_only = _component_only_manifest(payload)
    ab_release = _parse_ab_release(payload, channel)
    ab_only = ab_release is not None and not component_only and "package" not in payload
    if ab_only:
        assert ab_release is not None
        code_layer = next(layer for layer in ab_release.layers if layer.name == "code")
        archives = ab_release.layer_packages
        total_size = sum(pkg.size for pkg in archives)
        total_uncompressed = sum(pkg.uncompressed_size for pkg in archives)
        releases = [
            UpdateRelease(
                **metadata,
                package_url=code_layer.package.url,
                package_size=total_size,
                package_sha256=code_layer.package.sha256,
                uncompressed_size=total_uncompressed,
                package_kind="ab_layered",
                package_mirrors=code_layer.package.mirrors,
                ab_release=ab_release,
            )
        ]
    elif component_only:
        releases = []
    else:
        releases = [
            UpdateRelease(
                **metadata,
                **_manifest_package_fields(payload.get("package"), channel),
                ab_release=ab_release,
            )
        ]
    candidates = payload.get("incremental_packages", [])
    if not isinstance(candidates, list) or len(candidates) > MAX_INCREMENTAL_PACKAGES:
        raise UpdateError("增量更新包列表格式错误或数量超限。")
    if component_only and not candidates:
        raise UpdateError("组件更新清单没有可用的基线安装包。")
    fingerprints: set[str] = set()
    for candidate in candidates:
        if not isinstance(candidate, dict) or not _valid_digest(candidate.get("base_fingerprint")):
            raise UpdateError("增量更新包基线指纹格式错误。")
        fingerprint = candidate["base_fingerprint"].upper()
        if fingerprint in fingerprints:
            raise UpdateError("增量更新包包含重复基线指纹。")
        fingerprints.add(fingerprint)
        releases.append(UpdateRelease(
            **metadata, **_manifest_package_fields(candidate.get("package"), channel),
            package_kind="incremental", base_fingerprint=fingerprint,
        ))
    return tuple(releases)


def _component_only_manifest(payload: dict[str, object]) -> bool:
    protocol = payload.get("component_update_protocol")
    if "component_update_protocol" in payload and (type(protocol) is not int or protocol != 1):
        raise UpdateError("组件更新协议版本不受支持。")
    component_only = protocol == 1 and "package" not in payload
    if component_only and not isinstance(payload.get("version"), str):
        raise UpdateError("组件更新版本格式错误。")
    build = payload.get("build")
    if component_only and build is not None and (type(build) is not int or build < 0):
        raise UpdateError("组件更新构建号必须为非负整数。")
    return component_only


def manifest_package_releases(
    payload: dict[str, object], channel: UpdateChannel
) -> tuple[UpdateRelease, ...]:
    """Verify every signed default or component package before publication."""
    metadata = _manifest_release_metadata(payload, channel)
    return _manifest_package_releases(payload, channel, metadata)


def is_newer_update(
    version: str, build: int | None, *, current_version: str, current_build: int = 0
) -> bool:
    """Use the same version/build ordering for update offers and installation rechecks."""
    try:
        latest, current = Version(version), Version(current_version)
    except (TypeError, ValueError, InvalidVersion) as exc:
        raise UpdateError("更新版本格式错误。") from exc
    return latest > current or (latest == current and build is not None and build > current_build)
