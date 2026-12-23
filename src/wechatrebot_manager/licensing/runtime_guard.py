"""Local execution guards shared by the independent core and bridge processes."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from contextlib import closing
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime
from functools import wraps
from http.client import HTTPConnection, HTTPException
import inspect
import logging
import os
from pathlib import Path
import threading
import time
from typing import Callable

from ..port_config import load_runtime_ports
from .client import CLOCK_ROLLBACK_TOLERANCE, LicenseClient
from .config import load_channel
from .protocol import (
    ACCOUNT_PATTERN,
    FREE_MODEL_IMAGE_EDIT,
    FREE_MODEL_IMAGE_GEN,
    FREE_MODEL_MARKER,
    LicenseError,
    parse_json,
)

_LOG = logging.getLogger(__name__)
_READ_HOOK_PATHS = frozenset({
    "/api/health", "/api/get_profile_cache", "/api/get_contact", "/api/get_cdn_info",
    "/api/get_cgi_offset", "/api/get_frien_lists", "/api/update_all_friend",
    "/api/get_chatroom_list", "/api/get_room_members", "/api/get_chatroom_detail_cache",
    "/api/download_img", "/api/cdn_download", "/api/download_file",
    "/api/download_voice", "/api/download_video",
})
_READ_ONEBOT_ACTIONS = frozenset({
    "get_login_info", "get_self_info", "get_status", "get_version_info", "get_version",
    "can_send_image", "can_send_record", "get_msg", "get_group_msg_history",
    "get_friend_list", "get_group_list", "get_group_info", "get_stranger_info", "get_user_info",
    "get_group_member_info", "get_group_member_list", "get_group_member_cache",
})
_EVENT_RUN_ID_FIELD = "_wechatrebot_license_run_id"
_action_session: ContextVar[str | None] = ContextVar("wechatrebot_license_action", default=None)
_action_account: ContextVar[str] = ContextVar("wechatrebot_action_account", default="")
_PROVIDER_CALLS = frozenset({
    "text_chat", "text_chat_stream", "get_text", "get_audio", "get_audio_stream",
    "get_embedding", "get_embeddings", "get_embeddings_batch", "rerank",
})
_TRANSIENT_AUTH_ERRORS = frozenset({
    "cache_error", "storage_error", "device_error", "authorization_unavailable",
})
_TRANSIENT_CORE_STOP_THRESHOLD = 5
_STREAM_POST_CHUNK_RECHECK_SECONDS = 0.25


@dataclass(frozen=True, slots=True)
class _VerifiedSession:
    run_id: str
    account: str
    valid_until: int
    anchor_now: float
    anchor_monotonic: float
    anchor_wall: float


def resolve_install_root(module_file: str | Path = __file__, environ=None) -> Path | None:
    """Installed package placement is authoritative; environment is dev-only fallback."""
    path = Path(module_file).resolve()
    for parent in path.parents:
        if parent.name.casefold() == "python" and [item.name.casefold() for item in list(parent.parents)[:2]] == ["engine", "app"]:
            parents = list(parent.parents)
            if len(parents) >= 5 and parents[3].name.casefold() == "versions":
                return parents[4]
            return parents[2]
        if parent.name.casefold() == "src":
            parents = list(parent.parents)
            if (
                len(parents) >= 4
                and parents[0].name.casefold() == "manager"
                and parents[2].name.casefold() == "versions"
            ):
                return parents[3]
        if parent.name.casefold() != "site-packages":
            continue
        if [item.name.casefold() for item in list(parent.parents)[:3]] == ["lib", "python", "runtime"]:
            return parent.parents[3]
    configured = (os.environ if environ is None else environ).get("WECHATREBOT_INSTALL_ROOT", "")
    return Path(configured).expanduser().resolve() if configured else None


def probe_account(install_root: str | Path | None = None) -> str:
    """Read the bridge's actual identity, independently of the manager window."""
    try:
        port = load_runtime_ports(install_root).bridge_callback if install_root is not None else 5000
    except (OSError, ValueError, TypeError):
        # Invalid saved configuration is not a temporary health-query failure.
        # Keep it denied without falling back to another installation's port.
        return ""
    try:
        # Query the configured loopback port afresh. A general URL opener also
        # loads the Windows TLS trust store on every plain HTTP request.
        # HTTPConnection neither reads proxy settings nor follows redirects.
        with closing(HTTPConnection("127.0.0.1", port, timeout=2.0)) as connection:
            connection.request("GET", "/api/health")
            with connection.getresponse() as response:
                if response.status != 200:
                    raise ValueError()
                if response.length is not None and response.length > 16_384:
                    raise ValueError()
                raw = response.read(16_385)
                if response.length:
                    raise ValueError()  # Incomplete Content-Length, even if the prefix parses.
        if len(raw) > 16_384:
            raise ValueError()
        value = parse_json(raw)
        if any(value.get(field) is not True for field in (
            "service_ready", "status_available", "hook_ready",
        )):
            raise ValueError()
        if value.get("wechat_logged_in") is False:
            return ""
        account = value.get("wechat_identity")
        if value.get("wechat_logged_in") is not True or not isinstance(account, str) or not ACCOUNT_PATTERN.fullmatch(account):
            raise ValueError()
        return account
    except (OSError, HTTPException, ValueError, TypeError) as exc:
        raise LicenseError(
            "account_status_unavailable", "微信账号状态暂时不可用，正在重新确认连接。"
        ) from exc


class RuntimeGuard:
    def __init__(self, root: str | Path | None = None, *, client=None, account_source=None):
        self.root = Path(root).resolve() if root is not None else resolve_install_root()
        # Source-only legacy tests have no installation. This fallback is never
        # accepted once the bundled commercial channel is enabled.
        self._channel_root = self.root or Path(__file__).resolve().parents[1]
        self.client = client or LicenseClient(self._channel_root)
        self.account_source: Callable[[], str] = account_source or (lambda: probe_account(self.root))
        self._refresh_stop = threading.Event()
        self._refresh_thread: threading.Thread | None = None
        self._refresh_lock = threading.Lock()
        self._core_session: str | None = None
        self._core_block_lock = threading.Lock()
        self._core_blocked = False
        self._core_stop_reason = ""
        self._verified_session: _VerifiedSession | None = None

    @staticmethod
    def _denied(reason: str, message: str) -> dict:
        return {"enabled": True, "can_run": False, "state": reason, "message": message, "run_id": ""}

    def _remember_verified_session(self, state: dict, account: str) -> None:
        run_id = state.get("run_id")
        valid_until = state.get("valid_until")
        remaining = state.get("remaining_seconds")
        if (
            not account
            or not isinstance(run_id, str) or not run_id
            or type(valid_until) is not int or valid_until <= 0
            or type(remaining) is not int or remaining < 0
        ):
            return
        clock = getattr(self.client, "clock", time)
        with self._core_block_lock:
            self._verified_session = _VerifiedSession(
                run_id=run_id,
                account=account,
                valid_until=valid_until,
                anchor_now=float(valid_until - remaining),
                anchor_monotonic=float(clock.monotonic()),
                anchor_wall=float(clock.time()),
            )

    def _clear_verified_session(self) -> None:
        with self._core_block_lock:
            self._verified_session = None

    def _check_memory_expiry(self) -> dict | None:
        with self._core_block_lock:
            session = self._verified_session
            core_session = self._core_session
            if session is None or (core_session is not None and session.run_id != core_session):
                return None
        clock = getattr(self.client, "clock", time)
        wall_delta = float(clock.time()) - session.anchor_wall
        mono_delta = float(clock.monotonic()) - session.anchor_monotonic
        if wall_delta < -CLOCK_ROLLBACK_TOLERANCE or mono_delta < 0:
            return self._denied("clock_error", "系统已重启或时间校验异常，自动化已暂停；请校准时间并联网验证。")
        if session.anchor_now + mono_delta >= session.valid_until:
            return self._denied("expired", "订阅已到期，自动化已暂停；数据保留，续期后请手动恢复。")
        return None

    def _finalize_status(self, state: dict, actual: str = "") -> dict:
        if state.get("can_run") and actual:
            self._remember_verified_session(state, actual)
            return state
        state_code = str(state.get("state") or "")
        if state_code in _TRANSIENT_AUTH_ERRORS:
            if (memory_denial := self._check_memory_expiry()) is not None:
                return memory_denial
            return state
        if state_code != "account_status_unavailable":
            self._clear_verified_session()
        return state

    def _unavailable_account_status(self) -> dict:
        # The signed bound account is used only to check whether the existing
        # run grant survives. It never substitutes for an actual login probe.
        state = self.client.snapshot()
        account = state.get("account")
        if isinstance(account, str) and ACCOUNT_PATTERN.fullmatch(account):
            state = self.client.snapshot(account)
        if not state.get("can_run"):
            return state
        return {**state, "can_run": False, "state": "account_status_unavailable",
                "message": "微信账号状态暂时不可用，正在重新确认连接。"}

    def status(self, expected_account: str = "") -> dict:
        try:
            channel = load_channel(self._channel_root)
            if not channel.enabled:
                return {"enabled": False, "can_run": True, "state": "legacy", "run_id": ""}
            if self.root is None:
                return self._finalize_status(
                    self._denied("runtime_root_unavailable", "无法确认安装目录，自动化已暂停。")
                )
            try:
                actual = self.account_source()
            except LicenseError as exc:
                if exc.code != "account_status_unavailable":
                    raise
                return self._finalize_status(self._unavailable_account_status())
            actual = actual if isinstance(actual, str) and ACCOUNT_PATTERN.fullmatch(actual) else ""
            state = self.client.snapshot(actual)
            if not actual or (expected_account and expected_account != actual):
                mismatch = {**state, "can_run": False, "state": "account_mismatch",
                            "message": "无法确认当前实际微信账号，自动化已暂停。"}
                if not actual or (
                    not state.get("can_run")
                    and str(state.get("state") or "") not in _TRANSIENT_AUTH_ERRORS
                ):
                    return self._finalize_status(mismatch)
                return mismatch
            return self._finalize_status(state, actual)
        except LicenseError as exc:
            _LOG.debug("Runtime authorization error (%s)", exc.code)
            return self._finalize_status(self._denied(exc.code, str(exc)))
        except (OSError, ValueError, TypeError) as exc:
            # The client's safe status is authoritative. Never reveal a path,
            # local secret or raw transport error in a runtime failure.
            _LOG.debug("Runtime authorization unavailable (%s)", type(exc).__name__)
            return self._finalize_status(
                self._denied("authorization_unavailable", "授权暂时无法验证，自动化已暂停。")
            )

    def require(self, expected_account: str = "", *, session: str | None = None) -> dict:
        state = self.status(expected_account)
        if not state.get("enabled"):
            # Account-bound requests remain scoped even on legacy channels.
            # Unscoped legacy calls retain their existing no-probe behavior.
            if expected_account and self.account_source() != expected_account:
                raise LicenseError("account_mismatch", "微信账号已变化，原账号操作已取消。")
            return state
        self._require_run(state, session=session)
        return state

    @staticmethod
    def _require_run(state: dict, *, session: str | None) -> None:
        state_code = str(state.get("state") or "")
        if not state.get("can_run") and state_code in _TRANSIENT_AUTH_ERRORS:
            raise LicenseError(state_code, state.get("message") or "授权暂时无法验证，自动化已暂停。")
        if session is not None and session != state.get("run_id"):
            raise LicenseError("automation_paused", state.get("message") or "自动化已暂停，请在管理器中确认恢复。")
        if not state.get("can_run"):
            code = "account_status_unavailable" if state_code == "account_status_unavailable" else "automation_paused"
            raise LicenseError(code, state.get("message") or "自动化已暂停，请在管理器中确认恢复。")

    def _block_core(self, reason: str) -> None:
        with self._core_block_lock:
            if not self._core_blocked:
                self._core_stop_reason = reason
                self._core_blocked = True

    def claim_core_session(self) -> None:
        self._clear_verified_session()
        state = self.require()
        with self._core_block_lock:
            self._core_session = state.get("run_id", "")
            self._core_stop_reason = ""
            self._core_blocked = False
        self.start_refresh()

    def require_core(self, expected_account: str = "") -> dict:
        if self._core_blocked:
            raise LicenseError("automation_paused", "本次自动化运行已停止，请在管理器中确认恢复。")
        # A stale event's account cannot decide whether the current core is
        # authorized. First validate the actual account and original run grant.
        state = self.status()
        if not state.get("enabled"):
            return self.require(expected_account, session=self._core_session)
        try:
            self._require_run(state, session=self._core_session)
        except LicenseError as exc:
            # Recovery is a fresh core process/session. A still-unwinding old
            # task must not resume merely because the subscription was renewed.
            if exc.code != "account_status_unavailable" and exc.code not in _TRANSIENT_AUTH_ERRORS:
                self._block_core(
                    "run_session_changed" if state.get("can_run")
                    else str(state.get("state") or exc.code)
                )
            raise
        if expected_account and expected_account != state.get("account"):
            raise LicenseError("account_mismatch", "微信账号已变化，原账号操作已取消。")
        return state

    def _allow_event_with_state(self, event: dict, *, queued: bool = False) -> tuple[bool, dict | None]:
        if event.get("post_type") in {None, "", "meta_event"}:
            return True, None
        state = self.status(str(event.get("self_id") or ""))
        if not state.get("enabled"):
            return True, state
        if not state.get("can_run"):
            return False, state
        if queued and event.get(_EVENT_RUN_ID_FIELD) != state.get("run_id"):
            return False, state
        timestamp = event.get("time")
        granted = state.get("run_granted_at", 0)
        behind = state.get("clock_behind_seconds", 0)
        if type(behind) not in {int, float} or behind < 0:
            behind = 0
        effective_granted = granted - behind if granted else 0
        allowed = not (type(timestamp) in {int, float} and granted and timestamp < effective_granted)
        return allowed, state

    def allow_event(self, event: dict, *, queued: bool = False) -> bool:
        allowed, _ = self._allow_event_with_state(event, queued=queued)
        return allowed

    def queue_event(self, event: dict) -> dict | None:
        allowed, state = self._allow_event_with_state(event)
        if not allowed:
            return None
        value = dict(event)
        if state is not None and state.get("enabled"):
            if not state.get("can_run"):
                return None
            value[_EVENT_RUN_ID_FIELD] = state.get("run_id", "")
        return value

    def delivery_event(self, event: dict) -> dict | None:
        if not self.allow_event(event, queued=True):
            return None
        return {key: value for key, value in event.items() if key != _EVENT_RUN_ID_FIELD}

    def require_hook(self, path: str) -> None:
        if path not in _READ_HOOK_PATHS:
            self.require(_action_account.get(), session=_action_session.get())

    def refresh_once(self) -> dict:
        # A network request can cross expiry or a login change. Always re-read
        # the actual account and local state after it finishes.
        self.client.refresh_if_due()
        return self.status()

    def start_refresh(self) -> None:
        try:
            if not load_channel(self._channel_root).enabled:
                return
        except LicenseError:
            return
        with self._refresh_lock:
            if self._refresh_thread is not None and self._refresh_thread.is_alive():
                return
            self._refresh_stop.clear()

            def worker():
                while not self._refresh_stop.is_set():
                    try:
                        self.refresh_once()
                    except (OSError, ValueError, TypeError) as exc:
                        _LOG.debug("Runtime refresh deferred (%s)", type(exc).__name__)
                    self._refresh_stop.wait(2)

            self._refresh_thread = threading.Thread(target=worker, name="license-refresh", daemon=True)
            self._refresh_thread.start()

    def stop_refresh(self) -> None:
        self._refresh_stop.set()


_guard: RuntimeGuard | None = None
_guard_lock = threading.Lock()


def runtime_guard() -> RuntimeGuard:
    global _guard
    with _guard_lock:
        if _guard is None:
            _guard = RuntimeGuard()
        return _guard


def bind_account_source(source: Callable[[], str]) -> None:
    runtime_guard().account_source = source


def twitter_relay_authorization(method: str, path: str, raw: bytes = b"") -> str:
    """Sign a paid-only managed Twitter relay request without exposing device keys."""
    guard = runtime_guard()
    state = guard.require_core()
    if not state.get("enabled"):
        raise LicenseError("licensing_disabled", "当前安装未启用正式订阅授权，无法使用官方免代理推特通道。")
    return guard.client.twitter_relay_authorization(method, path, raw, state.get("run_id", ""))


def configure_free_model_transport(client, key: str):
    """Only the managed provider signs its final serialized OpenAI chat or image request."""
    if key != FREE_MODEL_MARKER:
        return client

    def authorization(url: str, path: str, raw: bytes) -> str:
        guard = runtime_guard()
        state = guard.require_core()
        if path.endswith(FREE_MODEL_IMAGE_GEN) or path.endswith(FREE_MODEL_IMAGE_EDIT):
            return guard.client.free_image_authorization(url, raw, state.get("run_id", ""))
        return guard.client.free_chat_authorization(url, raw, state.get("run_id", ""))

    async def authorize(request):
        if request.method != "POST":
            raise LicenseError("invalid_request", "免费模型仅支持聊天或生图请求。")
        raw = await request.aread()
        request.headers["Authorization"] = await asyncio.to_thread(
            authorization, str(request.url), request.url.path, raw,
        )

    client.follow_redirects = False
    client.event_hooks["request"].append(authorize)
    return client


def guard_bridge_action(function):
    """Keep a request's original permission across downloads, locks and child tasks."""
    @wraps(function)
    async def action(self, request, *args, **kwargs):
        guard = runtime_guard()
        resolve_params = getattr(self, "_params", None)
        params = resolve_params(request) if callable(resolve_params) else request.get("params", request.get("data", {}))
        supplied_account = str((params.get("self_id") if isinstance(params, Mapping) else "")
                               or request.get("self_id") or "").strip()
        inherited_account = _action_account.get()
        if supplied_account and inherited_account and supplied_account != inherited_account:
            raise LicenseError("account_mismatch", "微信账号已变化，原账号操作已取消。")
        expected_account = inherited_account or supplied_account
        inherited = _action_session.get()
        is_write = request.get("action") not in _READ_ONEBOT_ACTIONS
        if inherited is None:
            if is_write:
                state = await asyncio.to_thread(guard.require, expected_account)
            else:
                state = await asyncio.to_thread(guard.status)
            session = state.get("run_id", "") if state.get("can_run") else ""
        else:
            session = inherited
            if is_write:
                await asyncio.to_thread(guard.require, expected_account, session=session)
        token = _action_session.set(session)
        account_token = _action_account.set(expected_account)
        try:
            return await function(self, request, *args, **kwargs)
        finally:
            _action_account.reset(account_token)
            _action_session.reset(token)
    return action


def guard_provider_class(cls: type) -> None:
    """Wrap real provider overrides, including streaming and plugin subclasses."""
    for name in _PROVIDER_CALLS:
        function = cls.__dict__.get(name)
        if function is None or getattr(function, "_wechatrebot_guarded", False):
            continue
        if inspect.isasyncgenfunction(function):
            @wraps(function)
            async def stream(*args, __call=function, **kwargs):
                guard = runtime_guard()
                session = (await asyncio.to_thread(guard.require_core)).get("run_id", "")
                checked_at = time.monotonic()
                generator = __call(*args, **kwargs)
                try:
                    first = True
                    while True:
                        if not first:
                            await asyncio.to_thread(guard.require, session=session)
                            checked_at = time.monotonic()
                        first = False
                        try:
                            chunk = await generator.__anext__()
                        except StopAsyncIteration:
                            break
                        if time.monotonic() - checked_at >= _STREAM_POST_CHUNK_RECHECK_SECONDS:
                            await asyncio.to_thread(guard.require, session=session)
                            checked_at = time.monotonic()
                        yield chunk
                finally:
                    await generator.aclose()
            wrapped = stream
        elif inspect.iscoroutinefunction(function):
            @wraps(function)
            async def call(*args, __call=function, **kwargs):
                guard = runtime_guard()
                session = (await asyncio.to_thread(guard.require_core)).get("run_id", "")
                result = await __call(*args, **kwargs)
                await asyncio.to_thread(guard.require, session=session)
                return result
            wrapped = call
        else:
            continue
        wrapped._wechatrebot_guarded = True
        setattr(cls, name, wrapped)


async def watch_core(lifecycle, *, interval: float = 1.0) -> None:
    """Expiry checks never wait behind the independent network refresh thread."""
    guard = runtime_guard()
    transient_failures = 0
    while True:
        try:
            state = await asyncio.to_thread(guard.require_core)
            transient_failures = 0
            if not state.get("enabled"):
                return
        except LicenseError as exc:
            if exc.code == "account_status_unavailable":
                transient_failures = 0
                await asyncio.sleep(interval)
                continue
            if exc.code in _TRANSIENT_AUTH_ERRORS:
                transient_failures += 1
                if transient_failures < _TRANSIENT_CORE_STOP_THRESHOLD:
                    _LOG.debug(
                        "Transient runtime authorization check failure (%s, %d/%d)",
                        exc.code,
                        transient_failures,
                        _TRANSIENT_CORE_STOP_THRESHOLD,
                    )
                    await asyncio.sleep(interval)
                    continue
                guard._block_core(exc.code)
            lifecycle._license_stopping = True
            _LOG.warning(
                "[%s] Subscription unavailable; stopping automation and retaining WeChat/data. reason=%s",
                datetime.now().astimezone().isoformat(timespec="seconds"),
                guard._core_stop_reason or exc.code,
            )
            pending = list(getattr(getattr(lifecycle, "event_bus", None), "_pending_tasks", ()))
            for task in pending:
                task.cancel()
            if pending:
                try:
                    await asyncio.wait_for(asyncio.gather(*pending, return_exceptions=True), timeout=5)
                except TimeoutError:
                    _LOG.warning("Some pipeline tasks did not finish cancellation promptly.")
            try:
                await asyncio.wait_for(lifecycle.stop(), timeout=20)
            except TimeoutError:
                _LOG.error("Core shutdown timed out; authorization guards remain closed.")
                shutdown = getattr(lifecycle, "dashboard_shutdown_event", None)
                if shutdown is not None:
                    shutdown.set()
            finally:
                guard.stop_refresh()
            return
        await asyncio.sleep(interval)


async def finish_core_watch(lifecycle, watcher: asyncio.Task) -> None:
    if not getattr(lifecycle, "_license_stopping", False):
        watcher.cancel()
    await asyncio.gather(watcher, return_exceptions=True)
    runtime_guard().stop_refresh()
