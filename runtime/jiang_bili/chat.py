"""Current-chat operations shared by direct messages and the native AI tool."""
import asyncio
import html
import re

from astrbot.core.jiang.account import allowed, current
from astrbot.core.platform.wechat_group_policy import plugin_allowed

from .store import Feed

MODULE = "jiang_bili"
SCOPES = {"video": "仅视频", "article": "视频与专栏", "all": "全部动态"}
HELP = (
    "B 站订阅仅在当前会话生效\n"
    "B站订阅12345 或 b站订阅 12345 全部动态\n"
    "也可填写空间链接或准确昵称。默认仅视频，可选视频与专栏、全部动态。\n"
    "B站订阅列表 · B站我的订阅 · B站退订12345\n"
    "同群多人订阅只推一次，退订仅移除自己。"
)


def label(value):
    return " ".join(str(value or "").split())[:60]


async def find_users(keyword):
    from bilibili_api.search import SearchObjectType, search_by_type
    data = await search_by_type(keyword=keyword, search_type=SearchObjectType.USER)
    found = {}
    for item in data.get("result") or []:
        if not isinstance(item, dict):
            continue
        uid = str(item.get("mid") or "")
        name = label(html.unescape(re.sub(r"<[^>]*>", "", str(item.get("uname") or ""))))
        if name and re.fullmatch("[1-9][0-9]{0,18}", uid):
            found[uid] = name
    return found


async def resolve(task, db, target, sender):
    if task.value.isdigit():
        return task.value, ""
    if task.action == "remove":
        matches = {r["uid"]: r["name"] for r in db.chat_rows(target, sender) if r["mine"]}
    else:
        matches = await asyncio.wait_for(find_users(task.value), 10)
    exact = [uid for uid, name in matches.items() if name.casefold() == task.value.casefold()]
    if len(exact) == 1:
        return exact[0], ""
    if task.action == "remove":
        return None, "未找到唯一匹配的个人订阅，请发送「B站我的订阅」后按 UID 退订。"
    candidates = "\n".join(f"{label(name)} · UID {uid}" for uid, name in list(matches.items())[:5])
    return None, "未能唯一确认 UP 主，请发送「B站订阅 数字UID」。" + ("\n" + candidates if candidates else "")


def listing(db, target, sender, mine):
    rows = [r for r in db.chat_rows(target, sender) if not mine or r["mine"]]
    if not rows:
        return "你在当前会话还没有订阅 UP 主。" if mine else "当前会话还没有订阅 UP 主。"
    lines = ["我的 B 站订阅" if mine else "当前会话的 B 站订阅"]
    for row in rows:
        state = "已暂停" if row["paused"] else SCOPES[row["scope"]]
        lines.append(f"{label(row['name'])} · UID {row['uid']} · {state}")
    return "\n".join(lines)


async def execute(context, event, task, read_feed, *, source):
    if event.get_platform_name() != "aiocqhttp" or not await plugin_allowed(context, event, MODULE):
        raise PermissionError
    who = await current(context, event=event)
    sender = str(event.get_sender_id() or "").strip()
    target = str(event.get_group_id() or sender)
    if not sender or sender.endswith("@chatroom"):
        raise PermissionError
    await allowed(context, who, target, MODULE)
    if task.action == "help":
        return HELP
    db = Feed(who.data(MODULE))
    if task.action in ("list", "mine"):
        return listing(db, target, sender, task.action == "mine")
    uid, prompt = await resolve(task, db, target, sender)
    await current(context, who, event=event)
    if not uid:
        return prompt

    async def recheck():
        if not await plugin_allowed(context, event, MODULE):
            raise PermissionError
        await allowed(context, who, target, MODULE, verify_contact=task.action == "add")
        await current(context, who, event=event)

    if task.action == "remove":
        await recheck()
        result = db.leave(uid, target, sender)
        if result == "missing":
            return f"你在当前会话没有订阅 UID {uid}，其他订阅未变。"
        return f"已退订 UID {uid}。" + ("其他订阅仍会收到推送。" if result == "shared" else "")

    display = label(getattr(event, "get_sender_name", lambda: "")()) or sender
    await recheck()
    joined = db.join_existing(uid, target, sender, display, source)
    if joined is None:
        name, face, items = await asyncio.wait_for(read_feed(uid, who, profile=True), 18)
        if not task.value.isdigit() and label(name).casefold() != task.value.casefold():
            return f"昵称与资料不一致，请核对后按 UID 订阅。候选 UID {uid}。"
        await recheck()
        joined = db.subscribe(uid, name, face, target, task.option, False, items,
                              sender=sender, display=display, source=source)
    row = next(r for r in db.chat_rows(target, sender) if r["uid"] == uid)
    state = "已订阅" if joined else "你已订阅过"
    hint = "，当前会话已暂停推送" if row["paused"] else ""
    if row["scope"] != task.option:
        hint += "，沿用当前会话的推送范围"
    return f"{state} {label(row['name'])}（UID {uid}）· {SCOPES[row['scope']]}{hint}。"
