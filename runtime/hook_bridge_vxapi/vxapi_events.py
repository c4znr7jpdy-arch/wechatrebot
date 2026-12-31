"""Normalize VXRobot 4.2.2.13 onData push events into hook_bridge NormalizedEvents."""
from __future__ import annotations

from collections.abc import Mapping
import re
import time
from typing import Any, NamedTuple
from urllib.parse import parse_qsl, urlsplit
import xml.etree.ElementTree as ET

from .event_normalizer import (
    IGNORED_PRIVATE_CONTACTS,
    extract_pat_participants,
    integer,
    scalar,
)
from .models import NormalizedEvent


_IGNORED_PRIVATE_EXACT = frozenset(
    {
        *IGNORED_PRIVATE_CONTACTS,
        "fmessage",
        "filehelper",
        "floatbottle",
        "medianote",
        "newsapp",
        "qmessage",
        "tmessage",
        "weibo",
        "qqmail",
        "brandsessionholder",
        "notifymessage",
        "mphelper",
        "weixingameservice",
    }
)


def _is_ignored_private_sender(conversation_id: str) -> bool:
    lowered = conversation_id.strip().lower()
    if not lowered:
        return True
    if lowered in _IGNORED_PRIVATE_EXACT:
        return True
    if lowered.startswith("gh_"):
        return True
    return False


_GROUP_XML_SENDER_PREFIX_RE = re.compile(
    r"^([^:\s<>]{1,128}):\s*\r?\n(?=\s*(?:<|&lt;|\S))",
    re.DOTALL,
)
_IGNORED_SYSTEM_WX_TYPES = frozenset({37, 51, 128})


def _split_group_raw_prefix(raw_msg: str) -> tuple[str, str]:
    """Strip ``wxid_sender:\\n`` that WeChat prepends to group XML payloads."""
    match = _GROUP_XML_SENDER_PREFIX_RE.match(raw_msg)
    if match is None:
        return "", raw_msg
    return match.group(1).strip(), raw_msg[match.end() :]


class IncomingPayment(NamedTuple):
    chat: str
    number: str
    stamp: int
    native_url: str = ""
    invalid_time: str = ""


def _transfer_fields(pay, sender, room, account, stamp) -> IncomingPayment | None:
    """10900 only accepts an original, pending transfer addressed to this login."""
    def values(*names):
        return [(node.text or "").strip() if not len(node) else None
                for node in pay if node.tag in names]

    # Never use a receipt, refund, a 32-digit transcationid or a packet URL.
    subtype = values("paysubtype")
    if subtype != ["1"]:
        return None
    if values("sendid", "nativeurl"):
        return None
    ids, expiries = values("transferid"), values("invalidtime")
    if (len(ids) != 1 or not re.fullmatch(r"[0-9]{31}", ids[0] or "")
            or len(expiries) != 1 or not re.fullmatch(r"[1-9][0-9]{9}", expiries[0] or "")
            or int(expiries[0]) <= max(stamp, time.time())):
        return None
    payers = values("payer_username", "payerusername")
    receivers = values("receiver_username", "receiverusername")
    if payers and payers != [sender]:
        return None
    # A group event's to_wxid identifies the local session, NOT the payee.
    if (room or receivers) and receivers != [account]:
        return None
    return IncomingPayment(room or sender, ids[0], stamp, invalid_time=expiries[0])


def payment_fields(payload: Mapping[str, Any], account: str) -> IncomingPayment | None:
    """Validate the native 2001 envelope before dispatching by app message type."""
    data = payload.get("data")
    if type(payload.get("type")) is not int or payload["type"] != 2001 or not isinstance(data, dict):
        return None
    sender, room = data.get("from_wxid"), data.get("room_wxid")
    raw, stamp, source = data.get("raw_msg"), data.get("create_time"), data.get("new_msg_id")
    if (
        type(data.get("wx_type")) is not int or data["wx_type"] != 49 or data.get("self_sent") is not False
        or not account or data.get("to_wxid") != account or sender == account
        or not isinstance(sender, str) or not re.fullmatch(r"[A-Za-z0-9_.-]{1,128}", sender)
        or _is_ignored_private_sender(sender)
        or not isinstance(room, str) or (room and not re.fullmatch(r"[0-9]{1,32}@chatroom", room))
        or not isinstance(source, str) or not re.fullmatch(r"[1-9][0-9]{0,19}", source)
        or int(source) >= 1 << 64 or type(stamp) is not int or not isinstance(raw, str) or len(raw) > 65536
        or data.get("msg") or "<!" in raw.replace("<![CDATA[", "")
        or any(scope.get(key) for scope in (payload, data) for key in (
            "is_history", "history", "is_replay", "replay", "is_forward", "forwarded",
            "is_forwarded", "forward", "is_quote", "quoted", "is_sync", "is_offline", "is_quoted",
        ))
    ):
        return None
    prefix, xml = _split_group_raw_prefix(raw)
    if prefix and (not room or prefix != sender):
        return None
    try:
        root = ET.fromstring(xml.strip())
    except (ET.ParseError, ValueError, LookupError):
        return None
    if root.tag != "msg" or any(node.tag in {
        "refermsg", "recorditem", "recordinfo", "forwardmsg",
    } for node in root.iter()):
        return None
    if any((node.text or "").strip() not in ("", "0") or len(node) for node in root.iter("forwardflag")):
        return None

    def single(parent, tag):
        nodes = parent.findall(tag)
        return nodes[0] if len(nodes) == 1 else None

    def field(parent, tag):
        node = single(parent, tag)
        return (node.text or "").strip() if node is not None and not len(node) else ""

    app = single(root, "appmsg")
    if app is None or field(app, "type") not in ("2000", "2001"):
        return None
    pay = single(app, "wcpayinfo")
    if (pay is None or len(root.findall(".//appmsg")) != 1
            or len(root.findall(".//wcpayinfo")) != 1
            or any((node.text or "").strip() not in ("", sender)
                   for node in root.iter("fromusername"))):
        return None
    if field(app, "type") == "2000":
        return _transfer_fields(pay, sender, room, account, stamp)
    if any((node.text or "").strip() or len(node) for node in root.iter("transferid")):
        return None
    number, native = field(pay, "sendid"), field(pay, "nativeurl")
    if (not re.fullmatch(r"[0-9]{8,64}", number) or len(native) > 4096
            or not native.startswith("wxpay://c2cbizmessagehandler/hongbao/receivehongbao?")
            or re.search(r"[\x00-\x20#\\]", native)):
        return None
    try:
        query = parse_qsl(urlsplit(native).query, keep_blank_values=True, max_num_fields=64)
    except ValueError:
        return None
    if [(k, v) for k, v in query if k.casefold() == "sendid"] != [("sendid", number)]:
        return None
    return IncomingPayment(room or sender, number, stamp, native_url=native)


def red_packet_fields(
    payload: Mapping[str, Any], account: str
) -> tuple[str, str, str, int] | None:
    payment = payment_fields(payload, account)
    if payment is None or not payment.native_url:
        return None
    return payment.chat, payment.number, payment.native_url, payment.stamp


def _revoke_target(xml: str) -> tuple[str, str]:
    """Only a real 2001 system notice can supply a replacement conversation."""
    if "<revokemsg" not in xml or "<!DOCTYPE" in xml:
        return "", ""
    try:
        root = ET.fromstring(xml.strip())
    except (ET.ParseError, ValueError, LookupError):
        return "", ""
    if root.tag != "sysmsg" or root.get("type") != "revokemsg":
        return "", ""
    nodes = root.findall("revokemsg")
    if len(nodes) != 1:
        return "", ""
    node = nodes[0]
    session = (node.findtext("session") or "").strip()
    original_id = (node.findtext("newmsgid") or "").strip()
    if len(node.findall("session")) != 1 or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}(?:@chatroom)?", session):
        session = ""
    if len(node.findall("newmsgid")) != 1 or not re.fullmatch(r"[1-9][0-9]{0,19}", original_id):
        original_id = ""
    return session, original_id


def _normalize_2001(
    payload: Mapping[str, Any],
    data: Mapping[str, Any],
    *,
    current_bot_wxid: str,
) -> list[NormalizedEvent]:
    from_wxid = scalar(data.get("from_wxid")).strip()
    to_wxid = scalar(data.get("to_wxid")).strip()
    room_wxid = scalar(data.get("room_wxid")).strip()
    wx_type = integer(data.get("wx_type"))
    msg_text = scalar(data.get("msg"))
    raw_msg = scalar(data.get("raw_msg"))
    self_sent = bool(data.get("self_sent"))
    create_time = integer(data.get("create_time"))
    msg_id = scalar(data.get("msg_id")).strip()
    new_msg_id = scalar(data.get("new_msg_id")).strip()
    message_id = new_msg_id or msg_id

    raw_mentions = data.get("at_user_list")
    mentions: tuple[str, ...] = (
        tuple(
            scalar(item).strip()
            for item in raw_mentions
            if scalar(item).strip()
        )
        if isinstance(raw_mentions, list)
        else ()
    )

    is_group = (
        bool(room_wxid)
        or from_wxid.endswith("@chatroom")
        or (self_sent and to_wxid.endswith("@chatroom"))
    )
    conversation_id = room_wxid or (
        to_wxid if (self_sent and to_wxid) else from_wxid
    )
    account_id = current_bot_wxid or (
        from_wxid if (self_sent and not from_wxid.endswith("@chatroom")) else to_wxid
    )

    # A self-revoke can arrive with both envelope endpoints equal to the bot.
    # Resolve it before populating the legacy aliases or recording history.
    revoke_source = ""
    if wx_type in {10000, 10002} and not room_wxid:
        _, xml = _split_group_raw_prefix(raw_msg or msg_text)
        session, revoke_source = _revoke_target(xml)
        explicit_room = next(
            (v for v in (from_wxid, to_wxid) if v.endswith("@chatroom")), ""
        )
        if explicit_room or session.endswith("@chatroom"):
            room_wxid = conversation_id = explicit_room or session
            is_group = True
        elif conversation_id in {"", account_id}:
            conversation_id = session or account_id

    prefix_sender = ""
    clean_raw_msg = raw_msg
    if is_group and raw_msg:
        prefix_sender, clean_raw_msg = _split_group_raw_prefix(raw_msg)

    if self_sent:
        sender_id = from_wxid or account_id
    elif is_group and (
        not from_wxid
        or from_wxid == conversation_id
        or from_wxid.endswith("@chatroom")
    ):
        sender_id = prefix_sender or from_wxid
    else:
        sender_id = from_wxid

    content = msg_text if wx_type == 1 else (clean_raw_msg or msg_text)

    # Embed legacy-compatible XML keys under raw["data"] with group sender
    # prefixes already stripped so downstream XML parsers (inbound_image,
    # inbound_file, inbound_card, parse_quoted_message, history_original)
    # operate seamlessly on 4.2.2.13 events.
    compat_data: dict[str, Any] = dict(data)
    if clean_raw_msg:
        compat_data["raw_msg"] = clean_raw_msg
        compat_data["content_xml"] = clean_raw_msg
    compat_data["content"] = content
    compat_data["real_content"] = content
    compat_data.setdefault("msgType", wx_type)
    compat_data.setdefault("newMsgId", new_msg_id)
    compat_data.setdefault("msgId", msg_id)
    compat_data.setdefault("createTime", create_time)
    compat_data["fromUserName"] = conversation_id
    compat_data["toUserName"] = account_id
    if room_wxid:
        compat_data["room_wxid"] = room_wxid
    compat_raw: dict[str, Any] = {
        **payload,
        "account_wxid": account_id,
        "data": compat_data,
    }

    if wx_type in _IGNORED_SYSTEM_WX_TYPES:
        return [
            NormalizedEvent(
                kind="ignored",
                account_id=account_id,
                conversation_id=conversation_id,
                sender_id=sender_id,
                message_type=wx_type,
                content=content,
                message_id=message_id,
                create_time=create_time,
                raw=compat_raw,
            )
        ]

    kind = "message"
    if not is_group and _is_ignored_private_sender(conversation_id):
        kind = "ignored"

    if wx_type in {10000, 10002}:
        mentions = ()
        xml_body = clean_raw_msg or content
        pat = extract_pat_participants(xml_body)
        if pat is not None and account_id and pat[1] == account_id and not self_sent:
            pat_sender, _patted = pat
            sender_id = pat_sender or sender_id
            wx_type = 1
            content = "[拍一拍]"
            mentions = (account_id,) if is_group else ()
            kind = "message"
        elif "<revokemsg" in xml_body.casefold():
            kind = "history"
            if conversation_id == account_id:
                if revoke_source and account_id:
                    # HistoryStore looks up the exact outbound receipt off-loop.
                    compat_raw["_vxapi_revoke_source"] = revoke_source
                else:
                    kind = "ignored"
        else:
            kind = "ignored"

    if (self_sent or (account_id and sender_id == account_id)) and kind != "history":
        kind = "ignored"

    return [
        NormalizedEvent(
            kind=kind,
            account_id=account_id,
            conversation_id=conversation_id,
            sender_id=sender_id,
            message_type=wx_type,
            content=content,
            mentions=mentions,
            message_id=message_id,
            create_time=create_time,
            raw=compat_raw,
        )
    ]


def normalize_vxapi_event(
    payload: Mapping[str, Any],
    *,
    current_bot_wxid: str = "",
) -> list[NormalizedEvent]:
    """Convert one vxapi.dll onData push event into zero or more NormalizedEvents."""
    event_type = integer(payload.get("type"), default=-1)
    raw_data = payload.get("data")
    data: Mapping[str, Any] = raw_data if isinstance(raw_data, Mapping) else {}

    if event_type == 1001:
        return [
            NormalizedEvent(
                kind="vxapi_ready",
                raw=dict(payload),
            )
        ]

    if event_type == 1002:
        return [
            NormalizedEvent(
                kind="vxapi_qrcode",
                raw=dict(payload),
            )
        ]

    if event_type == 1003:
        wxid = scalar(data.get("wxid")).strip()
        nickname = scalar(data.get("nickname")).strip()
        avatar = scalar(data.get("avatar")).strip()
        return [
            NormalizedEvent(
                kind="login",
                account_id=wxid,
                sender_name=nickname,
                wechat_name=nickname,
                member_avatar=avatar,
                raw=dict(payload),
            )
        ]

    if event_type == 1004:
        wxid = scalar(data.get("wxid")).strip() or current_bot_wxid
        return [
            NormalizedEvent(
                kind="logout",
                account_id=wxid,
                raw=dict(payload),
            )
        ]

    if event_type == 1101 or event_type == 3002:
        return []

    if event_type == 2001:
        return _normalize_2001(payload, data, current_bot_wxid=current_bot_wxid)

    if event_type == 3001:
        room_wxid = scalar(data.get("room_wxid")).strip()
        changes = data.get("changes")
        if not room_wxid or not isinstance(changes, list):
            return []
        events: list[NormalizedEvent] = []
        for change in changes:
            if not isinstance(change, Mapping):
                continue
            member_wxid = scalar(change.get("wxid")).strip()
            if not member_wxid:
                continue
            new_nick = scalar(change.get("new_nickname")).strip()
            events.append(
                NormalizedEvent(
                    kind="group_member_update",
                    account_id=current_bot_wxid,
                    conversation_id=room_wxid,
                    sender_id=member_wxid,
                    group_nickname=new_nick,
                    raw=dict(payload),
                )
            )
        return events

    if event_type == 3003:
        room_wxid = scalar(data.get("room_wxid")).strip()
        return (
            [
                NormalizedEvent(
                    kind="vxapi_group_added",
                    account_id=current_bot_wxid,
                    conversation_id=room_wxid,
                    raw=dict(payload),
                )
            ]
            if room_wxid
            else []
        )

    if event_type == 3004:
        room_wxid = scalar(data.get("room_wxid")).strip()
        return (
            [
                NormalizedEvent(
                    kind="vxapi_group_removed",
                    account_id=current_bot_wxid,
                    conversation_id=room_wxid,
                    raw=dict(payload),
                )
            ]
            if room_wxid
            else []
        )

    if event_type == 3005:
        room_wxid = scalar(data.get("room_wxid")).strip()
        removed = data.get("removed")
        if not room_wxid or not isinstance(removed, list):
            return []
        now = int(time.time())
        events = []
        for item in removed:
            if not isinstance(item, Mapping):
                continue
            member_wxid = scalar(item.get("wxid")).strip()
            if not member_wxid:
                continue
            events.append(
                NormalizedEvent(
                    kind="group_decrease",
                    account_id=current_bot_wxid,
                    conversation_id=room_wxid,
                    sender_id=member_wxid,
                    message_id=f"group_decrease:{room_wxid}:{member_wxid}",
                    create_time=now,
                    notice_sub_type="leave",
                    raw=dict(payload),
                )
            )
        return events

    if event_type == 3006:
        room_wxid = scalar(data.get("room_wxid")).strip()
        added = data.get("added")
        if not room_wxid or not isinstance(added, list):
            return []
        inviter = scalar(data.get("inviter")).strip()
        create_time = integer(data.get("create_time")) or int(time.time())
        msg_id = scalar(data.get("msg_id")).strip()
        events = []
        for item in added:
            if not isinstance(item, Mapping):
                continue
            member_wxid = scalar(item.get("wxid")).strip()
            if not member_wxid:
                continue
            nickname = scalar(item.get("nickname")).strip()
            events.append(
                NormalizedEvent(
                    kind="group_increase",
                    account_id=current_bot_wxid,
                    conversation_id=room_wxid,
                    sender_id=member_wxid,
                    sender_name=nickname,
                    wechat_name=nickname,
                    group_nickname="",
                    operator_id=inviter,
                    notice_sub_type="invite" if inviter else "approve",
                    message_id=":".join(
                        part
                        for part in ("group_increase", room_wxid, member_wxid, msg_id)
                        if part
                    ),
                    create_time=create_time,
                    raw=dict(payload),
                )
            )
        return events

    return [NormalizedEvent.unknown(payload, event_type)]
