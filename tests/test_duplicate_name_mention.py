"""Regression tests for duplicate-nickname @mention disambiguation in AngelHeart."""
from __future__ import annotations

import asyncio
import importlib.util
import logging
from pathlib import Path
import sys
import time
from types import MethodType, SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import pytest

from test_hot_config_runtime import _runtime_function
from test_plugin_portability import _patched


ROOT = Path(__file__).parents[1]
PLUGIN = ROOT / "vendor/data/plugins/astrbot_plugin_angel_heart"


class Component(NS):
    pass


class At(Component):
    pass


class AtAll(At):
    pass


class Plain(Component):
    pass


class Reply(Component):
    pass


class File(Component):
    pass


class Image(Component):
    pass


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def patched_angel_heart(tmp_path_factory):
    # Apply every shipped AngelHeart patch in staging order.
    plugin_root = tmp_path_factory.mktemp("angel_heart")
    _patched(plugin_root, "astrbot_plugin_angel_heart", "roles/front_desk.py", all_patches=True)

    hits = _load_module("ah_test_message_hits", plugin_root / "core/utils/message_hits.py")

    def _convert_content(content):
        if isinstance(content, list):
            return "".join(
                str(item.get("text", ""))
                for item in content
                if isinstance(item, dict) and item.get("type") == "text"
            )
        return str(content or "")

    xml_source = (plugin_root / "core/utils/xml_formatter.py").read_text(encoding="utf-8-sig")
    xml_scope = {
        "format_relative_time": lambda _ts: "[刚刚]",
        "format_absolute_time": lambda _ts: "[10:06]",
        "convert_content_to_string": _convert_content,
    }
    xml_scope["build_image_attachment_text"] = _runtime_function(
        xml_source, "build_image_attachment_text", xml_scope
    )
    format_message_to_text = _runtime_function(xml_source, "format_message_to_text", xml_scope)

    status_source = (plugin_root / "core/angel_heart_status.py").read_text(encoding="utf-8-sig")
    status_scope = {
        "logger": logging.getLogger("test.ah.status"),
        "extract_plain_body_from_components": hits.extract_plain_body_from_components,
        "inspect_at_targets": hits.inspect_at_targets,
        "metadata_has_hit": hits.metadata_has_hit,
        "parse_pipe_phrases": hits.parse_pipe_phrases,
        "strip_other_at_mentions": hits.strip_other_at_mentions,
    }

    def make_status_checker(alias: str = "姜小妹"):
        cfg = NS(alias=alias, enter_on_mention_only=False, force_reply_when_summoned=True)
        checker = NS(
            config_manager=NS(for_chat=lambda _cid: cfg),
            _is_silenced=lambda _cid: False,
        )
        for fn in ("_alias_detection_enabled", "_detect_wake_word", "is_event_wake", "is_event_at_other_only"):
            setattr(checker, fn, MethodType(_runtime_function(status_source, fn, status_scope), checker))
        return checker

    front_source = (plugin_root / "roles/front_desk.py").read_text(encoding="utf-8-sig")
    front_scope = {
        "logger": logging.getLogger("test.ah.front"),
        "time": time,
        "At": At,
        "AtAll": AtAll,
        "Plain": Plain,
        "Reply": Reply,
        "File": File,
        "Image": Image,
        "AngelHeartStatus": NS(OBSERVATION="在场"),
        "PROCESS": "PROCESS",
        "KILL": "KILL",
        "build_message_metadata": hits.build_message_metadata,
        "extract_plain_body_from_components": hits.extract_plain_body_from_components,
        "inspect_at_targets": hits.inspect_at_targets,
        "parse_pipe_phrases": hits.parse_pipe_phrases,
        "parse_space_phrases": hits.parse_space_phrases,
    }

    def make_front(alias: str = "姜小妹", *, present: bool = True, enter_on_mention_only: bool = False):
        cfg = NS(
            alias=alias,
            focus_instructions="",
            enter_on_mention_only=enter_on_mention_only,
            force_reply_when_summoned=True,
        )
        stored: list[dict] = []
        ledger = NS(
            add_message=lambda _cid, msg: stored.append(msg),
            get_all_messages=lambda _cid: list(stored),
            organize_on_group_enter=Mock(),
        )
        debounce = NS(schedule=AsyncMock(return_value=None))
        ctx = NS(
            conversation_ledger=ledger,
            is_present=lambda _cid: present,
            transition_to_status=AsyncMock(),
            debounce_manager=debounce,
        )
        front = NS(
            context=ctx,
            config_manager=NS(for_chat=lambda _cid: cfg),
            status_checker=make_status_checker(alias),
            _get_event_message_id=lambda _evt: "msg-1",
            _ensure_message_id=lambda _evt: "msg-1",
            _normalize_sender_name=lambda _sid, name: name or "祈",
            _record_chat_source=lambda _cid, _evt: None,
            _check_and_handle_timeout=AsyncMock(),
        )
        for fn in ("cache_message", "_schedule_group_debounce"):
            setattr(front, fn, MethodType(_runtime_function(front_source, fn, front_scope), front))
        return front, stored, debounce

    decision_doc = (plugin_root / "prompts/modules/decision_logic.md").read_text(encoding="utf-8")
    return NS(
        hits=hits,
        format_message_to_text=format_message_to_text,
        make_status_checker=make_status_checker,
        make_front=make_front,
        decision_doc=decision_doc,
    )


def _make_event(components, *, self_id: str = "wxid_bot_b", sender_id: str = "wxid_qi"):
    extras: dict[str, object] = {}
    plain = "".join(c.text for c in components if isinstance(c, Plain))
    return NS(
        unified_msg_origin="aiocqhttp_hook41827:GroupMessage:12345@chatroom",
        get_self_id=lambda: self_id,
        get_sender_id=lambda: sender_id,
        get_sender_name=lambda: "祈",
        get_messages=lambda: list(components),
        get_message_outline=lambda: plain,
        get_timestamp=lambda: 1700000000.0,
        get_extra=lambda k, d=None: extras.get(k, d),
        set_extra=lambda k, v: extras.__setitem__(k, v),
        stop_event=Mock(),
        is_at_or_wake_command=False,
    )


@pytest.mark.parametrize("alias,text,other_name", [
    ("姜小妹", "@姜小妹\u2005说话", ""),
    ("姜小妹", "@姜小妹 说话", ""),
    ("姜小妹", "@姜小妹", ""),
    ("姜小妹", "@姜小妹，说话", ""),
    ("小妹", "@姜小妹\u2005说话", ""),
    ("小妹", "@姜小妹 说话", ""),
    ("姜 小妹", "@姜 小妹 说话", "姜 小妹"),
])
def test_duplicate_name_at_other_does_not_wake_or_schedule_bot(
    patched_angel_heart, monkeypatch, alias: str, text: str, other_name: str
) -> None:
    from wechatrebot_manager import reply_trace_runtime
    monkeypatch.setitem(sys.modules, "astrbot.core.wechat_reply_trace", reply_trace_runtime)

    front, stored, debounce = patched_angel_heart.make_front(alias=alias, present=True)
    event = _make_event([At(qq="wxid_bot_a", name=other_name), Plain(text=text)])

    asyncio.run(front.cache_message(event.unified_msg_origin, event))
    assert len(stored) == 1
    msg = stored[0]
    assert msg["is_at_self"] is False
    assert msg["at_other_only"] is True
    assert not patched_angel_heart.hits.metadata_has_hit(msg["metadata"], "at_self")
    assert not patched_angel_heart.hits.metadata_has_hit(msg["metadata"], "alias")
    assert front.status_checker.is_event_wake(event) is False
    assert front.status_checker.is_event_at_other_only(event) is True

    # Fallback path without cached metadata must also refuse to wake.
    raw_event = _make_event([At(qq="wxid_bot_a", name=other_name), Plain(text=text)])
    assert front.status_checker.is_event_wake(raw_event) is False
    assert front.status_checker.is_event_at_other_only(raw_event) is True

    # Scheduling must stop the event without calling debounce or Secretary.
    asyncio.run(front._schedule_group_debounce(event))
    debounce.schedule.assert_not_awaited()
    event.stop_event.assert_called_once()

    # Formatted ledger line must mark that the @ targeted someone else.
    msg["chat_id"] = event.unified_msg_origin
    rendered = patched_angel_heart.format_message_to_text(msg, alias=alias)
    assert "[仅@其他群友，非你]" in rendered
    assert "[仅@其他群友，非你]" in patched_angel_heart.decision_doc


def test_at_self_or_both_duplicate_bots_still_wakes(patched_angel_heart, monkeypatch) -> None:
    from wechatrebot_manager import reply_trace_runtime
    monkeypatch.setitem(sys.modules, "astrbot.core.wechat_reply_trace", reply_trace_runtime)

    for components in (
        [At(qq="wxid_bot_b", name=""), Plain(text="@姜小妹\u2005说话")],
        [At(qq="wxid_bot_a", name=""), At(qq="wxid_bot_b", name=""), Plain(text="@姜小妹\u2005@姜小妹\u2005说话")],
        [Reply(sender_id="wxid_bot_b"), At(qq="wxid_bot_a", name=""), Plain(text="@姜小妹\u2005说话")],
    ):
        front, stored, debounce = patched_angel_heart.make_front(alias="姜小妹", present=True)
        event = _make_event(components)
        asyncio.run(front.cache_message(event.unified_msg_origin, event))
        assert stored[0]["is_at_self"] is True
        assert stored[0]["at_other_only"] is False
        assert front.status_checker.is_event_wake(event) is True
        assert front.status_checker.is_event_at_other_only(event) is False
        asyncio.run(front._schedule_group_debounce(event))
        debounce.schedule.assert_awaited_once()


def test_at_different_user_plus_explicit_bot_alias_in_body_still_wakes(
    patched_angel_heart, monkeypatch
) -> None:
    from wechatrebot_manager import reply_trace_runtime
    monkeypatch.setitem(sys.modules, "astrbot.core.wechat_reply_trace", reply_trace_runtime)

    front, stored, debounce = patched_angel_heart.make_front(alias="姜小妹", present=True)
    event = _make_event([At(qq="wxid_zhangsan", name="张三"), Plain(text="@张三\u2005姜小妹在吗")])
    asyncio.run(front.cache_message(event.unified_msg_origin, event))
    assert patched_angel_heart.hits.metadata_has_hit(stored[0]["metadata"], "alias")
    assert front.status_checker.is_event_wake(event) is True
    asyncio.run(front._schedule_group_debounce(event))
    debounce.schedule.assert_awaited_once()


def test_plain_text_alias_without_at_component_still_wakes(
    patched_angel_heart, monkeypatch
) -> None:
    from wechatrebot_manager import reply_trace_runtime
    monkeypatch.setitem(sys.modules, "astrbot.core.wechat_reply_trace", reply_trace_runtime)

    front, stored, debounce = patched_angel_heart.make_front(alias="姜小妹", present=False)
    event = _make_event([Plain(text="姜小妹 说话")])
    asyncio.run(front.cache_message(event.unified_msg_origin, event))
    assert stored[0]["at_other_only"] is False
    assert patched_angel_heart.hits.metadata_has_hit(stored[0]["metadata"], "alias")
    assert front.status_checker.is_event_wake(event) is True
    asyncio.run(front._schedule_group_debounce(event))
    debounce.schedule.assert_awaited_once()
