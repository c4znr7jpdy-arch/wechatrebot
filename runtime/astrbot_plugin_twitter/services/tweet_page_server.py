"""Publish tweet pages through the existing authenticated content service."""

from __future__ import annotations

import asyncio
import base64
import copy
import importlib
from html import escape
from io import BytesIO
import re

from PIL import Image


_CARD_HTML_MAX_BYTES = 460 * 1024


class TweetPageBridge:
    @staticmethod
    def _active_plugin():
        for module_name in (
            "data.plugins.jiang_short_drama.main",
            "jiang_short_drama.main",
        ):
            try:
                module = importlib.import_module(module_name)
            except ImportError:
                continue
            plugin = getattr(module, "_ACTIVE_PLUGIN", None)
            if plugin is not None:
                return plugin
        return None

    @staticmethod
    def _avatar_jpeg(uri: str) -> str:
        raw = base64.b64decode(uri.split(",", 1)[1], validate=True)
        with Image.open(BytesIO(raw)) as image:
            if image.width * image.height > 16_000_000:
                raise ValueError("推主头像像素过大")
            image.thumbnail((240, 240))
            output = BytesIO()
            image.convert("RGB").save(output, "JPEG", quality=88)
        return base64.b64encode(output.getvalue()).decode("ascii")

    @staticmethod
    def _card_image_jpeg(raw: bytes, *, max_side: int = 960, quality: int = 78) -> str:
        with Image.open(BytesIO(raw)) as image:
            if image.width * image.height > 25_000_000:
                raise ValueError("推文图片像素过大")
            image.thumbnail((max_side, max_side))
            output = BytesIO()
            image.convert("RGB").save(output, "JPEG", quality=quality, optimize=True)
        return base64.b64encode(output.getvalue()).decode("ascii")

    async def _prepare_managed_media(self, snapshot: dict, twitter_api) -> tuple[dict, dict[str, str]]:
        """把官方中转媒体内联为压缩 JPEG，移除微信浏览器无法鉴权直放的中转视频地址。"""
        is_managed = getattr(twitter_api, "is_managed_media_url", None)
        if not callable(is_managed):
            return snapshot, {}

        prepared = copy.deepcopy(snapshot)
        replacements: dict[str, str] = {}
        budget = 340 * 1024

        async def _process_block(block: dict) -> None:
            nonlocal budget
            videos = block.get("videos") or []
            if videos:
                kept_videos = []
                kept_previews = []
                previews = block.get("video_previews") or []
                for idx, vurl in enumerate(videos):
                    if not is_managed(str(vurl)):
                        kept_videos.append(vurl)
                        if idx < len(previews):
                            kept_previews.append(previews[idx])
                block["videos"] = kept_videos
                block["video_previews"] = kept_previews

            images = block.get("images") or []
            if not images:
                return
            kept_images = []
            for raw_url in images:
                url = str(raw_url or "").strip()
                if not url:
                    continue
                if not is_managed(url):
                    kept_images.append(url)
                    continue
                if url in replacements:
                    kept_images.append(url)
                    continue
                if budget <= 8 * 1024:
                    continue
                try:
                    raw = await twitter_api.download_media(url, timeout=15.0)
                    encoded = await asyncio.to_thread(self._card_image_jpeg, raw)
                except Exception:
                    continue
                data_uri = f"data:image/jpeg;base64,{encoded}"
                if len(data_uri) <= budget:
                    replacements[url] = data_uri
                    kept_images.append(url)
                    budget -= len(data_uri)
            block["images"] = kept_images

        await _process_block(prepared)
        quote = prepared.get("quote")
        if isinstance(quote, dict):
            await _process_block(quote)
        return prepared, replacements

    async def create_urls(self, snapshot: dict, avatar_cache, *, twitter_api=None) -> tuple[str, str]:
        plugin = self._active_plugin()
        store = getattr(plugin, "selection_store", None)
        if store is None or not store.enabled or not hasattr(store, "store_payload"):
            raise ValueError("推文页面服务未配置，请检查内容服务")
        # Reuse the original renderer even though its local listener is disabled.
        server = plugin.player_server
        renderer = importlib.import_module(type(server).__module__)._tweet_page_html
        avatar_source = str(snapshot.get("avatar") or "")
        uri = await avatar_cache.get(avatar_source) if avatar_cache else None
        if avatar_source and not uri:
            raise ValueError("推主头像下载失败，暂时使用文字推送")
        avatar = await asyncio.to_thread(self._avatar_jpeg, uri) if uri else ""
        prepared, replacements = await self._prepare_managed_media(snapshot, twitter_api)
        html = renderer(prepared)
        if avatar:
            html = html.replace(
                f'src="{escape(avatar_source, quote=True)}"',
                f'src="data:image/jpeg;base64,{avatar}"',
            )
        for src_url, data_uri in replacements.items():
            escaped_src = escape(src_url, quote=True)
            candidate = html.replace(
                f'src="{escaped_src}"',
                f'src="{data_uri}"',
            )
            if len(candidate.encode("utf-8")) <= _CARD_HTML_MAX_BYTES:
                html = candidate
            else:
                html = re.sub(
                    rf'<img\b[^>]*\bsrc="{re.escape(escaped_src)}"[^>]*>',
                    "",
                    html,
                )
        token = await store.store_payload({
            "v": 1, "kind": "tweet", "html": html, "avatar": avatar,
        })
        if not token:
            raise ValueError("推文页面保存失败，暂时使用文字推送")
        base = store.player_url.removesuffix("/player")
        url = f"{base}/twitter/{token}"
        return url, f"{url}/avatar" if avatar else ""
