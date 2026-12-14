"""Stateless Ed25519 lease + device proof verification and per-license quotas."""
from __future__ import annotations

import base64
from collections import OrderedDict
from dataclasses import dataclass
from datetime import datetime
import hashlib
import re
import time
from typing import Callable
from zoneinfo import ZoneInfo

from wechatrebot_manager.licensing.protocol import (
    PAID_PLANS,
    TWITTER_RELAY_ACTION,
    LicenseError,
    parse_json,
    verify_lease,
    verify_request,
)

MAX_AUTH_HEADER_BYTES = 8192
MAX_NONCES = 50_000
MAX_BUCKETS = 10_000
MAX_SUBSCRIPTIONS_PER_LICENSE = 50
DEFAULT_DAILY_MEDIA_BYTES = 300 * 1024 * 1024
_BEIJING = ZoneInfo("Asia/Shanghai")
_SHA256_RE = re.compile(r"[a-f0-9]{64}")


@dataclass(frozen=True, slots=True)
class AuthenticatedClient:
    license_id: str
    device_id: str
    plan: str
    account: str
    valid_until: int
    lease_until: int


class _TokenBucket:
    __slots__ = ("tokens", "updated_at")

    def __init__(self, tokens: float, now: float) -> None:
        self.tokens = tokens
        self.updated_at = now


class RelayAuthorizer:
    """Verifies client leases using only the licensing public keys (no DB, no private key)."""

    def __init__(
        self,
        public_keys: dict[str, str],
        *,
        clock: Callable[[], float] = time.time,
        monotonic: Callable[[], float] = time.monotonic,
        max_subscriptions: int = MAX_SUBSCRIPTIONS_PER_LICENSE,
        daily_media_bytes: int = DEFAULT_DAILY_MEDIA_BYTES,
        sync_rpm: int = 6,
        lookup_rpm: int = 30,
        media_rpm: int = 90,
        peer_rpm: int = 600,
    ) -> None:
        if not public_keys:
            raise ValueError("At least one Ed25519 licensing public key is required")
        self.public_keys = dict(public_keys)
        self.clock = clock
        self.monotonic = monotonic
        self.max_subscriptions = max(1, int(max_subscriptions))
        self.daily_media_bytes = max(1, int(daily_media_bytes))
        self.limits = {
            "sync": max(1, int(sync_rpm)),
            "lookup": max(1, int(lookup_rpm)),
            "media": max(1, int(media_rpm)),
            "peer": max(1, int(peer_rpm)),
        }
        self._nonces: OrderedDict[tuple[str, str], int] = OrderedDict()
        self._buckets: OrderedDict[tuple[str, str], _TokenBucket] = OrderedDict()
        self._daily_media: dict[str, tuple[str, int]] = {}

    def _today_key(self) -> str:
        return datetime.fromtimestamp(self.clock(), _BEIJING).strftime("%Y-%m-%d")

    def allow_rate(self, scope: str, identity: str, *, period: float = 60.0) -> bool:
        rpm = self.limits[scope]
        now = self.monotonic()
        key = (scope, identity)
        bucket = self._buckets.get(key)
        if bucket is None:
            while len(self._buckets) >= MAX_BUCKETS:
                self._buckets.popitem(last=False)
            bucket = _TokenBucket(float(rpm), now)
            self._buckets[key] = bucket
        else:
            self._buckets.move_to_end(key)
            elapsed = max(0.0, now - bucket.updated_at)
            bucket.tokens = min(float(rpm), bucket.tokens + elapsed * rpm / period)
            bucket.updated_at = now
        if bucket.tokens < 1.0:
            return False
        bucket.tokens -= 1.0
        return True

    def _accept_nonce(self, device: str, nonce: str, now: int) -> None:
        while self._nonces:
            oldest_key, expires_at = next(iter(self._nonces.items()))
            if expires_at >= now and len(self._nonces) < MAX_NONCES:
                break
            self._nonces.pop(oldest_key, None)
        key = (device, nonce)
        if key in self._nonces:
            raise LicenseError("request_replayed", "请求已处理，请重试。")
        self._nonces[key] = now + 601

    def verify_header(
        self,
        header: str,
        *,
        method: str,
        path: str,
        body_sha256: str,
    ) -> AuthenticatedClient:
        if not isinstance(header, str) or not header.startswith("Bearer ") or len(header) > MAX_AUTH_HEADER_BYTES:
            raise LicenseError("invalid_request", "缺少有效的授权凭据。")
        try:
            raw = base64.b64decode(header[7:].strip(), validate=True)
            envelope = parse_json(raw)
        except (ValueError, TypeError) as exc:
            raise LicenseError("invalid_request", "授权凭据格式无效。") from exc
        if set(envelope) != {"lease", "proof"}:
            raise LicenseError("invalid_request", "授权凭据结构无效。")
        lease_env = envelope["lease"]
        proof_env = envelope["proof"]
        if not isinstance(lease_env, dict) or not isinstance(proof_env, dict):
            raise LicenseError("invalid_request", "授权凭据结构无效。")

        now = int(self.clock())
        device, proof_body = verify_request(proof_env, TWITTER_RELAY_ACTION, now)
        if (
            set(proof_body) != {"method", "path", "sha256"}
            or proof_body["method"] != method.upper()
            or proof_body["path"] != path
            or not isinstance(proof_body["sha256"], str)
            or not _SHA256_RE.fullmatch(proof_body["sha256"])
            or proof_body["sha256"] != body_sha256
        ):
            raise LicenseError("invalid_request", "请求签名与路径或正文不匹配。")

        payload = verify_lease(lease_env, self.public_keys, device)
        if payload["status"] != "active":
            raise LicenseError("license_revoked", "授权已停用，无法使用官方推特通道。")
        if now >= payload["valid_until"]:
            raise LicenseError("subscription_expired", "订阅已到期，请续期后使用官方推特通道。")
        if now >= payload["lease_until"]:
            raise LicenseError("lease_expired", "本地授权凭证已过期，请刷新授权后重试。")
        if not payload["account"]:
            raise LicenseError("account_required", "请先绑定微信账号后再使用官方推特通道。")
        if payload["plan"] not in PAID_PLANS:
            raise LicenseError(
                "paid_plan_required",
                "官方免代理推特通道仅对月付/年付正式订阅开放，请升级正式套餐或配置自备代理。",
            )

        self._accept_nonce(device, proof_env["nonce"], now)
        return AuthenticatedClient(
            license_id=payload["license_id"],
            device_id=device,
            plan=payload["plan"],
            account=payload["account"],
            valid_until=payload["valid_until"],
            lease_until=payload["lease_until"],
        )

    def media_used_today(self, license_id: str) -> int:
        today = self._today_key()
        entry = self._daily_media.get(license_id)
        if entry is None or entry[0] != today:
            return 0
        return entry[1]

    def media_remaining_today(self, license_id: str) -> int:
        return max(0, self.daily_media_bytes - self.media_used_today(license_id))

    def can_consume_media(self, license_id: str, size_bytes: int) -> bool:
        return self.media_used_today(license_id) + max(0, int(size_bytes)) <= self.daily_media_bytes

    def consume_media(self, license_id: str, size_bytes: int) -> int:
        today = self._today_key()
        # Keep the daily counter map bounded if old days accumulate.
        if len(self._daily_media) > MAX_BUCKETS:
            self._daily_media = {
                lid: val for lid, val in self._daily_media.items() if val[0] == today
            }
        used = self.media_used_today(license_id) + max(0, int(size_bytes))
        self._daily_media[license_id] = (today, used)
        return used

    def stats(self) -> dict:
        today = self._today_key()
        active_today = [val[1] for val in self._daily_media.values() if val[0] == today]
        return {
            "active_nonces": len(self._nonces),
            "media_licenses_today": len(active_today),
            "media_bytes_today": sum(active_today),
        }


def sha256_hex(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()
