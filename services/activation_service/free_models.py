"""Opt-in Sub2API chat relay. The upstream key and model scope are operator-owned."""
from __future__ import annotations

import asyncio
import base64
from dataclasses import dataclass, field
import hashlib
from pathlib import Path
import time

import aiohttp
from aiohttp import web

from wechatrebot_manager.json_io import read_bytes_atomic
from wechatrebot_manager.licensing.protocol import (
    FREE_MODEL_ACTION, FREE_MODEL_CHAT, FREE_MODEL_ID, LicenseError, canonical, parse_json, verify_request,
)
from .store import LicenseStore, _validate_body

SUB2_API = "https://sub.yyslss.online/v1"
CONFIG_FILENAME = "free-models.json"
MAX_CHAT_BYTES = 2 * 1024 * 1024
MAX_BUFFERED_BYTES = 8 * 1024 * 1024
MAX_OWNER_REQUESTS = 4
MAX_ACTIVE_REQUESTS = 16
_CHAT_FIELDS = frozenset({
    "model", "messages", "tools", "tool_choice", "parallel_tool_calls", "temperature", "top_p",
    "max_tokens", "max_completion_tokens", "stream", "stream_options", "stop", "response_format",
    "frequency_penalty", "presence_penalty", "seed", "reasoning_effort", "thinking",
})


@dataclass(frozen=True, slots=True)
class ModelConfig:
    key: str = field(repr=False)
    models: tuple[str, ...] | None

    @property
    def headers(self) -> dict:
        return {"Authorization": "Bearer " + self.key}

    @classmethod
    def validated(cls, key: str, models) -> ModelConfig:
        if (not isinstance(key, str) or not 1 <= len(key) <= 4096 or not key.isascii()
                or not key.isprintable() or " " in key):
            raise LicenseError("invalid_data", "请填写 Sub2API 专用密钥。")
        if models == "group":
            return cls(key, None)
        if (not isinstance(models, list) or len(models) > 1000 or
                any(not isinstance(item, str) or not FREE_MODEL_ID.fullmatch(item) for item in models)):
            raise LicenseError("invalid_data", "请检查模型 ID 格式，最多允许 1000 项。")
        return cls(key, tuple(dict.fromkeys(models)))

    @classmethod
    def load(cls, path: Path | None) -> ModelConfig:
        try:
            if path is not None and path.is_symlink():
                raise ValueError()
            raw = read_bytes_atomic(path, max_bytes=256 * 1024) if path else None
            if raw is not None:
                data = parse_json(raw)
                return cls.validated(data.get("api_key"), data.get("models"))
        except (OSError, ValueError, RecursionError):
            raise LicenseError("models_unavailable", "免费模型配置暂不可用。") from None
        raise LicenseError("models_disabled", "管理员尚未开放免费模型。")


async def _bounded_json(response: aiohttp.ClientResponse, limit: int) -> dict:
    data = bytearray()
    async for chunk in response.content.iter_chunked(65536):
        if len(data) + len(chunk) > limit:
            raise ValueError()
        data.extend(chunk)
    return parse_json(bytes(data))


def _chat_error(message: str, status: int) -> web.Response:
    return web.json_response({"error": {"message": message, "type": "free_model_error"}}, status=status)


class FreeModelGateway:
    def __init__(self, store: LicenseStore, path: Path | None, clock):
        self.store, self.path, self.clock = store, path, clock
        self._catalog_lock = asyncio.Lock()
        self._catalog_tasks: dict[str, asyncio.Task] = {}
        self._retry_after = 0.0
        self._failed_key = ""
        self._cached_key = ""
        self._expires_at = 0.0
        self._items: tuple[str, ...] = ()
        self._active: dict[str, int] = {}
        self._buffered_bytes = 0
        self._inflight = 0

    async def lifecycle(self, app):
        async with aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=150, sock_connect=8, sock_read=90),
            cookie_jar=aiohttp.DummyCookieJar(),
        ) as self.session:
            try:
                yield
            finally:
                pending = list(self._catalog_tasks.values())
                for task in pending:
                    task.cancel()
                await asyncio.gather(*pending, return_exceptions=True)

    async def _models(self, config: ModelConfig) -> tuple[str, ...]:
        if config.models is not None:
            return config.models
        digest = hashlib.sha256(config.key.encode()).hexdigest()
        if self._cached_key == digest and time.monotonic() < self._expires_at:
            return self._items
        task = self._catalog_tasks.get(digest)
        if task is None or task.done():
            task = asyncio.create_task(self._refresh_models(config, digest))
            self._catalog_tasks[digest] = task
            def done(result):
                if self._catalog_tasks.get(digest) is result:
                    self._catalog_tasks.pop(digest, None)
                if not result.cancelled():
                    result.exception()
            task.add_done_callback(done)
        return await asyncio.shield(task)

    async def _refresh_models(self, config: ModelConfig, digest: str) -> tuple[str, ...]:
        if digest == self._failed_key and self._retry_after > time.monotonic():
            await asyncio.sleep(max(0, self._retry_after - time.monotonic()))
        async with self._catalog_lock:
            if self._cached_key == digest and time.monotonic() < self._expires_at:
                return self._items
            try:
                async with self.session.get(
                    SUB2_API + "/models", headers=config.headers, allow_redirects=False,
                    timeout=aiohttp.ClientTimeout(total=7),
                ) as response:
                    if response.status != 200:
                        raise ValueError()
                    rows = (await _bounded_json(response, 2 * 1024 * 1024)).get("data")
                if not isinstance(rows, list):
                    raise ValueError()
                names = [row.get("id") for row in rows if isinstance(row, dict)]
                items = tuple(dict.fromkeys(name for name in names
                                            if isinstance(name, str) and FREE_MODEL_ID.fullmatch(name)))
                if len(items) > 1000:
                    raise ValueError()
            except (aiohttp.ClientError, TimeoutError, ValueError, RecursionError):
                self._failed_key, self._retry_after = digest, time.monotonic() + 1
                raise LicenseError("models_unavailable", "暂时无法读取免费模型。") from None
            self._cached_key, self._items, self._expires_at = digest, items, time.monotonic() + 120
            return items

    def _authorize(self, device: str, body: dict, *, chat: bool) -> None:
        now = int(self.clock())
        record = self.store.refresh(device, {"license_id": body["license_id"]}, now)
        self.store._active(record)
        if record["valid_until"] <= now:
            raise LicenseError("subscription_expired", "授权已到期。")
        if chat and (not record["account"] or type(body["revision"]) is not int
                     or body["revision"] != record["revision"]):
            raise LicenseError("binding_changed", "请重新验证当前授权。")

    async def catalog(self, device: str, body: dict) -> dict:
        _validate_body(body, {"license_id"})
        await asyncio.to_thread(self._authorize, device, body, chat=False)
        config = await asyncio.to_thread(ModelConfig.load, self.path)
        return {"items": list(await self._models(config))}

    def _verify_chat(self, token: str, raw: bytes) -> tuple[str, dict]:
        if not token.startswith("Bearer ") or len(token) > 4096:
            raise ValueError()
        envelope = parse_json(base64.b64decode(token[7:], validate=True))
        now = int(self.clock())
        device, body = verify_request(envelope, FREE_MODEL_ACTION, now)
        _validate_body(body, {"license_id", "revision", "sha256"})
        if body["sha256"] != hashlib.sha256(raw).hexdigest():
            raise ValueError()
        self.store.accept_nonce(device, envelope["nonce"], now)
        self._authorize(device, body, chat=True)
        return device, body

    async def chat(self, request: web.Request) -> web.StreamResponse:
        if request.content_type != "application/json" or request.query_string or request.headers.get("Content-Encoding"):
            return _chat_error("聊天请求格式无效。", 400)
        # The activation service also handles refreshes. Bound in-flight body
        # sizes before allocating buffers, including for chunked requests.
        size = request.content_length if request.content_length is not None else MAX_CHAT_BYTES
        if size > MAX_CHAT_BYTES:
            return _chat_error("聊天上下文过长，请缩短后重试。", 413)
        if self._inflight >= MAX_ACTIVE_REQUESTS or self._buffered_bytes + size > MAX_BUFFERED_BYTES:
            return _chat_error("免费模型正忙，请稍后重试。", 429)
        self._buffered_bytes += size
        self._inflight += 1
        try:
            async with asyncio.timeout(30):
                raw = await request.clone(client_max_size=MAX_CHAT_BYTES + 1).read()
            return await self._chat(request, raw)
        except TimeoutError:
            return _chat_error("接收聊天请求超时。", 408)
        finally:
            self._buffered_bytes -= size
            self._inflight -= 1

    async def _chat(self, request: web.Request, raw: bytes) -> web.StreamResponse:
        try:
            device, body = await asyncio.to_thread(self._verify_chat, request.headers.get("Authorization", ""), raw)
        except (ValueError, RecursionError):
            return _chat_error("请重新验证授权并启动机器人。", 403)
        owner = body["license_id"]
        if self._active.get(owner, 0) >= MAX_OWNER_REQUESTS:
            return _chat_error("免费模型正忙，请稍后重试。", 429)
        self._active[owner] = self._active.get(owner, 0) + 1
        try:
            return await self._forward(request, raw, device, body)
        except (aiohttp.ClientError, TimeoutError, ValueError, RecursionError):
            return _chat_error("免费模型暂时不可用，请稍后重试或切换模型。", 503)
        finally:
            self._active[owner] -= 1
            if not self._active[owner]:
                del self._active[owner]

    async def _forward(self, request: web.Request, raw: bytes, device: str, body: dict) -> web.StreamResponse:
        payload = parse_json(raw)
        if (not isinstance(payload.get("messages"), list) or not payload["messages"]
                or type(payload.get("stream", False)) is not bool):
            return _chat_error("请提供有效的聊天消息。", 400)
        config = await asyncio.to_thread(ModelConfig.load, self.path)
        if payload.get("model") not in await self._models(config):
            return _chat_error("模型已下线，请重新选择免费模型。", 403)
        # Catalog refresh may have waited on an external service. A request
        # queued during expiry, migration or shutdown must not start a new chat.
        if config.models is None:
            try:
                await asyncio.to_thread(self._authorize, device, body, chat=True)
                if config != await asyncio.to_thread(ModelConfig.load, self.path):
                    return _chat_error("免费模型配置已更新，请重试。", 409)
            except LicenseError:
                return _chat_error("请重新验证授权并确认模型可用。", 403)
        # Forward chat fields only. Device proof, client headers and arbitrary extra parameters stay here.
        data = canonical({key: value for key, value in payload.items() if key in _CHAT_FIELDS})
        async with self.session.post(
            SUB2_API + FREE_MODEL_CHAT, data=data, allow_redirects=False,
            headers={**config.headers, "Content-Type": "application/json"},
        ) as upstream:
            if upstream.status != 200:
                return _chat_error("免费模型请求未完成，请稍后重试或切换模型。", 429 if upstream.status == 429 else 502)
            if payload.get("stream"):
                return await self._stream(request, upstream)
            result = await _bounded_json(upstream, MAX_CHAT_BYTES)
            if "error" in result or not isinstance(result.get("choices"), list):
                raise ValueError()
            return web.json_response(result)

    @staticmethod
    async def _stream(request: web.Request, upstream: aiohttp.ClientResponse) -> web.StreamResponse:
        if upstream.content_type != "text/event-stream":
            raise ValueError()
        response = web.StreamResponse(headers={"Content-Type": "text/event-stream", "Cache-Control": "no-store",
                                               "X-Accel-Buffering": "no", "X-Content-Type-Options": "nosniff"})
        await response.prepare(request)
        try:
            async for line in upstream.content:
                if not line.startswith(b"data:"):
                    continue
                chunk = line[5:].strip()
                if chunk == b"[DONE]":
                    await response.write(b"data: [DONE]\n\n")
                    return response
                event = parse_json(chunk)
                if "error" in event or not isinstance(event.get("choices"), list):
                    break
                await response.write(b"data: " + canonical(event) + b"\n\n")
        except (ValueError, RecursionError, aiohttp.ClientError, TimeoutError):
            response["stream_interrupted"] = "invalid_response"
        else:
            response["stream_interrupted"] = "incomplete"
        await response.write(b'data: {"error":{"message":"Free model stream interrupted"}}\n\n')
        return response
