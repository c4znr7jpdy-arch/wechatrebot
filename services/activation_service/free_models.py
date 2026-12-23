"""Opt-in Sub2API chat & image relay. Upstream keys and model scopes are operator-owned."""
from __future__ import annotations

import asyncio
import base64
from dataclasses import dataclass, field
from email.parser import BytesParser
from email.policy import default as email_policy
import hashlib
from pathlib import Path
import time

import aiohttp
from aiohttp import web

from wechatrebot_manager.json_io import read_bytes_atomic
from wechatrebot_manager.licensing.protocol import (
    FREE_IMAGE_DEFAULT_MONTHLY_LIMIT,
    FREE_IMAGE_MAX_MONTHLY_LIMIT,
    FREE_MODEL_ACTION,
    FREE_MODEL_CHAT,
    FREE_MODEL_ID,
    FREE_MODEL_IMAGE_ACTION,
    FREE_MODEL_IMAGE_EDIT,
    FREE_MODEL_IMAGE_GEN,
    PAID_PLANS,
    LicenseError,
    canonical,
    parse_json,
    shanghai_month,
    verify_request,
)
from .store import LicenseStore, _validate_body

SUB2_API = "https://sub.yyslss.online/v1"
CONFIG_FILENAME = "free-models.json"
MAX_CHAT_BYTES = 2 * 1024 * 1024
MAX_BUFFERED_BYTES = 8 * 1024 * 1024
MAX_OWNER_REQUESTS = 4
MAX_ACTIVE_REQUESTS = 16
MAX_IMAGE_GEN_BYTES = 2 * 1024 * 1024
MAX_IMAGE_EDIT_BYTES = 12 * 1024 * 1024
MAX_IMAGE_BUFFERED_BYTES = 24 * 1024 * 1024
MAX_IMAGE_RESPONSE_BYTES = 24 * 1024 * 1024
MAX_IMAGE_OWNER_REQUESTS = 2
MAX_IMAGE_ACTIVE_REQUESTS = 8
MAX_IMAGE_EDIT_FILES = 6
_CHAT_FIELDS = frozenset({
    "model", "messages", "tools", "tool_choice", "parallel_tool_calls", "temperature", "top_p",
    "max_tokens", "max_completion_tokens", "stream", "stream_options", "stop", "response_format",
    "frequency_penalty", "presence_penalty", "seed", "reasoning_effort", "thinking",
})
_IMAGE_TEXT_FIELDS = frozenset({
    "model", "prompt", "n", "size", "aspect_ratio", "quality",
    "background", "output_format", "response_format", "output_compression", "moderation",
})
_IMAGE_JSON_EDIT_FIELDS = _IMAGE_TEXT_FIELDS | frozenset({"images", "mask"})
_IMAGE_FILE_FIELDS = frozenset({"image", "image[]", "mask"})


def _validate_api_key(key: object, message: str = "请填写 Sub2API 专用密钥。") -> str:
    if (not isinstance(key, str) or not 1 <= len(key) <= 4096 or not key.isascii()
            or not key.isprintable() or " " in key):
        raise LicenseError("invalid_data", message)
    return key


def _validate_models_scope(models: object) -> tuple[str, ...] | None:
    if models == "group":
        return None
    if (not isinstance(models, list) or len(models) > 1000 or
            any(not isinstance(item, str) or not FREE_MODEL_ID.fullmatch(item) for item in models)):
        raise LicenseError("invalid_data", "请检查模型 ID 格式，最多允许 1000 项。")
    return tuple(dict.fromkeys(models))


@dataclass(frozen=True, slots=True)
class ModelConfig:
    key: str = field(repr=False)
    models: tuple[str, ...] | None

    @property
    def headers(self) -> dict:
        return {"Authorization": "Bearer " + self.key}

    @classmethod
    def validated(cls, key: str, models) -> ModelConfig:
        return cls(_validate_api_key(key), _validate_models_scope(models))

    @classmethod
    def load(cls, path: Path | None) -> ModelConfig:
        bundle = FreeModelsBundle.load(path)
        if bundle.chat is None:
            raise LicenseError("models_disabled", "管理员尚未开放免费模型。")
        return bundle.chat


@dataclass(frozen=True, slots=True)
class ImageModelConfig:
    key: str = field(repr=False)
    models: tuple[str, ...] | None
    monthly_limit: int = FREE_IMAGE_DEFAULT_MONTHLY_LIMIT
    allow_trial: bool = False

    @property
    def headers(self) -> dict:
        return {"Authorization": "Bearer " + self.key}

    @classmethod
    def validated(
        cls,
        key: str,
        models,
        *,
        monthly_limit: object = FREE_IMAGE_DEFAULT_MONTHLY_LIMIT,
        allow_trial: object = False,
    ) -> ImageModelConfig:
        clean_key = _validate_api_key(key, "请填写 Sub2API 生图专用密钥。")
        clean_models = _validate_models_scope(models)
        if (type(monthly_limit) is not int
                or not 1 <= monthly_limit <= FREE_IMAGE_MAX_MONTHLY_LIMIT):
            raise LicenseError(
                "invalid_data",
                f"每月免费生图张数须为 1 至 {FREE_IMAGE_MAX_MONTHLY_LIMIT} 的整数。",
            )
        if type(allow_trial) is not bool:
            raise LicenseError("invalid_data", "试用权限设置无效。")
        return cls(clean_key, clean_models, monthly_limit=monthly_limit, allow_trial=allow_trial)

    def to_dict(self) -> dict:
        return {
            "api_key": self.key,
            "models": list(self.models) if self.models is not None else "group",
            "monthly_limit": self.monthly_limit,
            "allow_trial": self.allow_trial,
        }


@dataclass(frozen=True, slots=True)
class FreeModelsBundle:
    chat: ModelConfig | None = None
    image: ImageModelConfig | None = None

    @classmethod
    def load(cls, path: Path | None) -> FreeModelsBundle:
        try:
            if path is not None and path.is_symlink():
                raise ValueError()
            raw = read_bytes_atomic(path, max_bytes=256 * 1024) if path else None
            if raw is not None:
                data = parse_json(raw)
                chat = None
                image = None
                if "api_key" in data or "models" in data:
                    chat = ModelConfig.validated(data.get("api_key"), data.get("models"))
                if "image" in data and data["image"] is not None:
                    image_raw = data["image"]
                    if not isinstance(image_raw, dict):
                        raise ValueError()
                    image = ImageModelConfig.validated(
                        image_raw.get("api_key"),
                        image_raw.get("models"),
                        monthly_limit=image_raw.get("monthly_limit", FREE_IMAGE_DEFAULT_MONTHLY_LIMIT),
                        allow_trial=image_raw.get("allow_trial", False),
                    )
                if chat is None and image is None:
                    raise LicenseError("models_disabled", "管理员尚未开放免费模型。")
                return cls(chat=chat, image=image)
        except LicenseError as exc:
            if exc.code == "models_disabled":
                raise
            raise LicenseError("models_unavailable", "免费模型配置暂不可用。") from None
        except (OSError, ValueError, RecursionError):
            raise LicenseError("models_unavailable", "免费模型配置暂不可用。") from None
        raise LicenseError("models_disabled", "管理员尚未开放免费模型。")

    def to_dict(self) -> dict:
        result: dict = {}
        if self.chat is not None:
            result["api_key"] = self.chat.key
            result["models"] = list(self.chat.models) if self.chat.models is not None else "group"
        if self.image is not None:
            result["image"] = self.image.to_dict()
        return result


async def _bounded_json(response: aiohttp.ClientResponse, limit: int) -> dict:
    data = bytearray()
    async for chunk in response.content.iter_chunked(65536):
        if len(data) + len(chunk) > limit:
            raise ValueError()
        data.extend(chunk)
    return parse_json(bytes(data))


def _chat_error(message: str, status: int, *, error_type: str = "free_model_error") -> web.Response:
    return web.json_response({"error": {"message": message, "type": error_type}}, status=status)


def _parse_multipart_image_edit(content_type_header: str, raw: bytes) -> tuple[dict[str, str], list[tuple[str, str, str, bytes]]]:
    """Parse bounded multipart/form-data image edit payload using stdlib email parser."""
    header = content_type_header.encode("latin-1")
    message = BytesParser(policy=email_policy).parsebytes(
        b"Content-Type: " + header + b"\r\nMIME-Version: 1.0\r\n\r\n" + raw
    )
    if not message.is_multipart():
        raise ValueError("not multipart")
    fields: dict[str, str] = {}
    files: list[tuple[str, str, str, bytes]] = []
    for part in message.iter_parts():
        name = part.get_param("name", header="content-disposition")
        if not isinstance(name, str) or not name:
            continue
        filename = part.get_filename()
        payload = part.get_payload(decode=True) or b""
        if filename is not None or name in _IMAGE_FILE_FIELDS:
            if name not in _IMAGE_FILE_FIELDS or not payload:
                continue
            mime = part.get_content_type() or "application/octet-stream"
            safe_name = Path(filename or "image.png").name or "image.png"
            files.append((name, safe_name, mime, payload))
            if len(files) > MAX_IMAGE_EDIT_FILES:
                raise ValueError("too many files")
        elif name in _IMAGE_TEXT_FIELDS:
            fields[name] = payload.decode("utf-8", errors="strict")
    return fields, files


class FreeModelGateway:
    def __init__(self, store: LicenseStore, path: Path | None, clock):
        self.store, self.path, self.clock = store, path, clock
        self._catalog_lock = asyncio.Lock()
        self._catalog_tasks: dict[str, asyncio.Task] = {}
        self._failed_until: dict[str, float] = {}
        self._catalog_cache: dict[str, tuple[float, tuple[str, ...]]] = {}
        self._active: dict[str, int] = {}
        self._buffered_bytes = 0
        self._inflight = 0
        self._image_active: dict[str, int] = {}
        self._image_buffered_bytes = 0
        self._image_inflight = 0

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

    async def _models(self, config: ModelConfig | ImageModelConfig) -> tuple[str, ...]:
        if config.models is not None:
            return config.models
        digest = hashlib.sha256(config.key.encode()).hexdigest()
        cached = self._catalog_cache.get(digest)
        if cached is not None and time.monotonic() < cached[0]:
            return cached[1]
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

    async def _refresh_models(self, config: ModelConfig | ImageModelConfig, digest: str) -> tuple[str, ...]:
        retry_after = self._failed_until.get(digest, 0.0)
        if retry_after > time.monotonic():
            await asyncio.sleep(max(0, retry_after - time.monotonic()))
        async with self._catalog_lock:
            cached = self._catalog_cache.get(digest)
            if cached is not None and time.monotonic() < cached[0]:
                return cached[1]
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
                self._failed_until[digest] = time.monotonic() + 1
                raise LicenseError("models_unavailable", "暂时无法读取免费模型。") from None
            if len(self._catalog_cache) >= 8:
                self._catalog_cache.clear()
            self._catalog_cache[digest] = (time.monotonic() + 120, items)
            return items

    def _authorize(self, device: str, body: dict, *, chat: bool) -> dict:
        now = int(self.clock())
        record = self.store.refresh(device, {"license_id": body["license_id"]}, now)
        self.store._active(record)
        if record["valid_until"] <= now:
            raise LicenseError("subscription_expired", "授权已到期。")
        if chat and (not record["account"] or type(body["revision"]) is not int
                     or body["revision"] != record["revision"]):
            raise LicenseError("binding_changed", "请重新验证当前授权。")
        return record

    async def catalog(self, device: str, body: dict) -> dict:
        _validate_body(body, {"license_id"})
        record = await asyncio.to_thread(self._authorize, device, body, chat=False)
        bundle = await asyncio.to_thread(FreeModelsBundle.load, self.path)
        items = list(await self._models(bundle.chat)) if bundle.chat is not None else []
        result: dict = {"items": items}
        if bundle.image is not None:
            image_items = list(await self._models(bundle.image))
            period = shanghai_month(int(self.clock()))
            eligible = bool(bundle.image.allow_trial or record["plan"] in PAID_PLANS)
            used = (
                await asyncio.to_thread(self.store.free_image_usage, record["id"], period)
                if eligible else 0
            )
            limit = bundle.image.monthly_limit
            result["image_items"] = image_items
            result["image_quota"] = {
                "limit": limit,
                "used": used,
                "remaining": max(0, limit - used) if eligible else 0,
                "period": period,
                "eligible": eligible,
                "paid_only": not bundle.image.allow_trial,
            }
        return result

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

    def _verify_image(self, token: str, raw: bytes, expected_path: str) -> tuple[str, dict, dict]:
        if not token.startswith("Bearer ") or len(token) > 4096:
            raise ValueError()
        envelope = parse_json(base64.b64decode(token[7:], validate=True))
        now = int(self.clock())
        device, body = verify_request(envelope, FREE_MODEL_IMAGE_ACTION, now)
        _validate_body(body, {"license_id", "revision", "path", "sha256"})
        if body["path"] != expected_path or body["sha256"] != hashlib.sha256(raw).hexdigest():
            raise ValueError()
        self.store.accept_nonce(device, envelope["nonce"], now)
        record = self._authorize(device, body, chat=True)
        return device, body, record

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

    async def image_generate(self, request: web.Request) -> web.Response:
        return await self._image_entry(request, FREE_MODEL_IMAGE_GEN, MAX_IMAGE_GEN_BYTES, allow_multipart=False)

    async def image_edit(self, request: web.Request) -> web.Response:
        return await self._image_entry(request, FREE_MODEL_IMAGE_EDIT, MAX_IMAGE_EDIT_BYTES, allow_multipart=True)

    async def _image_entry(
        self,
        request: web.Request,
        expected_path: str,
        max_bytes: int,
        *,
        allow_multipart: bool,
    ) -> web.Response:
        allowed_types = {"application/json", "multipart/form-data"} if allow_multipart else {"application/json"}
        if request.content_type not in allowed_types or request.query_string or request.headers.get("Content-Encoding"):
            return _chat_error("生图请求格式无效。", 400)
        size = request.content_length if request.content_length is not None else max_bytes
        if size > max_bytes:
            return _chat_error("生图请求数据过大，请压缩参考图片后重试。", 413)
        if (self._image_inflight >= MAX_IMAGE_ACTIVE_REQUESTS
                or self._image_buffered_bytes + size > MAX_IMAGE_BUFFERED_BYTES):
            return _chat_error("免费生图正忙，请稍后重试。", 429)
        self._image_buffered_bytes += size
        self._image_inflight += 1
        try:
            async with asyncio.timeout(30):
                raw = await request.clone(client_max_size=max_bytes + 1).read()
            return await self._handle_image(request, raw, expected_path)
        except TimeoutError:
            return _chat_error("接收生图请求超时。", 408)
        finally:
            self._image_buffered_bytes -= size
            self._image_inflight -= 1

    async def _handle_image(self, request: web.Request, raw: bytes, expected_path: str) -> web.Response:
        try:
            device, body, record = await asyncio.to_thread(
                self._verify_image, request.headers.get("Authorization", ""), raw, expected_path,
            )
        except (ValueError, RecursionError):
            return _chat_error("请重新验证授权并启动机器人。", 403)
        owner = body["license_id"]
        if self._image_active.get(owner, 0) >= MAX_IMAGE_OWNER_REQUESTS:
            return _chat_error("免费生图正忙，请等待当前图片生成完成。", 429)
        self._image_active[owner] = self._image_active.get(owner, 0) + 1
        try:
            return await self._forward_image(request, raw, device, body, record, expected_path)
        except (aiohttp.ClientError, TimeoutError, ValueError, RecursionError):
            return _chat_error("免费生图暂时不可用，请稍后重试或切换模型。", 503)
        finally:
            self._image_active[owner] -= 1
            if not self._image_active[owner]:
                del self._image_active[owner]

    async def _forward_image(
        self,
        request: web.Request,
        raw: bytes,
        device: str,
        body: dict,
        record: dict,
        expected_path: str,
    ) -> web.Response:
        bundle = await asyncio.to_thread(FreeModelsBundle.load, self.path)
        img_cfg = bundle.image
        if img_cfg is None:
            return _chat_error("管理员尚未开放免费生图模型。", 503)
        if not img_cfg.allow_trial and record["plan"] not in PAID_PLANS:
            return _chat_error(
                "免费生图仅对月付/年付正式订阅开放，请升级正式套餐或配置自备生图模型。",
                403,
                error_type="paid_plan_required",
            )

        upstream_json: bytes | None = None
        upstream_form: aiohttp.FormData | None = None
        if request.content_type == "multipart/form-data":
            try:
                fields, files = _parse_multipart_image_edit(request.headers.get("Content-Type", ""), raw)
            except (UnicodeError, ValueError):
                return _chat_error("图片编辑表单格式无效。", 400)
            model = fields.get("model", "").strip()
            prompt = fields.get("prompt", "").strip()
            raw_n = fields.get("n", "1").strip()
            if not prompt or not files:
                return _chat_error("请提供有效的参考图片和编辑描述。", 400)
            if raw_n != "1":
                return _chat_error("免费生图每次仅支持生成 1 张图片。", 400)
            allowed_models = await self._models(img_cfg)
            if model not in allowed_models:
                return _chat_error("模型已下线，请重新选择免费生图模型。", 403)
            upstream_form = aiohttp.FormData()
            for key, value in fields.items():
                if key in _IMAGE_TEXT_FIELDS:
                    upstream_form.add_field(key, "1" if key == "n" else value)
            if "n" not in fields:
                upstream_form.add_field("n", "1")
            for field_name, filename, mime, content in files:
                upstream_form.add_field(field_name, content, filename=filename, content_type=mime)
        else:
            try:
                payload = parse_json(raw)
            except LicenseError:
                return _chat_error("生图请求格式无效。", 400)
            model = payload.get("model")
            prompt = payload.get("prompt")
            if not isinstance(prompt, str) or not prompt.strip():
                return _chat_error("请提供有效的生图描述。", 400)
            requested_n = payload.get("n", 1)
            if type(requested_n) is not int or requested_n != 1:
                return _chat_error("免费生图每次仅支持生成 1 张图片。", 400)
            if expected_path == FREE_MODEL_IMAGE_EDIT:
                images_field = payload.get("images")
                if not isinstance(images_field, list) or not images_field:
                    return _chat_error("请提供有效的参考图片。", 400)
            allowed_models = await self._models(img_cfg)
            if model not in allowed_models:
                return _chat_error("模型已下线，请重新选择免费生图模型。", 403)
            allowed_fields = _IMAGE_JSON_EDIT_FIELDS if expected_path == FREE_MODEL_IMAGE_EDIT else _IMAGE_TEXT_FIELDS
            sanitized = {key: value for key, value in payload.items() if key in allowed_fields}
            sanitized["n"] = 1
            upstream_json = canonical(sanitized)

        if img_cfg.models is None:
            try:
                await asyncio.to_thread(self._authorize, device, body, chat=True)
                latest_bundle = await asyncio.to_thread(FreeModelsBundle.load, self.path)
                if img_cfg != latest_bundle.image:
                    return _chat_error("免费生图配置已更新，请重试。", 409)
            except LicenseError:
                return _chat_error("请重新验证授权并确认生图模型可用。", 403)

        now = int(self.clock())
        period = shanghai_month(now)
        try:
            quota = await asyncio.to_thread(
                self.store.reserve_free_image, record["id"], period, img_cfg.monthly_limit, now,
            )
        except LicenseError as exc:
            return _chat_error(str(exc), 429, error_type="free_model_quota_exhausted")

        succeeded = False
        try:
            post_kwargs: dict = {
                "allow_redirects": False,
                "timeout": aiohttp.ClientTimeout(total=290, sock_connect=10, sock_read=260),
            }
            if upstream_form is not None:
                post_kwargs["data"] = upstream_form
                post_kwargs["headers"] = dict(img_cfg.headers)
            else:
                post_kwargs["data"] = upstream_json
                post_kwargs["headers"] = {**img_cfg.headers, "Content-Type": "application/json"}
            async with self.session.post(SUB2_API + expected_path, **post_kwargs) as upstream:
                if upstream.status != 200:
                    return _chat_error(
                        "免费生图请求未完成，本次不扣减额度，请稍后重试或切换模型。",
                        429 if upstream.status == 429 else 502,
                    )
                result = await _bounded_json(upstream, MAX_IMAGE_RESPONSE_BYTES)
                if "error" in result or not isinstance(result.get("data"), list) or not result["data"]:
                    raise ValueError()
                succeeded = True
                return web.json_response(
                    result,
                    headers={
                        "X-WeChatReBot-Image-Limit": str(quota["limit"]),
                        "X-WeChatReBot-Image-Used": str(quota["used"]),
                        "X-WeChatReBot-Image-Remaining": str(quota["remaining"]),
                        "X-WeChatReBot-Image-Period": str(quota["period"]),
                    },
                )
        finally:
            if not succeeded:
                try:
                    await asyncio.to_thread(self.store.refund_free_image, record["id"], period, int(self.clock()))
                except Exception:
                    pass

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
