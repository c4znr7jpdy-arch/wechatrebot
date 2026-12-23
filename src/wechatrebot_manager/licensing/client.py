"""Activation-code client shared by the manager and the independent runtime."""

from __future__ import annotations

from contextlib import contextmanager
import hashlib
from http.client import HTTPException
import math
from pathlib import Path
import re
import secrets
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener, getproxies, proxy_bypass

from ..single_instance import SingleInstanceLock
from .cache import LeaseCache, empty_state
from .config import LicenseChannel, load_channel
from .device import DeviceIdentity, Protection, WindowsProtection, boot_session_id, load_device, stable_machine_id
from .protocol import (
    ACCOUNT_PATTERN, CODE_MODES, FREE_MODEL_ACTION, FREE_MODEL_BASE, FREE_MODEL_CHAT, FREE_MODEL_ID,
    FREE_MODEL_IMAGE_ACTION, FREE_MODEL_IMAGE_EDIT, FREE_MODEL_IMAGE_GEN,
    PAID_PLANS, PLANS, TWITTER_RELAY_ACTION, LicenseError, canonical, display_time, encode, integer,
    parse_json, sign_request, verify_lease,
)


REFRESH_SECONDS = 1800
CLOCK_CHECKPOINT_SECONDS = 300
CLOCK_ROLLBACK_TOLERANCE = 5
_REMOTE_DENIALS = {"license_unavailable", "license_revoked", "subscription_expired"}
_ERROR_MESSAGES = {
    "code_unavailable": "激活码不可用，请检查输入或向微信群管理员领取适用的激活码。",
    "code_expired": "激活码已过领取期限，请联系微信群管理员。",
    "code_stale": "授权绑定已变更，请联系微信群管理员重新领取迁移码。",
    "preview_required": "请先预览激活码，再确认兑换。",
    "preview_stale": "预览已失效，请重新预览并确认兑换。",
    "trial_used": "此设备或微信账号已使用过试用，请领取月付或年付激活码。",
    "device_identity_unavailable": "无法确认当前设备身份，请检查系统环境后重试。",
    "device_identity_required": "领取试用需要设备身份，请更新管理器或检查系统环境后重试。",
    "license_unavailable": "当前设备授权不可用，请联系管理员恢复或迁移授权。",
    "license_revoked": "授权已撤销，自动化已暂停，请联系管理员。",
    "subscription_expired": "订阅已到期，请微信扫码入群领取续期码。",
    "account_bound": "授权已绑定其他微信账号，请在“订阅与授权”使用自助换绑。",
    "rebind_unavailable": "当前套餐不支持自助换绑微信账号。",
    "rebind_exhausted": "微信换绑次数已用完，可联系管理员购买次数码。",
    "paid_license_required": "次数码需要已有付费授权，请先兑换月卡或年卡。",
    "license_ambiguous": "本机有多份授权，请先恢复要充值的授权，或联系管理员核实。",
    "binding_changed": "授权绑定或套餐已变化，请重新读取换绑次数并确认。",
    "account_unavailable": "此微信账号无法绑定当前授权，请联系管理员。",
    "active_license_conflict": "本机已有有效付费授权，请联系管理员处理，不能直接替换。",
    "invalid_account": "请先连接微信并确认实际登录账号。",
    "invalid_request": "设备请求验证失败，请校准系统时间后重试。",
    "request_replayed": "请求已失效，请重试。",
    "rate_limited": "请求过于频繁，请稍后重试。",
    "invalid_data": "授权请求格式无效，请检查输入。",
    "service_unavailable": "授权服务暂时无法连接，有效离线凭证仍可使用。",
    "models_unavailable": "免费模型暂时不可用，请稍后重试或添加自备模型。",
    "models_disabled": "管理员尚未开放免费模型，可先添加自备模型。",
    "paid_plan_required": "免费生图仅对月付/年付正式订阅开放，请升级正式套餐或添加自备生图模型。",
    "image_quota_exhausted": "本月免费生图额度已用完，下月 1 日重置，或可配置自备生图模型。",
}


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        # Activation codes and device requests must stay at the configured service.
        raise LicenseError("service_unavailable", _ERROR_MESSAGES["service_unavailable"])


def _proxy_fallback_available(url: str) -> bool:
    parsed = urlsplit(url)
    hostname = parsed.hostname or ""
    if not hostname:
        return False
    try:
        if proxy_bypass(hostname):
            return False
    except OSError:
        pass
    proxies = getproxies()
    if not proxies:
        return False
    scheme = parsed.scheme.casefold()
    candidate = str(proxies.get(scheme) or proxies.get("all") or "").strip()
    if not candidate:
        return False
    if "://" in candidate:
        return candidate.split("://", 1)[0].casefold() in {"http", "https"}
    return True


def _open_direct_first(url: str, make_request, *, timeout: float, opener_factory=build_opener):
    """Connect directly over public internet first; fall back to system HTTP proxy only on transport error."""
    fallback = _proxy_fallback_available(url)
    direct_timeout = max(1.0, round(timeout * 0.6, 2)) if fallback else timeout
    try:
        return opener_factory(_NoRedirect(), ProxyHandler({})).open(
            make_request(), timeout=direct_timeout,
        )
    except HTTPError:
        raise
    except (OSError, URLError, HTTPException):
        if not fallback:
            raise
    proxy_timeout = max(1.0, round(timeout - direct_timeout, 2))
    return opener_factory(_NoRedirect()).open(make_request(), timeout=proxy_timeout)


def http_transport(url: str, payload: dict) -> dict:
    body = canonical(payload)
    headers = {"Content-Type": "application/json", "Accept": "application/json"}
    make_request = lambda: Request(url, data=body, method="POST", headers=dict(headers))
    try:
        try:
            response = _open_direct_first(url, make_request, timeout=10, opener_factory=build_opener)
        except HTTPError as exc:
            response = exc
        with response:
            raw = response.read(1_000_001)
        if len(raw) > 1_000_000:
            raise ValueError()
        return parse_json(raw)
    except (OSError, URLError, HTTPException, ValueError) as exc:
        raise LicenseError("service_unavailable", _ERROR_MESSAGES["service_unavailable"]) from exc


class LicenseClient:
    def __init__(self, root: str | Path, *, transport=None, clock=None,
                 protection: Protection | None = None, machine_id_source=None):
        self.root = Path(root).resolve()
        self.directory = self.root / "data" / "licensing"
        self.transport = transport or http_transport
        self.clock = clock or time
        self._boot_reader = getattr(self.clock, "boot_id", None) or boot_session_id
        self.protection = protection or WindowsProtection()
        self.machine_id_source = machine_id_source or stable_machine_id
        self.cache = LeaseCache(self.directory, self.protection)
        self.lock_key = f"licensing:{self.root}"

    def _machine_id(self) -> str:
        try:
            value = self.machine_id_source(self.root)
        except (OSError, ValueError) as exc:
            raise LicenseError("device_identity_unavailable", _ERROR_MESSAGES["device_identity_unavailable"]) from exc
        if not isinstance(value, str) or not re.fullmatch(r"[a-f0-9]{64}", value):
            raise LicenseError("device_identity_unavailable", _ERROR_MESSAGES["device_identity_unavailable"])
        return value

    @contextmanager
    def _locked(self):
        lock = SingleInstanceLock(self.lock_key)
        try:
            try:
                acquired = lock.acquire()
            except OSError as exc:
                raise LicenseError("storage_error", "无法锁定授权记录，请检查当前用户权限。") from exc
            if not acquired:
                raise LicenseError("busy", "授权操作正在进行，请稍后重试。")
            yield
        finally:
            try:
                lock.release()
            except OSError as exc:
                raise LicenseError("storage_error", "无法释放授权记录锁，请稍后重试。") from exc

    @staticmethod
    def _channel_required(channel: LicenseChannel) -> None:
        if not channel.enabled:
            raise LicenseError("licensing_disabled", "此安装尚未启用订阅授权。")
        if not channel.ready:
            raise LicenseError("configuration_pending", "授权服务尚未配置，请等待维护者配置服务后再激活。")

    def _load(self, *, create: bool = False) -> tuple[LicenseChannel, DeviceIdentity | None, dict, dict | None]:
        channel = load_channel(self.root)
        if not channel.ready:
            return channel, None, empty_state(""), None
        device = load_device(self.directory, self.protection, create=create)
        if device is None:
            return channel, None, empty_state(""), None
        state = self.cache.read(device.device_id)
        payload = None
        if state["lease"] is not None:
            payload = verify_lease(state["lease"], channel.public_keys, device.device_id)
            if payload["revision"] != state["revision"] or payload["issued_at"] != state["issued_at"]:
                raise LicenseError("lease_rollback", "授权记录版本不一致，请重新联网验证。")
        return channel, device, state, payload

    def _now(self, state: dict) -> tuple[float, bool]:
        wall = self.clock.time()
        if not state["issued_at"]:
            return wall, False
        wall_delta = wall - state["wall_time"]
        mono_delta = self.clock.monotonic() - state["monotonic_time"]
        # A restored cache must not become younger after a reboot and wall-clock
        # rollback. Offline use is restricted to the same verified Windows boot.
        try:
            same_boot = self._boot_id() == state["boot_id"]
        except LicenseError:
            same_boot = False
        rollback = (wall_delta < -CLOCK_ROLLBACK_TOLERANCE or mono_delta < 0
                    or not same_boot or state["requires_online"])
        # Within the same verified boot, advance trusted_time strictly by the
        # monotonic clock so forward NTP wall-clock corrections never push
        # trusted_time ahead of real UTC.
        if same_boot and mono_delta >= 0:
            elapsed = mono_delta
        else:
            elapsed = max(0, wall_delta, mono_delta)
        return state["trusted_time"] + elapsed, bool(rollback)

    def _boot_id(self) -> str:
        try:
            value = self._boot_reader()
            if not isinstance(value, str) or not re.fullmatch(r"[a-f0-9]{32}", value):
                raise ValueError()
            return value
        except (OSError, ValueError) as exc:
            raise LicenseError(
                "boot_identity", "无法确认 Windows 启动会话，自动化已暂停；请修复系统环境后联网验证。"
            ) from exc

    @classmethod
    def _reason(cls, state: dict, payload: dict | None, now: float, clock_error: bool,
                account: str = "", *, allow_running_offline: bool = True) -> str:
        if payload is None:
            return "unactivated"
        if clock_error:
            return "clock_error"
        if state["remote_denial"]:
            return state["remote_denial"]
        if payload["status"] == "revoked":
            return "revoked"
        if now >= payload["valid_until"]:
            return "expired"
        if now >= payload["lease_until"]:
            if not (allow_running_offline and cls._grant_matches(state["run_grant"], payload, now)):
                return "offline_expired"
        if account and payload["account"] and account != payload["account"]:
            return "account_mismatch"
        return ""

    @staticmethod
    def _grant_matches(grant: dict | None, payload: dict, now: float) -> bool:
        return bool(grant and grant["license_id"] == payload["license_id"]
                    and grant["device_id"] == payload["device"]
                    and grant["account"] == payload["account"]
                    and grant["revision"] == payload["revision"]
                    and now < grant["valid_until"])

    def _maintain(self, state: dict, payload: dict | None, account: str = "", *, persist: bool = True,
                  best_effort_clock: bool = False, allow_running_offline: bool = True) -> None:
        if payload is None:
            return
        now, clock_error = self._now(state)
        reason = self._reason(state, payload, now, clock_error, account, allow_running_offline=allow_running_offline)
        security_changed = False
        clock_changed = False
        if reason:
            security_changed = bool(state["run_grant"] or state["pause_reason"] != reason)
            state["run_grant"] = None
            state["pause_reason"] = reason
        if clock_error and not state["requires_online"]:
            state["requires_online"] = True
            state["refresh_after"] = 0
            state["refresh_failures"] = 0
            security_changed = True
        if not clock_error and now >= state["trusted_time"] + CLOCK_CHECKPOINT_SECONDS:
            state.update(trusted_time=now, wall_time=self.clock.time(), monotonic_time=self.clock.monotonic())
            clock_changed = True
        if (security_changed or clock_changed) and persist:
            try:
                self.cache.write(state)
            except LicenseError as exc:
                if exc.code == "storage_error" and best_effort_clock and not security_changed:
                    return
                raise

    @staticmethod
    def _base(channel: LicenseChannel | None = None) -> dict:
        return {
            "enabled": channel.enabled if channel else True,
            "configured": channel.ready if channel else False,
            "state": "unactivated", "message": "连接微信后可激活免费试用；已有激活码可在此查看并确认兑换。",
            "authorized": False, "can_connect": False, "can_run": False,
            "account": "", "license_id": "", "device_id": "", "plan": "",
            "valid_until": 0, "lease_until": 0, "expires_text": "", "remaining_seconds": 0,
            "plans": [{"id": key, **spec} for key, spec in PLANS.items()],
            "last_error": "", "refresh_after": 0, "run_id": "", "run_granted_at": 0,
            "clock_behind_seconds": 0,
        }

    def _snapshot(self, channel: LicenseChannel, device: DeviceIdentity | None, state: dict,
                  payload: dict | None, account: str = "", *, persist: bool = True,
                  best_effort_clock: bool = False) -> dict:
        result = self._base(channel)
        if not channel.enabled:
            result.update(state="legacy", message="此安装尚未启用订阅授权。", can_connect=True, can_run=True)
            return result
        if not channel.ready:
            result.update(state="configuration_pending", message="授权服务尚未配置，请等待维护者完成配置。")
            return result
        if device:
            result["device_id"] = device.device_id
        if payload is None:
            result["can_connect"] = True
            return result
        self._maintain(state, payload, account, persist=persist, best_effort_clock=best_effort_clock)
        now, clock_error = self._now(state)
        reason = self._reason(state, payload, now, clock_error, account)
        authorized = not reason or reason == "account_mismatch"
        can_run = bool(authorized and account and account == payload["account"]
                       and self._grant_matches(state["run_grant"], payload, now))
        wall_behind = max(0.0, now - self.clock.time())
        result.update(
            authorized=authorized, can_connect=authorized, can_run=can_run,
            account=payload["account"], license_id=payload["license_id"], plan=payload["plan"],
            valid_until=payload["valid_until"], lease_until=payload["lease_until"],
            can_restart_offline=bool(not reason and payload["account"] and now < payload["lease_until"]),
            expires_text=display_time(payload["valid_until"]),
            remaining_seconds=max(0, int(payload["valid_until"] - now)),
            last_error=state["last_error"], refresh_after=state["refresh_after"],
            run_id=state["run_grant"]["run_id"] if can_run else "",
            run_granted_at=state["run_grant"]["granted_at"] if can_run else 0,
            clock_behind_seconds=int(math.ceil(wall_behind)) if wall_behind > 0 else 0,
        )
        if reason:
            messages = {
                "expired": "订阅已到期，自动化已暂停；数据保留，续期后请手动恢复。",
                "offline_expired": "离线授权已过期，自动化已暂停；联网验证后请手动恢复。",
                "revoked": "授权已撤销，自动化已暂停，请联系管理员。",
                "clock_error": "系统已重启或时间校验异常，自动化已暂停；请校准时间并联网验证。",
                "account_mismatch": "实际登录微信与授权绑定账号不一致，自动化已暂停。",
                **_ERROR_MESSAGES,
            }
            result.update(state=reason, message=messages.get(reason, "授权暂不可用，请重新验证。"))
            if reason in {"expired", "subscription_expired"} and payload["plan"] == "trial":
                result["message"] = "你的试用已结束，可联系群主购买"
        elif not payload["account"]:
            result.update(state="active_unbound", message="设备已激活，请连接微信并确认绑定实际账号。")
        elif can_run:
            result.update(state="running", message="授权有效，自动化运行许可已开启。")
        elif state["pause_reason"]:
            result.update(state="paused", message="授权有效，自动化已暂停；请手动启动恢复。")
        else:
            result.update(state="ready", message="授权成功，请手动启动自动化。")
        if authorized and state["last_error"] == "service_unavailable":
            if result["can_restart_offline"]:
                result["message"] += " 本次开机内，离线凭证到期前可重新启动机器人。重启电脑后须联网验证。"
            elif can_run:
                result["message"] += " 本次可继续运行，停止后须联网验证才能再次启动。"
            else:
                result["message"] += " 授权服务暂不可达，请联网重新验证。"
        return result

    def snapshot(self, account: str = "") -> dict:
        """Read local status only; neither network nor first-use device creation."""
        try:
            try:
                with self._locked():
                    return self._snapshot(*self._load(), account, best_effort_clock=True)
            except LicenseError as exc:
                if exc.code != "busy":
                    raise
                # Network refresh can hold the writer lock. Atomic files still give
                # the independent runtime a coherent, locally verifiable lease.
                return self._snapshot(*self._load(), account, persist=False)
        except LicenseError as exc:
            try:
                channel = load_channel(self.root)
            except LicenseError:
                channel = None
            result = self._base(channel)
            result.update(state=exc.code, message=str(exc))
            return result

    @staticmethod
    def _code(value: str) -> str:
        if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_-]{8,160}", value.strip()):
            raise LicenseError("invalid_data", "请输入完整的激活码。")
        return value.strip()

    def _sign(self, device: DeviceIdentity, state: dict, action: str, body: dict) -> dict:
        self._boot_id()  # Do not consume an activation code when boot identity cannot be verified.
        now, clock_error = self._now(state)
        return sign_request(device.key, action, body, int(self.clock.time() if clock_error else now), secrets.token_hex(16))

    def _request(self, channel: LicenseChannel, device: DeviceIdentity, state: dict,
                 action: str, body: dict) -> tuple[dict, str, float]:
        signed = self._sign(device, state, action, body)
        nonce = signed["nonce"]
        started = self.clock.monotonic()
        try:
            response = self.transport(f"{channel.service_url}/v1/{action}", signed)
        except (OSError, TimeoutError) as exc:
            raise LicenseError("service_unavailable", _ERROR_MESSAGES["service_unavailable"]) from exc
        if not isinstance(response, dict) or type(response.get("ok")) is not bool:
            raise LicenseError("invalid_response", "授权服务响应无效，请稍后重试。")
        if not response["ok"]:
            error = response.get("error")
            code = error.get("code") if isinstance(error, dict) else None
            if not isinstance(code, str) or code not in _ERROR_MESSAGES:
                code = "service_unavailable"
            if code in _REMOTE_DENIALS and action in {"refresh", "bind", "rebind"}:
                state.update(remote_denial=code, run_grant=None, pause_reason=code)
                self.cache.write(state)
            raise LicenseError(code, _ERROR_MESSAGES[code])
        data = response.get("data")
        if not isinstance(data, dict):
            raise LicenseError("invalid_response", "授权服务响应无效，请稍后重试。")
        return data, nonce, max(0, self.clock.monotonic() - started)

    def twitter_relay_authorization(self, method: str, path: str, raw: bytes, run_id: str) -> str:
        """Build a stateless lease + device-proof Authorization header for paid Twitter relay."""
        channel, device, state, payload = self._load()
        self._channel_required(channel)
        now, clock_error = self._now(state)
        if (
            not device
            or not payload
            or not state.get("lease")
            or self._reason(state, payload, now, clock_error)
            or not self._grant_matches(state["run_grant"], payload, now)
            or not run_id
            or state["run_grant"]["run_id"] != run_id
        ):
            raise LicenseError("automation_paused", "当前运行授权不可用，请重新验证后启动机器人。")
        if payload["plan"] not in PAID_PLANS:
            raise LicenseError(
                "paid_plan_required",
                "官方免代理推特通道仅对月付/年付正式订阅开放，请升级正式套餐或配置自备代理。",
            )
        if now >= payload["lease_until"]:
            raise LicenseError("lease_expired", "本地授权凭证已过期，请联网刷新授权后重试。")
        self._boot_id()
        proof = sign_request(
            device.key,
            TWITTER_RELAY_ACTION,
            {
                "method": method.upper(),
                "path": path,
                "sha256": hashlib.sha256(raw).hexdigest(),
            },
            int(now),
            secrets.token_hex(16),
        )
        return "Bearer " + encode(canonical({"lease": state["lease"], "proof": proof}))

    def free_models(self) -> dict:
        """A catalogue read does not create a device, activate a trial or change the run grant."""
        channel, device, state, payload = self._load()
        self._channel_required(channel)
        now, clock_error = self._now(state)
        reason = self._reason(state, payload, now, clock_error)
        if not device or not payload or reason:
            raise LicenseError(reason or "unactivated", "请先激活免费试用或验证有效订阅，再读取免费模型。")
        data, _, _ = self._request(channel, device, state, "free-models", {"license_id": payload["license_id"]})
        items = data.get("items")
        if (not isinstance(items, list) or len(items) > 1000
                or any(not isinstance(item, str) or not FREE_MODEL_ID.fullmatch(item) for item in items)):
            raise LicenseError("invalid_response", "免费模型列表无效，请稍后重试。")
        raw_image_items = data.get("image_items")
        image_items: list[str] = []
        if raw_image_items is not None:
            if (not isinstance(raw_image_items, list) or len(raw_image_items) > 1000
                    or any(not isinstance(item, str) or not FREE_MODEL_ID.fullmatch(item) for item in raw_image_items)):
                raise LicenseError("invalid_response", "免费生图模型列表无效，请稍后重试。")
            image_items = list(dict.fromkeys(raw_image_items))
        raw_quota = data.get("image_quota")
        image_quota = None
        if raw_quota is not None:
            try:
                if (not isinstance(raw_quota, dict)
                        or not isinstance(raw_quota.get("period"), str)
                        or not re.fullmatch(r"\d{4}-\d{2}", raw_quota["period"])
                        or type(raw_quota.get("eligible")) is not bool
                        or type(raw_quota.get("paid_only")) is not bool):
                    raise ValueError()
                limit = integer(raw_quota["limit"])
                used = integer(raw_quota["used"])
                remaining = integer(raw_quota["remaining"])
                image_quota = {
                    "limit": limit,
                    "used": used,
                    "remaining": remaining,
                    "period": raw_quota["period"],
                    "eligible": raw_quota["eligible"],
                    "paid_only": raw_quota["paid_only"],
                }
            except (KeyError, TypeError, ValueError, LicenseError) as exc:
                raise LicenseError("invalid_response", "免费生图额度信息无效，请稍后重试。") from exc
        result: dict = {
            "items": list(dict.fromkeys(items)),
            "image_items": image_items,
            "api_base": channel.service_url + FREE_MODEL_BASE,
        }
        if image_quota is not None:
            result["image_quota"] = image_quota
        return result

    def free_chat_authorization(self, url: str, raw: bytes, run_id: str) -> str:
        channel, device, state, payload = self._load()
        self._channel_required(channel)
        now, clock_error = self._now(state)
        if (url != channel.service_url + FREE_MODEL_BASE + FREE_MODEL_CHAT or not device or not payload
                or self._reason(state, payload, now, clock_error) or not self._grant_matches(state["run_grant"], payload, now)
                or not run_id or state["run_grant"]["run_id"] != run_id):
            raise LicenseError("automation_paused", "当前运行授权不可用，请重新验证后启动机器人。")
        signed = self._sign(device, state, FREE_MODEL_ACTION, {
            "license_id": payload["license_id"], "revision": payload["revision"],
            "sha256": hashlib.sha256(raw).hexdigest(),
        })
        return "Bearer " + encode(canonical(signed))

    def free_image_authorization(self, url: str, raw: bytes, run_id: str) -> str:
        channel, device, state, payload = self._load()
        self._channel_required(channel)
        now, clock_error = self._now(state)
        base = channel.service_url + FREE_MODEL_BASE
        if url == base + FREE_MODEL_IMAGE_GEN:
            path = FREE_MODEL_IMAGE_GEN
        elif url == base + FREE_MODEL_IMAGE_EDIT:
            path = FREE_MODEL_IMAGE_EDIT
        else:
            raise LicenseError("automation_paused", "当前运行授权不可用，请重新验证后启动机器人。")
        if (not device or not payload
                or self._reason(state, payload, now, clock_error) or not self._grant_matches(state["run_grant"], payload, now)
                or not run_id or state["run_grant"]["run_id"] != run_id):
            raise LicenseError("automation_paused", "当前运行授权不可用，请重新验证后启动机器人。")
        signed = self._sign(device, state, FREE_MODEL_IMAGE_ACTION, {
            "license_id": payload["license_id"],
            "revision": payload["revision"],
            "path": path,
            "sha256": hashlib.sha256(raw).hexdigest(),
        })
        return "Bearer " + encode(canonical(signed))

    @staticmethod
    def _account(account: str) -> str:
        if not isinstance(account, str) or not ACCOUNT_PATTERN.fullmatch(account):
            raise LicenseError("invalid_account", _ERROR_MESSAGES["invalid_account"])
        return account

    def trial_status(self, account: str) -> dict:
        account = self._account(account)
        machine_id = self._machine_id()
        with self._locked():
            channel, device, state, _ = self._load(create=True)
            self._channel_required(channel)
            data, _, _ = self._request(channel, device, state, "trial-status", {
                "account": account, "machine_id": machine_id,
            })
            try:
                status = data["state"]
                deadline, remaining = integer(data["valid_until"]), integer(data["remaining_seconds"])
                if (status not in {"eligible", "active", "ended", "used", "paid"}
                        or data["account"] != account
                        or type(data["eligible"]) is not bool or type(data["recoverable"]) is not bool
                        or data["eligible"] != (status == "eligible")
                        or data["recoverable"] != (status == "active")
                        or remaining > PLANS["trial"]["seconds"] or (status == "active" and (not deadline or not remaining))
                        or (status != "active" and remaining)):
                    raise ValueError()
            except (KeyError, TypeError, ValueError, LicenseError) as exc:
                raise LicenseError("invalid_response", "试用状态响应无效，请稍后重试。") from exc
            return {key: data[key] for key in (
                "state", "eligible", "recoverable", "account", "valid_until", "remaining_seconds",
            )}

    def claim_trial(self, account: str) -> dict:
        account = self._account(account)
        machine_id = self._machine_id()
        with self._locked():
            channel, device, state, payload = self._load(create=True)
            self._channel_required(channel)
            now, clock_error = self._now(state)
            if payload:
                if clock_error:
                    raise LicenseError("clock_error", "请先联网验证现有授权，再查看试用资格。")
                if payload["status"] != "active" or state["remote_denial"]:
                    raise LicenseError("license_unavailable", _ERROR_MESSAGES["license_unavailable"])
                if payload["plan"] != "trial" and payload["valid_until"] > now:
                    raise LicenseError("active_license_conflict", _ERROR_MESSAGES["active_license_conflict"])
                if payload["plan"] == "trial" and payload["valid_until"] <= now:
                    raise LicenseError("trial_used", "你的试用已结束，可联系群主购买")
            data, nonce, elapsed = self._request(channel, device, state, "trial-claim", {
                "account": account, "machine_id": machine_id, "trial_seconds": PLANS["trial"]["seconds"],
            })
            approved = {"mode": "trial", "replaces_license_id": payload["license_id"] if payload else ""}
            return self._accept(channel, device, state, payload, data, nonce, elapsed,
                                account=account, approved=approved)

    def preview(self, code: str) -> dict:
        code = self._code(code)
        with self._locked():
            channel, device, state, payload = self._load(create=True)
            self._channel_required(channel)
            body = {"code": code}
            try:
                body["machine_id"] = self._machine_id()
            except LicenseError as exc:
                if exc.code != "device_identity_unavailable":
                    raise
            # A signed revocation is terminal for that license. A new paid card
            # opens an independent license instead of targeting the revoked one.
            reactivating = bool(payload and payload["status"] == "revoked")
            if payload and not reactivating:
                body["license_id"] = payload["license_id"]
            try:
                data, _, _ = self._request(channel, device, state, "preview", body)
            except LicenseError as exc:
                if exc.code != "license_revoked" or reactivating or not payload:
                    raise
                # Admin may have revoked the cached license before this client refreshed.
                # Fetch the signed revocation lease once so reactivation can proceed seamlessly.
                try:
                    refresh_data, refresh_nonce, refresh_elapsed = self._request(
                        channel, device, state, "refresh", {"license_id": payload["license_id"]},
                    )
                    self._accept(channel, device, state, payload, refresh_data, refresh_nonce, refresh_elapsed)
                    channel, device, state, payload = self._load()
                except LicenseError:
                    raise exc from None
                if not payload or payload["status"] != "revoked":
                    raise
                reactivating = True
                body.pop("license_id", None)
                data, _, _ = self._request(channel, device, state, "preview", body)
            try:
                if (not isinstance(data["preview_id"], str) or not 1 <= len(data["preview_id"]) <= 256
                        or data["plan"] not in PLANS or type(data["already_redeemed"]) is not bool
                        or data["mode"] not in CODE_MODES
                        or not isinstance(data["license_id"], str) or len(data["license_id"]) > 128
                        or not isinstance(data.get("replaces_license_id", ""), str)):
                    raise ValueError()
                integer(data["valid_until"])
                integer(data["expires_at"])
                if "account" in data and (not isinstance(data["account"], str) or len(data["account"]) > 128):
                    raise ValueError()
                if "previous_valid_until" in data:
                    integer(data["previous_valid_until"])
                for kind in ("rebind", "migration"):
                    before, after = kind + "_before", kind + "_after"
                    if before in data or after in data:
                        integer(data[before])
                        integer(data[after])
                        if data["already_redeemed"] and data[before] != data[after]:
                            raise ValueError()
                if data["mode"] == "rebind_credit":
                    for name in ("rebind_credits", "rebind_before", "rebind_after"):
                        integer(data[name])
                    if (not data["license_id"] or data["plan"] == "trial" or data.get("replaces_license_id")
                            or not 1 <= data["rebind_credits"] <= 1000
                            or data["rebind_after"] != data["rebind_before"] + (0 if data["already_redeemed"] else data["rebind_credits"])):
                        raise ValueError()
                replaced = data.get("replaces_license_id", "")
                if replaced and (data["mode"] != "migration" or not payload
                                 or replaced != payload["license_id"] or not data["license_id"]
                                 or data["license_id"] == replaced):
                    raise ValueError()
            except (ValueError, TypeError, KeyError) as exc:
                raise LicenseError("invalid_response", "激活码预览无效，请重新预览。") from exc
            if reactivating and (
                data["mode"] != "new" or data["plan"] not in {"month", "year"} or replaced
                or data["license_id"] == payload["license_id"]
                or bool(data["license_id"]) != data["already_redeemed"]
            ):
                raise LicenseError("code_unavailable", _ERROR_MESSAGES["code_unavailable"])
            result = {key: data[key] for key in (
                "preview_id", "plan", "mode", "valid_until", "license_id", "already_redeemed", "expires_at",
            )} | {"message": str(data.get("message", ""))[:300], "replaces_license_id": replaced}
            result.update({key: data[key] for key in (
                "account", "previous_valid_until", "rebind_credits", "rebind_before", "rebind_after",
                "migration_before", "migration_after",
            ) if key in data})
            if reactivating and not data["already_redeemed"]:
                result["message"] = ("旧授权保持撤销；确认后新开通授权，从本次兑换起算，不继承旧授权的剩余时长。"
                                     "兑换后需重新绑定微信并手动恢复机器人。")
            if data["plan"] == "trial" and data["mode"] == "new" and not data["already_redeemed"] and "machine_id" not in body:
                raise LicenseError("device_identity_unavailable", _ERROR_MESSAGES["device_identity_unavailable"])
            state["pending_preview"] = {
                **{key: result[key] for key in (
                    "preview_id", "mode", "license_id", "replaces_license_id", "plan", "valid_until", "expires_at",
                )},
                "code_hash": hashlib.sha256(code.encode("utf-8")).hexdigest(),
                "current_license_id": payload["license_id"] if payload else "",
            }
            self._maintain(state, payload, persist=False)
            self.cache.write(state)
            return result

    def prepare_device(self) -> dict:
        """Explicitly create a device fingerprint before requesting a migration code."""
        with self._locked():
            channel, device, state, payload = self._load(create=True)
            self._channel_required(channel)
            return self._snapshot(channel, device, state, payload, payload["account"] if payload else "")

    @staticmethod
    def _response_payload(channel: LicenseChannel, device: DeviceIdentity, state: dict, old: dict | None,
                          data: dict, nonce: str, account: str, approved: dict | None) -> tuple[dict, bool]:
        envelope = data.get("lease")
        if not isinstance(envelope, dict):
            raise LicenseError("invalid_lease", "授权服务未返回有效凭证，请重新验证。")
        payload = verify_lease(envelope, channel.public_keys, device.device_id)
        if payload["request_nonce"] != nonce:
            raise LicenseError("lease_replayed", "授权响应已失效，请重新验证。")
        switching = bool(old and payload["license_id"] != old["license_id"])
        permitted_switch = bool(approved and approved["mode"] == "migration" and old
                                and approved["replaces_license_id"] == old["license_id"]
                                and approved["license_id"] == payload["license_id"])
        if approved and approved["mode"] == "new" and old and old["status"] == "revoked":
            permitted_switch = bool(
                switching and approved["current_license_id"] == old["license_id"]
                and not approved["replaces_license_id"] and approved["plan"] in {"month", "year"}
                and payload["status"] == "active" and payload["plan"] == approved["plan"]
                and (not approved["license_id"] or (
                    payload["license_id"] == approved["license_id"]
                    and payload["valid_until"] == approved["valid_until"]
                ))
            )
            if not permitted_switch:
                raise LicenseError("identity_mismatch", "返回的授权身份不匹配，请重新验证。")
        if approved and approved["mode"] == "trial":
            if (payload["plan"] != "trial" or payload["status"] != "active" or not payload["account"]
                    or not payload["issued_at"] < payload["valid_until"] <= payload["issued_at"] + PLANS["trial"]["seconds"]
                    or (old and old["plan"] == "trial" and payload["valid_until"] != old["valid_until"])):
                raise LicenseError("invalid_lease", "试用授权响应无效，请重新验证。")
            permitted_switch = bool(old and old["plan"] != "trial"
                                    and approved["replaces_license_id"] == old["license_id"]
                                    and old["valid_until"] <= payload["issued_at"])
        if (switching and not permitted_switch) or (account and payload["account"] != account):
            raise LicenseError("identity_mismatch", "返回的授权身份不匹配，请重新验证。")
        if approved and approved["mode"] in {"migration", "rebind_credit"} and (
            payload["license_id"] != approved["license_id"] or payload["plan"] != approved["plan"]
            or payload["valid_until"] != approved["valid_until"]
        ):
            if approved["mode"] == "migration":
                raise LicenseError("migration_mismatch", "迁入授权与已确认的预览不一致，请重新预览。")
            raise LicenseError("credit_mismatch", "次数充值后的授权与预览不一致，请重新验证。")
        if (not switching and payload["revision"] < state["revision"]) or payload["issued_at"] < state["issued_at"]:
            raise LicenseError("lease_rollback", "授权响应版本已过期，请重新验证。")
        if old and not switching and payload["revision"] == state["revision"]:
            if any(payload[field] != old[field] for field in ("plan", "status", "valid_until", "account")):
                raise LicenseError("lease_rollback", "授权响应版本不一致，请重新验证。")
        return payload, switching

    def _accept(self, channel: LicenseChannel, device: DeviceIdentity, state: dict,
                old: dict | None, data: dict, nonce: str, round_trip: float, *, account: str = "",
                approved: dict | None = None) -> dict:
        boot_id = self._boot_id()
        payload, switching = self._response_payload(channel, device, state, old, data, nonce, account, approved)
        self._maintain(state, old, persist=False)
        now, clock_error = self._now(state)
        grant = state["run_grant"]
        migrating = bool(approved and approved["mode"] == "migration")
        preserve_run = bool(old and not switching and not migrating
                            and not self._reason(state, old, now, clock_error)
                            and self._grant_matches(grant, old, now)
                            and payload["account"] == old["account"]
                            and payload["status"] == "active"
                            and payload["issued_at"] < payload["lease_until"])
        if preserve_run:
            grant.update(revision=payload["revision"], valid_until=payload["valid_until"])
        else:
            grant = None
        state.update(
            lease=data["lease"], revision=payload["revision"], issued_at=payload["issued_at"],
            # Count the whole request round trip conservatively: transmission
            # latency must never buy extra seconds after subscription expiry.
            trusted_time=payload["issued_at"] + round_trip,
            wall_time=self.clock.time(), monotonic_time=self.clock.monotonic(),
            boot_id=boot_id,
            requires_online=False, remote_denial="", last_error="", refresh_failures=0,
            refresh_after=max(payload["issued_at"] + 60,
                              min(payload["issued_at"] + REFRESH_SECONDS, payload["lease_until"] - 60)),
            run_grant=grant,
        )
        if migrating:
            state["pause_reason"] = "migration"
        self._maintain(state, payload, persist=False)
        self.cache.write(state)
        return self._snapshot(channel, device, state, payload, account or payload["account"], persist=False)

    def redeem(self, code: str, preview_id: str) -> dict:
        code = self._code(code)
        if not isinstance(preview_id, str) or not 1 <= len(preview_id) <= 256:
            raise LicenseError("preview_required", _ERROR_MESSAGES["preview_required"])
        with self._locked():
            channel, device, state, payload = self._load()
            self._channel_required(channel)
            if not device:
                raise LicenseError("preview_required", _ERROR_MESSAGES["preview_required"])
            approved = state["pending_preview"]
            if (not approved or approved["preview_id"] != preview_id
                    or approved["code_hash"] != hashlib.sha256(code.encode("utf-8")).hexdigest()):
                raise LicenseError("preview_required", _ERROR_MESSAGES["preview_required"])
            current_id = payload["license_id"] if payload else ""
            if approved["replaces_license_id"] and current_id not in {
                approved["replaces_license_id"], approved["license_id"],
            }:
                raise LicenseError("preview_stale", _ERROR_MESSAGES["preview_stale"])
            body = {"code": code, "preview_id": preview_id}
            if approved["plan"] == "trial" and approved["mode"] == "new" and not approved["license_id"]:
                body["machine_id"] = self._machine_id()
            data, nonce, elapsed = self._request(channel, device, state, "redeem", body)
            return self._accept(channel, device, state, payload, data, nonce, elapsed, approved=approved)

    def _refresh(self, *, force: bool) -> dict:
        with self._locked():
            channel, device, state, payload = self._load()
            if not force and (not channel.ready or payload is None):
                return self._snapshot(channel, device, state, payload)
            self._channel_required(channel)
            if not device or payload is None:
                raise LicenseError("unactivated", "请先使用激活码激活设备。")
            now, clock_error = self._now(state)
            if not force and not clock_error and now < state["refresh_after"]:
                return self._snapshot(channel, device, state, payload, payload["account"], best_effort_clock=True)
            self._maintain(state, payload, persist=False)
            now, _ = self._now(state)
            if not force and now < state["refresh_after"]:
                return self._snapshot(channel, device, state, payload, payload["account"], best_effort_clock=True)
            try:
                data, nonce, elapsed = self._request(channel, device, state, "refresh", {"license_id": payload["license_id"]})
                return self._accept(channel, device, state, payload, data, nonce, elapsed)
            except LicenseError as exc:
                self._maintain(state, payload, persist=False)
                state["refresh_failures"] = min(state["refresh_failures"] + 1, 20)
                state["refresh_after"] = now + min(REFRESH_SECONDS, 30 * 2 ** (state["refresh_failures"] - 1))
                state["last_error"] = exc.code
                self.cache.write(state)
                raise

    def refresh(self) -> dict:
        return self._refresh(force=True)

    def refresh_if_due(self) -> dict:
        """Call from runtime maintenance, not from manager status polling."""
        try:
            return self._refresh(force=False)
        except LicenseError:
            return self.snapshot()

    def bind(self, account: str) -> dict:
        account = self._account(account)
        with self._locked():
            channel, device, state, payload = self._load()
            self._channel_required(channel)
            if not device or payload is None:
                raise LicenseError("unactivated", "请先使用激活码激活设备。")
            data, nonce, elapsed = self._request(channel, device, state, "bind", {
                "license_id": payload["license_id"], "account": account,
            })
            return self._accept(channel, device, state, payload, data, nonce, elapsed, account=account)

    def binding_status(self) -> dict:
        """Read server-owned counters without connecting WeChat or granting a run."""
        with self._locked():
            channel, device, state, payload = self._load()
            self._channel_required(channel)
            if not device or payload is None:
                raise LicenseError("unactivated", "请先激活订阅后再查看换绑次数。")
            data, _, _ = self._request(channel, device, state, "binding-status", {"license_id": payload["license_id"]})
            try:
                if (data["license_id"] != payload["license_id"] or data["plan"] not in PLANS
                        or not isinstance(data["account"], str)
                        or (data["account"] and not ACCOUNT_PATTERN.fullmatch(data["account"]))
                        or type(data["can_rebind"]) is not bool):
                    raise ValueError()
                for field in ("revision", "rebind_limit", "rebind_used", "rebind_remaining"):
                    integer(data[field])
                if "migration_remaining" in data:
                    integer(data["migration_remaining"])
                if (data["revision"] < state["revision"]
                        or data["rebind_remaining"] != max(0, data["rebind_limit"] - data["rebind_used"])
                        or (data["can_rebind"] and (not data["account"] or not data["rebind_remaining"]))):
                    raise ValueError()
            except (KeyError, TypeError, ValueError) as exc:
                raise LicenseError("invalid_response", "换绑次数暂时无法读取，请重新查询。") from exc
            return {field: data[field] for field in ("license_id", "account", "plan", "revision",
                    "rebind_limit", "rebind_used", "rebind_remaining", "can_rebind", "migration_remaining") if field in data}

    def rebind(self, account: str, *, expected_account: str, expected_revision: int) -> dict:
        account, expected_account = self._account(account), self._account(expected_account)
        integer(expected_revision)
        with self._locked():
            channel, device, state, payload = self._load()
            self._channel_required(channel)
            if not device or payload is None:
                raise LicenseError("unactivated", "请先激活订阅后再换绑。")
            # Rebinding never preserves an old account's automation session.
            state.update(run_grant=None, pause_reason="rebind")
            self.cache.write(state)
            data, nonce, elapsed = self._request(channel, device, state, "rebind", {
                "license_id": payload["license_id"], "account": account,
                "expected_account": expected_account, "expected_revision": expected_revision,
            })
            rebound, _ = self._response_payload(channel, device, state, payload, data, nonce, account, None)
            if (rebound["plan"] != payload["plan"] or rebound["valid_until"] != payload["valid_until"]
                    or rebound["status"] != "active"):
                raise LicenseError("invalid_lease", "换绑后的套餐权益不一致，请重新验证授权。")
            return self._accept(channel, device, state, payload, data, nonce, elapsed, account=account)

    def authorize_run(self, account: str) -> dict:
        with self._locked():
            channel, device, state, payload = self._load()
            if not channel.enabled:
                return self._snapshot(channel, device, state, payload, account)
            self._channel_required(channel)
            self._maintain(state, payload, account, allow_running_offline=False)
            now, clock_error = self._now(state)
            reason = self._reason(state, payload, now, clock_error, account, allow_running_offline=False)
            if reason or not account or not payload["account"]:
                result = self._snapshot(channel, device, state, payload, account)
                raise LicenseError(reason or "account_required", result["message"] if reason else "请先连接并绑定实际微信账号。")
            if not self._grant_matches(state["run_grant"], payload, now):
                state["run_grant"] = {
                    "license_id": payload["license_id"], "device_id": device.device_id,
                    "account": account, "valid_until": payload["valid_until"],
                    "revision": payload["revision"], "granted_at": int(now), "run_id": secrets.token_hex(16),
                }
            state["pause_reason"] = ""
            self.cache.write(state)
            return self._snapshot(channel, device, state, payload, account)

    def pause(self) -> dict:
        with self._locked():
            channel, device, state, payload = self._load()
            if device and payload:
                state.update(run_grant=None, pause_reason="user")
                self.cache.write(state)
            return self._snapshot(channel, device, state, payload, payload["account"] if payload else "")


__all__ = ["LicenseClient"]
