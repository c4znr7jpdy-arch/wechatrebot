"""Free multi-source Twitter fetcher (Syndication primary + FxTwitter/VxTwitter fallback)."""
from __future__ import annotations

from dataclasses import dataclass
import html
import json
import re
from typing import Any, Callable
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import aiohttp

from .proxy_pool import ProxyPool

USERNAME_RE = re.compile(r"^[A-Za-z0-9_]{1,15}$")
TWEET_ID_RE = re.compile(r"^\d{1,30}$")
_NEXT_DATA_RE = re.compile(
    r'<script[^>]+id=["\']__NEXT_DATA__["\'][^>]*>(.*?)</script>',
    re.S | re.I,
)
_SYNDICATION_BASE = "https://syndication.twitter.com"
_FXTWITTER_BASE = "https://api.fxtwitter.com"
_VXTWITTER_BASE = "https://api.vxtwitter.com"
_MAX_HTML_BYTES = 4 * 1024 * 1024
_MAX_JSON_BYTES = 2 * 1024 * 1024
TARGET_VIDEO_MAX_BITRATE = 2_200_000
_BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
_FX_UA = "AstrBot-Twitter-Plugin/1.8 (+https://github.com/Ars1027/astrbot_plugin_twitter)"


class UpstreamError(RuntimeError):
    def __init__(self, code: str, message: str, *, status: int = 502) -> None:
        self.code = code
        self.status = status
        super().__init__(message)


@dataclass(frozen=True, slots=True)
class TimelineResult:
    username: str
    tweets: list[dict[str, Any]]
    latest_id: str
    source: str


def normalize_username(value: Any) -> str:
    if not isinstance(value, str):
        raise UpstreamError("invalid_username", "推主用户名格式无效。", status=400)
    cleaned = value.strip().lstrip("@")
    if not USERNAME_RE.fullmatch(cleaned):
        raise UpstreamError("invalid_username", "推主用户名格式无效。", status=400)
    return cleaned


def normalize_tweet_id(value: Any) -> str:
    if not isinstance(value, str):
        raise UpstreamError("invalid_tweet_id", "推文编号格式无效。", status=400)
    cleaned = value.strip()
    if not TWEET_ID_RE.fullmatch(cleaned):
        raise UpstreamError("invalid_tweet_id", "推文编号格式无效。", status=400)
    return cleaned


def _format_duration(seconds_val: Any) -> str:
    try:
        seconds = max(0, int(round(float(seconds_val))))
    except (TypeError, ValueError):
        return ""
    hours, rem = divmod(seconds, 3600)
    minutes, secs = divmod(rem, 60)
    if hours:
        return f"{hours:d}:{minutes:02d}:{secs:02d}"
    return f"{minutes:d}:{secs:02d}"


def _apply_image_large(url: str) -> str:
    value = str(url or "").strip()
    if not value:
        return ""
    try:
        parts = urlsplit(value)
        if not (parts.hostname or "").lower().endswith("twimg.com"):
            return value
        if "/profile_images/" in parts.path:
            return value
        q = parse_qsl(parts.query, keep_blank_values=True)
        updated = False
        new_q: list[tuple[str, str]] = []
        for k, v in q:
            if k == "name":
                v = "large"
                updated = True
            new_q.append((k, v))
        if not updated:
            new_q.append(("name", "large"))
        return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(new_q), parts.fragment))
    except Exception:
        return value


def _select_medium_mp4(variants: list[dict]) -> str:
    mp4s: list[tuple[int, str]] = []
    for item in variants:
        if not isinstance(item, dict):
            continue
        url = str(item.get("url") or "").strip()
        if not url.startswith("https://"):
            continue
        ct = str(item.get("content_type") or item.get("container") or "").lower()
        if "mp4" not in ct and ".mp4" not in url.lower():
            continue
        try:
            bitrate = int(item.get("bitrate") or 0)
        except (TypeError, ValueError):
            bitrate = 0
        mp4s.append((bitrate, url))
    if not mp4s:
        return ""
    within_cap = [item for item in mp4s if 0 < item[0] <= TARGET_VIDEO_MAX_BITRATE]
    if within_cap:
        return max(within_cap, key=lambda x: x[0])[1]
    nonzero = [item for item in mp4s if item[0] > 0]
    if nonzero:
        return min(nonzero, key=lambda x: x[0])[1]
    return mp4s[0][1]


def _clean_syndication_text(tweet: dict) -> str:
    text = html.unescape(str(tweet.get("full_text") or tweet.get("text") or ""))
    entities = tweet.get("entities") or {}
    if isinstance(entities, dict):
        for item in entities.get("urls") or []:
            if isinstance(item, dict) and item.get("url") and item.get("expanded_url"):
                text = text.replace(str(item["url"]), str(item["expanded_url"]))
        for item in entities.get("media") or []:
            if isinstance(item, dict) and item.get("url"):
                text = text.replace(str(item["url"]), "")
    return text.strip()


def _extract_syndication_media(tweet: dict) -> tuple[list[str], list[str], list[dict]]:
    ext = tweet.get("extended_entities") or tweet.get("entities") or {}
    media_list = ext.get("media") if isinstance(ext, dict) else None
    if not isinstance(media_list, list):
        return [], [], []
    images: list[str] = []
    videos: list[str] = []
    previews: list[dict] = []
    for entry in media_list:
        if not isinstance(entry, dict):
            continue
        mtype = str(entry.get("type") or "").lower()
        if mtype == "photo":
            url = _apply_image_large(str(entry.get("media_url_https") or entry.get("media_url") or ""))
            if url and url not in images:
                images.append(url)
        elif mtype in {"video", "animated_gif"}:
            vinfo = entry.get("video_info") or {}
            variants = vinfo.get("variants") if isinstance(vinfo, dict) else []
            vurl = _select_medium_mp4(variants or [])
            if vurl and vurl not in videos:
                videos.append(vurl)
            poster = _apply_image_large(str(entry.get("media_url_https") or entry.get("media_url") or ""))
            dur_ms = vinfo.get("duration_millis") if isinstance(vinfo, dict) else None
            duration = _format_duration(float(dur_ms) / 1000.0) if dur_ms else ""
            if poster and not any(p.get("poster") == poster for p in previews):
                previews.append({"poster": poster, "duration": duration})
    return images, videos, previews


def _adapt_syndication_quote(raw: Any) -> dict | None:
    if not isinstance(raw, dict):
        return None
    qid = str(raw.get("id_str") or raw.get("id") or "").strip()
    if not qid.isdigit():
        return None
    user = raw.get("user") or {}
    if not isinstance(user, dict):
        user = {}
    images, videos, previews = _extract_syndication_media(raw)
    uname = str(user.get("screen_name") or "").lstrip("@")
    return {
        "author": str(user.get("name") or uname),
        "username": uname,
        "avatar": str(user.get("profile_image_url_https") or ""),
        "verified": bool(user.get("verified") or user.get("is_blue_verified")),
        "date": str(raw.get("created_at") or ""),
        "tweet_id": qid,
        "text": _clean_syndication_text(raw),
        "images": images,
        "videos": videos,
        "video_previews": previews,
    }


def adapt_syndication_tweet(raw: dict, fallback_username: str = "") -> dict | None:
    if not isinstance(raw, dict):
        return None
    outer_id = str(raw.get("id_str") or raw.get("id") or "").strip()
    if not outer_id.isdigit():
        return None

    outer_user = raw.get("user") or {}
    if not isinstance(outer_user, dict):
        outer_user = {}
    rt_source = raw.get("retweeted_status")
    retweet = None
    core = raw
    if isinstance(rt_source, dict) and str(rt_source.get("id_str") or rt_source.get("id") or "").isdigit():
        core = rt_source
        rt_uname = str(outer_user.get("screen_name") or fallback_username).lstrip("@")
        retweet = {
            "retweeter_username": rt_uname,
            "retweeter_screen_name": str(outer_user.get("name") or rt_uname),
        }

    user = core.get("user") or {}
    if not isinstance(user, dict):
        user = {}
    username = str(user.get("screen_name") or fallback_username).lstrip("@")
    core_id = str(core.get("id_str") or core.get("id") or outer_id).strip()
    images, videos, previews = _extract_syndication_media(core)

    def _stat(key: str) -> str:
        val = core.get(key)
        return "" if val is None else str(val)

    reply_screen = str(core.get("in_reply_to_screen_name") or "").strip()
    reply_id = str(core.get("in_reply_to_status_id_str") or "").strip()
    replying_to = (
        {"screen_name": reply_screen, "post": reply_id}
        if reply_screen or reply_id
        else None
    )

    return {
        "status": True,
        "cursor_id": outer_id,
        "tweet_id": core_id,
        "username": username,
        "screen_name": str(user.get("name") or username),
        "avatar": str(user.get("profile_image_url_https") or ""),
        "verified": bool(user.get("verified") or user.get("is_blue_verified")),
        "date": str(core.get("created_at") or raw.get("created_at") or ""),
        "stats": {
            "comments": _stat("reply_count"),
            "retweets": _stat("retweet_count"),
            "likes": _stat("favorite_count"),
            "views": "",
        },
        "text": _clean_syndication_text(core),
        "images": images,
        "videos": videos,
        "video_previews": previews,
        "quote": _adapt_syndication_quote(core.get("quoted_status")),
        "retweet": retweet,
        "is_r18": bool(core.get("possibly_sensitive")),
        "url": f"https://x.com/{username}/status/{core_id}" if username and core_id else "",
        "replying_to": replying_to,
        "is_pinned": False,
    }


def parse_syndication_html(raw_html: str, username: str) -> list[dict]:
    match = _NEXT_DATA_RE.search(raw_html or "")
    if not match:
        raise UpstreamError("upstream_parse_error", "Syndication 页面缺少数据节点。")
    try:
        payload = json.loads(match.group(1))
    except ValueError as exc:
        raise UpstreamError("upstream_parse_error", "Syndication 数据解析失败。") from exc
    entries = (
        payload.get("props", {})
        .get("pageProps", {})
        .get("timeline", {})
        .get("entries")
    )
    if not isinstance(entries, list):
        raise UpstreamError("upstream_parse_error", "Syndication 时间线结构无效。")

    parsed: list[dict] = []
    seen: set[str] = set()
    for entry in entries:
        if not isinstance(entry, dict) or entry.get("type") != "tweet":
            continue
        tweet_obj = (entry.get("content") or {}).get("tweet")
        adapted = adapt_syndication_tweet(tweet_obj, fallback_username=username)
        if adapted is None or adapted["cursor_id"] in seen:
            continue
        seen.add(adapted["cursor_id"])
        parsed.append(adapted)

    # First item is often a pinned tweet with an older snowflake ID.
    if len(parsed) >= 2 and int(parsed[0]["cursor_id"]) < int(parsed[1]["cursor_id"]):
        parsed[0]["is_pinned"] = True

    parsed.sort(key=lambda item: int(item["cursor_id"]))
    return parsed


def adapt_fxtwitter_status(status: dict, fallback_username: str = "", fallback_id: str = "") -> dict | None:
    if not isinstance(status, dict):
        return None
    author = status.get("author") or {}
    if not isinstance(author, dict):
        author = {}
    username = str(author.get("screen_name") or fallback_username).lstrip("@")
    tweet_id = str(status.get("id") or fallback_id).strip()
    if not tweet_id.isdigit():
        return None

    media = status.get("media") or {}
    images: list[str] = []
    videos: list[str] = []
    previews: list[dict] = []
    if isinstance(media, dict) and not media.get("broadcast"):
        all_entries = media.get("all") or []
        photos = media.get("photos") or [x for x in all_entries if isinstance(x, dict) and x.get("type") == "photo"]
        vids = media.get("videos") or [x for x in all_entries if isinstance(x, dict) and x.get("type") in {"video", "gif"}]
        for photo in photos:
            if isinstance(photo, dict):
                url = _apply_image_large(str(photo.get("url") or ""))
                if url and url not in images:
                    images.append(url)
        for vid in vids:
            if isinstance(vid, dict):
                variants = list(vid.get("formats") or [])
                if vid.get("url"):
                    variants.append({"container": "mp4", "url": vid["url"], "bitrate": 0})
                vurl = _select_medium_mp4(variants)
                if vurl and vurl not in videos:
                    videos.append(vurl)
                poster = _apply_image_large(str(vid.get("thumbnail_url") or ""))
                if poster and not any(p.get("poster") == poster for p in previews):
                    previews.append({"poster": poster, "duration": _format_duration(vid.get("duration"))})

    reposted_by = status.get("reposted_by") or {}
    retweet = None
    if isinstance(reposted_by, dict) and (reposted_by.get("screen_name") or reposted_by.get("name")):
        rt_u = str(reposted_by.get("screen_name") or "").lstrip("@")
        retweet = {
            "retweeter_username": rt_u,
            "retweeter_screen_name": str(reposted_by.get("name") or rt_u),
        }

    quote_raw = status.get("quote")
    quote = None
    if isinstance(quote_raw, dict):
        q_adapted = adapt_fxtwitter_status(quote_raw)
        if q_adapted is not None:
            quote = {
                "author": q_adapted["screen_name"],
                "username": q_adapted["username"],
                "avatar": q_adapted["avatar"],
                "verified": q_adapted["verified"],
                "date": q_adapted["date"],
                "tweet_id": q_adapted["tweet_id"],
                "text": q_adapted["text"],
                "images": q_adapted["images"],
                "videos": q_adapted["videos"],
                "video_previews": q_adapted["video_previews"],
            }

    verification = author.get("verification") or {}
    verified = bool(verification.get("verified")) if isinstance(verification, dict) else bool(author.get("verified"))

    def _stat(k: str) -> str:
        val = status.get(k)
        return "" if val is None else str(val)

    return {
        "status": True,
        "cursor_id": tweet_id,
        "tweet_id": tweet_id,
        "username": username,
        "screen_name": str(author.get("name") or username),
        "avatar": str(author.get("avatar_url") or ""),
        "verified": verified,
        "date": str(status.get("created_at") or ""),
        "stats": {
            "comments": _stat("replies"),
            "retweets": _stat("reposts"),
            "likes": _stat("likes"),
            "views": _stat("views"),
        },
        "text": str(status.get("text") or ""),
        "images": images,
        "videos": videos,
        "video_previews": previews,
        "quote": quote,
        "retweet": retweet,
        "is_r18": bool(status.get("possibly_sensitive")),
        "url": str(status.get("url") or (f"https://x.com/{username}/status/{tweet_id}" if username else "")),
        "replying_to": status.get("replying_to") if isinstance(status.get("replying_to"), dict) else None,
        "is_pinned": False,
    }


def adapt_vxtwitter_status(data: dict, fallback_id: str = "") -> dict | None:
    if not isinstance(data, dict):
        return None
    tweet_id = str(data.get("tweetID") or fallback_id).strip()
    if not tweet_id.isdigit():
        return None
    username = str(data.get("user_screen_name") or "").lstrip("@")
    images: list[str] = []
    videos: list[str] = []
    previews: list[dict] = []
    for item in data.get("media_extended") or []:
        if not isinstance(item, dict):
            continue
        mtype = str(item.get("type") or "").lower()
        url = str(item.get("url") or "").strip()
        if mtype == "image" and url:
            images.append(_apply_image_large(url))
        elif mtype in {"video", "gif"} and url:
            videos.append(url)
            poster = _apply_image_large(str(item.get("thumbnail_url") or ""))
            if poster:
                previews.append({"poster": poster, "duration": _format_duration(item.get("duration_millis", 0) / 1000.0 if item.get("duration_millis") else "")})

    return {
        "status": True,
        "cursor_id": tweet_id,
        "tweet_id": tweet_id,
        "username": username,
        "screen_name": str(data.get("user_name") or username),
        "avatar": str(data.get("user_profile_image_url") or ""),
        "verified": False,
        "date": str(data.get("date") or ""),
        "stats": {
            "comments": str(data.get("replies") or ""),
            "retweets": str(data.get("retweets") or ""),
            "likes": str(data.get("likes") or ""),
            "views": "",
        },
        "text": str(data.get("text") or ""),
        "images": images,
        "videos": videos,
        "video_previews": previews,
        "quote": None,
        "retweet": None,
        "is_r18": bool(data.get("possibly_sensitive")),
        "url": str(data.get("tweetURL") or (f"https://x.com/{username}/status/{tweet_id}" if username else "")),
        "replying_to": None,
        "is_pinned": False,
    }


async def _read_bounded(resp: aiohttp.ClientResponse, limit: int) -> bytes:
    buf = bytearray()
    async for chunk in resp.content.iter_chunked(65536):
        if len(buf) + len(chunk) > limit:
            raise UpstreamError("upstream_too_large", "上游响应超过大小上限。")
        buf.extend(chunk)
    return bytes(buf)


class TwitterUpstream:
    """Coordinates free upstream providers across the mihomo proxy pool."""

    def __init__(
        self,
        proxy_pool: ProxyPool,
        session_getter: Callable[[], aiohttp.ClientSession],
        *,
        syndication_base: str = _SYNDICATION_BASE,
        fxtwitter_base: str = _FXTWITTER_BASE,
        vxtwitter_base: str = _VXTWITTER_BASE,
        timeout_seconds: float = 12.0,
    ) -> None:
        self.proxy_pool = proxy_pool
        self._session_getter = session_getter
        self.syndication_base = syndication_base.rstrip("/")
        self.fxtwitter_base = fxtwitter_base.rstrip("/")
        self.vxtwitter_base = vxtwitter_base.rstrip("/")
        self.timeout_seconds = max(2.0, float(timeout_seconds))
        self.upstream_requests = 0

    async def _fetch_text(
        self,
        url: str,
        *,
        purpose: str,
        ua: str,
        max_bytes: int,
        attempts: int = 2,
    ) -> tuple[int, str]:
        session = self._session_getter()
        tried: set[str] = set()
        last_status = 0
        for _ in range(min(attempts, max(1, self.proxy_pool.size))):
            exit_node = self.proxy_pool.pick(purpose=purpose, exclude=tried)
            if exit_node is None:
                break
            tried.add(exit_node.url)
            self.upstream_requests += 1
            try:
                async with session.get(
                    url,
                    proxy=exit_node.url or None,
                    allow_redirects=True,
                    max_redirects=3,
                    headers={"User-Agent": ua, "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8"},
                    timeout=aiohttp.ClientTimeout(total=self.timeout_seconds, sock_connect=6, sock_read=self.timeout_seconds),
                ) as resp:
                    last_status = resp.status
                    if resp.status == 429:
                        self.proxy_pool.mark_rate_limited(exit_node, purpose=purpose)
                        continue
                    if resp.status >= 500:
                        # Upstream 5xx is not a broken proxy exit; try another exit/provider
                        # without cooling down healthy exits for unrelated upstream hosts.
                        continue
                    raw = await _read_bounded(resp, max_bytes)
                    self.proxy_pool.mark_success(exit_node)
                    return resp.status, raw.decode("utf-8", errors="replace")
            except UpstreamError:
                raise
            except (aiohttp.ClientError, TimeoutError, OSError):
                self.proxy_pool.mark_error(exit_node, purpose=purpose)
        if last_status == 429:
            raise UpstreamError("upstream_rate_limited", "上游触发限流，请稍后重试。", status=503)
        raise UpstreamError("upstream_unavailable", "上游数据源暂时不可用。", status=503)

    async def fetch_timeline(self, username: str) -> TimelineResult:
        username = normalize_username(username)
        # 1) Primary: Twitter Syndication across multi-exit mihomo pool.
        syndication_error: UpstreamError | None = None
        try:
            status, body = await self._fetch_text(
                f"{self.syndication_base}/srv/timeline-profile/screen-name/{username}",
                purpose="syndication",
                ua=_BROWSER_UA,
                max_bytes=_MAX_HTML_BYTES,
                attempts=2,
            )
            if status == 404:
                raise UpstreamError("not_found", "未找到该推主账号。", status=404)
            if status == 200:
                tweets = parse_syndication_html(body, username)
                if tweets:
                    latest_id = str(max(int(item["cursor_id"]) for item in tweets))
                    return TimelineResult(username=username, tweets=tweets, latest_id=latest_id, source="syndication")
        except UpstreamError as exc:
            if exc.code == "not_found":
                raise
            syndication_error = exc

        # 2) Fallback: FxTwitter v2 timeline (useful when syndication is rate-limited or empty for sensitive accounts).
        try:
            status, body = await self._fetch_text(
                f"{self.fxtwitter_base}/2/profile/{username}/statuses?count=10",
                purpose="general",
                ua=_FX_UA,
                max_bytes=_MAX_JSON_BYTES,
                attempts=1,
            )
            if status == 404:
                raise UpstreamError("not_found", "未找到该推主账号。", status=404)
            if status == 200:
                data = json.loads(body)
                if isinstance(data, dict) and int(data.get("code") or 0) == 200:
                    results = data.get("results") or []
                    tweets = []
                    for row in results:
                        adapted = adapt_fxtwitter_status(row, fallback_username=username)
                        if adapted is not None:
                            tweets.append(adapted)
                    tweets.sort(key=lambda item: int(item["cursor_id"]))
                    latest_id = str(max((int(item["cursor_id"]) for item in tweets), default=0)) if tweets else ""
                    return TimelineResult(username=username, tweets=tweets, latest_id=latest_id, source="fxtwitter")
        except UpstreamError as exc:
            if exc.code == "not_found":
                raise
        except (ValueError, TypeError):
            pass

        if syndication_error is not None:
            raise syndication_error
        return TimelineResult(username=username, tweets=[], latest_id="", source="syndication")

    async def fetch_profile(self, username: str) -> dict[str, Any]:
        username = normalize_username(username)
        status, body = await self._fetch_text(
            f"{self.fxtwitter_base}/{username}",
            purpose="general",
            ua=_FX_UA,
            max_bytes=_MAX_JSON_BYTES,
            attempts=2,
        )
        if status == 404:
            raise UpstreamError("not_found", "未找到该推主账号。", status=404)
        if status != 200:
            raise UpstreamError("upstream_unavailable", "暂时无法查询该推主资料。", status=503)
        try:
            data = json.loads(body)
        except ValueError as exc:
            raise UpstreamError("upstream_parse_error", "推主资料解析失败。") from exc
        if not isinstance(data, dict) or int(data.get("code") or 0) != 200 or not isinstance(data.get("user"), dict):
            raise UpstreamError("not_found", "未找到该推主账号。", status=404)
        user = data["user"]
        screen = str(user.get("screen_name") or username).lstrip("@")
        return {
            "status": True,
            "username": screen,
            "user_name": screen,
            "screen_name": str(user.get("name") or screen),
            "bio": str(user.get("description") or ""),
            "avatar": str(user.get("avatar_url") or ""),
            "latest_tweet_id": "",
        }

    async def fetch_status(self, tweet_id: str, username: str = "") -> dict[str, Any]:
        tweet_id = normalize_tweet_id(tweet_id)
        safe_user = ""
        if username:
            try:
                safe_user = normalize_username(username)
            except UpstreamError:
                safe_user = ""

        # 1) Primary: FxTwitter v1 (fast ~0.3s when username given) or v2.
        fx_url = (
            f"{self.fxtwitter_base}/{safe_user}/status/{tweet_id}"
            if safe_user
            else f"{self.fxtwitter_base}/2/status/{tweet_id}"
        )
        try:
            status, body = await self._fetch_text(
                fx_url,
                purpose="general",
                ua=_FX_UA,
                max_bytes=_MAX_JSON_BYTES,
                attempts=2,
            )
            if status == 404:
                raise UpstreamError("not_found", "未找到该推文。", status=404)
            if status == 200:
                data = json.loads(body)
                if isinstance(data, dict):
                    raw_status = data.get("status") or data.get("tweet")
                    adapted = adapt_fxtwitter_status(raw_status, fallback_username=safe_user, fallback_id=tweet_id)
                    if adapted is not None:
                        return adapted
        except UpstreamError as exc:
            if exc.code == "not_found":
                raise
        except (ValueError, TypeError):
            pass

        # 2) Fallback: VxTwitter (~0.4s)
        vx_path = f"{safe_user}/status/{tweet_id}" if safe_user else f"i/status/{tweet_id}"
        status, body = await self._fetch_text(
            f"{self.vxtwitter_base}/{vx_path}",
            purpose="general",
            ua=_FX_UA,
            max_bytes=_MAX_JSON_BYTES,
            attempts=1,
        )
        if status == 404:
            raise UpstreamError("not_found", "未找到该推文。", status=404)
        if status == 200:
            try:
                adapted = adapt_vxtwitter_status(json.loads(body), fallback_id=tweet_id)
                if adapted is not None:
                    return adapted
            except (ValueError, TypeError):
                pass
        raise UpstreamError("upstream_unavailable", "暂时无法获取该推文详情。", status=503)

    async def check_health(self) -> bool:
        try:
            profile = await self.fetch_profile("NASA")
            return bool(profile.get("status"))
        except UpstreamError:
            return False
