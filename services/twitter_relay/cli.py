"""CLI entry point for the standalone Twitter relay service."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys

from aiohttp import web

from wechatrebot_manager.licensing.protocol import decode, parse_json
from .app import create_app


def _load_public_keys(path: Path) -> dict[str, str]:
    raw = path.read_bytes()
    data = parse_json(raw)
    keys = data.get("public_keys", data)
    if not isinstance(keys, dict) or not keys:
        raise ValueError("public_keys must be a non-empty JSON object")
    validated: dict[str, str] = {}
    for key_id, value in keys.items():
        if not isinstance(key_id, str) or not key_id or not isinstance(value, str):
            raise ValueError("Invalid public_keys entry")
        decode(value, 32)
        validated[key_id] = value
    return validated


def _parse_proxies(raw: str) -> list[str]:
    return [item.strip() for item in str(raw or "").split(",") if item.strip()]


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="WeChatReBot 付费用户官方免代理推特中转服务")
    parser.add_argument(
        "--channel-file",
        type=Path,
        default=Path(os.environ.get("TWITTER_RELAY_CHANNEL_FILE", "/app/src/wechatrebot_manager/licensing-channel.json")),
        help="含授权公钥字典（public_keys）的只读 JSON 文件",
    )
    parser.add_argument("--host", default=os.environ.get("TWITTER_RELAY_HOST", "127.0.0.1"))
    parser.add_argument("--port", type=int, default=int(os.environ.get("TWITTER_RELAY_PORT", "8093")))
    parser.add_argument(
        "--proxies",
        default=os.environ.get("TWITTER_RELAY_PROXIES", ""),
        help="逗号分隔的上游代理地址列表，例如 http://172.19.0.1:17893,http://172.19.0.1:17894",
    )
    parser.add_argument(
        "--cache-dir",
        type=Path,
        default=Path(os.environ.get("TWITTER_RELAY_CACHE_DIR", "/cache/media")),
        help="媒体短时磁盘 LRU 缓存目录",
    )
    parser.add_argument(
        "--public-base-url",
        default=os.environ.get("TWITTER_RELAY_PUBLIC_BASE_URL", "https://tw.yyslss.online"),
        help="对外返回媒体链接的公网 HTTPS 基址",
    )
    parser.add_argument(
        "--max-disk-mb",
        type=int,
        default=int(os.environ.get("TWITTER_RELAY_MAX_DISK_MB", "1536")),
        help="媒体磁盘缓存上限（MiB）",
    )
    parser.add_argument(
        "--max-subscriptions",
        type=int,
        default=int(os.environ.get("TWITTER_RELAY_MAX_SUBSCRIPTIONS", "50")),
        help="单授权最多同步的博主数",
    )
    parser.add_argument(
        "--daily-media-mb",
        type=int,
        default=int(os.environ.get("TWITTER_RELAY_DAILY_MEDIA_MB", "300")),
        help="单授权每日媒体流量上限（MiB）",
    )
    parser.add_argument(
        "--refresh-interval",
        type=float,
        default=float(os.environ.get("TWITTER_RELAY_REFRESH_INTERVAL", "120")),
        help="服务端后台刷新活跃博主间隔（秒）",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        keys = _load_public_keys(args.channel_file)
        app = create_app(
            keys,
            proxies=_parse_proxies(args.proxies),
            cache_dir=args.cache_dir,
            public_base_url=args.public_base_url,
            max_disk_bytes=max(64, args.max_disk_mb) * 1024 * 1024,
            max_subscriptions=max(1, args.max_subscriptions),
            daily_media_bytes=max(10, args.daily_media_mb) * 1024 * 1024,
            refresh_interval=args.refresh_interval,
        )
        web.run_app(app, host=args.host, port=args.port, access_log=None)
        return 0
    except Exception as exc:
        print(json.dumps({"ok": False, "error": type(exc).__name__}), file=sys.stderr)
        return 1
