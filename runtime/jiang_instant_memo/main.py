"""Local reminders use the original message and sender. The model cannot supply an identity."""
from __future__ import annotations

import asyncio
from collections import defaultdict
from datetime import datetime, timedelta
import hashlib
import re

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent, MessageChain, filter
from astrbot.api.star import Star
from astrbot.core.jiang.account import CST, allowed, contacts, current, deliver, delivery_window, policy
from astrbot.core.jiang.bili import chat
from astrbot.core.jiang.web import register
from astrbot.core.platform.wechat_group_policy import plugin_allowed

from .intent import Intent, parse
from .store import Notebook, Scope

MODULE = "jiang_instant_memo"
REPEATS = {"once":"单次","daily":"每日","workday":"周一至周五","weekly":"每周"}
PRIVATE_PROMPT = "群内不公开个人内容。请先添加机器人为好友，再在本群发起查询，结果将发送至本人私聊。"


def stamp(when):
    return when.astimezone(CST).strftime("%Y-%m-%d %H:%M")


def parse_date(value):
    when = datetime.strptime(value, "%Y-%m-%dT%H:%M").replace(tzinfo=CST)
    if when <= datetime.now(CST):
        raise ValueError("请选择未来的北京时间。")
    return when


def scope_for(who, row):
    return Scope(who.account, str(row["chat"]), str(row["creator"]))


def nonce(event):
    raw = event.message_obj
    value = str(getattr(raw, "message_id", "") or "")
    if not value:
        value = str(getattr(raw, "timestamp", "") or id(event))
    return hashlib.sha256(f"{value}\n{event.message_str}".encode()).hexdigest()


class InstantMemo(Star):
    def __init__(self, context):
        super().__init__(context)
        self.worker = None
        register(context, MODULE, self.manage)

    async def initialize(self):
        self.worker = asyncio.create_task(self.poll())

    async def terminate(self):
        if self.worker:
            self.worker.cancel()
            await asyncio.gather(self.worker, return_exceptions=True)

    def admin(self, who, origin, creator):
        if creator == who.account:
            return True
        # The WeChat bridge cannot reliably attest group roles. Use configured
        # robot administrators; never derive authority from a card or nickname.
        ids = self.context.get_config(origin).get("admins_id", [])
        return isinstance(ids, list) and creator in {str(value) for value in ids}

    async def manage(self, who, data):
        db = Notebook(who.data(MODULE))
        action = data["action"]
        if action == "rules":
            db.rules(who.account, data["rules"])
        elif action == "contacts":
            return {"contacts":await contacts(self.context, who, groups=data.get("groups") is True)}
        elif action == "add":
            target = str(data["target"])
            group = target.endswith("@chatroom")
            scope = Scope(who.account, target, who.account if group else target)
            task = Intent("reminder",data["text"],parse_date(data["when"]),data["repeat"],group)
            await self.recipient(who, scope, task)
            db.remind(scope, task, data["nonce"], admin=True, friend=not group)
        elif action in ("pause","resume","delete","edit"):
            scope = scope_for(who,data)
            key = int(data["id"])
            due = parse_date(data["when"]) if action == "edit" else None
            if action in ("resume","edit"):
                row = next((r for r in db.tasks(who.account,scope) if r["id"] == key), None)
                if not row:
                    raise ValueError("提醒不存在。")
                await self.recipient(who,scope,Intent("reminder",row["text"],repeat=row["repeat"],
                                                     group=row["target"].endswith("@chatroom")))
            db.change(scope,key,action,due,data.get("text") if due else None)
        elif action == "note":
            db.mutate(scope_for(who,data),int(data["id"]),data["op"],data.get("text"))
        elif action == "clean":
            selection = data["items"]
            if not data.get("confirmed") or not isinstance(selection,list) or len(selection)>200:
                raise ValueError("请确认要删除的备忘。")
            for row in selection:
                db.mutate(scope_for(who,row),int(row["id"]),"delete")
        elif action not in ("overview","search"):
            raise ValueError("未知的备忘操作。")
        return {"rules":db.rules(who.account), "tasks":db.tasks(who.account),
                "notes":db.search(who.account,str(data.get("keyword","")),str(data.get("chat_filter","")))}

    async def recipient(self, who, scope, task):
        if task.group and not scope.chat.endswith("@chatroom"):
            raise ValueError("请在目标群内发起群提醒。")
        if scope.chat.endswith("@chatroom") and (task.group or task.repeat != "once"):
            if not self.admin(who, who.origin(scope.chat), scope.creator):
                raise PermissionError("群公开或周期提醒仅限已核实的机器人管理员。")
        target = scope.chat if task.group else scope.creator
        await allowed(self.context, who, scope.chat, MODULE)
        await allowed(self.context, who, target, MODULE, verify_contact=True)
        delivery_window(policy(who,target), datetime.now(CST))
        return target

    @filter.event_message_type(filter.EventMessageType.ALL, priority=2_200_000)
    async def on_memo(self, event: AstrMessageEvent):
        if event.get_platform_name() != "aiocqhttp":
            return
        task = parse(event.message_str, datetime.now(CST))
        if not task:
            return
        event.stop_event()
        response = await self.execute(event, task)
        if response:
            event.is_at_or_wake_command = True
            await event.send(event.plain_result(response))

    @filter.llm_tool(name="instant_memo")
    async def instant_memo(self, event: AstrMessageEvent) -> str:
        """只按当前用户原消息执行速记、提醒和查询。不得用模型生成的身份、时间或目标代替用户授权。"""
        task = parse(event.message_str, datetime.now(CST))
        if not task:
            return "没有识别到明确的速记请求，请确认具体内容和时间。"
        return await self.execute(event, task)

    async def execute(self, event, task):
        if not await plugin_allowed(self.context,event,MODULE):
            return "此会话未开启速记备忘。"
        who = await current(self.context,event=event)
        creator = str(event.get_sender_id() or "")
        group = str(event.get_group_id() or "")
        scope = Scope(who.account,group or creator,creator)
        book = Notebook(who.data(MODULE))
        if not book.rules(who.account)["enabled"]:
            return "速记备忘已暂停。"
        key = nonce(event)
        try:
            if task.kind == "clarify":
                return "请补充明确的北京时间、提醒内容和对象，例如“明天上午9点提醒我交文件”。"
            if task.kind == "note":
                item = book.note(scope,task.text,key)
                return f"已记下，备忘 #{item}。"
            if task.kind in ("edit","delete","pin","unpin"):
                book.mutate(scope,task.item,task.kind,task.text)
                return f"已更新备忘 #{task.item}。"
            if task.kind in ("pause","resume","cancel"):
                book.change(scope,task.item,"delete" if task.kind=="cancel" else task.kind)
                return f"已更新提醒 #{task.item}。"
            if task.kind == "reminder":
                await self.recipient(who,scope,task)
                admin = self.admin(who,event.unified_msg_origin,creator)
                item = book.remind(scope,task,key,admin=admin,friend=not task.group)
                return (f"已设提醒 #{item} · 北京时间 {stamp(task.due)} · {REPEATS[task.repeat]} · "
                        + ("当前群" if task.group else "本人私聊"))
            if task.kind == "find":
                lines = [f"#{r['id']} {'[置顶] ' if r['pinned'] else ''}{r['text'][:240]}"
                         for r in book.notes(scope,task.text)[:10]]
            else:
                lines = [f"#{r['id']} {stamp(datetime.fromtimestamp(r['ready'],CST))} · {r['text'][:120]}"
                         for r in book.tasks(who.account,scope)[:10] if r["state"] != "done"]
            result = "\n".join(lines) or "本会话暂未找到符合的个人记录。"
            if not group:
                return result
            try:
                await allowed(self.context,who,creator,MODULE,verify_contact=True)
                await deliver(self.context,who,creator,MODULE,"lookup:"+key,MessageChain().message(result))
                return "查询结果已发到本人私聊。"
            except Exception:
                return PRIVATE_PROMPT
        except PermissionError:
            return "请核实本人好友关系、聊天发送权限和管理员身份。群内普通成员只能创建本人单次提醒。"
        except ValueError as exc:
            return str(exc)

    async def poll(self):
        while True:
            try:
                who = await current(self.context)
                book = Notebook(who.data(MODULE))
                now = datetime.now(CST)
                batches = defaultdict(list)
                if book.rules(who.account)["enabled"]:
                    for job in book.due(who.account,now):
                        batches[job["target"]].append(job)
                for target, jobs in batches.items():
                    for start in range(0,len(jobs),8):
                        await self.dispatch(who,book,target,jobs[start:start+8],now)
            except PermissionError:
                pass
            except Exception:
                logger.warning("备忘检查暂时失败，保留原提醒等待下一次检查。")
            await asyncio.sleep(20)

    async def dispatch(self,who,book,target,jobs,now):
        group = target.endswith("@chatroom")
        rules = book.rules(who.account)
        try:
            await allowed(self.context, who, target, MODULE, verify_contact=True)
            until = delivery_window(policy(who,target),now)
        except Exception:
            for job in jobs:
                book.defer(job,now+timedelta(minutes=5),"目标关系、账号或权限待核实")
            return
        claimed = []
        for job in jobs:
            if until and rules["quiet"] == "delay":
                book.defer(job,until,"安静时段顺延")
                continue
            try:
                await allowed(self.context,who,job["chat"],MODULE)
                if job["chat"].endswith("@chatroom") and (group or job["repeat"] != "once"):
                    if not self.admin(who,who.origin(job["chat"]),job["creator"]):
                        raise PermissionError
                if (not group and job["creator"] != target) or group and target != job["chat"]:
                    raise PermissionError
            except PermissionError:
                book.defer(job,now+timedelta(minutes=10),"来源会话或管理权限待核实")
                continue
            if not book.claim(job,now):
                book.defer(job,now+timedelta(minutes=5),"等待可用配额或规则恢复")
                continue
            if until or (group and now.timestamp()-job["ready"] > 300):
                book.finish(job,"skip",now)
            else:
                claimed.append(job)
        if not claimed:
            return

        def active():
            settings = book.rules(who.account)
            return settings["enabled"] and settings["groups" if group else "personal"] and all(
                book.active(j) and (not j["chat"].endswith("@chatroom") or
                (not group and j["repeat"] == "once") or self.admin(who,who.origin(j["chat"]),j["creator"]))
                for j in claimed)

        lines = [f"#{j['id']} {stamp(datetime.fromtimestamp(j['scheduled'],CST))} · {j['text']}" for j in claimed]
        message = "提醒 · 北京时间\n" + "\n".join(lines)
        if rules["polish"]:
            try:
                preface = await asyncio.wait_for(chat(self.context,who.origin(target),"",
                    "给一组到期待办写一句不超过二十字的中文提醒开场白，不添加具体时间、姓名或承诺。"),8)
                if re.fullmatch(r"[\u4e00-\u9fff，。！ ]{2,20}",preface.strip()):
                    message = preface.strip() + "\n" + message
            except Exception:
                pass
        run = ",".join(f"{j['id']}:{j['scheduled']}" for j in claimed)
        try:
            for job in claimed:
                await allowed(self.context,who,job["chat"],MODULE)
            await deliver(self.context,who,target,MODULE,"task:"+run,MessageChain().message(message),still_active=active)
        except PermissionError:
            outcome = "blocked"
        except Exception:
            outcome = "unknown"
        else:
            outcome = "sent"
        for job in claimed:
            book.finish(job,outcome,now)
