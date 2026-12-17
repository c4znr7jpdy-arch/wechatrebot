"""Use fakes for every external boundary. No bridge or live network is needed."""
import asyncio
import json
from datetime import datetime, timezone, timedelta
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest

from runtime.jiang_shared.account import Identity, current, delivery_window, LeaseBook
from runtime.jiang_shared.bili import RecentVideo, material, parse_video, parse_uid, summarize
from runtime.jiang_bili.store import Feed, normalize_item


def test_relogin_invalidates_workspace_and_credentials(tmp_path):
    bot = NS(get_login_info=AsyncMock(return_value={"user_id": "A", "account_session": "s1"}))
    ctx = NS(get_platform=lambda key: NS(bot=bot, meta=lambda: NS(id="wechat", name="aiocqhttp")))
    who = asyncio.run(current(ctx))
    assert who.account == "A"
    bot.get_login_info.return_value["account_session"] = "s2"
    with pytest.raises(PermissionError):
        asyncio.run(current(ctx, who))
    b = Identity("B", "wechat", "s3")
    assert b.folder(tmp_path) != who.folder(tmp_path)
    assert asyncio.run(current(ctx)).folder(tmp_path) == who.folder(tmp_path)
    bot.get_login_info.return_value = {}
    with pytest.raises(PermissionError):
        asyncio.run(current(ctx))


@pytest.mark.parametrize("value", ["1234", "https://space.bilibili.com/1234/video?x=1", "UID: 1234"])
def test_uid(value):
    assert parse_uid(value) == "1234"


@pytest.mark.parametrize("value", ["https://example.org/1234", "", "0", "1234@chatroom", "1234.1"])
def test_reject_non_account(value):
    with pytest.raises(ValueError):
        parse_uid(value)


def test_video_selection_is_private_to_sender_and_login():
    clock = [10]
    mem = RecentVideo(clock=lambda: clock[0])
    ref = parse_video("省流 https://www.bilibili.com/video/BV1xx411c7mD?p=2")
    assert ref == ("BV1xx411c7mD", 2)
    key = ("A", "s1", "group", "alice")
    mem.put(key, ref)
    for index in range(4):
        other = list(key)
        other[index] += "!"
        assert mem.get(tuple(other)) is None
    assert mem.get(key) == ref
    clock[0] += 1900
    assert mem.get(key) is None


def test_subtitles_first_and_no_fabricated_timeline():
    data = {"title": "小视频", "desc": "产品介绍", "pages": [{"part": "第一段"}]}
    text, basis = material(data, [{"content": "字幕内容", "from": 61}], ["噪声"])
    assert "字幕内容" in text and "噪声" not in text and "字幕" in basis
    text, basis = material(data, [], ["高赞内容"])
    assert "产品介绍" in text and "高赞内容" in text and "评论" in basis
    model = AsyncMock(return_value="01:20 观点一")
    output = asyncio.run(summarize(model, text, basis, "章节笔记", "第一段说了什么"))
    assert "01:20" not in output and "依据" in output and "无字幕" in output
    assert len(model.call_args.args[0]) < 17000
    assert not asyncio.run(summarize(model, "", "", "章节笔记", ""))
    model.assert_awaited_once()


def test_cross_midnight_and_delivery_lease(tmp_path):
    tz = timezone(timedelta(hours=8))
    now = datetime(2026, 12, 16, 23, 45, tzinfo=tz)
    rule = {"quiet_hours": {"enabled": True, "start": "22:00", "end": "08:00"}}
    assert delivery_window(rule, now) == now.replace(day=17, hour=8, minute=0)
    assert delivery_window(rule, now.replace(hour=12)) is None
    with pytest.raises(PermissionError):
        delivery_window({"scheduled_enabled": False}, now)
    db = LeaseBook(tmp_path / "ledger.db")
    assert db.reserve("peer", "run1", "2026-12-16", 2)
    assert not LeaseBook(tmp_path / "ledger.db").reserve("peer", "run1", "2026-12-16", 2)
    assert db.reserve("peer", "run2", "2026-12-16", 2)
    assert not db.reserve("peer", "run3", "2026-12-16", 2)
    assert db.reserve("other", "run3", "2026-12-16", 2)


def test_feed_cursor_partial_success_and_restart(tmp_path):
    db = Feed(tmp_path)
    item = lambda i: {"id": str(i), "kind": "video", "title": f"视频{i}", "url": "https://t.bilibili.com/1"}
    for peer in ("room@chatroom", "friend"):
        db.subscribe("123", "作者", "", peer, "video", False, [item(2)])
    db.ingest("123", [item(2), item(1)])
    assert not db.pending()
    db.ingest("123", [item(4), item(3), item(2)])
    jobs = db.pending()
    assert len(jobs) == 4
    assert jobs[0]["item_id"] == "3"
    for job in jobs:
        assert db.claim(job)
        assert not db.claim(job)
        db.finish(job, "sent" if job["target"] == "friend" else "retry", delay=0)
    db = Feed(tmp_path)
    db.ingest("123", [item(4), item(3), item(2)])
    assert [j["target"] for j in db.pending()] == ["room@chatroom"] * 2
    db.change("123", "room@chatroom", "pause")
    assert not db.pending()
    assert not db.claim(next(j for j in jobs if j["target"] == "room@chatroom"))
    db.change("123", "room@chatroom", "resume")
    assert len(db.pending()) == 2
    db.change("123", "room@chatroom", "delete")
    assert not db.pending()


def test_normalize_dynamic():
    raw = {"id_str": "910", "type": "DYNAMIC_TYPE_AV", "modules": {"module_dynamic": {
        "major": {"archive": {"title": "新投稿", "bvid": "BV1xx411c7mD"}}}}}
    row = normalize_item(raw)
    assert row["kind"] == "video" and "BV1xx411c7mD" in row["url"]
    assert normalize_item({}) is None


def test_pre_member_database_keeps_cursor_and_panel_ownership(tmp_path):
    import sqlite3
    from contextlib import closing
    with closing(sqlite3.connect(tmp_path / "subscriptions.db")) as conn, conn:
        conn.execute("""CREATE TABLE subscriptions(
            uid TEXT, name TEXT, avatar TEXT, target TEXT, scope TEXT, ai INTEGER,
            cursor TEXT, paused INTEGER, PRIMARY KEY(uid,target))""")
        conn.execute("INSERT INTO subscriptions VALUES('12','星空','','old@chatroom','all',1,'100',1)")
    db = Feed(tmp_path)
    legacy = db.rows(include_requesters=True)[0]
    assert legacy["paused"] and legacy["cursor"] == "100"
    assert legacy["requesters"] == [dict(display="", sender="", source="legacy")]
    assert db.join_existing("12", "old@chatroom", "user", "昵称", "chat")
    assert db.leave("12", "old@chatroom", "user") == "shared"
    assert Feed(tmp_path).rows(include_requesters=True) == [legacy]
    db.subscribe("12", "星空", "", "friend", "video", False, [{"id":"900"}])
    assert db.join_existing("12", "friend", "friend", "朋友", "chat")
    assert db.leave("12", "friend", "friend") == "shared"
    assert db.leave("12", "friend", "friend") == "missing"
    db.change("12", "friend", "delete")
    assert db.join_existing("12", "friend", "someone", "新朋友", "chat") is None
    assert Feed(tmp_path).rows(include_requesters=True) == [legacy]


@pytest.mark.parametrize("text, expected", [
    ("b站订阅 123", ("add","123","video")),
    ("B站订阅123", ("add","123","video")),
    ("请帮我订阅B站UP主123的动态", ("add","123","all")),
    ("请在本群订阅 B 站 UP 主 123 的视频与专栏", ("add","123","article")),
    ("我想订阅 UP 主 123", ("add","123","video")),
    ("帮我看看本群订阅了哪些B站UP主", ("list","","")),
    ("取消订阅 UP主123", ("remove","123","video")),
    ("订阅B站 https://space.bilibili.com/123?from=app", ("add","123","video")),
])
def test_bili_subscription_natural_language(text, expected):
    from runtime.jiang_shared.subscription_intent import bili_request, Request
    assert bili_request(text) == Request(*expected)


def test_specific_twitter_requests_only():
    from runtime.jiang_shared.subscription_intent import twitter_request, Request
    for text in ("关注Xcode", "订阅Xbox", "如何订阅推特", "不要订阅推特 @hello", "订阅推特 @news 到其他群"):
        assert twitter_request(text) is None
    assert twitter_request("请帮我订阅推特账号OpenAI的推文") == Request("add", "OpenAI")
    assert twitter_request("我想关注 X 账号 @News") == Request("add", "News")
