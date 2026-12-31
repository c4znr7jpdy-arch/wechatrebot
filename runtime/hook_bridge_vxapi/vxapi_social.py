"""Typed VXAPI operations for the manager. No raw payloads from the UI."""
from __future__ import annotations

from pathlib import Path
import re
import tempfile


def _text(value, limit=256, *, required=True):
    if not isinstance(value, str) or len(value) > limit or (required and not value.strip()):
        raise ValueError("invalid value")
    return value.strip()


def _id(value, group=False):
    pattern = r"[0-9]+@chatroom" if group else r"[A-Za-z0-9_.-]+"
    if not re.fullmatch(pattern, _text(value)):
        raise ValueError("invalid identifier")
    return value


def _role(data, account):
    owner = str(data.get("owner_wxid") or "")
    flag = data.get("is_owner")
    if owner and isinstance(flag, bool) and flag != (owner == account):
        return "unknown"
    if flag is True or owner == account:
        return "owner"
    if not owner and flag is not False:
        return "unknown"
    matches = [m for m in data.get("members", []) if m.get("wxid") == account]
    if len(matches) != 1 or type(matches[0].get("is_admin")) is not bool:
        return "unknown"
    return "admin" if matches[0]["is_admin"] else "member"


def _file(value, video=False):
    path = Path(_text(value, 4096))
    if not path.is_absolute() or str(path).startswith(("//", "\\\\")):
        raise ValueError("local files only")
    suffix = path.suffix.lower()
    if suffix not in ((".mp4",) if video else (".jpg", ".jpeg")):
        raise ValueError("invalid file")
    if not path.is_file() or not 0 < path.stat().st_size <= (100 if video else 20)*1024*1024:
        raise ValueError("invalid file size")
    with path.open("rb") as f:
        head = f.read(12)
    if not (head[4:8] == b"ftyp" if video else head.startswith(b"\xff\xd8\xff")):
        raise ValueError("invalid media")
    return str(path)


async def _sns_picture(call, p):
    """SDK 10770, using only fixed files in the manager's temporary directory."""
    handle, key = _text(p["handle"], 64), _text(p["key"], 32)
    size = p["enclen"]
    if not re.fullmatch(r"wrb-sns-[a-z0-9_]{8}", handle):
        raise ValueError("invalid image handle")
    if not re.fullmatch(r"[0-9]{1,20}|0x[0-9a-fA-F]{1,16}", key):
        raise ValueError("invalid image metadata")
    if int(key, 16 if key.startswith("0x") else 10) >= 2**64:
        raise ValueError("invalid image metadata")
    root = Path(tempfile.gettempdir()).resolve() / handle
    source, target = root / "cdn.bin", root / "image.jpg"
    if (source.resolve(strict=True) != source or not source.is_file() or source.stat().st_nlink != 1
            or target.exists() or target.is_symlink() or target.resolve() != target):
        raise ValueError("invalid image files")
    length = source.stat().st_size
    if type(size) is not int or not 0 <= size <= length or not 0 < length <= 12 * 1024 * 1024:
        raise ValueError("invalid image length")
    data = await call(10770, {"cdn_path": str(source), "key": key,
                              "enclen": size, "save_path": str(target)})
    if (not target.is_file() or target.resolve() != target or target.stat().st_nlink != 1
            or Path(data.get("file_path") or "") != target or target.stat().st_size != data.get("size")
            or not 0 < target.stat().st_size <= 12 * 1024 * 1024):
        raise ValueError("image not confirmed")
    return {"ready": True}


async def dispatch_social(hook, account, p, current):
    async def call(code, fields):
        if not await current(account):
            raise ValueError("account changed")
        result = await hook._call(code, fields, timeout=80 if code == 10760 else 30)
        return hook._require_ok_data(code, result)

    op = p["action"]
    if op in ("pin", "fold"):
        target = _text(p["user_id"])
        _id(target, target.endswith("@chatroom"))
        if type(p["enabled"]) is not bool:
            raise ValueError("invalid state")
        await call(10621 if op == "pin" else 10622, {"user_id": target, op: p["enabled"]})
        return {"accepted": True}
    if op in ("room", "add", "rename", "notice"):
        room = _id(p["room_wxid"], True)
        data = await call(10310, {"room_wxid": room})
        if data.get("room_wxid") != room:
            raise ValueError("room changed")
        role = _role(data, account)
        members = [{key: m.get(key) for key in ("wxid", "is_admin", "is_friend")}
                   for m in data.get("members", []) if isinstance(m, dict)]
        if op == "room":
            return {"role": role, "members": members}
        if op == "add":
            member = _id(p["member_wxid"])
            if member == account or not any(m["wxid"] == member and m["is_friend"] is False for m in members):
                raise ValueError("relationship unknown")
            perm = p.get("moments_permission", 0)
            if type(perm) is not int or perm not in (0, 1):
                raise ValueError("invalid permission")
            fields = {"room_wxid": room, "member_wxid": member, "moments_permission": perm,
                      "verify_msg": _text(p.get("verify_msg", ""), 500, required=False)}
            if not perm and "moments_state" in p:
                value = p["moments_state"]
                if type(value) is not int or value not in (0, 1, 3):
                    raise ValueError("invalid restriction")
                fields["moments_state"] = value
            result = await call(10223, fields)
            if not result.get("v3"):
                raise ValueError("request not confirmed")
            return {"requested": True}
        if role not in ("owner", "admin"):
            raise ValueError("missing role")
        key = "nickname" if op == "rename" else "content"
        await call(10351 if op == "rename" else 10353,
                   {"room_wxid": room, key: _text(p["content"], 64 if op == "rename" else 4000)})
        return {"accepted": True}
    if op == "sns_picture":
        return await _sns_picture(call, p)
    if op == "feed":
        fields = {k: _text(p.get(k, ""), 8192, required=False) for k in ("cursor", "token")}
        if p.get("wxid"):
            fields["wxid"] = _id(p["wxid"])
        data = await call(10711 if "wxid" in fields else 10701, fields)
        if not isinstance(data.get("feeds"), list):
            raise ValueError("missing feed")
        return {k: data.get(k) for k in ("feeds", "cursor", "token")}
    if op in ("detail", "like", "comment"):
        feed = _text(p["feed_id"], 32)
        if not re.fullmatch(r"[0-9]+|0x[0-9A-Fa-f]+", feed):
            raise ValueError("invalid feed")
        if op == "detail":
            data = await call(10780, {"feed_ids": [feed]})
            return {"feeds": data.get("feeds", [])}
        fields = {"feed_id": feed}
        if op == "like":
            if type(p["liked"]) is not bool:
                raise ValueError("invalid like")
            fields["liked"] = p["liked"]
        else:
            fields["content"] = _text(p["content"], 1000)
        await call(10721 if op == "like" else 10731, fields)
        return {"accepted": True}
    if op == "publish":
        images = p.get("images", [])
        video = p.get("video")
        if not isinstance(images, list) or len(images)>9 or (images and video):
            raise ValueError("invalid media")
        fields = {"text": _text(p.get("text", ""), 10000, required=not (images or video)),
                  "type": "text", "privacy_type": 1}
        if video:
            fields.update(type="video", video_path=_file(video, True))
        elif images:
            fields.update(type="image", image_path=[_file(t) for t in images])
        data = await call(10760, fields)
        return {"feed_id": _text(str(data.get("feed_id") or ""))}
    raise ValueError("unsupported action")
