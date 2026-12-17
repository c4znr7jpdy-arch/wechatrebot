"""Real plugin handlers with no robot, network, engine lifecycle or real account."""
import asyncio
from datetime import datetime, timedelta
import importlib
import sys
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import pytest
from runtime.jiang_shared import account, bili as shared_bili, service, subscription_intent


@pytest.fixture
def plugins(tmp_path, monkeypatch):
    class Base:
        def __init__(self, context):
            self.context = context

    class Message:
        def message(self, value):
            return value

    def decorate(*args, **kwargs):
        return lambda f: f

    filters = NS(event_message_type=decorate, EventMessageType=NS(ALL="all"),
                 llm_tool=decorate, on_llm_request=decorate)
    spec = {
        "astrbot.api": NS(logger=Mock()),
        "astrbot.api.event": NS(filter=filters, MessageChain=Message, AstrMessageEvent=object),
        "astrbot.api.star": NS(Star=Base),
        "astrbot.api.web": NS(request=NS(), json_response=lambda data, **kw: data,
                              error_response=lambda message, **kw: {"error": message, **kw}),
        "astrbot.core.jiang.account": account, "astrbot.core.jiang.service": service,
        "astrbot.core.jiang.bili": shared_bili,
        "astrbot.core.jiang.subscription_intent": subscription_intent,
        "astrbot.core.jiang.web": NS(register=lambda *args: None),
        "astrbot.core.utils.astrbot_path": NS(get_astrbot_plugin_data_path=lambda: str(tmp_path)),
        "astrbot.core.platform.wechat_group_policy": NS(plugin_allowed=AsyncMock(return_value=True),
                                                         session_plugin_allowed=AsyncMock(return_value=True)),
    }
    for name, module in spec.items():
        monkeypatch.setitem(sys.modules, name, module)
    login = {"user_id": "owner", "account_session": "session-A"}
    bot = NS(get_login_info=AsyncMock(side_effect=lambda: dict(login)),
             get_friend_list=AsyncMock(return_value=[{"user_id":"alice"}]),
             get_group_list=AsyncMock(return_value=[{"group_id":"room@chatroom"}]))
    platform = NS(meta=lambda: NS(name="aiocqhttp", id="wechat"), bot=bot)
    ctx = NS(get_platform=lambda name: platform, get_platform_inst=lambda pid: platform,
             get_config=lambda origin: {"admins_id":["admin"]}, register_web_api=Mock())
    who = account.Identity("owner", "wechat", "session-A")
    def event(sender="alice", text="查一下备忘", group="room@chatroom"):
        return NS(get_platform_name=lambda: "aiocqhttp", message_str=text, message_obj=NS(message_id=27),
                  get_group_id=lambda: group, get_sender_id=lambda: sender, get_self_id=lambda: "owner",
                  unified_msg_origin=who.origin(group or sender), stop_event=Mock(), send=AsyncMock(),
                  plain_result=lambda text: text, is_at_or_wake_command=True)
    monkeypatch.delitem(sys.modules, "runtime.jiang_bili.chat", raising=False)
    names = ["runtime.jiang_" + m + ".main" for m in ("bili", "instant_memo", "knowledge_base")]
    for name in names:
        monkeypatch.delitem(sys.modules, name, raising=False)
    modules = [importlib.import_module(name) for name in names]
    try:
        yield NS(bili=modules[0], memo=modules[1], kb=modules[2], who=who, event=event,
                 ctx=ctx, login=login, bot=bot)
    finally:
        sys.modules.pop("runtime.jiang_bili.chat", None)
        for name in names:
            sys.modules.pop(name, None)


def test_same_wechat_after_relogin_rejects_old_request(plugins):
    p = plugins
    async def verify():
        assert await account.current(p.ctx, event=p.event()) == p.who
        p.login["account_session"] = "session-B"
        with pytest.raises(PermissionError):
            await account.current(p.ctx, p.who)
        p.login.update(user_id="intruder")
        with pytest.raises(PermissionError):
            await account.current(p.ctx, event=p.event())
    asyncio.run(verify())


def test_group_memo_results_go_only_to_verified_creator(plugins, monkeypatch):
    p = plugins
    memo = p.memo.InstantMemo(p.ctx)
    sender = AsyncMock()
    monkeypatch.setattr(p.memo, "deliver", sender)
    async def verify():
        response = await memo.execute(p.event(), p.memo.Intent("note", "私人单号"))
        assert "已记下" in response and "私人单号" not in response
        result = await memo.execute(p.event(), p.memo.Intent("find", "单号"))
        sender.assert_awaited_once()
        assert "私人单号" not in result and "私人单号" in sender.await_args.args[-1]
        assert sender.await_args.args[2] == "alice"
        response = await memo.execute(p.event("bob"), p.memo.Intent("find", "单号"))
        assert "私人单号" not in response and sender.await_count == 1
        assert p.bot.get_friend_list.await_args.kwargs == {"self_id": "owner", "account_session": "session-A"}
        when = datetime.now(account.CST) + timedelta(hours=1)
        task = p.memo.Intent("reminder", "群提醒", when, "weekly", True)
        assert "管理员" in await memo.execute(p.event(), task)
        assert "当前群" in await memo.execute(p.event("admin"), task)
    asyncio.run(verify())


def test_service_withdrawal_while_model_is_busy(plugins, monkeypatch):
    p = plugins
    kb = p.kb.LocalKnowledge(p.ctx)
    library = p.kb.Library(p.who.data(p.kb.MODULE))
    key = library.create("资料", "embedding", "sig")["id"]
    library.publish(key, "", "1"*32, [{"id":"a","chunks":["维修需要凭证。"]}], "embedding", "sig")
    opts = {"mode":"service", "libraries":[key], "fallback":"请核实"}
    monkeypatch.setattr(p.kb, "account_mode", lambda *a: opts)
    monkeypatch.setattr(p.kb.native, "models", lambda context: {"embedding":"sig"})
    monkeypatch.setattr(p.kb.native, "search", AsyncMock(return_value=[
        {"kb_id":key, "generation":"1"*32, "content":"维修需要凭证。"}]))
    async def during_answer(*args):
        library.delete(key)
        return "维修需要凭证。"
    monkeypatch.setattr(p.kb, "chat", during_answer)
    event = p.event(text="怎么维修")
    asyncio.run(kb.customer(event))
    event.send.assert_awaited_once_with("请核实")
    event.stop_event.assert_called_once()
    with pytest.raises(ValueError):
        library.get(key)


def test_uid_preview_never_stages_delivery(plugins, monkeypatch):
    p = plugins
    sub = p.bili.BiliSubscriptions(p.ctx)
    monkeypatch.setattr(p.bili, "read_feed", AsyncMock(return_value=(
        "投稿人", "", [{"id":"103", "title":"视频", "kind":"video"}])))
    result = asyncio.run(sub.manage(p.who, {"action":"test", "uid":"12345"}))
    assert result == {"name":"投稿人", "preview":["视频"]}
    assert not p.bili.Feed(p.who.data(p.bili.MODULE)).rows()


def test_paginated_poll_requires_complete_range_even_with_pinned_item(plugins, monkeypatch):
    p = plugins
    def item(n):
        return {"id_str":str(n), "type":"DYNAMIC_TYPE_AV", "modules":{}}
    top = item(8)
    top["modules"]["module_tag"] = {"text":"置顶"}
    fetch = AsyncMock(side_effect=[
        {"items":[top, item(13), item(12)], "has_more":True, "offset":"next"},
        {"items":[item(12), item(11), item(10)], "has_more":False},
    ])
    monkeypatch.setitem(sys.modules, "bilibili_api.user", NS(User=lambda **kw: NS(get_dynamics_new=fetch)))
    monkeypatch.setattr(p.bili, "credential", AsyncMock(return_value=None))
    _, _, items = asyncio.run(p.bili.read_feed("12345", p.who, since=10))
    assert {i["id"] for i in items} == {"11","12","13"}
    assert len(items) == 3 and fetch.await_count == 2
    fetch.side_effect = [{"items":[item(23)], "has_more":True, "offset":"same"}]*2
    with pytest.raises(ValueError):
        asyncio.run(p.bili.read_feed("12345", p.who, since=10))


def test_deleting_compact_library_keeps_other_indexes_and_account_catalog(plugins):
    p = plugins
    p.ctx.get_all_embedding_providers = lambda: []
    kb = p.kb.LocalKnowledge(p.ctx)
    catalog = p.kb.Library(p.who.data(p.kb.MODULE))
    paths = []
    keys = []
    for name in ("一", "二"):
        key = catalog.create(name, "embedding", "sig")["id"]
        keys.append(key)
        gen = "7"*32
        folder = catalog.folder(key, gen, new=True)
        folder.mkdir()
        paths.append(folder)
        (folder / "index.json").write_text("{}", encoding="utf8")
        catalog.publish(key, "", gen, [], "embedding", "sig")
    asyncio.run(kb.manage(p.who, {"action": "delete", "library": keys[0]}))
    assert not paths[0].exists()
    assert (paths[1] / "index.json").is_file()
    assert [row["id"] for row in catalog.all()] == [keys[1]]


def test_bili_member_isolation_chat_and_tool(plugins, monkeypatch):
    p = plugins
    plugin = p.bili.BiliSubscriptions(p.ctx)
    db = p.bili.Feed(p.who.data(p.bili.MODULE))
    first, second = "room@chatroom", "another@chatroom"
    p.bot.get_group_list.return_value = [{"group_id": g} for g in (first, second)]
    feed = AsyncMock(return_value=("星空", "", [{"id": "80"}]))
    monkeypatch.setattr(p.bili, "read_feed", feed)

    async def verify():
        event = p.event(text="b站订阅 123 全部动态")
        event.get_sender_name = lambda: "小林"
        await plugin.on_bili_subscription(event)
        event.stop_event.assert_called_once()
        assert "全部动态" in event.send.await_args.args[0]
        assert "已订阅过" in await plugin.bili_subscription(p.event(text="B站订阅123"))
        assert "已订阅" in await plugin.bili_subscription(p.event("bob", "请帮我订阅 B 站 UP 主 123"))
        assert feed.await_count == 1
        assert "已订阅" in await plugin.bili_subscription(p.event("bob", "B站订阅123", second))
        assert "已订阅" in await plugin.bili_subscription(p.event("alice", "B站订阅123", ""))
        assert "已订阅" in await plugin.bili_subscription(p.event("bob", "B站订阅456", second))
        rows = (await plugin.manage(p.who, {"action":"overview"}))["rows"]
        assert len(rows) == 4 and not db.pending()
        primary = next(r for r in rows if r["target"] == first)
        assert primary["scope"] == "all"
        assert {(r["sender"], r["display"], r["source"]) for r in primary["requesters"]} == {
            ("alice", "小林", "chat"), ("bob", "bob", "ai")}
        result = await plugin.bili_subscription(p.event("eve", "B站订阅列表"))
        assert "123" in result and not any(s in result for s in ("456", "bob", "小林", second))
        assert "还没有" in await plugin.bili_subscription(p.event("eve", "B站我的订阅"))
        assert "没有订阅" in await plugin.bili_subscription(p.event("eve", "B站退订123"))
        db.ingest("123", [{"id":"81", "kind":"video", "title":"一条视频", "url":"url"}])
        assert sorted(job["target"] for job in db.pending()) == sorted([first, second, "alice"])
        assert "其他订阅" in await plugin.bili_subscription(p.event(text="帮我取消订阅B站123"))
        assert len(db.pending()) == 3
        assert "已退订" in await plugin.bili_subscription(p.event("bob", "B站退订123"))
        assert {job["target"] for job in db.pending()} == {second, "alice"}
        assert not db.chat_rows(first, "alice")
        db.change("123", second, "pause")
        assert [r["target"] for r in db.pending()] == ["alice"]
        assert "已暂停" in await plugin.bili_subscription(p.event("alice", "B站订阅123", second))
        assert [r["target"] for r in db.pending()] == ["alice"]
    asyncio.run(verify())


def test_bili_ambiguity_permissions_and_stale_login(plugins, monkeypatch):
    p = plugins
    plugin = p.bili.BiliSubscriptions(p.ctx)
    chat = sys.modules["runtime.jiang_bili.chat"]
    db = p.bili.Feed(p.who.data(p.bili.MODULE))
    search = AsyncMock(return_value={"71":"同名", "72":"同名"})
    monkeypatch.setattr(chat, "find_users", search)
    feed = AsyncMock(return_value=("同名", "", []))
    monkeypatch.setattr(p.bili, "read_feed", feed)
    async def verify():
        for text in ("如何订阅B站123", "不要订阅B站123", "帮我订阅B站123到另一个群",
                     "帮我订阅上面那个人", "B站订阅123吗", "B站订阅123\nB站退订456"):
            event = p.event(text=text)
            await plugin.on_bili_subscription(event)
            event.send.assert_not_awaited()
            assert "未修改" in await plugin.bili_subscription(event)
        response = await plugin.bili_subscription(p.event(text="B站订阅同名"))
        assert "71" in response and "72" in response
        feed.assert_not_awaited()
        chat.plugin_allowed.return_value = False
        assert "登录" in await plugin.bili_subscription(p.event(text="B站订阅123"))
        feed.assert_not_awaited()
        chat.plugin_allowed.return_value = True
        foreign = p.event(text="B站订阅123")
        foreign.unified_msg_origin = p.who.origin("victim@chatroom")
        assert "登录" in await plugin.bili_subscription(foreign)
        feed.assert_not_awaited()
        async def switch(*args, **kwargs):
            p.login.update(account_session="session-new")
            return "同名", "", []
        feed.side_effect = switch
        assert "登录" in await plugin.bili_subscription(p.event(text="B站订阅 https://space.bilibili.com/123?from=app"))
        feed.assert_awaited_once()
        assert not db.rows()
    asyncio.run(verify())


def test_bili_name_command_and_permission_during_fetch(plugins, monkeypatch):
    p = plugins
    plugin = p.bili.BiliSubscriptions(p.ctx)
    chat = sys.modules["runtime.jiang_bili.chat"]
    db = p.bili.Feed(p.who.data(p.bili.MODULE))
    monkeypatch.setattr(chat, "find_users", AsyncMock(return_value={"71": "旅行日记", "72":"旅行日记选集"}))
    feed = AsyncMock(return_value=("旅行日记", "", [{"id":"80"}]))
    monkeypatch.setattr(p.bili, "read_feed", feed)
    async def verify():
        resp = await plugin.bili_subscription(p.event(text="b站订阅 旅行日记"))
        assert "已订阅" in resp and "71" in resp
        feed.assert_awaited_once_with("71", p.who, profile=True)
        assert "已退订" in await plugin.bili_subscription(p.event(text="B站退订旅行日记"))
        assert not db.rows()
        async def revoke(*args, **kwargs):
            chat.plugin_allowed.return_value = False
            return "旅行日记", "", []
        feed.side_effect = revoke
        resp = await plugin.bili_subscription(p.event(text="请帮我订阅B站UP主71"))
        assert "允许" in resp and not db.rows()
    asyncio.run(verify())
