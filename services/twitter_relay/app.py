"""Bounded public aiohttp application for the managed Twitter relay."""
from __future__ import annotations

import logging
from pathlib import Path
import time
from typing import Callable

import aiohttp
from aiohttp import web

from wechatrebot_manager.licensing.protocol import LicenseError, parse_json
from .auth import AuthenticatedClient, RelayAuthorizer, sha256_hex
from .media import MediaError, MediaStore
from .proxy_pool import ProxyPool
from .scheduler import RelayScheduler
from .upstream import TwitterUpstream, UpstreamError

_LOG = logging.getLogger(__name__)
MAX_SYNC_BODY_BYTES = 32 * 1024
AUTHORIZER_KEY = web.AppKey("relay_authorizer", RelayAuthorizer)
PROXY_POOL_KEY = web.AppKey("relay_proxy_pool", ProxyPool)
MEDIA_KEY = web.AppKey("relay_media", MediaStore)
SCHEDULER_KEY = web.AppKey("relay_scheduler", RelayScheduler)


def _error(code: str, message: str, status: int) -> web.Response:
    return web.json_response({"ok": False, "error": {"code": code, "message": message}}, status=status)


def create_app(
    public_keys: dict[str, str],
    *,
    proxies: list[str] | tuple[str, ...] = (),
    cache_dir: Path | str = "/tmp/twitter-relay-media",
    public_base_url: str = "",
    max_disk_bytes: int = int(1.5 * 1024 * 1024 * 1024),
    max_subscriptions: int = 50,
    daily_media_bytes: int = 300 * 1024 * 1024,
    refresh_interval: float = 120.0,
    clock: Callable[[], float] = time.time,
    monotonic: Callable[[], float] = time.monotonic,
    upstream_factory: Callable[[ProxyPool, Callable[[], aiohttp.ClientSession]], TwitterUpstream] | None = None,
    enable_background: bool = True,
) -> web.Application:
    authorizer = RelayAuthorizer(
        public_keys,
        clock=clock,
        monotonic=monotonic,
        max_subscriptions=max_subscriptions,
        daily_media_bytes=daily_media_bytes,
    )
    proxy_pool = ProxyPool(proxies, monotonic=monotonic)
    session_holder: dict[str, aiohttp.ClientSession | None] = {"session": None}

    def get_session() -> aiohttp.ClientSession:
        session = session_holder["session"]
        if session is None or session.closed:
            raise RuntimeError("HTTP session is not active")
        return session

    media = MediaStore(
        Path(cache_dir),
        proxy_pool,
        public_base_url=public_base_url,
        max_disk_bytes=max_disk_bytes,
        clock=clock,
        session_getter=get_session,
    )
    upstream = (
        upstream_factory(proxy_pool, get_session)
        if upstream_factory is not None
        else TwitterUpstream(proxy_pool, get_session)
    )
    scheduler = RelayScheduler(
        upstream,
        media,
        clock=clock,
        monotonic=monotonic,
        refresh_interval=refresh_interval,
    )

    async def lifecycle(app: web.Application):
        connector = aiohttp.TCPConnector(limit=64, limit_per_host=16, enable_cleanup_closed=True)
        async with aiohttp.ClientSession(
            connector=connector,
            cookie_jar=aiohttp.DummyCookieJar(),
            trust_env=False,
        ) as session:
            session_holder["session"] = session
            if enable_background:
                scheduler.start()
            try:
                yield
            finally:
                await scheduler.stop()
                session_holder["session"] = None

    def _authenticate(request: web.Request, raw_body: bytes) -> AuthenticatedClient:
        return authorizer.verify_header(
            request.headers.get("Authorization", ""),
            method=request.method,
            path=request.path_qs,
            body_sha256=sha256_hex(raw_body),
        )

    @web.middleware
    async def boundary(request: web.Request, handler):
        try:
            if not authorizer.allow_rate("peer", request.remote or "unknown"):
                response = _error("rate_limited", "请求过于频繁，请稍后重试。", 429)
                response.headers["Retry-After"] = "60"
            else:
                response = await handler(request)
        except LicenseError as exc:
            status = (
                401
                if exc.code in {"invalid_request", "request_replayed", "invalid_lease", "invalid_signature"}
                else 403
            )
            response = _error(exc.code, str(exc), status)
        except MediaError as exc:
            response = _error(exc.code, str(exc), exc.status)
        except UpstreamError as exc:
            response = _error(exc.code, str(exc), exc.status)
        except web.HTTPRequestEntityTooLarge:
            response = _error("request_too_large", "请求数据过大。", 413)
        except web.HTTPException as exc:
            response = _error("invalid_endpoint", "请求方法或地址无效。", exc.status)
        except Exception as exc:
            _LOG.error("Twitter relay request failed (%s)", type(exc).__name__)
            response = _error("service_unavailable", "推特中转服务暂不可用，请稍后重试。", 503)
        response.headers.setdefault("Cache-Control", "no-store")
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        return response

    async def health(request: web.Request) -> web.Response:
        return web.json_response({
            "ok": True,
            "data": {
                "status": "ok",
                "schema_version": 1,
                "upstream_ready": proxy_pool.ready_count(purpose="general") > 0,
                "server_time": int(clock()),
            },
        })

    async def sync_handler(request: web.Request) -> web.Response:
        if request.content_type != "application/json":
            return _error("invalid_data", "请求格式必须为 JSON。", 400)
        raw = await request.read()
        client = _authenticate(request, raw)
        if not authorizer.allow_rate("sync", client.license_id):
            resp = _error("rate_limited", "同步过于频繁，请按建议间隔重试。", 429)
            resp.headers["Retry-After"] = "60"
            return resp
        body = parse_json(raw)
        items = body.get("items")
        if not isinstance(items, list):
            return _error("invalid_data", "订阅列表格式无效。", 400)
        if len(items) > authorizer.max_subscriptions:
            return _error(
                "subscription_limit_exceeded",
                f"单个付费授权最多同步 {authorizer.max_subscriptions} 个推特博主。",
                400,
            )
        if any(not isinstance(item, dict) for item in items):
            return _error("invalid_data", "订阅项格式无效。", 400)
        max_per_user = body.get("max_per_user", 5)
        if type(max_per_user) is not int or not 1 <= max_per_user <= 20:
            return _error("invalid_data", "max_per_user 须为 1 至 20 的整数。", 400)
        cycle, part, parts = body.get("cycle", ""), body.get("part", 0), body.get("parts", 1)
        lookup = body.get("lookup", False)
        if (not isinstance(cycle, str) or len(cycle) > 64 or type(part) is not int
                or type(parts) is not int or not 0 <= part < parts <= 32 or type(lookup) is not bool
                or (parts > 1 and not cycle)):
            return _error("invalid_data", "订阅同步批次无效。", 400)
        try:
            data = await scheduler.sync(client.license_id, items, max_per_user=max_per_user,
                                        cycle=cycle, part=part, parts=parts, lookup=lookup,
                                        limit=authorizer.max_subscriptions)
        except ValueError as exc:
            return _error("invalid_data", str(exc), 400)
        return web.json_response({"ok": True, "data": data})

    async def profile_handler(request: web.Request) -> web.Response:
        client = _authenticate(request, b"")
        if not authorizer.allow_rate("lookup", client.license_id):
            return _error("rate_limited", "查询过于频繁，请稍后重试。", 429)
        profile = await scheduler.get_profile(request.match_info["username"])
        return web.json_response({"ok": True, "data": profile})

    async def status_handler(request: web.Request) -> web.Response:
        client = _authenticate(request, b"")
        if not authorizer.allow_rate("lookup", client.license_id):
            return _error("rate_limited", "查询过于频繁，请稍后重试。", 429)
        username = request.query.get("username", "")
        tweet = await scheduler.get_status(request.match_info["tweet_id"], username=username)
        return web.json_response({"ok": True, "data": tweet})

    async def media_handler(request: web.Request) -> web.StreamResponse:
        client = _authenticate(request, b"")
        if not authorizer.allow_rate("media", client.license_id):
            return _error("rate_limited", "媒体下载过于频繁，请稍后重试。", 429)
        media_id = request.match_info["media_id"]
        _, cached = await media.resolve(media_id)
        if request.method == "HEAD":
            return web.Response(
                status=200,
                headers={
                    "Content-Type": cached.content_type,
                    "Content-Length": str(cached.size),
                    "Cache-Control": "private, max-age=300",
                    "X-Content-Type-Options": "nosniff",
                },
            )
        if not authorizer.can_consume_media(client.license_id, cached.size):
            return _error(
                "media_quota_exceeded",
                "今日官方媒体中转流量额度（300 MiB）已用完，次日自动恢复。",
                429,
            )
        try:
            handle = cached.path.open("rb")
        except FileNotFoundError:
            _, cached = await media.resolve(media_id)
            handle = cached.path.open("rb")
        authorizer.consume_media(client.license_id, cached.size)
        stream = web.StreamResponse(
            status=200,
            headers={
                "Content-Type": cached.content_type,
                "Content-Length": str(cached.size),
                "Cache-Control": "private, max-age=300",
                "X-Content-Type-Options": "nosniff",
            },
        )
        try:
            await stream.prepare(request)
            while chunk := handle.read(65536):
                await stream.write(chunk)
            await stream.write_eof()
        finally:
            handle.close()
        return stream

    async def internal_stats(request: web.Request) -> web.Response:
        if request.remote not in {"127.0.0.1", "::1"}:
            raise web.HTTPForbidden()
        return web.json_response({
            "ok": True,
            "data": {
                "auth": authorizer.stats(),
                "proxies": proxy_pool.stats(),
                "scheduler": scheduler.stats(),
                "media": media.stats(),
            },
        })

    app = web.Application(middlewares=[boundary], client_max_size=MAX_SYNC_BODY_BYTES)
    app[AUTHORIZER_KEY] = authorizer
    app[PROXY_POOL_KEY] = proxy_pool
    app[MEDIA_KEY] = media
    app[SCHEDULER_KEY] = scheduler
    app.cleanup_ctx.append(lifecycle)
    app.router.add_get("/v1/twitter/health", health)
    app.router.add_get("/health", health)
    app.router.add_post("/v1/twitter/sync", sync_handler)
    app.router.add_get("/v1/twitter/profile/{username}", profile_handler)
    app.router.add_get("/v1/twitter/status/{tweet_id}", status_handler)
    app.router.add_get("/v1/twitter/media/{media_id}", media_handler)
    app.router.add_get("/internal/stats", internal_stats)
    return app
