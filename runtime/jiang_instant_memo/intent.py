"""Conservative parsing of Chinese notes and unambiguous Beijing-time reminders."""
from dataclasses import dataclass
from datetime import datetime, timedelta
import re


@dataclass(frozen=True)
class Intent:
    kind: str
    text: str = ""
    due: datetime | None = None
    repeat: str = "once"
    group: bool = False
    item: int = 0


def next_due(previous, repeat, now):
    if repeat == "once":
        return None
    if repeat not in ("daily", "workday", "weekly"):
        raise ValueError("重复规则无效。")
    step = 7 if repeat == "weekly" else 1
    periods = max(1, (now - previous).days // step)
    candidate = previous + timedelta(days=step * periods)
    while candidate <= now or (repeat == "workday" and candidate.weekday() >= 5):
        candidate += timedelta(days=step)
    return candidate


def number(value):
    if value.isdigit():
        return int(value)
    digits = "零一二三四五六七八九"
    value = value.replace("两", "二")
    if "十" in value:
        left, right = value.split("十")
        return (digits.index(left) if left else 1) * 10 + (digits.index(right) if right else 0)
    return digits.index(value)


def parse(message, now):
    text = (message or "").strip().lstrip("/").strip()
    if not text or len(text) > 2000:
        return None
    if match := re.fullmatch(r"(?:请|帮我|请帮我)?(?:记一下|记住|记一笔|记下来|速记|添加备忘|备忘录)[,，：:\s]*(.+)", text, re.S):
        return Intent("note", match[1].strip())
    if match := re.fullmatch(r"(?:查备忘|找备忘|我的备忘(?:录)?|查看备忘录|帮我找上次的|查找备忘)[,，：:\s]*(.*)", text):
        return Intent("find", match[1].strip())
    if match := re.fullmatch(r"(删除|置顶|取消置顶|修改)(?:备忘|笔记)(?:录)?\s*#?(\d{1,12})\s*(?:为|改成|[:：])?\s*(.*)", text):
        return Intent({"删除":"delete","修改":"edit","置顶":"pin","取消置顶":"unpin"}[match[1]],
                      match[3], item=int(match[2]))
    if text in ("我的提醒", "查看提醒", "提醒列表"):
        return Intent("tasks")
    if match := re.fullmatch(r"(取消|删除|暂停|恢复)提醒\s*#?(\d{1,12})",text):
        return Intent({"取消":"cancel","删除":"cancel","暂停":"pause","恢复":"resume"}[match[1]],item=int(match[2]))
    if "提醒" not in text:
        return None
    before, _, body = text.partition("提醒")
    before = re.sub(r"^(?:请帮我|请|帮我)", "", before)
    group = bool(re.search(r"在群(?:里|内)|群里|本群",before) or re.match(r"(?:大家|全群|群里|所有人)",body))
    before = re.sub(r"在群(?:里|内)|群里|本群", "", before)
    before = re.sub(r"\s+", "", before)
    body = re.sub(r"^(?:我|大家|全群|群里|所有人)?[,，：:\s]*", "", body).strip()
    if len(before) > 32 or (before and not re.search(r"后|周|天|日|点|分|:|：|晚|早|时|月", before)):
        return None
    unsure = Intent("clarify")
    if not body or re.match(r"(?:他|她|他们|她们|其他群|别的群)", body):
        return unsure
    try:
        if before == "半小时后":
            return Intent("reminder",body,now+timedelta(minutes=30),group=group)
        if match := re.fullmatch(r"([0-9零一二三四五六七八九两十]{1,5})(分钟|小时|天)后",before):
            minutes = number(match[1]) * {"分钟":1,"小时":60,"天":1440}[match[2]]
            if 1 <= minutes <= 525600:
                return Intent("reminder",body,now+timedelta(minutes=minutes),group=group)
            return unsure
        found = re.fullmatch(r"(今天|明天|后天|每天|每日|工作日|每个工作日|每周[一二三四五六日天]|(?:\d{4}年)?\d{1,2}月\d{1,2}日)?"
                             r"(上午|早上|中午|下午|晚上)?([0-9一二三四五六七八九十两]{1,3})(?:[点时](半|\d{1,2}分?)?|[：:](\d{2}))",before)
        if not found:
            return unsure
        day, period, hour, minute, colon = found.groups()
        hh = number(hour)
        mm = 30 if minute == "半" else int((minute or colon or "0").rstrip("分"))
        if period in ("下午","晚上","中午") and 1 <= hh < 12:
            hh += 12
        due = now.replace(hour=hh,minute=mm,second=0,microsecond=0)
        repeat = "once"
        if day in ("每天","每日","工作日","每个工作日"):
            repeat = "workday" if "工作日" in day else "daily"
            if due <= now:
                due += timedelta(days=1)
            while repeat == "workday" and due.weekday() >= 5:
                due += timedelta(days=1)
        elif day and day.startswith("每周"):
            repeat = "weekly"
            weekday = "一二三四五六日".index(day[-1].replace("天","日"))
            due += timedelta(days=(weekday - now.weekday()) % 7)
            if due <= now:
                due += timedelta(days=7)
        elif day and "月" in day:
            parts = [int(x) for x in re.findall(r"\d+",day)]
            due = due.replace(year=parts[0] if len(parts) == 3 else now.year,month=parts[-2],day=parts[-1])
        else:
            due += timedelta(days={"明天":1, "后天":2}.get(day,0))
        if due <= now:
            return unsure
        return Intent("reminder",body,due,repeat,group)
    except (ValueError,OverflowError):
        return unsure
