"""Subscription writes always come from one explicit request in the current message."""
from dataclasses import dataclass
import re


@dataclass(frozen=True)
class Request:
    action: str
    value: str = ""
    option: str = ""


_BILI = r"(?:b\s*站|哔哩哔哩|bilibili)"
_TWITTER = r"(?:推特|twitter(?![A-Za-z0-9_])|X(?![A-Za-z0-9_])(?:平台)?)"
_START = r"(?:请|麻烦)?\s*(?:帮我|帮忙|给我|为我|给本群|给这个群|在本群|在当前群|我想要?)?\s*"
_ACTION = r"(?P<action>取消订阅|取消关注|退订|取关|订阅|关注|追更)"
_LIST = r"(?:看看|查看|列出|查一下|查询)?\s*(?:本群|这个群|当前会话)?(?:的)?\s*"
_CANCEL = {"取消订阅", "取消关注", "退订", "取关"}
_SCOPES = {"全部动态": "all", "全部": "all", "动态": "all", "视频与专栏": "article",
           "仅视频": "video", "视频": "video", "更新": "video", "投稿": "video"}
_MODES = {"卡片": "card", "文字": "text", "截图": "screenshot"}


def message(event):
    """The engine strips the bot mention and optional wake prefix from message_str."""
    for part in getattr(getattr(event, "message_obj", None), "message", []) or []:
        if type(part).__name__ == "AtAll" or (
            type(part).__name__ == "At" and str(part.qq) != str(event.get_self_id())
        ):
            return ""
    raw = str(event.message_str or "").strip()
    if len(raw) > 300 or "\n" in raw or "\r" in raw:
        return ""
    return raw.removeprefix("/").strip().rstrip("。！!").strip()


def _match(text, site, noun):
    # Anchor both orders. A mention inside a question, quote or negation is not consent.
    for pattern in (rf"{site}\s*{_ACTION}", rf"{_ACTION}\s*(?:一下\s*)?{site}"):
        match = re.fullmatch(_START + pattern + rf"\s*(?:一下\s*)?(?:的\s*)?(?:{noun}\s*)?[:：]?\s*(.*)", text, re.I)
        if match:
            return ("remove" if match["action"] in _CANCEL else "add"), match[2].strip()
    return None


def bili_request(text):
    if re.fullmatch(_START + _LIST + _BILI + r"\s*(?:订阅帮助|帮助)", text, re.I):
        return Request("help")
    if re.fullmatch(_START + _LIST + rf"(?:{_BILI}\s*我的订阅|我的\s*{_BILI}\s*订阅)(?:列表)?", text, re.I):
        return Request("mine")
    if re.fullmatch(_START + _LIST + rf"(?:{_BILI}\s*(?:订阅列表|列表|订阅了哪些\s*UP\s*主)|"
                    rf"订阅了哪些\s*{_BILI}\s*UP\s*主)[？?]?", text, re.I):
        return Request("list")
    match = _match(text, _BILI, r"UP\s*主|博主")
    if not match:
        # “订阅 UP 主 12345” includes an explicit creator type and identifier.
        short = re.fullmatch(_START + _ACTION + r"\s*(?:一下\s*)?UP\s*主\s*(.+)", text, re.I)
        if short:
            match = ("remove" if short["action"] in _CANCEL else "add"), short[2].strip()
    if not match:
        return None
    action, value = match
    if not value:
        return Request("help")
    if re.search(r"[？吗呢]|怎么|如何|示例|教程|不要|别订阅|其他群|到.{0,15}群|发给", value.split("?", 1)[0]):
        return None
    if value in {"功能", "命令", "设置", "用法", "方法", "说明", "这个人", "这个", "他", "她", "上面那个"}:
        return Request("help")
    scope = "video"
    suffix = re.fullmatch(r"(.+?)(?:\s+|的\s*)(全部动态|全部|动态|视频与专栏|仅视频|视频|更新|投稿)", value)
    if suffix:
        value, scope = suffix[1].strip(), _SCOPES[suffix[2]]
    uid = re.fullmatch(r"(?:UID\s*[:：]?\s*)?([1-9][0-9]{0,18})", value, re.I)
    link = re.fullmatch(r"(?:https?://)?space\.bilibili\.com/([1-9][0-9]{0,18})(?:[/?#]\S*)?", value, re.I)
    if uid or link:
        return Request(action, (uid or link)[1], scope)
    if re.fullmatch(r"@?[\w.·-]{1,40}", value) and not value.lstrip("@").isdigit():
        return Request(action, value.lstrip("@"), scope)
    return Request("help")


def twitter_request(text):
    if re.fullmatch(_START + _LIST + _TWITTER + r"\s*(?:订阅列表|列表|关注列表)", text, re.I):
        return Request("list")
    match = _match(text, _TWITTER, r"账号|推主|博主")
    if not match:
        return None
    action, value = match
    user = re.fullmatch(r"@?([A-Za-z0-9_]{1,15})(?:\s*的(?:推文|更新|动态))?(?:\s+(文字|卡片|截图))?", value)
    if not user or (action == "remove" and user[2]):
        return None
    return Request(action, user[1], _MODES.get(user[2], ""))
