"""One live login per request. Never select a partition from a client supplied account."""
from __future__ import annotations

import asyncio
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path
import re
import sqlite3
from zoneinfo import ZoneInfo

CST = timezone(timedelta(hours=8))
_ID = re.compile(r"[A-Za-z0-9_.-]{1,128}(?:@chatroom)?")


@dataclass(frozen=True)
class Identity:
    account: str
    platform: str
    session: str

    @property
    def fingerprint(self):
        return hashlib.sha256(("wrb-backup-v1:" + self.account).encode()).hexdigest()

    @property
    def token(self):
        return hashlib.sha256(f"{self.fingerprint}:{self.platform}:{self.session}".encode()).hexdigest()

    def folder(self, root):
        path = Path(root) / "accounts" / self.fingerprint
        path.mkdir(parents=True, exist_ok=True)
        return path

    def data(self, plugin):
        from astrbot.core.utils.astrbot_path import get_astrbot_plugin_data_path
        return self.folder(Path(get_astrbot_plugin_data_path()) / plugin)

    def origin(self, target):
        if not _ID.fullmatch(target) or target in (".", ".."):
            raise ValueError("会话标识无效")
        kind = "GroupMessage" if target.endswith("@chatroom") else "FriendMessage"
        return f"{self.platform}:{kind}:{target}"


async def current(context, expected=None, *, event=None):
    try:
        platform = context.get_platform("aiocqhttp")
        meta = platform.meta()
        login = await asyncio.wait_for(platform.bot.get_login_info(), timeout=5)
        who = Identity(str(login.get("user_id") or "").strip(), str(meta.id or ""),
                       str(login.get("account_session") or ""))
        if (meta.name != "aiocqhttp" or not who.session or not who.platform
                or not _ID.fullmatch(who.account) or who.account.endswith("@chatroom")
                or (expected is not None and who != expected)):
            raise ValueError
        if event is not None:
            target = str(event.get_group_id() or event.get_sender_id() or "")
            if str(event.get_self_id()) != who.account or who.origin(target) != event.unified_msg_origin:
                raise ValueError
        return who
    except Exception as exc:
        raise PermissionError("请确认原微信已登录、授权有效，并重新打开此页。") from exc


async def contact_labels(context, who, *, groups):
    """Read display names and alternate nicknames for the same verified login."""
    bot = context.get_platform_inst(who.platform).bot
    key = "group_id" if groups else "user_id"
    getter = bot.get_group_list if groups else bot.get_friend_list
    rows = await asyncio.wait_for(getter(self_id=who.account, account_session=who.session), timeout=10)
    await current(context, who)
    labels = {}
    for row in rows:
        target = str(row.get(key) or "") if isinstance(row, dict) else ""
        if not _ID.fullmatch(target) or target in (".", "..") or target.endswith("@chatroom") != groups:
            continue
        nickname = str(row.get("nickname") or "").strip()
        name = str(row.get("group_name") or row.get("remark") or "").strip() or nickname or target
        labels[target] = (name, nickname if nickname != name else "")
    return labels


async def contacts(context, who, *, groups):
    labels = await contact_labels(context, who, groups=groups)
    return {target: label[0] for target, label in labels.items()}


def policy(who, target):
    groups = target.endswith("@chatroom")
    path = Path.cwd().parent.parent / "data/manager" / (
        "group-policies.json" if groups else "private-chat-policies.json")
    try:
        payload = json.loads(path.read_text("utf-8-sig"))
    except FileNotFoundError:
        return {}
    if payload["schema_version"] != 1:
        raise PermissionError("会话策略版本不匹配")
    return payload["accounts"].get(who.account, {}).get("groups" if groups else "contacts", {}).get(target, {})


def delivery_window(rule, now):
    limit = rule.get("daily_limit", 3)
    if (rule.get("bot_enabled", True) is not True or rule.get("scheduled_enabled", True) is not True
            or type(limit) is not int or not 1 <= limit <= 100):
        raise PermissionError("此聊天已关闭推送或额度为零")
    quiet = rule.get("quiet_hours", {})
    if quiet.get("enabled", False) is False:
        return None
    tz = quiet.get("timezone", "Asia/Shanghai")
    local = now.astimezone(CST if tz == "Asia/Shanghai" else ZoneInfo(tz))
    start = datetime.strptime(quiet.get("start", "22:00"), "%H:%M").time()
    end = datetime.strptime(quiet.get("end", "08:00"), "%H:%M").time()
    t = local.time()
    if start <= t < end or (start >= end and (t >= start or t < end)):
        return datetime.combine(local.date() + timedelta(days=t >= end), end, local.tzinfo)
    return None


class LeaseBook:
    """Persist a unique reservation before network I/O. Uncertain receipts stay reserved."""
    def __init__(self, path):
        self.path = path
        with closing(sqlite3.connect(path)) as db:
            db.execute("""CREATE TABLE IF NOT EXISTS reservations(
                target TEXT, run TEXT, day TEXT, state TEXT, PRIMARY KEY(target,run))""")
            db.execute("CREATE INDEX IF NOT EXISTS usage ON reservations(target,day)")

    def reserve(self, target, run, day, limit):
        with closing(sqlite3.connect(self.path, timeout=1)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            count = db.execute("SELECT count(*) FROM reservations WHERE target=? AND day=?",
                               (target, day)).fetchone()[0]
            if count >= limit:
                return False
            return db.execute("INSERT OR IGNORE INTO reservations VALUES(?,?,?,'unknown')",
                              (target, run, day)).rowcount == 1

    def finish(self, target, run, sent):
        with closing(sqlite3.connect(self.path, timeout=1)) as db, db:
            db.execute(("UPDATE reservations SET state='sent'" if sent else "DELETE FROM reservations")
                       + " WHERE target=? AND run=?", (target, run))


async def allowed(context, who, target, module, *, verify_contact=False):
    from astrbot.core.platform.wechat_group_policy import session_plugin_allowed
    session = who.origin(target)
    if verify_contact and target not in await contacts(context, who, groups=target.endswith("@chatroom")):
        raise PermissionError("未核实此群或好友，个人提醒需要先添加机器人为微信好友。")
    if not await session_plugin_allowed(context, session, module, account_id=who.account):
        raise PermissionError("请先在群聊或私聊管理中单独允许此功能。")
    await current(context, who)
    return session


async def deliver(context, who, target, module, run, message, *, still_active=lambda: True):
    from astrbot.core.platform.wechat_background_policy import send_background_message
    session = await allowed(context, who, target, module)
    book = LeaseBook(who.data("jiang_delivery") / "delivery.db")
    now = datetime.now(CST)
    rule = policy(who, target)
    if delivery_window(rule, now) or not still_active():
        raise PermissionError("处于安静时段或任务已取消")
    key = module + ":" + run
    if not book.reserve(target, key, now.date().isoformat(), rule.get("daily_limit", 3)):
        raise PermissionError("已达到本日上限或已预留本轮投递")
    try:
        await current(context, who)
        if not still_active() or delivery_window(policy(who, target), datetime.now(CST)):
            raise PermissionError("已停止推送")
        ok = await send_background_message(context, session, message, module, account_id=who.account,
                                           account_session=who.session, active=still_active)
    except PermissionError:
        book.finish(target, key, False)
        raise
    if not ok:
        raise RuntimeError("发送结果待核查")
    book.finish(target, key, True)
