"""Local plugin pages, manager assets and same-origin engine proxy handling."""
from __future__ import annotations

from http import HTTPStatus
from http.server import BaseHTTPRequestHandler
from html import escape
import json
import secrets
from pathlib import Path
import re
import sys
from typing import Any, TYPE_CHECKING
from urllib.parse import unquote, urlsplit

from .customer_config import load_ui_theme
from .admin_plugin_control import CONTROL_PATH, handle_plugin_control
from .plugin_errors import PluginCenterError
from .plugin_schema_profiles import _ANGEL_HEART_MODULE
from .ui_skins import load_skin_catalog, load_ui_skin

if TYPE_CHECKING:
    from .plugin_center import PluginCenterService


_PAGE_ID = re.compile(r"^[A-Za-z0-9_.-]+$")


_PLUGIN_EXTENSION_SEGMENT = re.compile(r"^[A-Za-z0-9_.~-]+$")


_PROXY_PREFIXES = (
    "/api/plugin/page/",
    "/api/plug/",
)


_MAX_BODY_BYTES = 4 * 1024 * 1024


_MAX_UPLOAD_BYTES = 12 * 1024 * 1024


_MAX_MEME_PACK_UPLOAD_BYTES = 120 * 1024 * 1024


_SHARED_STATIC_ASSETS: dict[str, tuple[str, str]] = {
    "/workspace.css": ("workspace.css", "text/css; charset=utf-8"),
    "/workspace.js": ("workspace.js", "text/javascript; charset=utf-8"),
    "/theme-tokens.css": ("theme-tokens.css", "text/css; charset=utf-8"),
    "/feature-page-theme.js": ("feature-page-theme.js", "text/javascript; charset=utf-8"),
    "/plugin-skin-bridge.css": ("plugin-skin-bridge.css", "text/css; charset=utf-8"),
    "/feature-page-overrides.css": ("feature-page-overrides.css", "text/css; charset=utf-8"),
    "/design-overrides.css": ("design-overrides.css", "text/css; charset=utf-8"),
    "/provider-settings.css": ("provider-settings.css", "text/css; charset=utf-8"),
    "/assets/AlimamaShuHeiTi-Bold.woff2": ("assets/AlimamaShuHeiTi-Bold.woff2", "font/woff2"),
    "/assets/AlibabaPuHuiTi2-Regular.woff2": ("assets/AlibabaPuHuiTi2-Regular.woff2", "font/woff2"),
    "/assets/AlibabaPuHuiTi2-Bold.woff2": ("assets/AlibabaPuHuiTi2-Bold.woff2", "font/woff2"),
}


_MANAGER_WEB_ASSETS: frozenset[str] = frozenset({
    "/app.css",
    "/app.js",
    "/tab-motion.js",
    "/scheduled-tasks.js",
    "/model-services.js",
    "/model-service-tests.js",
    "/chat-management.js",
    "/chat-profiles.js",
    "/contact-profile.js",
    "/settings-layout.css",
    "/message-history.js",
    "/social-chat.js",
    "/moments.js",
    "/moments.css",
    "/features.js",
    "/preview.js",
    "/updates.js",
    "/updates.css",
    "/settings.js",
    "/activity.js",
    "/activity-errors.js",
    "/activity.css",
    "/runtime-alerts.js",
    "/runtime-environment.js",
    "/runtime-alerts.css",
    "/core-settings.js",
    "/date-range.js",
    "/report-preview.js",
    "/panel-layout.js",
    "/subscription.js",
    "/subscription.css",
    "/soft-theme.js",
})


_ASSET_CONTENT_TYPES: dict[str, str] = {
    ".png": "image/png",
    ".webp": "image/webp",
    ".ico": "image/x-icon",
    ".woff2": "font/woff2",
}


_LOCAL_UI_CONTENT_SECURITY_POLICY = (
    "default-src 'self'; img-src 'self' data: blob:; style-src 'self'; "
    "script-src 'self'; connect-src 'self'; frame-src 'self'"
)


_MANAGER_UI_CONTENT_SECURITY_POLICY = (
    "default-src 'self'; img-src 'self' data: blob: https://wx.qlogo.cn; "
    "style-src 'self'; script-src 'self'; connect-src 'self'; frame-src 'self'"
)


def _normalize_plugin_extension_endpoint(endpoint: str) -> str:
    value = str(endpoint or "").strip().strip("/")
    parts = value.split("/") if value else []
    if not parts or any(
        part in {"", ".", ".."} or not _PLUGIN_EXTENSION_SEGMENT.fullmatch(part)
        for part in parts
    ):
        raise PluginCenterError("高级配置页请求无效。")
    return "/".join(parts)


def _extension_body_limit(upstream_path: str, content_type: str) -> int:
    if not content_type.casefold().startswith("multipart/form-data;"):
        return _MAX_BODY_BYTES
    if urlsplit(upstream_path).path == "/api/plug/jiang_knowledge_base/upload":
        return 32 * 1024 * 1024 + 64 * 1024
    if urlsplit(upstream_path).path == "/api/plug/meme_manager/packs/import":
        return _MAX_MEME_PACK_UPLOAD_BYTES
    return _MAX_UPLOAD_BYTES


def _white_label_core_page_content(
    path: str,
    content_type: str,
    raw: bytes,
) -> bytes:
    """Rebrand the bundled core page without changing its internal API contract."""
    decoded_path = unquote(path)
    media_type = content_type.partition(";")[0].strip().casefold()
    if (
        _ANGEL_HEART_MODULE not in decoded_path
        or "/content/" not in decoded_path
        or media_type
        not in {
            "text/html",
            "text/css",
            "text/javascript",
            "application/javascript",
        }
    ):
        return raw
    for original, replacement in (
        ("天使之心", "机器人核心"),
        ("天使心", "机器人核心"),
        ("AngelHeart", "机器人核心"),
        ("kawayiYokami", "核心维护者"),
        ("插件设置", "核心设置"),
        ("助理", "机器人"),
        ("助手", "机器人"),
    ):
        raw = raw.replace(original.encode("utf-8"), replacement.encode("utf-8"))
    return raw


def _asset_root() -> Path:
    candidates = [Path(__file__).with_name("plugin_webui")]
    bundle_root = getattr(sys, "_MEIPASS", None)
    if bundle_root:
        candidates.append(Path(bundle_root) / "wechatrebot_manager" / "plugin_webui")
    for candidate in candidates:
        if (candidate / "index.html").is_file():
            return candidate
    raise FileNotFoundError("功能配置中心资源缺失，请重新安装管理器。")


def _skin_catalog(shared_assets: Path) -> list[dict[str, str]]:
    try:
        return load_skin_catalog(shared_assets)
    except (OSError, ValueError):
        # Keep the base UI available without exposing any unverified styles.
        return []


def _appearance(install_root: str | Path | None, shared_assets: Path) -> dict[str, str]:
    if install_root is None:
        return {"skin": "", "theme": ""}
    try:
        skin = load_ui_skin(install_root, asset_root=shared_assets)
    except (OSError, ValueError):
        skin = ""
    return {"skin": skin, "theme": load_ui_theme(install_root)}


def _window_background(
    install_root: str | Path, shared_assets: Path, *, light: str, dark: str,
) -> str:
    appearance = _appearance(install_root, shared_assets)
    is_dark = appearance["theme"] == "dark"
    if appearance["skin"] == "codex-black":
        return "#0A0A0C" if is_dark else "#0F0F12"
    return dark if is_dark else light


def _skin_catalog_markup(catalog: list[dict[str, str]]) -> bytes:
    serialized = json.dumps(catalog, ensure_ascii=False)
    for character, escaped in (("&", "\\u0026"), ("<", "\\u003c"), (">", "\\u003e")):
        serialized = serialized.replace(character, escaped)
    markup = [f'<script type="application/json" id="managerSkinCatalog">{serialized}</script>']
    markup.extend(
        f'<link rel="stylesheet" data-manager-skin="{escape(item["id"], quote=True)}" '
        f'href="{escape(item["stylesheet"], quote=True)}">'
        for item in catalog if item["stylesheet"]
    )
    return "\n  ".join(markup).encode("utf-8")


def _inject_appearance(raw: bytes, install_root: str | Path | None, shared_assets: Path) -> bytes:
    appearance = _appearance(install_root, shared_assets)
    theme = appearance["theme"]
    attributes = ""
    if theme:
        attributes += f' data-saved-theme="{theme}" data-theme="{theme}"'
    catalog = _skin_catalog(shared_assets)
    if catalog:
        skin = escape(appearance["skin"], quote=True)
        attributes += f' data-saved-skin="{skin}"'
        if skin and skin != "default":
            attributes += f' data-skin="{skin}"'
        marker = b"<!-- manager-skins -->"
        markup = _skin_catalog_markup(catalog)
        if marker in raw:
            raw = raw.replace(marker, markup, 1)
        else:
            # Older plugin templates have no skin placeholder.
            raw = raw.replace(b"</head>", markup + b"\n</head>", 1)
    return raw.replace(b'<html lang="zh-CN">', f'<html lang="zh-CN"{attributes}>'.encode("utf-8"), 1)


def _handler(
    service: PluginCenterService, *, manager_assets: Path | None = None,
    plugin_control_token: str = "",
):
    assets = manager_assets if manager_assets is not None else _asset_root()
    manager_mode = manager_assets is not None
    shared_assets = assets if manager_mode else assets.with_name("app_webui")
    install_root = getattr(service, "install_root", None)

    class Handler(BaseHTTPRequestHandler):
        server_version = "WeChatReBot"
        sys_version = ""

        def log_message(self, _format: str, *_args: object) -> None:
            return

        def _security_headers(self) -> None:
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "SAMEORIGIN")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Cache-Control", "no-store")

        def _send_json(self, status: int, payload: dict[str, Any]) -> None:
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self._security_headers()
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _send_error(self, exc: Exception) -> None:
            status = int(getattr(exc, "status_code", HTTPStatus.INTERNAL_SERVER_ERROR))
            message = str(exc) if isinstance(exc, PluginCenterError) else "操作未完成，请稍后重试。"
            self._send_json(status, {"ok": False, "message": message})

        def _read_request_body(self, limit: int, *, require_non_empty: bool = False) -> bytes:
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except ValueError as exc:
                raise PluginCenterError("请求长度无效。") from exc
            if length < 0:
                raise PluginCenterError("请求长度无效。")
            if require_non_empty and length == 0:
                raise PluginCenterError("请求内容为空或过大。")
            if length > limit:
                raise PluginCenterError(
                    "请求内容为空或过大。" if require_non_empty else "请求内容过大。"
                )
            return self.rfile.read(length) if length else b""

        def _body(self) -> dict[str, Any]:
            raw = self._read_request_body(_MAX_BODY_BYTES, require_non_empty=True)
            try:
                value = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise PluginCenterError("请求内容不是有效的 JSON。") from exc
            if not isinstance(value, dict):
                raise PluginCenterError("请求内容格式不正确。")
            return value

        def _require_same_origin(self) -> None:
            # Same-origin GETs often have no Origin. Check the loopback authority
            # and browser fetch metadata as well when they are present.
            host, port = self.server.server_address[:2]
            authority = f"{host}:{port}"
            if (
                self.headers.get("Host", authority) != authority
                or self.headers.get("Origin") not in (None, f"http://{authority}")
                or self.headers.get("Sec-Fetch-Site") not in (None, "same-origin", "none")
            ):
                raise PluginCenterError("请求来源无效。")

        def _parts(self) -> list[str]:
            return [unquote(part) for part in urlsplit(self.path).path.strip("/").split("/") if part]

        def _serve_asset(self, relative: str, content_type: str, *, root: Path | None = None) -> None:
            target = (root if root is not None else assets) / relative
            if not target.is_file():
                self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "message": "页面资源不存在。"})
                return
            raw = target.read_bytes()
            if relative == "index.html":
                raw = _inject_appearance(raw, install_root, shared_assets)
            self.send_response(HTTPStatus.OK)
            self._security_headers()
            self.send_header(
                "Content-Security-Policy",
                _MANAGER_UI_CONTENT_SECURITY_POLICY
                if manager_mode
                else _LOCAL_UI_CONTENT_SECURITY_POLICY,
            )
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _forward_upstream(
            self,
            upstream_path: str,
            *,
            content_type: str,
            limit: int,
            forward_headers: tuple[str, ...],
            rebrand_path: str | None = None,
        ) -> None:
            raw_body = self._read_request_body(limit)
            body = raw_body if raw_body else None
            status, headers, raw = service.engine.raw_request(
                self.command,
                upstream_path,
                body=body,
                content_type=content_type,
                accept_language=self.headers.get("Accept-Language", "zh-CN"),
            )
            normalized_headers = {key.casefold(): value for key, value in headers.items()}
            if rebrand_path is not None:
                raw = _white_label_core_page_content(
                    rebrand_path,
                    normalized_headers.get("content-type", ""),
                    raw,
                )
            self.send_response(status)
            self._security_headers()
            for key in forward_headers:
                value = normalized_headers.get(key.casefold())
                if value:
                    self.send_header(key, value)
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _proxy(self) -> None:
            self._require_same_origin()
            split = urlsplit(self.path)
            if not any(split.path.startswith(prefix) for prefix in _PROXY_PREFIXES):
                self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "message": "页面不存在。"})
                return
            upstream_path = split.path + (f"?{split.query}" if split.query else "")
            self._forward_upstream(
                upstream_path,
                content_type=self.headers.get("Content-Type", "application/json"),
                limit=_MAX_BODY_BYTES,
                forward_headers=("Content-Type", "Content-Security-Policy", "Permissions-Policy"),
                rebrand_path=split.path,
            )

        def _proxy_extension(self, public_id: str, endpoint: str) -> None:
            self._require_same_origin()
            split = urlsplit(self.path)
            upstream_path = service.extension_path(public_id, endpoint)
            if split.query:
                upstream_path = f"{upstream_path}?{split.query}"
            content_type = self.headers.get("Content-Type", "application/json")
            self._forward_upstream(
                upstream_path,
                content_type=content_type,
                limit=_extension_body_limit(upstream_path, content_type),
                forward_headers=("Content-Type",),
            )

        def do_GET(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler API
            try:
                split = urlsplit(self.path)
                if split.path == "/plugin-center":
                    self._serve_asset("index.html", "text/html; charset=utf-8", root=_asset_root())
                    return
                if split.path in {"/", "/index.html"}:
                    self._serve_asset("index.html", "text/html; charset=utf-8")
                    return
                shared_asset = _SHARED_STATIC_ASSETS.get(split.path)
                if shared_asset is not None:
                    if split.path == "/plugin-skin-bridge.css":
                        self._require_same_origin()
                    asset_path, content_type = shared_asset
                    self._serve_asset(asset_path, content_type, root=shared_assets)
                    return
                if manager_mode and split.path in _MANAGER_WEB_ASSETS:
                    content_type = "text/css" if split.path.endswith(".css") else "text/javascript"
                    self._serve_asset(split.path.lstrip("/"), f"{content_type}; charset=utf-8")
                    return
                if split.path == "/assets/app.css":
                    self._serve_asset("app.css", "text/css; charset=utf-8", root=_asset_root())
                    return
                if split.path == "/assets/app.js":
                    self._serve_asset("app.js", "text/javascript; charset=utf-8", root=_asset_root())
                    return
                if split.path.endswith(".css"):
                    for item in _skin_catalog(shared_assets):
                        if split.path == f'/{item["stylesheet"]}':
                            self._require_same_origin()
                            self._serve_asset(item["stylesheet"], "text/css; charset=utf-8", root=shared_assets)
                            return
                if manager_mode and split.path.startswith("/assets/"):
                    asset_name = split.path.removeprefix("/assets/")
                    if _PAGE_ID.fullmatch(asset_name):
                        content_type = _ASSET_CONTENT_TYPES.get(Path(asset_name).suffix.lower())
                        if content_type:
                            self._serve_asset(f"assets/{asset_name}", content_type)
                            return
                if any(split.path.startswith(prefix) for prefix in _PROXY_PREFIXES):
                    self._proxy()
                    return
                parts = self._parts()
                if parts == ["control", "appearance"]:
                    self._require_same_origin()
                    data = _appearance(install_root, shared_assets)
                    # A focused window needs a valid choice even if only the theme was saved.
                    data["skin"] = data["skin"] or "default"
                    self._send_json(HTTPStatus.OK, {"ok": True, "data": data})
                    return
                if parts == ["control", "catalog"]:
                    self._send_json(HTTPStatus.OK, {"ok": True, "data": service.catalog()})
                    return
                if len(parts) == 3 and parts[:2] == ["control", "plugins"]:
                    self._send_json(HTTPStatus.OK, {"ok": True, "data": service.detail(parts[2])})
                    return
                if len(parts) == 4 and parts[:2] == ["control", "plugins"] and parts[3] == "pack-storage":
                    self._send_json(HTTPStatus.OK, {"ok": True, "data": service.meme_pack_storage(parts[2])})
                    return
                if len(parts) == 6 and parts[:2] == ["control", "plugins"] and parts[3] == "pages" and parts[5] == "entry":
                    self._send_json(HTTPStatus.OK, {"ok": True, "data": service.page_entry(parts[2], parts[4])})
                    return
                if len(parts) >= 5 and parts[:2] == ["control", "plugins"] and parts[3] == "extension":
                    self._proxy_extension(parts[2], "/".join(parts[4:]))
                    return
                self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "message": "页面不存在。"})
            except Exception as exc:
                self._send_error(exc)

        def do_PUT(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler API
            try:
                self._require_same_origin()
                if any(urlsplit(self.path).path.startswith(prefix) for prefix in _PROXY_PREFIXES):
                    self._proxy()
                    return
                parts = self._parts()
                if len(parts) != 4 or parts[:2] != ["control", "plugins"] or parts[3] != "config":
                    self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "message": "页面不存在。"})
                    return
                body = self._body()
                config = body.get("config")
                if not isinstance(config, dict):
                    raise PluginCenterError("配置内容格式不正确。")
                data = service.save(parts[2], config, str(body.get("revision") or "") or None)
                self._send_json(HTTPStatus.OK, {"ok": True, "data": data})
            except Exception as exc:
                self._send_error(exc)

        def do_PATCH(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler API
            try:
                self._require_same_origin()
                if any(urlsplit(self.path).path.startswith(prefix) for prefix in _PROXY_PREFIXES):
                    self._proxy()
                    return
                parts = self._parts()
                if len(parts) != 4 or parts[:2] != ["control", "plugins"] or parts[3] != "enabled":
                    self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "message": "页面不存在。"})
                    return
                enabled = self._body().get("enabled")
                if not isinstance(enabled, bool):
                    raise PluginCenterError("启用状态无效。")
                data = service.set_enabled(parts[2], enabled)
                self._send_json(HTTPStatus.OK, {"ok": True, "data": data})
            except Exception as exc:
                self._send_error(exc)

        def do_POST(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler API
            try:
                if urlsplit(self.path).path == CONTROL_PATH:
                    # Consume the bounded request before rejecting it. Closing
                    # with unread POST bytes can reset loopback sockets on Windows.
                    payload = self._body()
                    self._require_same_origin()
                    authorization = self.headers.get("Authorization", "")
                    if (
                        not plugin_control_token
                        or self.client_address[0] != "127.0.0.1"
                        or not secrets.compare_digest(authorization, f"Bearer {plugin_control_token}")
                    ):
                        self._send_json(HTTPStatus.FORBIDDEN, {"ok": False, "message": "请求未获授权。"})
                        return
                    data = handle_plugin_control(service, payload)
                    self._send_json(HTTPStatus.OK, {"ok": True, "data": data})
                    return
                self._require_same_origin()
                if any(urlsplit(self.path).path.startswith(prefix) for prefix in _PROXY_PREFIXES):
                    self._proxy()
                    return
                parts = self._parts()
                if len(parts) >= 5 and parts[:2] == ["control", "plugins"] and parts[3] == "extension":
                    self._proxy_extension(parts[2], "/".join(parts[4:]))
                    return
                if len(parts) != 4 or parts[:2] != ["control", "plugins"] or parts[3] != "reload":
                    self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "message": "页面不存在。"})
                    return
                data = service.reload(parts[2])
                self._send_json(HTTPStatus.OK, {"ok": True, "data": data})
            except Exception as exc:
                self._send_error(exc)

        def do_DELETE(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler API
            try:
                self._require_same_origin()
                if any(urlsplit(self.path).path.startswith(prefix) for prefix in _PROXY_PREFIXES):
                    self._proxy()
                    return
                self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "message": "页面不存在。"})
            except Exception as exc:
                self._send_error(exc)

    return Handler
