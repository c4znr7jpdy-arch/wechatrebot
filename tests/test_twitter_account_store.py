import asyncio
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest

from runtime.astrbot_plugin_twitter.account_store import AccountStore, verified_legacy
from runtime.jiang_shared.account import Identity


def test_filter_old_subscriptions_keeps_history_and_cursor_without_guessing_owner():
    relation = {"status": True, "account_id": "A", "recent_deliveries": [{"tweet_id": "4"}]}
    room = "wechat:GroupMessage:room@chatroom"
    legacy = {"openai": {"since_id": "5", "subscribers": {
        room: relation, "wechat:FriendMessage:other": {"account_id": "B"},
        "wechat:FriendMessage:unknown": {"status": True}}}}
    verified = verified_legacy(legacy, Identity("A","wechat","s"))
    assert verified == {"openai":{"since_id":"5", "subscribers":{room:relation}}}
    assert len(legacy["openai"]["subscribers"]) == 3
    assert not verified_legacy(legacy, Identity("C","wechat","s"))


def test_subscription_store_pins_account_across_await(tmp_path, monkeypatch):
    from runtime.jiang_shared import account
    monkeypatch.setattr(Identity, "data", lambda who, plugin: who.folder(tmp_path))
    bot = NS(get_login_info=AsyncMock(return_value={"user_id":"A","account_session":"1"}))
    ctx = NS(get_platform=lambda name: NS(bot=bot, meta=lambda: NS(id="wechat",name=name)))
    store = AccountStore(ctx, AsyncMock(return_value={}), account)
    async def run():
        await store.bind()
        await store.put("twitter_subs", {"name":"A"})
        bot.get_login_info.return_value["user_id"] = "B"
        with pytest.raises(PermissionError):
            await store.put("twitter_subs", {"name":"stale"})
        await store.bind()
        assert await store.get("twitter_subs", {}) == {}
        bot.get_login_info.return_value.update(user_id="A",account_session="2")
        with pytest.raises(PermissionError):
            await store.get("twitter_subs", {})
        await store.bind()
        assert await store.get("twitter_subs", {}) == {"name":"A"}
    asyncio.run(run())


def test_confirming_exact_legacy_author_never_copies_other_subscribers_or_history(tmp_path, monkeypatch):
    from runtime.jiang_shared import account
    monkeypatch.setattr(Identity, "data", lambda who, plugin: who.folder(tmp_path))
    bot = NS(get_login_info=AsyncMock(return_value={"user_id":"A", "account_session":"1"}))
    ctx = NS(get_platform=lambda name: NS(bot=bot, meta=lambda: NS(id="wechat", name=name)))
    room = "wechat:GroupMessage:a@chatroom"
    legacy = {"news":{"since_id":"99","processed_tweet_ids":["97","99"],"subscribers":{
        room:{"status": True, "recent_deliveries":[{"text":"private"}]},
        "wechat:FriendMessage:b":{"account_id":"B"}}}}
    store = AccountStore(ctx, AsyncMock(return_value=legacy), account)
    check = AsyncMock()
    monkeypatch.setattr(account, "allowed", check)
    async def run():
        await store.bind()
        class Service:
            _lock = asyncio.Lock()
            get_all = lambda self: store.get("twitter_subs", {})
            save_all = lambda self, data: store.put("twitter_subs", data)
        service = Service()
        with pytest.raises(PermissionError):
            await store.resume_legacy(service, "news", "wechat:FriendMessage:b")
        await store.resume_legacy(service, "NEWS", room)
        subs = await service.get_all()
        check.assert_awaited_with(ctx, store.owner.get(), "a@chatroom", "astrbot_plugin_twitter", verify_contact=True)
        assert subs["news"]["since_id"] == "99"
        assert set(subs["news"]["subscribers"]) == {room}
        verified = subs["news"]["subscribers"][room]
        assert verified["account_id"] == "A" and not verified["status"]
        assert "recent_deliveries" not in verified
        assert "account_id" not in legacy["news"]["subscribers"][room]
        with pytest.raises(ValueError):
            await store.resume_legacy(service, "news", room)
    asyncio.run(run())
