"""Keep the legacy engine KV untouched. New subscriptions live in the current account partition."""
from contextvars import ContextVar
from datetime import datetime
import json
import os
import uuid

MODULE = "astrbot_plugin_twitter"


def verified_legacy(source, who):
    result = {}
    for key, author in source.items():
        if not isinstance(author, dict) or not isinstance(author.get("subscribers"), dict):
            continue
        valid = {}
        for umo, sub in author["subscribers"].items():
            if not isinstance(sub, dict) or sub.get("account_id") != who.account:
                continue
            try:
                if umo == who.origin(umo.split(":", 2)[2]):
                    valid[umo] = sub
            except (IndexError, ValueError):
                continue
        if valid:
            result[key] = {**author, "subscribers": valid}
    return result


class AccountStore:
    def __init__(self, context, legacy, api):
        self.context, self.legacy, self.api = context, legacy, api
        self.owner = ContextVar("twitter_owner", default=None)
        self.post = ContextVar("twitter_delivery", default=None)
        self.poll_login = None

    async def bind(self, event=None, *, poll=None):
        who = await self.api.current(self.context, event=event)
        self.owner.set(who)
        self.post.set(None)
        if poll is not None and who != self.poll_login:
            for mapping in (poll._pending_collective_cursors, poll._pending_collective_tweet_ids,
                            poll._pending_collective_times, poll._live_since, poll._last_completed_checks,
                            poll.delivery._collected_tweets, poll.delivery._pending_retweet_seen):
                mapping.clear()
            self.poll_login = who
        return who

    async def check(self):
        who = self.owner.get()
        if who is None:
            raise PermissionError("微信尚未核验")
        return await self.api.current(self.context, who)

    @staticmethod
    def path(who, key):
        if key not in ("twitter_subs", "twitter_retweet_dedup_seen"):
            raise ValueError("未知订阅数据")
        return who.data(MODULE) / (key + ".json")

    async def get(self, key, default):
        who = await self.check()
        path = self.path(who, key)
        if not path.exists():
            if key != "twitter_subs":
                return default
            old = await self.legacy(key, {})
            initial = verified_legacy(old, who) if isinstance(old, dict) else {}
            await self.check()
            if not path.exists():
                if old and old != initial:
                    path.with_suffix(".pending").write_text("unverified", encoding="utf-8")
                self._write(path, initial)
        return json.loads(path.read_text("utf-8"))

    @staticmethod
    def _write(path, value):
        tmp = path.with_suffix("." + uuid.uuid4().hex + ".tmp")
        try:
            with tmp.open("x", encoding="utf-8") as f:
                json.dump(value, f, ensure_ascii=False)
                f.flush()
                os.fsync(f.fileno())
            tmp.replace(path)
        finally:
            tmp.unlink(missing_ok=True)

    async def put(self, key, value):
        self._write(self.path(await self.check(), key), value)

    def begin(self, tweets):
        self.post.set({"tweets": tweets, "sent": False})

    async def send(self, umo, message):
        from astrbot.core.platform.wechat_background_policy import send_background_message
        who = await self.check()
        target = umo.split(":", 2)[-1]
        if who.origin(target) != umo:
            raise PermissionError("推送会话未核实")
        group = self.post.get()
        if not group:
            raise PermissionError("缺少投递标识")
        tweets = group["tweets"]
        def active():
            data = json.loads(self.path(who, "twitter_subs").read_text("utf-8"))
            rule = self.api.policy(who, target)
            if self.api.delivery_window(rule, datetime.now(self.api.CST)):
                return False
            for name, _ in tweets:
                sub = data.get(name, {}).get("subscribers", {}).get(umo)
                if not sub or not sub.get("status", True):
                    return False
            return True
        if not active():
            raise PermissionError("订阅已暂停或处于安静时段")
        run = ",".join(f"{name}:{tid}" for name, tid in tweets)
        if not group["sent"]:
            await self.api.deliver(self.context, who, target, MODULE, run, message, still_active=active)
            group["sent"] = True
            return
        await send_background_message(self.context, umo, message, MODULE, account_id=who.account,
                                      account_session=who.session, active=active)
