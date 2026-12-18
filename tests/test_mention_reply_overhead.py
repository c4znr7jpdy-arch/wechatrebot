"""Replay the shipped reply path with fake I/O, without starting AstrBot or WeChat."""
from __future__ import annotations

import ast
import asyncio
from collections.abc import AsyncGenerator
from enum import Enum
import inspect
import json
import logging
import sys
import time
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import pytest

from test_hot_config_runtime import _runtime_function
from test_plugin_portability import _patched
from test_reply_trace_runtime import event, patched_engine, recorded_projection, records, traced
from test_voice_tool_delivery import patched_method, patched_plugins
from wechatrebot_manager import reply_trace_runtime as trace


@pytest.fixture(scope="module")
def learning(tmp_path_factory):
    folder = tmp_path_factory.mktemp("mention-learning")
    source = _patched(folder, "astrbot_plugin_self_learning",
                      "services/state/affection_manager.py", all_patches=True)
    tree = ast.parse(source)
    kind = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "InteractionType")
    ns = {"Enum": Enum, "logger": logging.getLogger("learning-test")}
    exec(compile(ast.Module(body=[kind], type_ignores=[]), "affection", "exec"), ns)
    manager = type("Affection", (), {
        name: _runtime_function(source, name, ns)
        for name in ("analyze_interaction_type", "_rule_based_interaction_analysis")
    })
    adapter = (folder / "core/framework_llm_adapter.py").read_text("utf8")
    return (manager, _runtime_function(adapter, "initialize_providers", ns),
            _runtime_function(adapter, "_set_filter_cache", {"time": time}))


@pytest.mark.parametrize("enabled,message,expected", [
    (False, "@小妹 再次测试", "chat"), (False, "你真棒", "compliment"),
    (False, "谢谢你", "thanks"), (False, "你好", "care"),
    (False, "看看操作系统版本", "chat"), (False, "6点见", "chat"),
    (False, "@好可爱 你好呀", "care"), (False, "查询垃圾分类", "chat"),
    (False, "有安全威胁吗", "chat"), (False, "你是白痴", "insult"),
    (False, "你去死", "insult"), (True, "再次测试", "help"),
])
def test_affection_obeys_realtime_switch(learning, enabled, message, expected):
    manager = learning[0]()
    manager.config = NS(enable_realtime_llm_filter=enabled)
    manager.get_current_mood = AsyncMock(return_value=None)
    manager._logger = logging.getLogger("affection-test")
    manager.llm_adapter = NS(has_filter_provider=Mock(return_value=True),
                             filter_chat_completion=AsyncMock(return_value=" HELP "))
    result = asyncio.run(manager.analyze_interaction_type("group", "user", message))
    assert result.value == expected
    assert manager.get_current_mood.await_count == int(enabled)
    assert manager.llm_adapter.has_filter_provider.call_count == int(enabled)
    assert manager.llm_adapter.filter_chat_completion.await_count == int(enabled)


def test_invalid_classification_does_not_log_payloads(learning, caplog):
    obj = learning[0]()
    obj.config = NS(enable_realtime_llm_filter=True)
    obj.get_current_mood = AsyncMock(return_value=None)
    obj._logger = logging.getLogger("affection-test")
    obj.llm_adapter = NS(has_filter_provider=lambda: True, filter_chat_completion=AsyncMock(
        return_value="![image](data:image/png;base64," + "SECRET" * 500_000 + ")"))
    with caplog.at_level(logging.INFO):
        result = asyncio.run(obj.analyze_interaction_type("group", "user", "你真棒 PRIVATE"))
    assert result.value == "compliment"
    assert "SECRET" not in caplog.text and "PRIVATE" not in caplog.text
    assert len(caplog.text) < 500


@pytest.mark.parametrize("selection,expected", [
    ("auto", "default"), ("explicit", "other"), ("image", "default"),
    ("missing", "default"), ("legacy", "legacy"), ("no-chat", None),
    ("bad-format", "default"), ("voice", "default"), ("embedding", "default"),
    ("old-image", "default"), ("old-string", "default"), ("old-text", "old-text"),
])
def test_text_tasks_never_route_to_image_endpoints(learning, monkeypatch, selection, expected):
    monkeypatch.setitem(sys.modules, "astrbot.core.provider.entities",
                        NS(ProviderType=NS(CHAT_COMPLETION=NS(value="chat"))))

    def provider(name, **settings):
        meta = NS(id=name, provider_type=NS(value="chat"))
        return NS(meta=lambda: meta, provider_config=settings)

    providers = {
        "bad-format": NS(meta=lambda: NS(id="bad", provider_type=NS(value="chat")), provider_config=35),
        "voice": provider("voice", service_kind="voice"), "embedding": provider("embedding", service_kind="embedding"),
        "old-string": provider("old-string", modalities="image,audio"),
        "old-text": provider("old-text", modalities="TEXT, image"),
        "image": provider("image", service_kind="image", modalities=["image"]),
        "old-image": provider("old-image", modalities=["image"]),
        "other": provider("other", service_kind="chat"),
        "default": provider("default", service_kind="chat", modalities=["text", "image"]),
        "legacy": provider("legacy"),
    }
    if selection == "no-chat":
        providers = {k: v for k, v in providers.items() if "image" in k}
    ctx = NS(get_all_providers=providers.values, get_provider_by_id=providers.get,
             get_using_provider=lambda: providers.get("default", providers["image"]))
    obj = NS(context=ctx)
    configured = {"auto": None, "explicit": "other"}.get(selection, selection)
    learning[1](obj, NS(filter_provider_id=configured, refine_provider_id=configured,
                        reinforce_provider_id=configured))
    bound = (obj.filter_provider, obj.refine_provider, obj.reinforce_provider)
    if expected is None:
        assert bound == (None, None, None) and obj._needs_lazy_init
    else:
        assert bound[0] is providers[expected]
        assert all(item is None or item.meta().id in {"other", "default", "legacy", "old-text"} for item in bound)
        if selection in {"auto", "explicit", "legacy"}:
            assert all(item is providers[expected] for item in bound)


@pytest.mark.parametrize("enabled,mode", [(False, "audio_only"), (True, "text_only"), (True, "audio_only")])
def test_inactive_voice_skips_io_but_active_voice_still_checks_grants(patched_plugins, enabled, mode):
    plugin = NS(plugin_config=NS(auto_tts_enabled=enabled, reply_mode=mode),
                _voice_allowed=AsyncMock(return_value=False), logger=Mock())
    auto = patched_method(patched_plugins, "auto_tts_reply")
    asyncio.run(auto(plugin, object()))
    assert plugin._voice_allowed.await_count == int(enabled and mode != "text_only")



class Request:
    pass


class Reply:
    def __init__(self, payload):
        self.payload = payload


def replay(directory, monkeypatch, actions, *, check=lambda _account: None, platform="aiocqhttp_hook41827"):
    """Execute the four shipped generator/scheduler boundaries, with only I/O stubbed out."""
    from wechatrebot_manager.licensing import runtime_guard as guard

    output = NS(calls=[], checks=[], decorated=[], sent=[], visits=[], agent=[])
    item = event(group=True)
    item.get_platform_id = lambda: platform
    item.get_self_id = lambda: "account"
    item.result = None
    item.get_result = lambda: item.result
    item.set_result = lambda value: setattr(item, "result", value)
    item.clear_result = lambda: item.set_result(None)
    item.stopped = False
    item.is_stopped = lambda: item.stopped
    item._has_send_oper = False
    item.call_llm = False
    item.is_at_or_wake_command = True
    output.event = item

    def require(account):
        output.checks.append(account)
        check(account)

    runtime = lambda: NS(require_core=require)
    monkeypatch.setattr(guard, "runtime_guard", runtime)
    ns = {"runtime_guard": runtime, "ProviderRequest": Request, "AsyncGenerator": AsyncGenerator,
          "asyncio": asyncio, "inspect": inspect, "logger": logging.getLogger("scheduler"),
          "CommandResult": Reply, "MessageEventResult": Reply, "star_map": {"plugin": NS(name="test")}}

    def load(file, function="process"):
        return _runtime_function((directory / "astrbot/core/pipeline" / file).read_text("utf8"), function, ns)

    ns["call_handler"] = load("context_utils.py", "call_handler")
    star = load("process_stage/method/star_request.py")
    process = load("process_stage/stage.py")
    dispatch = load("scheduler.py", "_process_stages")

    def make_handler(action):
        async def handler(evt):
            output.calls.append(action)
            if action == "stop":
                evt.stopped = True
            if action == "set":
                evt.set_result(Reply("manual"))
            if action == "request":
                return Request()
            if action == "command":
                return Reply("command")
            if action == "marker":
                return "marker"

        async def multiple(evt):
            output.calls.append(action)
            yield Reply("first")
            yield Reply("second")

        return NS(handler=multiple if action == "multiple" else handler,
                  handler_name=action, handler_full_name=action, handler_module_path="plugin")

    item.set_extra("activated_handlers", [make_handler(action) for action in actions])

    async def agent(evt):
        output.agent.append(evt.get_extra("provider_request"))
        evt.set_result(Reply("answer"))
        yield
        evt.clear_result()

    async def decorate(evt):
        output.visits.append("decorate")
        if evt.result:
            output.decorated.append(evt.result.payload)

    async def respond(evt):
        output.visits.append("send")
        if evt.result:
            output.sent.append(evt.result.payload)
            evt._has_send_oper = True

    stage = NS(ctx=NS(astrbot_config={"provider_settings": {}}),
               star_request_sub_stage=NS(process=lambda evt: star(None, evt)),
               agent_sub_stage=NS(process=agent))
    scheduler = NS(stages=[NS(process=lambda evt: process(stage, evt)),
                           NS(process=decorate), NS(process=respond)])
    scheduler._process_stages = lambda *args: dispatch(scheduler, *args)
    output.run = lambda: scheduler._process_stages(item)
    return output


@pytest.mark.parametrize("platform,visits,checks", [
    ("aiocqhttp_hook41827", 4, 15), ("other", 24, 25),
])
def test_empty_plugin_returns_and_one_actual_reply(patched_engine, monkeypatch, platform, visits, checks):
    result = replay(patched_engine, monkeypatch, ["silent"] * 10, platform=platform)
    asyncio.run(result.run())
    assert result.checks == ["account"] * checks
    assert result.calls == ["silent"] * 10
    assert result.visits == ["decorate", "send"] * (visits // 2)
    assert result.decorated == result.sent == ["answer"]
    assert result.agent == [None]


@pytest.mark.parametrize("action,replies", [
    ("command", ["command"]), ("multiple", ["first", "second"]),
    ("set", ["manual"]), ("request", ["answer"]), ("marker", ["answer"]),
])
def test_preserve_results_and_continuations(patched_engine, monkeypatch, action, replies):
    result = replay(patched_engine, monkeypatch, ["silent", action])
    asyncio.run(result.run())
    assert result.sent == result.decorated == replies
    if action == "request":
        assert len(result.agent) == 1 and isinstance(result.agent[0], Request)
    elif action == "marker":
        assert result.visits == ["decorate", "send"] * 3
    else:
        assert not result.agent


def test_stop_does_not_resume_other_plugins_or_model(patched_engine, monkeypatch):
    result = replay(patched_engine, monkeypatch, ["stop", "command"])
    asyncio.run(result.run())
    assert result.calls == ["stop"]
    assert result.sent == result.agent == []


@pytest.mark.parametrize("error", [PermissionError, asyncio.CancelledError])
def test_empty_return_rechecks_before_resuming_plugins(patched_engine, monkeypatch, error):
    def check(_account):
        if result.calls:
            raise error()

    result = replay(patched_engine, monkeypatch, ["silent", "command"], check=check)
    with pytest.raises(error):
        asyncio.run(result.run())
    assert result.checks == ["account", "account"]
    assert result.calls == ["silent"]
    assert result.agent == result.sent == result.visits == []



def test_large_or_missing_filter_output_is_not_retained(learning):
    owner = NS(_filter_cache={}, _filter_cache_max_size=2)
    for value in ("A" * 3_000_000, None, {}, "help"):
        learning[2](owner, "response", value)
        if value != "help":
            assert not owner._filter_cache
    assert owner._filter_cache["response"][1] == "help"


@pytest.mark.parametrize("delayed", ["stop", "result"])
def test_state_changes_during_guard_are_observed(patched_engine, monkeypatch, delayed):
    def check(_account):
        if len(result.checks) == 2:
            if delayed == "stop":
                result.event.stopped = True
            else:
                result.event.set_result(Reply("late"))

    result = replay(patched_engine, monkeypatch, ["silent"], check=check)
    asyncio.run(result.run())
    assert result.sent == ([] if delayed == "stop" else ["late"])
    assert not result.agent


def mention():
    item = event(group=True)
    item.get_self_id = lambda: "bot-private"
    item.get_messages = lambda: [type("At", (), {"qq": "bot-private"})()]
    item.get_sender_id = lambda: "sender-private"
    item.unified_msg_origin = "session-private"
    item.stop_event = Mock()
    item.is_stopped = lambda: False
    item.plugins_name = []
    trace.trace_received(item)
    return item


@pytest.mark.parametrize("present", [True, False])
def test_actual_entry_check_preserves_ledger_boundary_and_reports_only_real_work(tmp_path, traced, present):
    source = _patched(tmp_path, "astrbot_plugin_angel_heart", "roles/front_desk.py", all_patches=True)
    schedule = _runtime_function(source, "_schedule_group_debounce", {
        "logger": logging.getLogger("test.entry"), "time": time,
        "AngelHeartStatus": NS(OBSERVATION="present")})
    item = mention()
    ledger = NS(get_all_messages=lambda _: [{"timestamp": 1}, {"timestamp": 10}],
                organize_on_group_enter=Mock())
    ctx = NS(is_present=lambda _: present, conversation_ledger=ledger,
             transition_to_status=AsyncMock(), debounce_manager=NS(schedule=AsyncMock(return_value=None)))
    owner = NS(_ensure_message_id=lambda _: "secret-id", _check_and_handle_timeout=AsyncMock(),
               status_checker=NS(is_event_wake=lambda _: True), context=ctx,
               config_manager=NS(for_chat=lambda _: NS(enter_on_mention_only=True)))
    asyncio.run(schedule(owner, item))
    ctx.debounce_manager.schedule.assert_awaited_once()
    item.stop_event.assert_called_once()
    if present:
        ledger.organize_on_group_enter.assert_not_called()
        ctx.transition_to_status.assert_not_awaited()
    else:
        ledger.organize_on_group_enter.assert_called_once_with("session-private", keep_from_timestamp=10)
        ctx.transition_to_status.assert_awaited_once()
        assert item.get_extra("angelheart_group_enter_organized") is True
    assert [r["stage"] for r in records(traced) if r["phase"] == "end"] == (
        ["entry_check"] if present else ["entry_check", "organize", "transition"])


def test_real_response_hooks_and_decoration_are_timed_without_content(patched_engine, traced, tmp_path):
    owner = patched_engine / "astrbot/core"
    calls = []

    async def hook(evt, kind, *args):
        calls.append(kind)

    async def decorate(evt):
        calls.append("decorate")

    kinds = NS(OnLLMResponseEvent="response", OnAgentDoneEvent="done", OnDecoratingResultEvent="decorate")
    handler = NS(handler=decorate, handler_name="secret-plugin", handler_module_path="plug")
    registry = NS(get_handlers_by_event_type=lambda *a, **k: [handler])
    done = _runtime_function((owner / "astr_agent_hooks.py").read_text("utf8"), "on_agent_done",
                             {"call_event_hook": hook, "EventType": kinds})
    process = _runtime_function((owner / "pipeline/result_decorate/stage.py").read_text("utf8"), "process", {
        "EventType": kinds, "star_handlers_registry": registry, "star_map": {"plug": NS(name="test")},
        "ResultContentType": NS(STREAMING_RESULT=1, STREAMING_FINISH=2),
        "logger": logging.getLogger("test.hooks")})

    async def run():
        item = mention()
        item.get_result = lambda: NS(chain=["private-body"], result_content_type=2)
        with trace.trace_stage(item, "pipeline"):
            with trace.trace_mention_stage(item, "intake"):
                pass
            await done(None, NS(context=NS(event=item)), NS(reasoning_content="private-reasoning"))
            assert item.get_extra("_llm_reasoning_content") == "private-reasoning"
            assert not [value async for value in process(NS(content_safe_check_reply=False), item)]
            with trace.trace_stage(item, "send"):
                pass

    asyncio.run(run())
    assert calls == ["response", "done", "decorate"]
    view = recorded_projection(tmp_path, traced)
    assert view["complete"] and view["first_send_seconds"] is not None
    assert [row["code"] for row in view["stages"]] == ["received", "intake", "response_hooks", "decorate", "send"]
    payload = json.dumps(records(traced)) + json.dumps(view)
    assert "private" not in payload and "secret" not in payload


def test_only_direct_mentions_extend_traces_and_cancellation_propagates(traced):
    for item in (event(group=True), event(), NS(), None):
        with trace.trace_mention_stage(item, "intake"):
            pass
    assert not records(traced)
    item = mention()
    with pytest.raises(asyncio.CancelledError):
        with trace.trace_mention_stage(item, "decorate"):
            raise asyncio.CancelledError("secret")
    assert records(traced)[-1]["status"] == "cancelled"
    assert "secret" not in json.dumps(records(traced))
