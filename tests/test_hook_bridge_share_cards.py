"""Inbound WeChat AppMsg share and mini-program cards must reach link parsing."""
from __future__ import annotations

import asyncio
from html import escape
import json
import re
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import pytest

from test_hook_bridge_outbound_policy_patch import patched_bridge, patched_modules
from test_office_integration import office_bridge
from test_plugin_portability import PROJECT_PLUGINS, _function, _patched


BILI_SHORT_URL = "https://b23.tv/abc123XYZ?share_source=weixin&share_medium=android"
BILI_BV = "BV1xx411c7mD"
BILI_AVID = "113698842411234"
GROUP_ID = "51632940287@chatroom"


def _appmsg_xml(
    *,
    app_type: int,
    title: str = "吳亦凡监狱中的近况被曝！",
    des: str = "UP主：竹林咸话\n播放：54.5万",
    url: str = "",
    lowurl: str = "",
    dataurl: str = "",
    appname: str = "哔哩哔哩",
    appid: str = "wx2a416286e96100ed",
    weapp_appid: str = "",
    weapp_username: str = "",
    pagepath: str = "",
    extra_appmsg: str = "",
    cdata_url: bool = False,
    raw_url: bool = False,
) -> str:
    url_node = ""
    if url:
        if cdata_url:
            url_node = f"<url><![CDATA[{url}]]></url>"
        elif raw_url:
            url_node = f"<url>{url}</url>"
        else:
            url_node = f"<url>{escape(url)}</url>"
    lowurl_node = f"<lowurl>{escape(lowurl)}</lowurl>" if lowurl else ""
    dataurl_node = f"<dataurl>{escape(dataurl)}</dataurl>" if dataurl else ""
    weapp_node = ""
    if weapp_appid or weapp_username or pagepath:
        weapp_parts = []
        if weapp_username:
            weapp_parts.append(f"<username>{escape(weapp_username)}</username>")
        if weapp_appid:
            weapp_parts.append(f"<appid>{escape(weapp_appid)}</appid>")
        if pagepath:
            weapp_parts.append(f"<pagepath><![CDATA[{pagepath}]]></pagepath>")
        weapp_node = "<weappinfo>" + "".join(weapp_parts) + "</weappinfo>"
    appinfo = f"<appinfo><version>1</version><appname>{escape(appname)}</appname></appinfo>" if appname else ""
    return (
        f'<msg><appmsg appid="{escape(appid)}" sdkver="0">'
        f"<title>{escape(title)}</title>"
        f"<des>{escape(des)}</des>"
        f"<type>{app_type}</type>"
        f"{url_node}{lowurl_node}{dataurl_node}{weapp_node}{extra_appmsg}"
        f"</appmsg>{appinfo}</msg>"
    )


def _normalize_and_encode(bridge, tmp_path, *, xml: str, field: str = "content", sender: str = "wxid_trq1c905eckq22"):
    data = {
        "fromUserName": GROUP_ID,
        "toUserName": "wxid_bot",
        "msgType": 49,
        "newMsgId": "12908",
        "createTime": 1797917834,
        "member_info": {"userName": sender, "nickName": "姜小妹"},
        field: xml,
    }
    payload = {
        "event_type": 2004,
        "account_wxid": "wxid_bot",
        "data": data,
    }
    event = bridge.app.normalize_event(payload)
    assert event.kind == "message"
    assert event.message_type == 49
    assert event.sender_id == sender

    application = object.__new__(bridge.app.BridgeApplication)
    application.state = bridge.app.BridgeState(600, 256)
    application._active_native_downloads = 0
    application._native_download_generation = 0
    application.settings = NS(
        media_root=tmp_path,
        media_max_bytes=100_000,
        request_timeout_seconds=0.02,
        file_download_timeout_seconds=0.02,
    )
    application.hook = NS(download_file=AsyncMock())

    prepared = asyncio.run(application._prepare_inbound_media(event))
    application.hook.download_file.assert_not_awaited()
    assert prepared is event
    assert prepared.media_path is None
    return bridge.message_codec.encode_inbound(prepared, "wxid_bot", 9001)


def _load_extract_json_url():
    source = (PROJECT_PLUGINS / "astrbot_plugin_parser/core/utils.py").read_text(encoding="utf-8")
    from urllib.parse import unquote

    namespace = {
        "json": json,
        "re": re,
        "Any": object,
        "unquote": unquote,
    }
    namespace["URL_RE"] = re.compile(r"https?://[^\s\"'<>\\]+")
    namespace["_iter_json_string_values"] = _function(source, "_iter_json_string_values", namespace)
    namespace["_clean_embedded_url"] = _function(source, "_clean_embedded_url", namespace)
    return _function(source, "extract_json_url", namespace)


@pytest.mark.parametrize(
    "app_type,url,expected_url,extra",
    [
        pytest.param(4, BILI_SHORT_URL, BILI_SHORT_URL, {}, id="bili-app-type4-short-link"),
        pytest.param(5, BILI_SHORT_URL, BILI_SHORT_URL, {}, id="bili-link-type5-short-link"),
        pytest.param(
            4,
            f"https://www.bilibili.com/video/{BILI_BV}?share_source=weixin&share_medium=android",
            f"https://www.bilibili.com/video/{BILI_BV}?share_source=weixin&share_medium=android",
            {"raw_url": True},
            id="bili-type4-unescaped-ampersand",
        ),
        pytest.param(
            5,
            "https://b23.tv/cdata123?a=1&amp;b=2",
            "https://b23.tv/cdata123?a=1&b=2",
            {"cdata_url": True},
            id="bili-type5-cdata-escaped-ampersand",
        ),
        pytest.param(
            4,
            "",
            f"https://m.bilibili.com/video/{BILI_BV}",
            {"lowurl": f"https://m.bilibili.com/video/{BILI_BV}"},
            id="bili-lowurl-fallback",
        ),
        pytest.param(
            3,
            "https://music.163.com/song?id=123456",
            "https://music.163.com/song?id=123456",
            {"appname": "网易云音乐"},
            id="music-type3-card",
        ),
        pytest.param(
            76,
            "https://y.music.163.com/m/song?id=654321",
            "https://y.music.163.com/m/song?id=654321",
            {"appname": "网易云音乐"},
            id="music-video-type76-card",
        ),
        pytest.param(
            5,
            "https://v.douyin.com/itsMDM8TgTs/",
            "https://v.douyin.com/itsMDM8TgTs/",
            {"appname": "抖音"},
            id="douyin-type5-card",
        ),
    ],
)
def test_share_cards_encode_as_onebot_json_with_extractable_url(
    office_bridge, tmp_path, app_type, url, expected_url, extra
):
    xml = _appmsg_xml(app_type=app_type, url=url, **extra)
    encoded = _normalize_and_encode(office_bridge, tmp_path, xml=xml)

    assert len(encoded["message"]) == 1
    segment = encoded["message"][0]
    assert segment["type"] == "json"
    card_payload = json.loads(segment["data"]["data"])
    assert card_payload["url"] == expected_url
    assert card_payload["meta"]["news"]["jumpUrl"] == expected_url

    extract_json_url = _load_extract_json_url()
    assert extract_json_url(card_payload) == expected_url


@pytest.mark.parametrize(
    "field,transform",
    [
        pytest.param("content", lambda x: f"wxid_trq1c905eckq22:\n<?xml version=\"1.0\"?>\n{x}", id="group-prefixed-content"),
        pytest.param("content_xml", lambda x: escape(x), id="escaped-content-xml"),
        pytest.param("real_content", lambda x: x, id="real-content"),
    ],
)
def test_group_prefix_and_escaped_xml_variants_decode_cleanly(office_bridge, tmp_path, field, transform):
    xml = _appmsg_xml(app_type=4, url=BILI_SHORT_URL)
    encoded = _normalize_and_encode(office_bridge, tmp_path, xml=transform(xml), field=field)
    segment = encoded["message"][0]
    assert segment["type"] == "json"
    extract_json_url = _load_extract_json_url()
    assert extract_json_url(json.loads(segment["data"]["data"])) == BILI_SHORT_URL


@pytest.mark.parametrize(
    "app_type,pagepath,fallback_url,expected_url",
    [
        pytest.param(
            33,
            f"pages/video/video.html?bvid={BILI_BV}&amp;p=2",
            "https://mp.weixin.qq.com/mp/waerrpage?appid=wx7564fd5313d24844&type=upgrade#wechat_redirect",
            f"https://www.bilibili.com/video/{BILI_BV}?p=2",
            id="bili-miniprogram-bvid-and-page",
        ),
        pytest.param(
            36,
            f"pages/video/index?avid={BILI_AVID}&amp;share_source=weixin",
            "https://mp.weixin.qq.com/mp/waerrpage?appid=wx7564fd5313d24844&type=upgrade#wechat_redirect",
            f"https://www.bilibili.com/video/av{BILI_AVID}",
            id="bili-miniprogram-avid",
        ),
        pytest.param(
            33,
            "pages/live/live.html?roomid=22637261",
            "",
            "https://live.bilibili.com/22637261",
            id="bili-miniprogram-live",
        ),
        pytest.param(
            33,
            "pages/opus/opus.html?id=987654321",
            "",
            "https://www.bilibili.com/opus/987654321",
            id="bili-miniprogram-opus",
        ),
        pytest.param(
            33,
            "pages/dynamic/detail?id=987654321",
            "",
            "https://t.bilibili.com/987654321",
            id="bili-miniprogram-dynamic",
        ),
        pytest.param(
            33,
            "pages/article/article.html?id=123456",
            "",
            "https://www.bilibili.com/read/cv123456",
            id="bili-miniprogram-article",
        ),
        pytest.param(
            36,
            "pages/redirect/index?url=https%3A%2F%2Fb23.tv%2Ffromweapp",
            "https://mp.weixin.qq.com/mp/waerrpage?appid=wx123&type=upgrade",
            "https://b23.tv/fromweapp",
            id="miniprogram-embedded-url",
        ),
    ],
)
def test_bilibili_and_generic_miniprogram_cards_resolve_target_url(
    office_bridge, tmp_path, app_type, pagepath, fallback_url, expected_url
):
    xml = _appmsg_xml(
        app_type=app_type,
        url=fallback_url,
        weapp_appid="wx7564fd5313d24844",
        weapp_username="gh_cb5e5529f950@app",
        pagepath=pagepath,
    )
    encoded = _normalize_and_encode(office_bridge, tmp_path, xml=xml)
    assert encoded["message"][0]["type"] == "json"
    extract_json_url = _load_extract_json_url()
    assert extract_json_url(json.loads(encoded["message"][0]["data"]["data"])) == expected_url


@pytest.mark.parametrize(
    "xml",
    [
        pytest.param(
            _appmsg_xml(app_type=2000, title="微信转账", url="https://b23.tv/should-not-parse"),
            id="wechat-transfer",
        ),
        pytest.param(
            _appmsg_xml(app_type=2001, title="微信红包", url="https://b23.tv/should-not-parse"),
            id="wechat-redpacket",
        ),
        pytest.param(
            _appmsg_xml(
                app_type=19,
                title="聊天记录",
                url="https://b23.tv/should-not-parse",
                extra_appmsg="<recorditem>https://b23.tv/nested</recorditem>",
            ),
            id="merged-chat-history",
        ),
        pytest.param(
            _appmsg_xml(
                app_type=5,
                title="伪造记录",
                url="https://b23.tv/should-not-parse",
                extra_appmsg="<recorditem>nested</recorditem>",
            ),
            id="type5-with-recorditem",
        ),
        pytest.param(
            _appmsg_xml(
                app_type=33,
                title="外卖订单",
                appname="某外卖小程序",
                appid="wx0000000000000000",
                weapp_appid="wx0000000000000000",
                weapp_username="gh_000000000000@app",
                pagepath="pages/order/detail?id=123456&aid=654321",
                url="https://mp.weixin.qq.com/mp/waerrpage?appid=wx0000000000000000&type=upgrade#wechat_redirect",
            ),
            id="non-bili-miniprogram-waerrpage-only",
        ),
        pytest.param(
            _appmsg_xml(app_type=5, title="危险协议", url="javascript:alert(1)"),
            id="javascript-url",
        ),
        pytest.param(
            _appmsg_xml(app_type=5, title="本地文件", url="file:///C:/Windows/win.ini"),
            id="file-url",
        ),
        pytest.param(
            '<!DOCTYPE msg [<!ENTITY xxe "bad">]>' + _appmsg_xml(app_type=5, url=BILI_SHORT_URL),
            id="doctype-rejected",
        ),
        pytest.param(
            "<msg><appmsg><title>broken",
            id="malformed-xml",
        ),
    ],
)
def test_non_share_or_unsafe_appmsgs_fall_back_to_placeholder(office_bridge, tmp_path, xml):
    encoded = _normalize_and_encode(office_bridge, tmp_path, xml=xml)
    assert encoded["message"] == [{"type": "text", "data": {"text": "[文件或应用消息]"}}]


def test_end_to_end_bilibili_card_triggers_parser_and_passes_group_policy(
    office_bridge, patched_modules, tmp_path
):
    xml = _appmsg_xml(
        app_type=4,
        title="年度总结：吳亦凡监狱中的近况被曝！",
        des="UP主：竹林咸话\n播放：54.5万",
        url=BILI_SHORT_URL,
        appname="哔哩哔哩",
    )
    encoded = _normalize_and_encode(office_bridge, tmp_path, xml=xml)

    class Plain:
        def __init__(self, text):
            self.text = text

    class At:
        def __init__(self, qq):
            self.qq = qq

    class Json:
        def __init__(self, data):
            self.data = json.loads(data) if isinstance(data, str) else data

    class Reply:
        def __init__(self, chain):
            self.chain = chain

    chain = [Json(seg["data"]["data"]) for seg in encoded["message"] if seg["type"] == "json"]
    assert len(chain) == 1

    class Event:
        def __init__(self):
            self.chain = chain
            # Card messages emit Json only, so message_str stays empty and never
            # falsely triggers "总结" / "省流" auto-summary from the video title.
            self.message_str = ""
            self.unified_msg_origin = f"aiocqhttp_hook41827:GroupMessage:{GROUP_ID}"
            self.is_at_or_wake_command = False
            self.message_obj = NS(raw_message={"self_id": "wxid_bot"})

        def get_messages(self):
            return self.chain

        def get_self_id(self):
            return "wxid_bot"

        def get_group_id(self):
            return GROUP_ID

        def get_sender_id(self):
            return "wxid_trq1c905eckq22"

        def is_private_chat(self):
            return False

    source = _patched(tmp_path, "astrbot_plugin_parser", "main.py", all_patches=True)
    extract_json_url = _load_extract_json_url()

    class FakeBiliParser:
        def __init__(self):
            self.login = NS(bind=lambda _who: _NullCtx())
            self.parse = AsyncMock(
                return_value=NS(
                    url=f"https://bilibili.com/{BILI_BV}",
                    get_resource_id=lambda: BILI_BV,
                )
            )

    class _NullCtx:
        def __enter__(self):
            return None

        def __exit__(self, *_args):
            return False

    fake_bili = FakeBiliParser()
    identity = NS(account="wxid_bot", session="sess-1", token="tok-1")
    namespace = {
        "filter": NS(
            event_message_type=lambda *_: lambda method: method,
            EventMessageType=NS(ALL="all"),
        ),
        "re": re,
        "logger": Mock(),
        "At": At,
        "Plain": Plain,
        "Json": Json,
        "Reply": Reply,
        "AiocqhttpMessageEvent": Event,
        "BilibiliParser": FakeBiliParser,
        "extract_json_url": extract_json_url,
        "current": AsyncMock(return_value=identity),
        "parse_video": lambda value: (BILI_BV, 1) if BILI_BV in str(value) else None,
    }
    on_message = _function(source, "on_message", namespace)

    policy = patched_modules.policy.OutboundGroupPolicy(tmp_path / "group-policies.json")
    delivered = []

    async def send_parse_result(target_event, result):
        decision = await policy.authorize(
            target_event.get_self_id(),
            target_event.get_group_id(),
            delivery="reply",
            wake=target_event.is_at_or_wake_command,
        )
        assert decision.allowed, decision.message
        delivered.append(result.url)

    recent_puts = []
    plugin = NS(
        context=object(),
        cfg=NS(whitelist=[], blacklist=[], require_at_in_group=True),
        key_pattern_list=[("b23.tv", re.compile(r"b23\.tv/[A-Za-z\d\._?%&+\-=/#]+"))],
        parser_map={"b23.tv": fake_bili},
        debouncer=NS(hit_link=Mock(return_value=False), hit_resource=Mock(return_value=False)),
        sender=NS(send_parse_result=AsyncMock(side_effect=send_parse_result)),
        arbiter=NS(compete=AsyncMock()),
        summary=NS(
            requested=lambda message: bool(re.search(r"总结|省流|归纳|章节笔记|概括", message or "")),
            recent=NS(put=lambda key, ref: recent_puts.append((key, ref))),
        ),
        send_summary=AsyncMock(),
    )

    event = Event()
    asyncio.run(on_message(plugin, event))

    fake_bili.parse.assert_awaited_once()
    assert fake_bili.parse.await_args.args[0] == "b23.tv"
    assert delivered == [f"https://bilibili.com/{BILI_BV}"]
    assert recent_puts == [
        (("wxid_bot", "sess-1", event.unified_msg_origin, "wxid_trq1c905eckq22"), (BILI_BV, 1))
    ]
    plugin.send_summary.assert_not_awaited()
    assert event.is_at_or_wake_command is False


def test_share_card_json_segment_is_ignored_by_repeater(office_bridge, tmp_path):
    xml = _appmsg_xml(app_type=4, url=BILI_SHORT_URL)
    encoded = _normalize_and_encode(office_bridge, tmp_path, xml=xml)
    assert encoded["message"][0]["type"] == "json"

    repeater_source = (PROJECT_PLUGINS / "jiang_repeater/main.py").read_text(encoding="utf-8")
    ns = {
        "re": re,
        "json": json,
        "_COMMAND_PREFIXES": ("/", "\\", "#"),
        "_PLAIN_COMMAND_RE": re.compile(r"$^"),
        "_INTERNAL_TEXT_MARKERS": (),
        "_SYSTEM_MEDIA_PLACEHOLDERS": frozenset({"[文件或应用消息]"}),
        "_QUOTED_IMAGE_FAILURE": "[引用图片下载失败]",
        "_UNSUPPORTED_MESSAGE_RE": re.compile(r"$^"),
    }
    ns["_component_type"] = _function(repeater_source, "_component_type", ns)
    ns["_get_message_components"] = _function(repeater_source, "_get_message_components", ns)
    ns["_contains_quote_metadata"] = _function(repeater_source, "_contains_quote_metadata", ns)
    ns["_is_system_media_placeholder"] = _function(repeater_source, "_is_system_media_placeholder", ns)
    repeat_block_reason = _function(repeater_source, "_repeat_block_reason", ns)

    event = NS(
        get_sender_id=lambda: "wxid_trq1c905eckq22",
        get_self_id=lambda: "wxid_bot",
        get_messages=lambda: [NS(type="json", data=json.loads(encoded["message"][0]["data"]["data"]))],
        is_at_or_wake_command=False,
    )
    assert repeat_block_reason(event, "") == "empty"
    assert repeat_block_reason(event, "吳亦凡监狱中的近况被曝！") == "non_plain_component"


def test_resolved_bilibili_card_urls_match_real_bilibili_parser_patterns():
    import ast

    source = (PROJECT_PLUGINS / "astrbot_plugin_parser/core/parsers/bilibili/__init__.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    patterns: list[tuple[str, re.Pattern[str]]] = []
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        for dec in node.decorator_list:
            if (
                isinstance(dec, ast.Call)
                and isinstance(dec.func, ast.Name)
                and dec.func.id == "handle"
                and len(dec.args) == 2
                and all(isinstance(arg, ast.Constant) and isinstance(arg.value, str) for arg in dec.args)
            ):
                patterns.append((dec.args[0].value, re.compile(dec.args[1].value)))
    patterns.sort(key=lambda item: -len(item[0]))
    assert patterns

    for url in (
        BILI_SHORT_URL,
        f"https://www.bilibili.com/video/{BILI_BV}",
        f"https://www.bilibili.com/video/{BILI_BV}?p=2",
        f"https://www.bilibili.com/video/av{BILI_AVID}",
        "https://live.bilibili.com/22637261",
        "https://www.bilibili.com/opus/987654321",
        "https://t.bilibili.com/987654321",
        "https://www.bilibili.com/read/cv123456",
    ):
        matched = next(
            ((kw, pat.search(url)) for kw, pat in patterns if kw in url and pat.search(url)),
            None,
        )
        assert matched is not None, f"BilibiliParser did not match {url}"
