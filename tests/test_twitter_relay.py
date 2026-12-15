"""End-to-end tests for services.twitter_relay and the client managed provider."""
from __future__ import annotations

import asyncio
import base64
import hashlib
import importlib.util
import json
from pathlib import Path
import secrets
import sys
import types

from aiohttp import web
from aiohttp.test_utils import TestServer
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
import pytest
import pytest_asyncio

from services.twitter_relay.app import MEDIA_KEY, create_app
from services.twitter_relay.media import MediaStore, is_allowed_media_url
from services.twitter_relay.proxy_pool import ProxyPool
from services.twitter_relay.upstream import (
    TwitterUpstream,
    parse_syndication_html,
)
from wechatrebot_manager.licensing.protocol import (
    TWITTER_RELAY_ACTION,
    LicenseError,
    canonical,
    encode,
    fingerprint,
    issue_lease,
    public_key,
    sign_request,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
PLUGIN_ROOT = REPO_ROOT / "runtime" / "astrbot_plugin_twitter"


class _Clock:
    def __init__(self, now: float = 1_765_700_000.0) -> None:
        self.wall = now
        self.mono = 10_000.0

    def time(self) -> float:
        return self.wall

    def monotonic(self) -> float:
        return self.mono

    def advance(self, seconds: float) -> None:
        self.wall += seconds
        self.mono += seconds


def _make_lease(
    server_key: Ed25519PrivateKey,
    key_id: str,
    device_key: Ed25519PrivateKey,
    *,
    now: int,
    plan: str = "month",
    status: str = "active",
    account: str = "wxid_paid_user",
    license_id: str = "lic_paid_001",
    valid_offset: int = 30 * 86400,
    lease_offset: int = 86400,
) -> dict:
    dev = fingerprint(public_key(device_key))
    payload = {
        "schema_version": 1,
        "audience": "wechatrebot",
        "license_id": license_id,
        "device": dev,
        "account": account,
        "plan": plan,
        "status": status,
        "issued_at": now,
        "lease_until": now + lease_offset,
        "valid_until": now + valid_offset,
        "revision": 2,
        "request_nonce": secrets.token_hex(16),
    }
    return issue_lease(server_key, key_id, payload)


def _auth_header(
    lease: dict,
    device_key: Ed25519PrivateKey,
    method: str,
    path: str,
    raw: bytes,
    now: int,
    *,
    nonce: str | None = None,
) -> str:
    proof = sign_request(
        device_key,
        TWITTER_RELAY_ACTION,
        {
            "method": method.upper(),
            "path": path,
            "sha256": hashlib.sha256(raw).hexdigest(),
        },
        now,
        nonce or secrets.token_hex(16),
    )
    return "Bearer " + encode(canonical({"lease": lease, "proof": proof}))


def _syndication_html(entries: list[dict]) -> str:
    blob = json.dumps({
        "props": {"pageProps": {"timeline": {"entries": entries}}},
    })
    return f'<!doctype html><html><body><script id="__NEXT_DATA__" type="application/json">{blob}</script></body></html>'


def test_parse_syndication_html_handles_pinned_retweet_quote_and_medium_video():
    entries = [
        {
            "type": "tweet",
            "content": {
                "tweet": {
                    "id_str": "100",
                    "full_text": "Old pinned post",
                    "created_at": "Mon Dec 07 20:00:00 +0000 2026",
                    "user": {"screen_name": "NASA", "name": "NASA", "profile_image_url_https": "https://pbs.twimg.com/a.jpg", "verified": True},
                }
            },
        },
        {
            "type": "tweet",
            "content": {
                "tweet": {
                    "id_str": "300",
                    "full_text": "RT @orig: launch video https://t.co/media",
                    "created_at": "Mon Dec 14 07:30:00 +0000 2026",
                    "user": {"screen_name": "NASA", "name": "NASA"},
                    "retweeted_status": {
                        "id_str": "250",
                        "full_text": "Launch video! https://t.co/media",
                        "created_at": "Mon Dec 14 07:00:00 +0000 2026",
                        "user": {"screen_name": "orig", "name": "Original", "profile_image_url_https": "https://pbs.twimg.com/orig.jpg", "is_blue_verified": True},
                        "entities": {"media": [{"url": "https://t.co/media"}]},
                        "extended_entities": {
                            "media": [
                                {
                                    "type": "photo",
                                    "media_url_https": "https://pbs.twimg.com/media/pic1.jpg",
                                },
                                {
                                    "type": "video",
                                    "media_url_https": "https://pbs.twimg.com/thumb/vid1.jpg",
                                    "video_info": {
                                        "duration_millis": 12000,
                                        "variants": [
                                            {"content_type": "application/x-mpegURL", "url": "https://video.twimg.com/v.m3u8"},
                                            {"content_type": "video/mp4", "bitrate": 432000, "url": "https://video.twimg.com/low.mp4"},
                                            {"content_type": "video/mp4", "bitrate": 2176000, "url": "https://video.twimg.com/mid.mp4"},
                                            {"content_type": "video/mp4", "bitrate": 8500000, "url": "https://video.twimg.com/uhd.mp4"},
                                        ],
                                    },
                                },
                            ]
                        },
                    },
                }
            },
        },
        {
            "type": "tweet",
            "content": {
                "tweet": {
                    "id_str": "200",
                    "full_text": "Normal post https://t.co/link",
                    "created_at": "Sun Dec 13 10:00:00 +0000 2026",
                    "user": {"screen_name": "NASA", "name": "NASA"},
                    "entities": {"urls": [{"url": "https://t.co/link", "expanded_url": "https://nasa.gov"}]},
                }
            },
        },
    ]
    parsed = parse_syndication_html(_syndication_html(entries), "NASA")
    assert [t["cursor_id"] for t in parsed] == ["100", "200", "300"]
    assert parsed[0]["is_pinned"] is True
    assert parsed[1]["text"] == "Normal post https://nasa.gov"
    rt = parsed[2]
    assert rt["cursor_id"] == "300"
    assert rt["tweet_id"] == "250"
    assert rt["retweet"] == {"retweeter_username": "NASA", "retweeter_screen_name": "NASA"}
    assert rt["images"] == ["https://pbs.twimg.com/media/pic1.jpg?name=large"]
    # Picks medium-bitrate MP4 (<= 2.2 Mbps), skipping 8.5 Mbps UHD!
    assert rt["videos"] == ["https://video.twimg.com/mid.mp4"]
    assert rt["video_previews"] == [{"poster": "https://pbs.twimg.com/thumb/vid1.jpg?name=large", "duration": "0:12"}]


def test_proxy_pool_lru_rotation_and_rate_limit_cooldown():
    clock = _Clock()
    pool = ProxyPool(
        ["http://172.19.0.1:17893", "http://172.19.0.1:17894", "http://172.19.0.1:17895"],
        monotonic=clock.monotonic,
        syndication_spacing_seconds=15.0,
        rate_limit_cooldown_seconds=180.0,
    )
    e1 = pool.pick(purpose="syndication")
    e2 = pool.pick(purpose="syndication")
    e3 = pool.pick(purpose="syndication")
    assert {e1.url, e2.url, e3.url} == {
        "http://172.19.0.1:17893",
        "http://172.19.0.1:17894",
        "http://172.19.0.1:17895",
    }
    # All three are on soft 15s spacing now
    assert pool.pick(purpose="syndication") is None
    pool.mark_rate_limited(e1, purpose="syndication")
    clock.advance(20.0)
    # e2 and e3 recovered after 15s spacing; e1 is still on 180s cooldown
    next_exit = pool.pick(purpose="syndication")
    assert next_exit is not None and next_exit.url != e1.url
    assert pool.ready_count(purpose="syndication") == 1


def test_media_allowlist_blocks_ssrf():
    assert is_allowed_media_url("https://pbs.twimg.com/media/abc.jpg?name=large")
    assert is_allowed_media_url("https://video.twimg.com/ext_tw_video/1/v.mp4")
    assert not is_allowed_media_url("http://pbs.twimg.com/media/abc.jpg")
    assert not is_allowed_media_url("https://127.0.0.1/secret")
    assert not is_allowed_media_url("https://evil.example/pbs.twimg.com/a.jpg")
    assert not is_allowed_media_url("https://user:pass@pbs.twimg.com/a.jpg")


@pytest_asyncio.fixture
async def relay_env(tmp_path):
    clock = _Clock()
    server_key = Ed25519PrivateKey.generate()
    key_id = fingerprint(public_key(server_key))[:16]
    pub_keys = {key_id: public_key(server_key)}
    paid_device = Ed25519PrivateKey.generate()
    paid_device_2 = Ed25519PrivateKey.generate()
    trial_device = Ed25519PrivateKey.generate()

    counters = {"syndication": 0, "fx_timeline": 0, "fx_profile": 0, "fx_status": 0, "vx_status": 0, "media": 0}
    import time as _real_time
    base_snowflake = max(1, int(_real_time.time() * 1000) - 1288834974657) << 22
    since_id_prev = str(base_snowflake + (10_000 << 22))
    tweet_id_new = str(base_snowflake + (60_000 << 22))
    mode = {"syndication_status": 200, "fx_status_code": 200, "media_bytes": b"\xff\xd8\xff\xe0" + b"A" * 1024, "media_ct": "image/jpeg"}

    async def fake_syndication(request):
        counters["syndication"] += 1
        user = request.match_info["username"]
        if mode["syndication_status"] != 200:
            return web.Response(status=mode["syndication_status"], text="limited")
        if user.lower() == "ghost":
            return web.Response(status=404, text="not found")
        html_doc = _syndication_html([
            {
                "type": "tweet",
                "content": {
                    "tweet": {
                        "id_str": tweet_id_new,
                        "full_text": f"Hello from {user}!",
                        "created_at": "Mon Dec 14 08:00:00 +0000 2026",
                        "user": {"screen_name": user, "name": f"{user} Official", "profile_image_url_https": "https://pbs.twimg.com/avatar1.jpg", "verified": True},
                        "extended_entities": {
                            "media": [
                                {"type": "photo", "media_url_https": "https://pbs.twimg.com/media/img1.jpg"},
                                {
                                    "type": "video",
                                    "media_url_https": "https://pbs.twimg.com/media/poster1.jpg",
                                    "video_info": {
                                        "duration_millis": 15000,
                                        "variants": [
                                            {"content_type": "video/mp4", "bitrate": 1500000, "url": "https://video.twimg.com/vid1.mp4"},
                                        ],
                                    },
                                },
                            ]
                        },
                    }
                },
            }
        ])
        return web.Response(text=html_doc, content_type="text/html")

    async def fake_fx_profile(request):
        counters["fx_profile"] += 1
        user = request.match_info["username"]
        if user.lower() == "ghost":
            return web.json_response({"code": 404}, status=404)
        return web.json_response({
            "code": 200,
            "user": {"screen_name": user, "name": f"{user} Official", "description": "Space agency", "avatar_url": "https://pbs.twimg.com/avatar1.jpg"},
        })

    async def fake_fx_timeline(request):
        counters["fx_timeline"] += 1
        user = request.match_info["username"]
        return web.json_response({
            "code": 200,
            "results": [{
                "type": "status",
                "id": "2002",
                "text": f"Fallback tweet for {user}",
                "created_at": "Mon Dec 14 08:05:00 +0000 2026",
                "author": {"screen_name": user, "name": user, "avatar_url": "https://pbs.twimg.com/avatar1.jpg"},
                "media": {},
            }],
        })

    async def fake_fx_status(request):
        counters["fx_status"] += 1
        if mode["fx_status_code"] != 200:
            return web.Response(status=mode["fx_status_code"])
        tid = request.match_info["tweet_id"]
        return web.json_response({
            "code": 200,
            "status": {
                "type": "status",
                "id": tid,
                "text": f"Single status {tid}",
                "created_at": "Mon Dec 14 08:10:00 +0000 2026",
                "author": {"screen_name": "NASA", "name": "NASA", "avatar_url": "https://pbs.twimg.com/avatar1.jpg"},
                "media": {"photos": [{"url": "https://pbs.twimg.com/media/img1.jpg"}]},
            },
        })

    async def fake_vx_status(request):
        counters["vx_status"] += 1
        tid = request.match_info["tweet_id"]
        return web.json_response({
            "tweetID": tid,
            "text": f"Vx fallback {tid}",
            "user_screen_name": "NASA",
            "user_name": "NASA",
            "date": "Mon Dec 14 08:10:00 +0000 2026",
            "media_extended": [],
        })

    upstream_app = web.Application()
    upstream_app.router.add_get("/srv/timeline-profile/screen-name/{username}", fake_syndication)
    upstream_app.router.add_get("/2/profile/{username}/statuses", fake_fx_timeline)
    upstream_app.router.add_get("/2/status/{tweet_id}", fake_fx_status)
    upstream_app.router.add_get("/{username}/status/{tweet_id}", fake_fx_status)
    upstream_app.router.add_get("/vx/{username}/status/{tweet_id}", fake_vx_status)
    upstream_app.router.add_get("/{username}", fake_fx_profile)

    async with TestServer(upstream_app) as up_srv:
        up_base = str(up_srv.make_url("")).rstrip("/")
        app = create_app(
            pub_keys,
            proxies=(),
            cache_dir=tmp_path / "media_cache",
            public_base_url="",
            daily_media_bytes=2500,
            clock=clock.time,
            monotonic=clock.monotonic,
            enable_background=False,
            upstream_factory=lambda pool, getter: TwitterUpstream(
                pool,
                getter,
                syndication_base=up_base,
                fxtwitter_base=up_base,
                vxtwitter_base=f"{up_base}/vx",
            ),
        )
        # Patch media download to serve controlled test bytes without leaving localhost.
        media_store: MediaStore = app[MEDIA_KEY]

        async def fake_download(entry):
            counters["media"] += 1
            limit = media_store.max_bytes[entry.kind]
            data = mode["media_bytes"]
            if len(data) > limit:
                from services.twitter_relay.media import MediaError
                raise MediaError("media_too_large", "too large", 413)
            bin_path = media_store._bin_path(entry.media_id)
            meta_path = media_store._meta_path(entry.media_id)
            bin_path.write_bytes(data)
            meta_path.write_text(json.dumps({
                "kind": entry.kind,
                "content_type": mode["media_ct"],
                "size": len(data),
                "cached_at": clock.time(),
            }), encoding="utf-8")
            from services.twitter_relay.media import CachedMediaFile
            return CachedMediaFile(path=bin_path, content_type=mode["media_ct"], size=len(data))

        media_store._download_and_cache = fake_download

        async with TestServer(app) as srv:
            base_url = str(srv.make_url("")).rstrip("/")
            media_store.public_base_url = base_url
            yield types.SimpleNamespace(
                app=app,
                server=srv,
                base_url=base_url,
                clock=clock,
                server_key=server_key,
                key_id=key_id,
                paid_device=paid_device,
                paid_device_2=paid_device_2,
                trial_device=trial_device,
                counters=counters,
                mode=mode,
                tweet_id_new=tweet_id_new,
                since_id_prev=since_id_prev,
            )


@pytest.mark.asyncio
async def test_relay_rejects_trial_expired_revoked_tampered_and_replayed(relay_env):
    import httpx

    env = relay_env
    now = int(env.clock.time())
    body = canonical({"items": [{"username": "NASA", "since_id": "1000"}], "max_per_user": 5})

    async with httpx.AsyncClient(trust_env=False) as http:
        # 1) Trial lease is strictly rejected with 403 paid_plan_required
        trial_lease = _make_lease(env.server_key, env.key_id, env.trial_device, now=now, plan="trial", license_id="lic_trial")
        r = await http.post(
            f"{env.base_url}/v1/twitter/sync",
            content=body,
            headers={
                "Content-Type": "application/json",
                "Authorization": _auth_header(trial_lease, env.trial_device, "POST", "/v1/twitter/sync", body, now),
            },
        )
        assert r.status_code == 403
        assert r.json()["error"]["code"] == "paid_plan_required"

        # 2) Revoked paid lease rejected
        revoked = _make_lease(env.server_key, env.key_id, env.paid_device, now=now, plan="year", status="revoked")
        r = await http.post(
            f"{env.base_url}/v1/twitter/sync",
            content=body,
            headers={
                "Content-Type": "application/json",
                "Authorization": _auth_header(revoked, env.paid_device, "POST", "/v1/twitter/sync", body, now),
            },
        )
        assert r.status_code == 403
        assert r.json()["error"]["code"] == "license_revoked"

        # 3) Expired lease_until rejected
        expired_lease = _make_lease(env.server_key, env.key_id, env.paid_device, now=now - 1000, lease_offset=500, valid_offset=86400)
        r = await http.post(
            f"{env.base_url}/v1/twitter/sync",
            content=body,
            headers={
                "Content-Type": "application/json",
                "Authorization": _auth_header(expired_lease, env.paid_device, "POST", "/v1/twitter/sync", body, now),
            },
        )
        assert r.status_code == 403
        assert r.json()["error"]["code"] == "lease_expired"

        # 4) Wrong device signing someone else's lease rejected with 401
        paid_lease = _make_lease(env.server_key, env.key_id, env.paid_device, now=now, plan="month")
        r = await http.post(
            f"{env.base_url}/v1/twitter/sync",
            content=body,
            headers={
                "Content-Type": "application/json",
                "Authorization": _auth_header(paid_lease, env.paid_device_2, "POST", "/v1/twitter/sync", body, now),
            },
        )
        assert r.status_code == 401

        # 5) Tampered body rejected
        good_hdr = _auth_header(paid_lease, env.paid_device, "POST", "/v1/twitter/sync", body, now, nonce="a" * 32)
        tampered = canonical({"items": [{"username": "OpenAI", "since_id": "1000"}], "max_per_user": 5})
        r = await http.post(
            f"{env.base_url}/v1/twitter/sync",
            content=tampered,
            headers={"Content-Type": "application/json", "Authorization": good_hdr},
        )
        assert r.status_code == 401

        # 6) Valid request succeeds once; exact replay fails with 401 request_replayed
        r1 = await http.post(
            f"{env.base_url}/v1/twitter/sync",
            content=body,
            headers={"Content-Type": "application/json", "Authorization": good_hdr},
        )
        assert r1.status_code == 200 and r1.json()["ok"] is True
        r2 = await http.post(
            f"{env.base_url}/v1/twitter/sync",
            content=body,
            headers={"Content-Type": "application/json", "Authorization": good_hdr},
        )
        assert r2.status_code == 401
        assert r2.json()["error"]["code"] == "request_replayed"


@pytest.mark.asyncio
async def test_relay_deduplicates_across_licenses_enforces_limits_and_media_quota(relay_env):
    import httpx

    env = relay_env
    now = int(env.clock.time())
    lease1 = _make_lease(env.server_key, env.key_id, env.paid_device, now=now, plan="month", license_id="lic_1")
    lease2 = _make_lease(env.server_key, env.key_id, env.paid_device_2, now=now, plan="year", license_id="lic_2")
    body = canonical({"items": [{"username": "NASA", "since_id": "1000"}], "max_per_user": 5})

    async with httpx.AsyncClient(trust_env=False) as http:
        # Two different paid licenses both sync NASA -> upstream syndication called ONLY ONCE!
        r1 = await http.post(
            f"{env.base_url}/v1/twitter/sync",
            content=body,
            headers={"Content-Type": "application/json", "Authorization": _auth_header(lease1, env.paid_device, "POST", "/v1/twitter/sync", body, now)},
        )
        r2 = await http.post(
            f"{env.base_url}/v1/twitter/sync",
            content=body,
            headers={"Content-Type": "application/json", "Authorization": _auth_header(lease2, env.paid_device_2, "POST", "/v1/twitter/sync", body, now)},
        )
        assert r1.status_code == 200 and r2.status_code == 200
        assert env.counters["syndication"] == 1
        tweets = r1.json()["data"]["results"]["NASA"]["tweets"]
        assert len(tweets) == 1
        img_url = tweets[0]["images"][0]
        assert img_url.startswith(f"{env.base_url}/v1/twitter/media/")

        # Over 50 subscriptions rejected cleanly
        too_many = canonical({"items": [{"username": f"user{i}", "since_id": ""} for i in range(51)], "max_per_user": 5})
        r_limit = await http.post(
            f"{env.base_url}/v1/twitter/sync",
            content=too_many,
            headers={"Content-Type": "application/json", "Authorization": _auth_header(lease1, env.paid_device, "POST", "/v1/twitter/sync", too_many, now)},
        )
        assert r_limit.status_code == 400
        assert r_limit.json()["error"]["code"] == "subscription_limit_exceeded"

        # Media download: 1st hit fetches upstream, 2nd hit serves from disk cache, 3rd hits daily 2500B test quota!
        media_path = img_url[len(env.base_url):]
        m1 = await http.get(img_url, headers={"Authorization": _auth_header(lease1, env.paid_device, "GET", media_path, b"", now)})
        assert m1.status_code == 200 and len(m1.content) == 1028
        m2 = await http.get(img_url, headers={"Authorization": _auth_header(lease1, env.paid_device, "GET", media_path, b"", now)})
        assert m2.status_code == 200 and env.counters["media"] == 1
        m3 = await http.get(img_url, headers={"Authorization": _auth_header(lease1, env.paid_device, "GET", media_path, b"", now)})
        assert m3.status_code == 429 and m3.json()["error"]["code"] == "media_quota_exceeded"

        # Unknown media ID returns 404
        unknown_path = "/v1/twitter/media/" + "0" * 24
        m404 = await http.get(
            env.base_url + unknown_path,
            headers={"Authorization": _auth_header(lease2, env.paid_device_2, "GET", unknown_path, b"", now)},
        )
        assert m404.status_code == 404


@pytest.mark.asyncio
async def test_relay_fallbacks_when_syndication_429_and_fx_status_500(relay_env):
    import httpx

    env = relay_env
    now = int(env.clock.time())
    lease = _make_lease(env.server_key, env.key_id, env.paid_device, now=now, plan="year")

    # Force Syndication 429 -> falls back to FxTwitter timeline cleanly
    env.mode["syndication_status"] = 429
    body = canonical({"items": [{"username": "OpenAI", "since_id": "1000"}], "max_per_user": 5})
    async with httpx.AsyncClient(trust_env=False) as http:
        r = await http.post(
            f"{env.base_url}/v1/twitter/sync",
            content=body,
            headers={"Content-Type": "application/json", "Authorization": _auth_header(lease, env.paid_device, "POST", "/v1/twitter/sync", body, now)},
        )
        assert r.status_code == 200
        assert r.json()["data"]["results"]["OpenAI"]["tweets"][0]["text"] == "Fallback tweet for OpenAI"
        assert env.counters["fx_timeline"] == 1

        # Force FxTwitter single status 500 -> falls back to VxTwitter cleanly
        env.mode["fx_status_code"] = 500
        st_path = "/v1/twitter/status/99999?username=NASA"
        r_st = await http.get(
            env.base_url + st_path,
            headers={"Authorization": _auth_header(lease, env.paid_device, "GET", st_path, b"", now)},
        )
        assert r_st.status_code == 200
        assert r_st.json()["data"]["text"] == "Vx fallback 99999"
        assert env.counters["vx_status"] == 1


@pytest.mark.asyncio
async def test_client_managed_provider_end_to_end_and_per_group_dedup(relay_env):
    env = relay_env
    now = int(env.clock.time())
    # Give enough media quota for multi-group retries in this E2E test.
    from services.twitter_relay.app import AUTHORIZER_KEY
    env.app[AUTHORIZER_KEY].daily_media_bytes = 100 * 1024
    lease = _make_lease(env.server_key, env.key_id, env.paid_device, now=now, plan="month")

    # Load real runtime plugin modules in isolation with minimal astrbot stubs
    pkg_name = "wrb_managed_twitter_e2e"
    for name in list(sys.modules):
        if name == pkg_name or name.startswith(pkg_name + "."):
            del sys.modules[name]

    class _Comp:
        def __init__(self, **kw):
            self.__dict__.update(kw)

    class Plain(_Comp):
        def __init__(self, text):
            super().__init__(text=text)

    class Image(_Comp):
        @staticmethod
        def fromURL(url):
            return Image(file=url)

        @staticmethod
        def fromBytes(data):
            return Image(data=data)

    class Video(_Comp):
        @staticmethod
        def fromURL(url):
            return Video(file=url)

        @staticmethod
        def fromFileSystem(path):
            return Video(path=path)

    class MessageChain(_Comp):
        pass

    astrbot = types.ModuleType("astrbot")
    astrbot_api = types.ModuleType("astrbot.api")
    astrbot_api.logger = types.SimpleNamespace(**{k: (lambda *a, **kw: None) for k in ("debug", "info", "warning", "error")})
    astrbot_event = types.ModuleType("astrbot.api.event")
    astrbot_event.MessageChain = MessageChain
    astrbot_mc = types.ModuleType("astrbot.api.message_components")
    astrbot_mc.Plain = Plain
    astrbot_mc.Image = Image
    astrbot_mc.Video = Video
    astrbot_mc.Node = _Comp
    astrbot_mc.Nodes = _Comp
    astrbot_core = types.ModuleType("astrbot.core")
    astrbot_platform = types.ModuleType("astrbot.core.platform")
    policy = types.ModuleType("astrbot.core.platform.wechat_background_policy")

    sent_log: list[tuple[str, list]] = []
    fail_umos: set[str] = {"p:GroupMessage:groupB"}

    async def fake_send(_ctx, umo, chain, _plugin_name):
        if umo in fail_umos:
            raise RuntimeError("simulated send error on groupB")
        sent_log.append((umo, chain.chain))
        return True

    policy.send_background_message = fake_send
    sys.modules.update({
        "astrbot": astrbot,
        "astrbot.api": astrbot_api,
        "astrbot.api.event": astrbot_event,
        "astrbot.api.message_components": astrbot_mc,
        "astrbot.core": astrbot_core,
        "astrbot.core.platform": astrbot_platform,
        "astrbot.core.platform.wechat_background_policy": policy,
    })

    pkg = types.ModuleType(pkg_name)
    pkg.__path__ = [str(PLUGIN_ROOT)]
    sys.modules[pkg_name] = pkg
    api_mod = importlib.import_module(f"{pkg_name}.twitter_api")
    sub_mod = importlib.import_module(f"{pkg_name}.services.subscription_service")
    msg_mod = importlib.import_module(f"{pkg_name}.services.tweet_message_service")
    del_mod = importlib.import_module(f"{pkg_name}.services.tweet_delivery_service")
    poll_mod = importlib.import_module(f"{pkg_name}.services.polling_service")

    api = api_mod.TwitterAPI(
        provider="managed",
        managed_api_base=env.base_url,
        managed_auth_provider=lambda m, p, b: _auth_header(lease, env.paid_device, m, p, b, int(env.clock.time())),
    )
    assert await api.check_managed_available() is True

    kv = {
        sub_mod.KV_SUBS_KEY: {
            "NASA": {
                "screen_name": "NASA",
                "since_id": env.since_id_prev,
                "processed_tweet_ids": [env.since_id_prev],
                "subscribers": {
                    "p:GroupMessage:groupA": {"status": True, "r18": False, "media": False, "delivery_mode": "text"},
                    "p:GroupMessage:groupB": {"status": True, "r18": False, "media": False, "delivery_mode": "text"},
                },
            }
        }
    }

    async def kv_get(k, default):
        return kv.get(k, default)

    async def kv_put(k, v):
        kv[k] = v

    subs = sub_mod.SubscriptionService(kv_get, kv_put, api, lambda: api.is_ready)
    msg_svc = msg_mod.TweetMessageService(
        object(),
        api,
        lambda *_a, **_kw: None,
        msg_mod.TweetMessageSettings(
            no_text=False,
            send_media_separately=True,
            include_tweet_link=True,
            text_render_mode="text",
            screenshot_theme="dark",
            video_max_size_mb=25,
            translate_enabled=False,
            translate_target_lang="简体中文",
            translate_provider_id="",
            translate_custom_prompt_enabled=False,
            translate_custom_prompt="",
            pre_download_media=False,
            proxy=None,  # Notice: NO local proxy configured!
        ),
    )
    delivery = del_mod.TweetDeliveryService(
        object(),
        subs,
        msg_svc,
        del_mod.TweetDeliverySettings(use_node=False, collective_forward=False, collective_max_authors=5, deduplicate_retweets=False),
    )
    polling = poll_mod.PollingService(
        api,
        subs,
        delivery,
        poll_mod.PollingSettings(include_retweets=True, data_provider="managed", custom_nitter_url="", website_list=()),
    )

    try:
        # Round 1: groupA succeeds (and downloads managed image without local proxy!), groupB fails.
        await polling.check_all()
        assert len(sent_log) >= 1 and all(umo == "p:GroupMessage:groupA" for umo, _ in sent_log)
        assert any(isinstance(c, Image) and getattr(c, "data", None) for _, chain in sent_log for c in chain)
        # Cursor did NOT advance because groupB failed, yet groupA is recorded as delivered!
        assert kv[sub_mod.KV_SUBS_KEY]["NASA"]["since_id"] == env.since_id_prev

        # Round 2: groupB recovers; groupA MUST NOT get a duplicate!
        group_a_count_before = sum(1 for umo, _ in sent_log if umo == "p:GroupMessage:groupA")
        fail_umos.clear()
        await polling.check_all()
        assert sum(1 for umo, _ in sent_log if umo == "p:GroupMessage:groupA") == group_a_count_before
        assert sum(1 for umo, _ in sent_log if umo == "p:GroupMessage:groupB") >= 1
        assert kv[sub_mod.KV_SUBS_KEY]["NASA"]["since_id"] == env.tweet_id_new
    finally:
        await api.close()


def test_license_client_twitter_relay_authorization_enforces_paid_only(tmp_path):
    from wechatrebot_manager.licensing.client import LicenseClient
    from wechatrebot_manager.licensing.device import DeviceIdentity
    from wechatrebot_manager.licensing.config import PACKAGED_CHANNEL

    class _PlainProtection:
        def protect(self, v: bytes) -> bytes:
            return v

        def unprotect(self, v: bytes) -> bytes:
            return v

    class _FakeClock:
        def __init__(self):
            self._t = 1_765_700_000.0
            self._m = 500.0

        def time(self) -> float:
            return self._t

        def monotonic(self) -> float:
            return self._m

        def boot_id(self) -> str:
            return "a" * 32

    server_key = Ed25519PrivateKey.generate()
    key_id = fingerprint(public_key(server_key))[:16]
    root = tmp_path / "install"
    (root / "config").mkdir(parents=True)
    (root / "config" / "licensing.json").write_text(json.dumps({
        "schema_version": 1,
        "enabled": True,
        "service_url": "https://ss.yyslss.online/wechatrebot-license",
        "public_keys": {key_id: public_key(server_key)},
    }), encoding="utf-8")

    # Point PACKAGED_CHANNEL to disabled file so local test channel loads
    disabled_channel = tmp_path / "disabled.json"
    disabled_channel.write_text(json.dumps({"schema_version": 1, "enabled": False, "service_url": "", "public_keys": {}}), encoding="utf-8")
    import wechatrebot_manager.licensing.config as cfg_mod
    original_packaged = cfg_mod.PACKAGED_CHANNEL
    cfg_mod.PACKAGED_CHANNEL = disabled_channel
    try:
        clock = _FakeClock()
        client = LicenseClient(root, clock=clock, protection=_PlainProtection())
        # Initialize device
        client.prepare_device()
        from wechatrebot_manager.licensing.device import load_device
        dev = load_device(client.directory, client.protection)
        assert dev is not None

        def seed_plan(plan: str):
            now = int(clock.time())
            lease = _make_lease(server_key, key_id, dev.key, now=now, plan=plan)
            state = client.cache.read(dev.device_id)
            state.update(
                lease=lease,
                revision=lease["payload"]["revision"],
                issued_at=now,
                trusted_time=float(now),
                wall_time=clock.time(),
                monotonic_time=clock.monotonic(),
                boot_id=clock.boot_id(),
                requires_online=False,
                remote_denial="",
                run_grant=None,
            )
            client.cache.write(state)
            return client.authorize_run("wxid_paid_user")["run_id"]

        # Trial plan is rejected locally before any network call
        trial_run = seed_plan("trial")
        with pytest.raises(LicenseError) as exc_info:
            client.twitter_relay_authorization("POST", "/v1/twitter/sync", b"{}", trial_run)
        assert exc_info.value.code == "paid_plan_required"

        # Paid month plan produces a valid Authorization header accepted by RelayAuthorizer
        paid_run = seed_plan("month")
        hdr = client.twitter_relay_authorization("POST", "/v1/twitter/sync", b'{"items":[]}', paid_run)
        from services.twitter_relay.auth import RelayAuthorizer, sha256_hex
        authorizer = RelayAuthorizer({key_id: public_key(server_key)}, clock=clock.time, monotonic=clock.monotonic)
        authed = authorizer.verify_header(
            hdr,
            method="POST",
            path="/v1/twitter/sync",
            body_sha256=sha256_hex(b'{"items":[]}'),
        )
        assert authed.plan == "month"
        assert authed.account == "wxid_paid_user"
    finally:
        cfg_mod.PACKAGED_CHANNEL = original_packaged


@pytest.mark.asyncio
async def test_managed_screenshot_card_and_video_fallback_without_local_proxy():
    from io import BytesIO
    from PIL import Image as PilImage

    pkg_name = "wrb_managed_media_render_test"
    for name in list(sys.modules):
        if name == pkg_name or name.startswith(pkg_name + "."):
            del sys.modules[name]

    class _Comp:
        def __init__(self, **kw):
            self.__dict__.update(kw)

    class Plain(_Comp):
        def __init__(self, text):
            super().__init__(text=text)

    class Image(_Comp):
        @staticmethod
        def fromURL(url):
            return Image(file=url)

        @staticmethod
        def fromBytes(data):
            return Image(data=data)

    class Video(_Comp):
        @staticmethod
        def fromURL(url):
            return Video(file=url)

        @staticmethod
        def fromFileSystem(path):
            return Video(path=path)

    class Share(_Comp):
        pass

    astrbot_mod = types.ModuleType("astrbot")
    astrbot_api_mod = types.ModuleType("astrbot.api")
    astrbot_api_mod.logger = types.SimpleNamespace(
        debug=lambda *a, **k: None,
        info=lambda *a, **k: None,
        warning=lambda *a, **k: None,
        error=lambda *a, **k: None,
    )
    comp_mod = types.ModuleType("astrbot.api.message_components")
    comp_mod.Plain = Plain
    comp_mod.Image = Image
    comp_mod.Video = Video
    comp_mod.Share = Share

    saved_modules = {k: sys.modules.get(k) for k in ("astrbot", "astrbot.api", "astrbot.api.message_components")}
    sys.modules["astrbot"] = astrbot_mod
    sys.modules["astrbot.api"] = astrbot_api_mod
    sys.modules["astrbot.api.message_components"] = comp_mod

    plugin_dir = Path(__file__).resolve().parents[1] / "runtime" / "astrbot_plugin_twitter"
    try:
        pkg = types.ModuleType(pkg_name)
        pkg.__path__ = [str(plugin_dir)]
        sys.modules[pkg_name] = pkg
        services_pkg = types.ModuleType(f"{pkg_name}.services")
        services_pkg.__path__ = [str(plugin_dir / "services")]
        sys.modules[f"{pkg_name}.services"] = services_pkg

        def _load(rel: str, mod_name: str):
            spec = importlib.util.spec_from_file_location(mod_name, plugin_dir / rel)
            mod = importlib.util.module_from_spec(spec)
            sys.modules[mod_name] = mod
            spec.loader.exec_module(mod)
            return mod

        _load("twitter_api.py", f"{pkg_name}.twitter_api")
        _load("twitter_renderer.py", f"{pkg_name}.twitter_renderer")
        _load("services/avatar_cache_service.py", f"{pkg_name}.services.avatar_cache_service")
        page_mod = _load("services/tweet_page_server.py", f"{pkg_name}.services.tweet_page_server")
        msg_mod = _load("services/tweet_message_service.py", f"{pkg_name}.services.tweet_message_service")

        # Create real small JPEG bytes for Pillow compression test
        buf = BytesIO()
        PilImage.new("RGB", (64, 64), color=(10, 120, 220)).save(buf, format="JPEG")
        sample_jpeg = buf.getvalue()
        sample_uri = "data:image/jpeg;base64," + base64.b64encode(sample_jpeg).decode("ascii")

        good_img = "https://tw.yyslss.online/v1/twitter/media/" + "a" * 24
        bad_img = "https://tw.yyslss.online/v1/twitter/media/" + "b" * 24
        good_poster = "https://tw.yyslss.online/v1/twitter/media/" + "c" * 24
        managed_vid = "https://tw.yyslss.online/v1/twitter/media/" + "d" * 24
        public_img = "https://pbs.twimg.com/media/public.jpg"

        class _FakeApi:
            def is_managed_media_url(self, url: str) -> bool:
                return str(url).startswith("https://tw.yyslss.online/v1/twitter/media/")

            async def download_media(self, url: str, **_kw) -> bytes:
                if url == bad_img:
                    raise RuntimeError("upstream 503")
                return sample_jpeg

            async def download_media_to_data_uri(self, url: str) -> str:
                if url == bad_img:
                    raise RuntimeError("upstream 503")
                return sample_uri

            async def get_remote_file_size(self, url: str) -> int:
                return 30 * 1024 * 1024

        api = _FakeApi()
        settings = msg_mod.TweetMessageSettings(
            no_text=False,
            send_media_separately=True,
            include_tweet_link=True,
            text_render_mode="screenshot",
            screenshot_theme="light",
            video_max_size_mb=25,
            translate_enabled=False,
            translate_target_lang="简体中文",
            translate_provider_id="",
            translate_custom_prompt_enabled=False,
            translate_custom_prompt="",
            pre_download_media=False,
            proxy=None,
        )
        svc = msg_mod.TweetMessageService(None, api, None, settings, avatar_cache=None)

        # 1. Screenshot mode without local proxy still inlines managed images/posters & drops failed managed URLs
        prepared = await svc.prepare_screenshot_media({
            "avatar": good_img,
            "images": [good_img, bad_img, public_img],
            "video_previews": [{"poster": good_poster}, {"poster": bad_img}],
            "quote": {"images": [good_img], "video_previews": [{"poster": good_poster}]},
        })
        assert prepared["images"] == [sample_uri, public_img]
        assert prepared["video_previews"][0]["poster"] == sample_uri
        assert prepared["video_previews"][1]["poster"] == ""
        assert prepared["quote"]["images"] == [sample_uri]
        assert prepared["quote"]["video_previews"][0]["poster"] == sample_uri

        # 2. Oversized managed video does not leak auth-protected tw.yyslss.online media URL in WeChat text
        chain = []
        await svc.append_media_components(chain, [], [managed_vid])
        assert len(chain) == 1
        assert "tw.yyslss.online" not in chain[0].text
        assert "原推文链接" in chain[0].text

        # 3. WeChat card bridge inlines managed images and removes unplayable managed video URLs
        bridge = page_mod.TweetPageBridge()
        card_snap, replacements = await bridge._prepare_managed_media(
            {
                "images": [good_img, bad_img],
                "videos": [managed_vid],
                "video_previews": [{"poster": good_poster}],
                "quote": {"images": [good_img], "videos": [managed_vid]},
            },
            api,
        )
        assert card_snap["images"] == [good_img]
        assert card_snap["videos"] == []
        assert card_snap["quote"]["videos"] == []
        assert good_img in replacements and replacements[good_img].startswith("data:image/jpeg;base64,")
    finally:
        for k, prev in saved_modules.items():
            if prev is None:
                sys.modules.pop(k, None)
            else:
                sys.modules[k] = prev
        for name in list(sys.modules):
            if name == pkg_name or name.startswith(pkg_name + "."):
                del sys.modules[name]
