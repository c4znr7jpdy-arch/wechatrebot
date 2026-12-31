"""HookClient-compatible async adapter backed by VXRobot 4.2.2.13 vxapi.dll."""
from __future__ import annotations

import asyncio
import base64
import binascii
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Mapping, Sequence
from contextlib import closing
import hashlib
import ipaddress
import json
import logging
import os
from pathlib import Path
import re
import socket
import sqlite3
import time
from typing import Any
from urllib.parse import urljoin, urlsplit
import urllib.request
from xml.sax.saxutils import escape as xml_escape

from wechatrebot_manager.licensing.runtime_guard import runtime_guard

from .hook_client import HookApiError
from .media import MediaError
from .models import ReplyTarget, SendResult
from .state import account_scope, ensure_current_account
from .vxapi_media import (
    VxApiMediaError,
    prepare_image,
    prepare_link_card_thumb,
    prepare_video,
    prepare_voice,
)
from .vxapi_runtime import VxApiCommandError, VxApiRuntime


logger = logging.getLogger(__name__)

_AT_PLACEHOLDER_TOKEN = "{$@}"
_MANUAL_AT_RE = re.compile(r"@[^\u2005\r\n]+\u2005")
_MAX_EMOJI_CACHE = 512
_LOCAL_VIDEO_HOLD_SECONDS = 600


def _release_local_video(path: Path) -> None:
    try:
        path.unlink(missing_ok=True)
    except OSError:
        # The existing periodic bridge-* cleanup also covers restarts/busy files.
        logger.info("vxapi local video still in use; defer to media cleanup")


def _xml_field(value: Any) -> str:
    return xml_escape(str(value or ""), {"'": "&apos;", '"': "&quot;"})


def _as_dict(value: Any) -> dict[str, Any]:
    return dict(value) if isinstance(value, Mapping) else {}


def _as_int(value: Any, default: int = 0) -> int:
    if value in (None, ""):
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _valid_message_id(value: str) -> bool:
    return bool(re.fullmatch(r"[1-9][0-9]{0,19}", value)) and int(value) < 1 << 64


def _parse_vx_send_result(
    raw: Mapping[str, Any], *, target: str | None = None
) -> SendResult:
    ok = raw.get("ok") is True and _as_int(raw.get("ret"), default=-1) == 0
    data = _as_dict(raw.get("data"))
    newmsgid = str(data.get("newmsgid") or data.get("new_msg_id") or "").strip() or None
    msg = str(raw.get("msg") or "").strip()
    return SendResult(
        ok=ok,
        message_id=newmsgid,
        create_time=int(time.time()) if ok and newmsgid else None,
        to_user_name=target,
        error=None if ok else (msg or f"VXAPI ret={raw.get('ret')}"),
        raw=dict(raw),
    )


def _format_at_content(text: str, members: Sequence[str]) -> str:
    if not members:
        return text
    placeholder_count = text.count(_AT_PLACEHOLDER_TOKEN)
    if placeholder_count == len(members):
        return text
    if placeholder_count == 0 and len(_MANUAL_AT_RE.findall(text)) == len(members):
        return text
    stripped = text.replace(_AT_PLACEHOLDER_TOKEN, "").lstrip()
    prefix = " ".join(_AT_PLACEHOLDER_TOKEN for _ in members)
    return f"{prefix} {stripped}" if stripped else prefix


def _normalize_member_record(member: Mapping[str, Any]) -> dict[str, Any]:
    record = dict(member)
    wxid = str(record.get("wxid") or record.get("userName") or "").strip()
    nickname = str(record.get("nickname") or record.get("nickName") or "").strip()
    display_name = str(
        record.get("display_name") or record.get("displayName") or ""
    ).strip()
    avatar = str(record.get("avatar") or record.get("smallHeadImgUrl") or "").strip()
    if wxid:
        record.setdefault("userName", wxid)
        record.setdefault("user_id", wxid)
    if nickname:
        record.setdefault("nickName", nickname)
    if display_name:
        record.setdefault("displayName", display_name)
    if avatar:
        record.setdefault("smallHeadImgUrl", avatar)
        record.setdefault("bigHeadImgUrl", avatar)
    return record


def _normalize_contact_record(contact: Mapping[str, Any]) -> dict[str, Any]:
    record = dict(contact)
    wxid = str(record.get("wxid") or record.get("userName") or "").strip()
    nickname = str(record.get("nickname") or record.get("nickName") or "").strip()
    remark = str(record.get("remark") or record.get("remarkName") or "").strip()
    avatar = str(record.get("avatar") or record.get("smallHeadImgUrl") or "").strip()
    if wxid:
        record.setdefault("userName", wxid)
        record.setdefault("user_id", wxid)
    if nickname:
        record.setdefault("nickName", nickname)
    if remark:
        record.setdefault("remarkName", remark)
    if avatar:
        record.setdefault("smallHeadImgUrl", avatar)
        record.setdefault("bigHeadImgUrl", avatar)
    return record


def _normalize_room_record(room: Mapping[str, Any]) -> dict[str, Any]:
    record = dict(room)
    room_wxid = str(record.get("room_wxid") or record.get("wxid") or "").strip()
    if room_wxid:
        record.setdefault("group_id", room_wxid)
        record.setdefault("wxid", room_wxid)
        record.setdefault("userName", room_wxid)
    members = record.get("members")
    if isinstance(members, list):
        record["members"] = [
            _normalize_member_record(item)
            for item in members
            if isinstance(item, Mapping)
        ]
    return record


def _packet_enabled(manager: Path, account: str, chat: str, stamp: int) -> bool:
    group = chat.endswith("@chatroom")
    path = manager / ("group-policies.json" if group else "private-chat-policies.json")
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
        if type(data["schema_version"]) is not int or data["schema_version"] != 1:
            return False
        record = data["accounts"][account]["groups" if group else "contacts"][chat]
        since = record.get("auto_red_packet_since")
        return (record.get("bot_enabled", True) is True and record.get("auto_red_packet") is True
                and type(since) is int and 0 < since < stamp)
    except (OSError, KeyError, ValueError, AttributeError, TypeError):
        return False


def _packet_record(manager: Path, account: str, chat: str, digest: str, state: str) -> bool:
    # The unique reservation is durable BEFORE submitting. Neither a crash nor
    # a timeout can lead to replay. No raw XML, payment IDs or responses on disk.
    with closing(sqlite3.connect(manager / "red-packets.sqlite3", timeout=2)) as db, db:
        if state == "pending":
            db.execute("CREATE TABLE IF NOT EXISTS red_packets (account TEXT NOT NULL, "
                       "conversation TEXT NOT NULL, packet_hash TEXT NOT NULL, state TEXT NOT NULL, "
                       "stamp INTEGER NOT NULL, PRIMARY KEY(account, packet_hash))")
            result = db.execute(
                "INSERT OR IGNORE INTO red_packets(account,conversation,packet_hash,state,stamp) "
                "VALUES(?,?,?,?,?)", (account, chat, digest, state, int(time.time())),
            )
        else:
            result = db.execute(
                "UPDATE red_packets SET state=?,stamp=? WHERE account=? AND packet_hash=? "
                "AND conversation=? AND state='pending'",
                (state, int(time.time()), account, digest, chat),
            )
        return result.rowcount == 1


def _packet_result(result: Mapping[str, Any], chat: str, number: str) -> str:
    data = _as_dict(result.get("data"))
    if (data.get("send_id", number) != number or data.get("wxid", chat) != chat
            or data.get("session", chat) != chat):
        return "unknown"
    code = data.get("open_retcode")
    if result.get("ok") is True and type(code) is int and code == 0:
        return "claimed" if data.get("send_id") == number and data.get("wxid") == chat else "unknown"
    text = " ".join(str(x or "") for x in (
        data.get("status_mess"), data.get("open_retmsg"), result.get("msg"),
    ))
    if "过期" in text or "超时退回" in text:
        return "expired"
    if any(t in text for t in ("领完", "抢完", "抢光", "领光", "手慢了")):
        return "empty"
    if ("仅" in text and "可领" in text) or "专属" in text or "指定" in text:
        return "restricted"
    received = data.get("receive_status")
    if (result.get("ok") is True and code is None and
            (data.get("hb_status") in (3, 4) or (type(received) is int and received >= 2)
             or "已领取" in text or "已领过" in text)):
        return "already"
    if "超时" in text or "timeout" in text.lower():
        return "unknown"
    return "failed" if result.get("ok") is False or type(code) is int else "unknown"


def _transfer_enabled(manager: Path, account: str, chat: str, stamp: int) -> bool:
    group = chat.endswith("@chatroom")
    path = manager / ("group-policies.json" if group else "private-chat-policies.json")
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
        if type(data["schema_version"]) is not int or data["schema_version"] != 1:
            return False
        record = data["accounts"][account]["groups" if group else "contacts"][chat]
        since = record.get("auto_transfer_since")
        return (
            record.get("bot_enabled") is True
            and record.get("auto_transfer") is True
            and type(since) is int and 0 < since < stamp
        )
    except (OSError, KeyError, ValueError, AttributeError, TypeError):
        return False


def _transfer_record(manager: Path, account: str, chat: str, digest: str, state: str) -> bool:
    with closing(sqlite3.connect(manager / "red-packets.sqlite3", timeout=2)) as db, db:
        db.execute(
            "CREATE TABLE IF NOT EXISTS transfers (account TEXT NOT NULL, "
            "conversation TEXT NOT NULL, transfer_hash TEXT NOT NULL, state TEXT NOT NULL, "
            "stamp INTEGER NOT NULL, PRIMARY KEY(account, transfer_hash))"
        )
        if state == "pending":
            result = db.execute(
                "INSERT OR IGNORE INTO transfers(account,conversation,transfer_hash,state,stamp) "
                "VALUES(?,?,?,?,?)", (account, chat, digest, state, int(time.time())),
            )
        else:
            result = db.execute(
                "UPDATE transfers SET state=?,stamp=? WHERE account=? AND transfer_hash=? "
                "AND conversation=? AND state='pending'",
                (state, int(time.time()), account, digest, chat),
            )
        return result.rowcount == 1


def _transfer_result(result: Mapping[str, Any], transfer_id: str) -> str:
    # ret=-2 means submission without a corresponding payment response.
    ret = result.get("ret")
    if ret == -2:
        return "unknown"
    if result.get("ok") is False:
        return "failed"
    data = _as_dict(result.get("data"))
    code = data.get("retcode")
    if (
        result.get("ok") is not True or type(ret) is not int or ret != 0
        or data.get("transfer_id") != transfer_id
        or data.get("action") != "accept"
        or data.get("status_source") != "tenpay-response"
        or type(code) is not int
    ):
        return "unknown"
    return "accepted" if code == 0 else "failed"


def _is_cdn_session_error(detail: str) -> bool:
    folded = str(detail or "").casefold()
    return any(
        token in folded
        for token in ("10400", "snapshot", "凭据", "cdn 会话", "cdn会话", "未初始化")
    )


def _is_transient_cdn_transport_error(detail: str) -> bool:
    folded = str(detail or "").casefold()
    return any(
        token in folded
        for token in (
            "wsa ",
            "wsa10",
            "send failed",
            "recv failed",
            "timed out",
            "timeout",
            "connection reset",
            "broken pipe",
            "eof",
            "initializesecuritycontext",
            "缺少 retcode",
            "empty response",
            "response total budget",
        )
    )


_TRUSTED_WECHAT_THUMB_HOSTS = frozenset({"wx.qlogo.cn", "thirdwx.qlogo.cn"})
_LINK_CARD_THUMB_FETCH_TIMEOUT = 6.0
_LINK_CARD_THUMB_MAX_DOWNLOAD_BYTES = 8 * 1024 * 1024
_LINK_CARD_THUMB_MAX_REDIRECTS = 3


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _is_trusted_wechat_thumb_url(url: str) -> bool:
    parsed = urlsplit(str(url or "").strip())
    host = (parsed.hostname or "").lower()
    return parsed.scheme in {"http", "https"} and host in _TRUSTED_WECHAT_THUMB_HOSTS


def _is_public_address(raw_ip: str) -> bool:
    try:
        addr = ipaddress.ip_address(raw_ip)
    except ValueError:
        return False
    return not (
        addr.is_private
        or addr.is_loopback
        or addr.is_link_local
        or addr.is_multicast
        or addr.is_reserved
        or addr.is_unspecified
    )


def _is_public_thumb_target(url: str) -> bool:
    parsed = urlsplit(url)
    if parsed.scheme not in {"http", "https"}:
        return False
    host = (parsed.hostname or "").strip().lower()
    if not host or "." not in host or host in {"localhost", "localhost.localdomain"}:
        return False
    try:
        ipaddress.ip_address(host)
    except ValueError:
        try:
            infos = socket.getaddrinfo(
                host,
                parsed.port or (443 if parsed.scheme == "https" else 80),
                type=socket.SOCK_STREAM,
            )
        except OSError:
            return False
        if not infos:
            return False
        return all(_is_public_address(info[4][0]) for info in infos)
    return _is_public_address(host)


def _fetch_link_card_thumb_bytes(
    thumb_url: str,
    *,
    timeout: float = _LINK_CARD_THUMB_FETCH_TIMEOUT,
    max_bytes: int = _LINK_CARD_THUMB_MAX_DOWNLOAD_BYTES,
) -> bytes | None:
    cleaned = str(thumb_url or "").strip()
    if not cleaned:
        return None
    parsed = urlsplit(cleaned)
    if parsed.scheme == "":
        local = Path(cleaned)
        if local.is_file() and local.stat().st_size <= max_bytes:
            return local.read_bytes()
        return None
    if parsed.scheme not in {"http", "https"}:
        return None
    opener = urllib.request.build_opener(_NoRedirectHandler())
    current = cleaned
    for _ in range(_LINK_CARD_THUMB_MAX_REDIRECTS + 1):
        if not _is_public_thumb_target(current):
            return None
        req = urllib.request.Request(
            current,
            headers={
                "User-Agent": (
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/124.0.0.0 Safari/537.36"
                ),
                "Accept": "image/avif,image/webp,image/apng,image/*,*/*;q=0.8",
            },
        )
        try:
            with opener.open(req, timeout=timeout) as resp:
                data = resp.read(max_bytes + 1)
                if not data or len(data) > max_bytes:
                    return None
                return data
        except urllib.error.HTTPError as exc:
            if exc.code in {301, 302, 303, 307, 308}:
                location = exc.headers.get("Location")
                if not location:
                    return None
                current = urljoin(current, location)
                continue
            return None
        except OSError:
            return None
    return None


def _sanitize_upload_filename(name: str) -> str:
    cleaned = Path(str(name or "").replace("\\", "/")).name.strip(" .")
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", cleaned).strip(" .")
    return cleaned


class VxApiHookClient:
    """Async HookClient drop-in implementation over native vxapi.dll."""

    backend_name = "vxapi_42213"
    supports_direct_cdn_download = True

    def __init__(
        self,
        runtime: VxApiRuntime,
        media_root: Path,
        *,
        timeout: float = 15.0,
        video_download_timeout_seconds: float = 180.0,
        video_upload_timeout_seconds: float = 180.0,
    ) -> None:
        self.runtime = runtime
        self.media_root = media_root.expanduser().resolve()
        self.timeout = max(1.0, float(timeout))
        self.video_download_timeout_seconds = max(
            self.timeout, float(video_download_timeout_seconds)
        )
        self.video_upload_timeout_seconds = max(
            self.timeout, float(video_upload_timeout_seconds)
        )
        self._known_emojis: OrderedDict[str, int] = OrderedDict()
        self._self_wxid: str = ""
        self._album_lock = asyncio.Lock()
        self._album_receipts: set[str] | None = None
        self._album_changed = asyncio.Event()
        self._packet_tasks: set[asyncio.Task[None]] = set()
        self._packet_login = object()
        self._packet_since = 0

    def set_self_wxid(self, wxid: str) -> None:
        self._self_wxid = str(wxid or "").strip()
        self._packet_login = object()
        self._packet_since = int(time.time()) if self._self_wxid else 0

    def consume_payment(self, app, client_id: int, payload: Mapping[str, Any]) -> bool:
        """Consume only original native payment messages before normal dispatch."""
        if payload.get("type") in (1001, 1003, 1004) and client_id == getattr(
            self.runtime, "client_id", None
        ):
            self._packet_since = 0
            self._packet_login = object()
        data = _as_dict(payload.get("data"))
        raw = data.get("raw_msg")
        if (
            payload.get("type") != 2001
            or data.get("wx_type") != 49
            or not isinstance(raw, str)
            or "<wcpayinfo" not in raw
            or not any(token in raw for token in ("<sendid", "<transferid", "<nativeurl"))
        ):
            return False
        from .vxapi_events import payment_fields

        account = self._self_wxid
        payment = payment_fields(payload, account)
        if payment is None or not self._packet_since or len(self._packet_tasks) >= 8:
            return True
        stamp = payment.stamp
        epoch, login = app.state.account_epoch, self._packet_login
        connection = getattr(app.onebot, "_connected_at", 0)

        def current() -> bool:
            return (
                login is self._packet_login
                and 0 < self._packet_since < stamp
                and 0 <= time.time() - stamp <= 30
                and 0 < int(connection) < stamp
                and app.state.account_epoch == epoch
                and app.state.bot_wxid == account == self._self_wxid
                and app.hook is self
                and app._vxapi_runtime is self.runtime
                and client_id > 0
                and client_id == self.runtime.client_id
                and self.runtime.is_ready
                and app._hook_ready
                and app._vxapi_attached
                and not app._stop_event.is_set()
                and app.onebot.connected
                and app.onebot.connected_identity == account
                and app.onebot._connected_at == connection
                and app.onebot.heartbeat_fresh
                and app._vxapi_is_alive()
            )

        manager = app.settings.project_root.parent.parent / "data/manager"
        if current():
            with account_scope(app.state):
                if payment.native_url:
                    task = asyncio.create_task(
                        self._claim_red_packet(
                            manager, current, account, payment.chat,
                            payment.number, payment.native_url, stamp,
                        ),
                        name="incoming-red-packet",
                    )
                else:
                    task = asyncio.create_task(
                        self._accept_transfer(
                            manager, current, account, payment.chat,
                            payment.number, payment.invalid_time, stamp,
                        ),
                        name="incoming-transfer",
                    )
            self._packet_tasks.add(task)
            task.add_done_callback(self._packet_tasks.discard)
        return True

    def consume_red_packet(self, app, client_id: int, payload: Mapping[str, Any]) -> bool:
        return self.consume_payment(app, client_id, payload)

    async def stop_payments(self) -> None:
        self._packet_since = 0
        tasks = list(self._packet_tasks)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    async def stop_red_packets(self) -> None:
        await self.stop_payments()

    async def _accept_transfer(
        self, manager, current, account, chat, transfer_id, invalid_time, stamp
    ):
        def authorized(run=None):
            state = runtime_guard().require(account, session=run)
            granted = state.get("run_granted_at")
            run_id = state.get("run_id")
            if (
                state.get("enabled") is True
                and state.get("can_run") is True
                and state.get("account") == account
                and type(granted) is int
                and 0 < granted < stamp
                and isinstance(run_id, str)
                and run_id
                and (run is None or run == run_id)
            ):
                return run_id
            return None

        digest = hashlib.sha256((account + "\0" + transfer_id).encode()).hexdigest()
        reserved, outcome = False, "skipped"
        try:
            if not current() or not await asyncio.to_thread(
                _transfer_enabled, manager, account, chat, stamp
            ):
                return
            run = await asyncio.to_thread(authorized)
            if not run or not current():
                return
            reserved = await asyncio.to_thread(
                _transfer_record, manager, account, chat, digest, "pending"
            )
            if not reserved:
                return
            ensure_current_account()
            if (
                not authorized(run)
                or not _transfer_enabled(manager, account, chat, stamp)
                or not current()
            ):
                return
            if int(invalid_time) <= time.time():
                outcome = "expired"
                return
            outcome = "unknown"
            result = await self._call(
                10900,
                {
                    "transfer_id": transfer_id,
                    "invalid_time": invalid_time,
                    "wxid": chat,
                    "action": "accept",
                },
                timeout=25,
            )
            outcome = _transfer_result(result, transfer_id)
        except Exception:
            logger.warning("transfer not confirmed; no retry")
        finally:
            if reserved:
                try:
                    await asyncio.to_thread(
                        _transfer_record, manager, account, chat, digest, outcome
                    )
                except Exception:
                    logger.warning("transfer status unavailable; reservation retained")

    async def _claim_red_packet(self, manager, current, account, chat, number, native, stamp):
        def authorized(run=None):
            state = runtime_guard().require(account, session=run)
            granted = state.get("run_granted_at")
            run_id = state.get("run_id")
            if (state.get("enabled") is True and state.get("can_run") is True
                    and state.get("account") == account and type(granted) is int and 0 < granted < stamp
                    and isinstance(run_id, str) and run_id and (run is None or run == run_id)):
                return run_id
            return None

        digest = hashlib.sha256((account + "\0" + number).encode()).hexdigest()
        reserved, outcome = False, "skipped"
        try:
            if not current() or not await asyncio.to_thread(_packet_enabled, manager, account, chat, stamp):
                return
            run = await asyncio.to_thread(authorized)
            if not run or not current():
                return
            reserved = await asyncio.to_thread(_packet_record, manager, account, chat, digest, "pending")
            if not reserved:
                return
            # No await between final checks and the native command submission.
            ensure_current_account()
            if not authorized(run) or not _packet_enabled(manager, account, chat, stamp) or not current():
                return
            outcome = "unknown"
            result = await self._call(10910, {
                "send_id": number, "wxid": chat, "native_url": native,
            }, timeout=45)
            outcome = _packet_result(result, chat, number)
        except Exception:
            # Never log transport details or the server's payment payload.
            logger.warning("red packet not confirmed; no retry")
        finally:
            if reserved:
                try:
                    await asyncio.to_thread(_packet_record, manager, account, chat, digest, outcome)
                except Exception:
                    logger.warning("red packet status unavailable; reservation retained")

    @property
    def in_flight_requests(self) -> int:
        return self.runtime.in_flight_requests

    @property
    def response_generation(self) -> int:
        return self.runtime.response_generation

    def remember_inbound_emoji(self, md5: str, size: int) -> None:
        key = str(md5 or "").strip().lower()
        if not key or size <= 0:
            return
        self._known_emojis[key] = int(size)
        self._known_emojis.move_to_end(key)
        while len(self._known_emojis) > _MAX_EMOJI_CACHE:
            self._known_emojis.popitem(last=False)

    async def _call(
        self,
        cmd_type: int,
        data: Mapping[str, Any] | None = None,
        *,
        timeout: float | None = None,
        require_license: bool = True,
        require_account_scope: bool = True,
    ) -> dict[str, Any]:
        if require_account_scope:
            ensure_current_account()
        if require_license:
            runtime_guard().require_hook(f"vxapi:{cmd_type}")
        try:
            return await self.runtime.send_command(
                cmd_type,
                data or {},
                timeout_seconds=self.timeout if timeout is None else timeout,
            )
        except VxApiCommandError as exc:
            raise HookApiError(f"vxapi:{cmd_type}", None, str(exc)) from exc

    def _require_ok_data(self, cmd_type: int, raw: Mapping[str, Any]) -> dict[str, Any]:
        if raw.get("ok") is True and _as_int(raw.get("ret"), default=-1) == 0:
            return _as_dict(raw.get("data"))
        detail = str(raw.get("msg") or f"ret={raw.get('ret')}")
        raise HookApiError(f"vxapi:{cmd_type}", None, detail)

    async def init_cdn(self) -> dict[str, Any]:
        raw = await self._call(
            10400, {}, require_license=False, require_account_scope=False
        )
        return _as_dict(raw.get("data"))

    async def _upload_media(
        self,
        payload: Mapping[str, Any],
        *,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        effective_timeout = timeout or max(self.timeout, 60.0)
        raw: dict[str, Any] = {}
        max_attempts = 3
        for attempt in range(1, max_attempts + 1):
            raw = await self._call(10410, payload, timeout=effective_timeout)
            if raw.get("ok") is True and _as_int(raw.get("ret"), default=-1) == 0:
                return _as_dict(raw.get("data"))
            detail = str(raw.get("msg") or f"ret={raw.get('ret')}")
            if attempt >= max_attempts:
                break
            if payload.get("file_type") == "video" and (
                _is_cdn_session_error(detail) or _is_transient_cdn_transport_error(detail)
            ):
                # Only retry the upload. A reset may invalidate the session
                # immediately; do not send the next upload on that same session.
                logger.warning("vxapi 10410 video %s; refreshing CDN before attempt %d/%d",
                               "connection reset" if "10054" in detail else "transport/session error",
                               attempt + 1, max_attempts)
                await asyncio.sleep(0.35 if attempt == 1 else 0.8)
                try:
                    session = await self.init_cdn()
                except (HookApiError, asyncio.TimeoutError):
                    logger.warning("vxapi 10400 video refresh not confirmed")
                    break
                if type(session.get("status")) is not int or session["status"] != 1:
                    logger.warning("vxapi 10400 video session unavailable")
                    break
                continue
            if _is_cdn_session_error(detail):
                logger.warning(
                    "vxapi 10410 upload reported CDN session error (%s); "
                    "re-initializing 10400 and retrying (attempt %s/%s)",
                    detail,
                    attempt + 1,
                    max_attempts,
                )
                try:
                    await self.init_cdn()
                except Exception:
                    logger.warning("vxapi 10400 recovery call failed", exc_info=True)
                    break
                continue
            if _is_transient_cdn_transport_error(detail):
                delay = 0.35 if attempt == 1 else 0.8
                logger.warning(
                    "vxapi 10410 upload hit transient CDN transport error (%s); "
                    "retrying in %.2fs (attempt %s/%s)",
                    detail,
                    delay,
                    attempt + 1,
                    max_attempts,
                )
                await asyncio.sleep(delay)
                if attempt >= 2:
                    try:
                        await self.init_cdn()
                    except Exception:
                        logger.warning(
                            "vxapi 10400 refresh before final retry failed",
                            exc_info=True,
                        )
                continue
            break
        return self._require_ok_data(10410, raw)

    async def send_text(self, wxid: str, text: str) -> SendResult:
        raw = await self._call(10502, {"to_wxid": wxid, "content": text})
        return _parse_vx_send_result(raw, target=wxid)

    async def send_reply_text(
        self, wxid: str, text: str, target: ReplyTarget
    ) -> SendResult:
        if target.message_id:
            raw_msg_id = str(target.message_id).strip()
            req_payload: dict[str, Any] = {
                "to_wxid": wxid,
                "content": text,
                "newmsgid": int(raw_msg_id) if raw_msg_id.isdigit() else raw_msg_id,
            }
            if self._self_wxid:
                req_payload["self_wxid"] = self._self_wxid
            try:
                raw = await self._call(10576, req_payload)
                result = _parse_vx_send_result(raw, target=wxid)
                if result.ok:
                    return result
                logger.info(
                    "vxapi 10576 quote reply rejected (%s); falling back to 10571 XML",
                    result.error,
                )
            except (HookApiError, asyncio.TimeoutError) as exc:
                logger.info(
                    "vxapi 10576 quote reply failed (%s); falling back to 10571 XML",
                    exc,
                )

        content = _xml_field(text)
        quoted = _xml_field(target.content)
        from_usr = wxid if wxid.endswith("@chatroom") else target.sender_id
        xml = (
            '<appmsg appid="" sdkver="0">'
            f"<title>{content}</title>"
            f"<des>{content}</des>"
            "<action>view</action><type>57</type><showtype>0</showtype>"
            f"<content>{content}</content><url></url><lowurl></lowurl>"
            "<appattach><totallen>0</totallen><attachid></attachid>"
            "<fileext></fileext></appattach><extinfo></extinfo>"
            "<sourceusername></sourceusername><sourcedisplayname></sourcedisplayname>"
            "<commenturl></commenturl><thumburl></thumburl>"
            "<messageaction></messageaction><laninfo></laninfo>"
            "<refermsg>"
            "<type>1</type>"
            f"<svrid>{_xml_field(target.message_id)}</svrid>"
            f"<fromusr>{_xml_field(from_usr)}</fromusr>"
            f"<chatusr>{_xml_field(target.sender_id)}</chatusr>"
            f"<displayname>{_xml_field(target.sender_name)}</displayname>"
            f"<content>{quoted}</content>"
            "<msgsource></msgsource>"
            "</refermsg></appmsg>"
        )
        return await self.send_app_xml(wxid, xml, 57)

    async def send_at_text(
        self, room_id: str, text: str, wxids: Sequence[str]
    ) -> SendResult:
        cleaned = [str(item).strip() for item in wxids if str(item).strip()]
        if not cleaned:
            return await self.send_text(room_id, text)
        at_all = any(item in {"notify@all", "all"} for item in cleaned)
        if at_all:
            payload: dict[str, Any] = {
                "room_wxid": room_id,
                "members": [],
                "content": text if text else " ",
                "at_all": True,
            }
        else:
            payload = {
                "room_wxid": room_id,
                "members": cleaned,
                "content": _format_at_content(text, cleaned),
                "at_all": False,
            }
        raw = await self._call(10512, payload)
        return _parse_vx_send_result(raw, target=room_id)

    @staticmethod
    def is_douyin_album_target(target: str) -> bool:
        """Explicit single-group pilot. No group is enabled on a normal install."""
        return bool(
            re.fullmatch(r"[0-9]+@chatroom", target)
            and target == os.environ.get("WECHATREBOT_DOUYIN_ALBUM_TEST_GROUP", "").strip()
        )

    def observe_album_receipt(self, client_id: int, payload: Mapping[str, Any]) -> None:
        # Called on the runtime loop before ignored filehelper/self events are dropped.
        seen = self._album_receipts
        if seen is None or client_id != self.runtime.client_id or payload.get("type") != 2001:
            return
        item = _as_dict(payload.get("data"))
        if (
            item.get("self_sent") is not True or item.get("wx_type") != 3
            or item.get("to_wxid") != "filehelper" or item.get("room_wxid")
            or item.get("from_wxid") != self._self_wxid
        ):
            return
        source = str(item.get("new_msg_id") or "").strip()
        if _valid_message_id(source) and len(seen) < 256:
            seen.add(source)
            self._album_changed.set()

    async def send_douyin_album(
        self, target: str, paths: Sequence[Path], *,
        account: str, authorize: Callable[[], Awaitable[bool]],
        receipt_timeout: float = 5.0,
    ) -> SendResult:
        """One ordered 10574 after all matching 2001s. Never resend an uncertain batch."""
        client = self.runtime.client_id

        def failed(reason: str) -> SendResult:
            return SendResult(ok=False, to_user_name=target, error=reason)

        async def permitted() -> bool:
            if not await authorize():
                return False
            ensure_current_account()
            return bool(
                account and self._self_wxid == account and self.is_douyin_album_target(target)
                and client and self.runtime.client_id == client
            )

        if not self.is_douyin_album_target(target) or not 2 <= len(paths) <= 35:
            return failed("本群未参与图集试点或图片数量不适用。")
        async with self._album_lock:
            ids: list[str] = []
            seen: set[str] = set()
            self._album_receipts = seen
            try:
                for path in paths:
                    if not await permitted():
                        return failed("账号或群权限已变化，图集已取消。")
                    sent = await self.send_image("filehelper", path)
                    source = str(sent.message_id or "").strip()
                    if not sent.ok or not _valid_message_id(source) or source in ids:
                        return failed("文件传输助手未返回有效的图片消息标识。")
                    ids.append(source)

                # 10522 may complete either before or after its corresponding 2001.
                async def wait_for_images() -> None:
                    while not seen.issuperset(ids):
                        self._album_changed.clear()
                        await self._album_changed.wait()

                try:
                    await asyncio.wait_for(wait_for_images(), timeout=receipt_timeout)
                except asyncio.TimeoutError:
                    return failed("未收到完整的文件传输助手图片回执，未向群里发送。")
                if not await permitted():
                    return failed("账号或群权限已变化，图集已取消。")
                raw = await self._call(10574, {"to_wxid": target, "newmsgid": ids})
                final = _parse_vx_send_result(raw, target=target)
                if not final.ok or not _valid_message_id(final.message_id or "") or final.message_id in ids:
                    return failed("合并转发未确认，请检查原群，勿重复发送。")
                return final
            finally:
                self._album_receipts = None
                self._album_changed.clear()

    async def send_image(self, wxid: str, path: Path) -> SendResult:
        prepared = await prepare_image(path, self.media_root)
        try:
            upload_req: dict[str, Any] = {
                "file_type": "image",
                "target_wxid": wxid,
                "thumb_path": str(prepared.thumb_path),
                "mid_path": str(prepared.mid_path),
                "progress": False,
            }
            if prepared.original_path is not None:
                upload_req["original_path"] = str(prepared.original_path)
            try:
                uploaded = await self._upload_media(upload_req)
            except HookApiError as exc:
                if "original_path" not in upload_req:
                    raise
                logger.warning(
                    "vxapi 10410 image upload with original_path failed (%s); "
                    "retrying with mid+thumb only target=%s",
                    exc,
                    wxid,
                )
                fallback_req = {
                    key: value
                    for key, value in upload_req.items()
                    if key != "original_path"
                }
                uploaded = await self._upload_media(fallback_req)
            file_size = _as_int(uploaded.get("file_size"))
            mid_size = _as_int(uploaded.get("mid_size")) or file_size
            send_req: dict[str, Any] = {
                "to_wxid": wxid,
                "cdn_handle": str(uploaded.get("file_id") or ""),
                "aes_key": str(uploaded.get("aes_key") or ""),
                "file_md5": str(uploaded.get("file_md5") or ""),
                "file_name": str(uploaded.get("file_name") or path.name),
                "length": mid_size,
                "hd_length": file_size or mid_size,
                "thumb_length": _as_int(uploaded.get("thumb_size")),
                "thumb_width": _as_int(uploaded.get("thumb_width")),
                "thumb_height": _as_int(uploaded.get("thumb_height")),
            }
            raw = await self._call(10522, send_req)
            return _parse_vx_send_result(raw, target=wxid)
        finally:
            prepared.cleanup()

    async def send_file(
        self, wxid: str, path: Path, *, file_name: str = ""
    ) -> SendResult:
        resolved = path.expanduser().resolve()
        uploaded = await self._upload_media(
            {
                "file_type": "file",
                "target_wxid": wxid,
                "file_path": str(resolved),
                "progress": False,
            },
            timeout=self.video_upload_timeout_seconds,
        )
        preferred_name = _sanitize_upload_filename(file_name)
        if (
            preferred_name
            and not Path(preferred_name).suffix
            and resolved.suffix
            and resolved.suffix.lower() != ".bin"
        ):
            preferred_name = f"{preferred_name}{resolved.suffix}"
        effective_name = (
            preferred_name
            or str(uploaded.get("file_name") or "").strip()
            or resolved.name
        )
        file_ext = Path(effective_name).suffix.lstrip(".") or resolved.suffix.lstrip(".")
        send_req = {
            "to_wxid": wxid,
            "cdn_handle": str(uploaded.get("file_id") or ""),
            "aes_key": str(uploaded.get("aes_key") or ""),
            "file_md5": str(uploaded.get("file_md5") or ""),
            "file_size": _as_int(uploaded.get("file_size")) or resolved.stat().st_size,
            "file_name": effective_name,
            "file_ext": file_ext,
        }
        raw = await self._call(10542, send_req)
        return _parse_vx_send_result(raw, target=wxid)

    async def _send_voice_common(self, wxid: str, path: Path) -> SendResult:
        try:
            prepared = await prepare_voice(path, self.media_root)
        except VxApiMediaError as exc:
            return SendResult(ok=False, error=str(exc), to_user_name=wxid)
        try:
            uploaded = await self._upload_media(
                {
                    "file_type": "voice",
                    "target_wxid": wxid,
                    "file_path": str(prepared.silk_path),
                    "progress": False,
                }
            )
            send_req = {
                "to_wxid": wxid,
                "cdn_handle": str(uploaded.get("file_id") or ""),
                "aes_key": str(uploaded.get("aes_key") or ""),
                "length": _as_int(uploaded.get("file_size"))
                or prepared.silk_path.stat().st_size,
                "voice_length_ms": _as_int(uploaded.get("voice_length_ms"))
                or prepared.duration_ms,
            }
            raw = await self._call(10561, send_req)
            return _parse_vx_send_result(raw, target=wxid)
        finally:
            prepared.cleanup()

    async def send_silk_voice(self, wxid: str, path: Path) -> SendResult:
        return await self._send_voice_common(wxid, path)

    async def send_mp3_voice(self, wxid: str, path: Path) -> SendResult:
        return await self._send_voice_common(wxid, path)

    async def send_emotion(self, wxid: str, path: Path) -> SendResult:
        resolved = path.expanduser().resolve()
        if resolved.is_file():
            data = await asyncio.to_thread(resolved.read_bytes)
            md5 = hashlib.md5(data).hexdigest().lower()  # noqa: S324 - WeChat emoji protocol identifier
            cached_size = self._known_emojis.get(md5)
            if cached_size:
                raw = await self._call(
                    10562,
                    {"to_wxid": wxid, "md5": md5, "size": cached_size},
                )
                result = _parse_vx_send_result(raw, target=wxid)
                if result.ok:
                    return result
        # 4.2.2.13 10562 cannot upload arbitrary newly-generated stickers;
        # degrade cleanly to standard image delivery so chat flow stays unbroken.
        logger.info(
            "vxapi emotion_downgraded_to_image target=%s file=%s",
            wxid,
            resolved.name,
        )
        return await self.send_image(wxid, resolved)

    async def send_native_video(self, wxid: str, path: Path) -> SendResult:
        try:
            prepared = await prepare_video(path, self.media_root)
        except (MediaError, OSError, ValueError) as exc:
            logger.warning("vxapi video preparation failed (%s); not sent", type(exc).__name__)
            return SendResult(ok=False, to_user_name=wxid, error="视频转码失败，未发送文件。")

        staged: Path | None = None

        async def local_video(reason: str) -> SendResult:
            nonlocal staged
            # 10410 is upload only. Never invoke this after a message was
            # submitted, even if its receipt was lost.
            try:
                staged = await asyncio.to_thread(prepared.stage_local_send, self.media_root)
            except (OSError, MediaError):
                logger.warning("vxapi 10531 video staging failed; no submission")
                return SendResult(ok=False, to_user_name=wxid, error="无法准备本地视频，未发送。")

            # 10531 accepts a *path*. Its response acknowledges submission,
            # not consumption of the MP4. A lost response can also mean queued.
            logger.info("vxapi video %s; submitting 10531 bytes=%d seconds=%d",
                        reason, prepared.video_length, prepared.play_length)
            raw: dict[str, Any] = {}
            try:
                raw = await self._call(
                    10531,
                    {"to_wxid": wxid, "file_path": str(staged)},
                    timeout=self.video_upload_timeout_seconds,
                )
            except (HookApiError, asyncio.TimeoutError, asyncio.CancelledError):
                logger.warning("vxapi 10531 video result unknown; no resend")
                raise
            finally:
                if raw.get("ok") is False:
                    _release_local_video(staged)
                else:
                    asyncio.get_running_loop().call_later(
                        _LOCAL_VIDEO_HOLD_SECONDS, _release_local_video, staged
                    )
            result = _parse_vx_send_result(raw, target=wxid)
            logger.log(logging.INFO if result.ok else logging.WARNING,
                       "vxapi 10531 video %s; ret=%d; delivery not verified",
                       "submitted" if result.ok else "not confirmed",
                       _as_int(raw.get("ret"), default=-1))
            return result

        try:
            if prepared.cover_path is None:
                return await local_video("cover unavailable")
            try:
                uploaded = await self._upload_media(
                    {
                        "file_type": "video",
                        "target_wxid": wxid,
                        "file_path": str(prepared.video_path),
                        "cover_path": str(prepared.cover_path),
                        "play_length": prepared.play_length,
                        "progress": False,
                    },
                    timeout=self.video_upload_timeout_seconds,
                )
            except (HookApiError, asyncio.TimeoutError):
                return await local_video("upload not confirmed")

            file_id = str(uploaded.get("file_id") or "").strip()
            aes_key = str(uploaded.get("aes_key") or "").strip()
            file_md5 = str(uploaded.get("file_md5") or "").strip()
            if not (file_id and aes_key and file_md5):
                return await local_video("upload metadata incomplete")
            file_size = _as_int(uploaded.get("file_size")) or prepared.video_length
            send_req = {
                "to_wxid": wxid,
                "cdn_handle": file_id,
                "aes_key": aes_key,
                "file_md5": file_md5,
                "raw_handle": str(uploaded.get("raw_file_id") or file_id),
                "raw_aes_key": str(uploaded.get("raw_aes_key") or aes_key),
                "raw_md5": str(uploaded.get("raw_md5") or file_md5),
                "length": file_size,
                "raw_length": _as_int(uploaded.get("raw_size")) or file_size,
                "thumb_length": _as_int(uploaded.get("thumb_size"))
                or prepared.cover_length,
                "thumb_width": _as_int(uploaded.get("thumb_width")),
                "thumb_height": _as_int(uploaded.get("thumb_height")),
                "play_length": _as_int(uploaded.get("play_length"))
                or prepared.play_length,
            }
            try:
                raw = await self._call(10532, send_req)
            except (HookApiError, asyncio.TimeoutError, asyncio.CancelledError):
                logger.warning("vxapi 10532 video result unknown; no resend")
                raise
            result = _parse_vx_send_result(raw, target=wxid)
            logger.log(logging.INFO if result.ok else logging.WARNING,
                       "vxapi 10532 video %s; ret=%d; has_message_id=%s; delivery not verified",
                       "submitted" if result.ok else "not confirmed",
                       _as_int(raw.get("ret"), default=-1), bool(result.message_id))
            return result
        finally:
            prepared.cleanup(keep=staged)

    async def _upload_link_card_thumb(
        self,
        wxid: str,
        thumb_url: str,
    ) -> dict[str, Any] | None:
        cleaned = str(thumb_url or "").strip()
        if not cleaned or _is_trusted_wechat_thumb_url(cleaned):
            return None
        try:
            image_bytes = await asyncio.to_thread(
                _fetch_link_card_thumb_bytes, cleaned
            )
            if not image_bytes:
                return None
            prepared = await prepare_link_card_thumb(image_bytes, self.media_root)
        except Exception as exc:
            logger.debug(
                "vxapi link card cover preparation skipped url=%s err=%s",
                cleaned[:120],
                exc,
            )
            return None
        try:
            uploaded = await self._upload_media(
                {
                    "file_type": "image",
                    "target_wxid": wxid,
                    "thumb_path": str(prepared.thumb_path),
                    "mid_path": str(prepared.mid_path),
                    "progress": False,
                },
                timeout=min(self.timeout, 20.0),
            )
            file_id = str(uploaded.get("file_id") or "").strip()
            aes_key = str(uploaded.get("aes_key") or "").strip()
            if not file_id or not aes_key:
                return None
            return {
                "cdnthumburl": file_id,
                "cdnthumbaeskey": aes_key,
                "cdnthumbmd5": str(uploaded.get("thumb_md5") or "").strip()
                or prepared.thumb_md5,
                "cdnthumblength": _as_int(uploaded.get("thumb_size"))
                or prepared.thumb_size,
                "cdnthumbwidth": _as_int(uploaded.get("thumb_width"))
                or prepared.thumb_width,
                "cdnthumbheight": _as_int(uploaded.get("thumb_height"))
                or prepared.thumb_height,
            }
        except Exception as exc:
            logger.warning(
                "vxapi link card cover CDN upload failed (%s); sending thumburl fallback",
                exc,
            )
            return None
        finally:
            prepared.cleanup()

    async def send_link_card(
        self,
        wxid: str,
        title: str,
        description: str,
        thumb_url: str,
        url: str,
    ) -> SendResult:
        cdn_thumb = await self._upload_link_card_thumb(wxid, thumb_url)
        if cdn_thumb is not None:
            appattach_xml = (
                "<appattach>"
                "<totallen>0</totallen>"
                "<attachid></attachid>"
                "<fileext></fileext>"
                f"<cdnthumburl>{_xml_field(cdn_thumb['cdnthumburl'])}</cdnthumburl>"
                f"<cdnthumbmd5>{_xml_field(cdn_thumb['cdnthumbmd5'])}</cdnthumbmd5>"
                f"<cdnthumblength>{cdn_thumb['cdnthumblength']}</cdnthumblength>"
                f"<cdnthumbwidth>{cdn_thumb['cdnthumbwidth']}</cdnthumbwidth>"
                f"<cdnthumbheight>{cdn_thumb['cdnthumbheight']}</cdnthumbheight>"
                f"<cdnthumbaeskey>{_xml_field(cdn_thumb['cdnthumbaeskey'])}</cdnthumbaeskey>"
                f"<aeskey>{_xml_field(cdn_thumb['cdnthumbaeskey'])}</aeskey>"
                "<encryver>0</encryver>"
                "</appattach>"
            )
        else:
            appattach_xml = (
                "<appattach><totallen>0</totallen><attachid></attachid>"
                "<fileext></fileext></appattach>"
            )
        xml = (
            '<appmsg appid="" sdkver="0">'
            f"<title>{_xml_field(title)}</title>"
            f"<des>{_xml_field(description)}</des>"
            "<action>view</action>"
            "<type>5</type>"
            "<showtype>0</showtype>"
            "<content></content>"
            f"<url>{_xml_field(url)}</url>"
            f"<lowurl>{_xml_field(url)}</lowurl>"
            f"<thumburl>{_xml_field(thumb_url)}</thumburl>"
            f"{appattach_xml}"
            "</appmsg>"
        )
        return await self.send_app_xml(wxid, xml, 5)

    async def send_app_xml(
        self, wxid: str, content: str, app_type: int = 3
    ) -> SendResult:
        del app_type  # 10571 determines type from the XML payload itself.
        raw = await self._call(10571, {"to_wxid": wxid, "xml": content})
        return _parse_vx_send_result(raw, target=wxid)

    async def send_pat(self, wxid: str, room_id: str = "") -> SendResult:
        payload: dict[str, Any] = {
            "wxid": wxid,
            "room_wxid": room_id,
        }
        if self._self_wxid:
            payload["self_wxid"] = self._self_wxid
        raw = await self._call(10581, payload)
        return _parse_vx_send_result(raw, target=room_id or wxid)

    async def recall(
        self, message_id: str, create_time: int, to_user_name: str
    ) -> SendResult:
        payload: dict[str, Any] = {
            "to_wxid": to_user_name,
            "newmsgid": str(message_id),
        }
        if create_time > 0:
            payload["create_time"] = int(create_time)
        if self._self_wxid:
            payload["self_wxid"] = self._self_wxid
        raw = await self._call(10582, payload)
        return _parse_vx_send_result(raw, target=to_user_name)

    async def get_profile(
        self,
        *,
        require_license: bool = True,
        require_account_scope: bool = True,
    ) -> dict[str, Any]:
        raw = await self._call(
            10103,
            {},
            require_license=require_license,
            require_account_scope=require_account_scope,
        )
        data = self._require_ok_data(10103, raw)
        wxid = str(data.get("wxid") or "").strip()
        if wxid:
            self._self_wxid = wxid
        nickname = str(data.get("nickname") or "").strip()
        alias = str(data.get("alias") or "").strip()
        avatar = str(data.get("avatar") or "").strip()
        # Preserve flat fields plus userInfo/userInfoExt views expected by
        # callback_server.manager_contact_detail for self-profile lookup.
        return {
            **data,
            "userInfo": {
                "userName": wxid,
                "wxid": wxid,
                "nickName": nickname,
                "nickname": nickname,
                "alias": alias,
            },
            "userInfoExt": {
                "smallHeadImgUrl": avatar,
                "bigHeadImgUrl": avatar,
                "avatar": avatar,
            },
        }

    async def get_friends(
        self, *, force_refresh: bool = False
    ) -> list[dict[str, Any]]:
        del force_refresh
        raw = await self._call(10201, {}, timeout=max(self.timeout, 30.0))
        data = self._require_ok_data(10201, raw)
        friends = data.get("friends")
        if not isinstance(friends, list):
            raise HookApiError("vxapi:10201", None, "friends list missing")
        return [
            _normalize_contact_record(item)
            for item in friends
            if isinstance(item, Mapping)
        ]

    async def get_groups(self) -> list[dict[str, Any]]:
        try:
            return await self.get_groups_strict(force_refresh=False)
        except (HookApiError, asyncio.TimeoutError):
            return []

    async def get_groups_strict(
        self, *, force_refresh: bool = False
    ) -> list[dict[str, Any]]:
        del force_refresh
        raw = await self._call(
            10301, {"detail_type": 0}, timeout=max(self.timeout, 30.0)
        )
        data = self._require_ok_data(10301, raw)
        rooms = data.get("rooms")
        if not isinstance(rooms, list):
            raise HookApiError("vxapi:10301", None, "rooms list missing")
        return [
            _normalize_room_record(item)
            for item in rooms
            if isinstance(item, Mapping)
        ]

    async def get_groups_with_members(self) -> list[dict[str, Any]]:
        """Fetch all rooms and their full member rosters in one 10301 batch call."""
        raw = await self._call(
            10301, {"detail_type": 2}, timeout=max(self.timeout, 30.0)
        )
        data = self._require_ok_data(10301, raw)
        rooms = data.get("rooms")
        if not isinstance(rooms, list):
            raise HookApiError("vxapi:10301", None, "rooms list missing")
        return [
            _normalize_room_record(item)
            for item in rooms
            if isinstance(item, Mapping)
        ]

    async def get_group_members(self, room_id: str) -> list[dict[str, Any]]:
        try:
            return await self.get_group_members_strict(room_id)
        except (HookApiError, asyncio.TimeoutError):
            return []

    async def get_group_members_strict(self, room_id: str) -> list[dict[str, Any]]:
        raw = await self._call(
            10310, {"room_wxid": room_id}, timeout=max(self.timeout, 30.0)
        )
        data = self._require_ok_data(10310, raw)
        members = data.get("members")
        if not isinstance(members, list):
            raise HookApiError("vxapi:10310", None, "members list missing")
        return [
            _normalize_member_record(item)
            for item in members
            if isinstance(item, Mapping)
        ]

    async def get_group_detail_members(self, room_id: str) -> list[dict[str, Any]]:
        return await self.get_group_members(room_id)

    async def get_group_qrcode(self, room_id: str) -> str:
        raw = await self._call(10381, {"room_wxid": room_id}, timeout=15.0)
        data = self._require_ok_data(10381, raw)
        encoded = data.get("image_base64")
        if (
            data.get("available") is False
            or not isinstance(encoded, str)
            or not encoded
            or len(encoded) > 2 * 1024 * 1024
        ):
            raise HookApiError(
                "vxapi:10381", None, "QR code response is unavailable or invalid"
            )
        try:
            image = base64.b64decode(encoded, validate=True)
        except (binascii.Error, ValueError) as exc:
            raise HookApiError("vxapi:10381", None, "QR code base64 is invalid") from exc
        if image.startswith(b"\x89PNG\r\n\x1a\n") and image.endswith(b"IEND\xaeB`\x82"):
            mime = "image/png"
        elif image.startswith(b"\xff\xd8\xff") and image.endswith(b"\xff\xd9"):
            mime = "image/jpeg"
        else:
            raise HookApiError("vxapi:10381", None, "QR code image format is invalid")
        return f"data:{mime};base64,{encoded}"

    async def get_contact(self, wxid: str) -> dict[str, Any]:
        if wxid.endswith("@chatroom"):
            raw = await self._call(10310, {"room_wxid": wxid})
            return _normalize_room_record(self._require_ok_data(10310, raw))
        raw = await self._call(10211, {"wxid": wxid})
        return _normalize_contact_record(self._require_ok_data(10211, raw))

    async def download_cdn(
        self,
        file_id: str,
        aes_key: str,
        image_type: int,
        destination: Path,
        *,
        file_size: int = 0,
        file_key: str = "",
        timeout: float | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "file_id": file_id,
            "aes_key": aes_key,
            "file_type": int(image_type),
            "save_path": str(destination),
        }
        if file_size > 0:
            payload["file_size"] = int(file_size)
        if file_key:
            payload["file_key"] = file_key
        effective_timeout = timeout or (
            self.video_download_timeout_seconds
            if int(image_type) in {4, 5}
            else max(self.timeout, 30.0)
        )
        raw = await self._call(10420, payload, timeout=effective_timeout)
        if raw.get("ok") is True and _as_int(raw.get("ret"), default=-1) == 0:
            return raw
        detail = str(raw.get("msg") or "")
        if _is_cdn_session_error(detail):
            logger.warning(
                "vxapi 10420 download reported CDN session error (%s); "
                "re-initializing 10400 and retrying once",
                detail,
            )
            try:
                await self.init_cdn()
            except Exception:
                logger.warning("vxapi 10400 recovery call failed", exc_info=True)
            else:
                raw = await self._call(10420, payload, timeout=effective_timeout)
        elif _is_transient_cdn_transport_error(detail):
            logger.warning(
                "vxapi 10420 download hit transient CDN transport error (%s); "
                "retrying once",
                detail,
            )
            await asyncio.sleep(0.35)
            raw = await self._call(10420, payload, timeout=effective_timeout)
        return raw
