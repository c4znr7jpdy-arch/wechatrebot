"""Run the shipped tool loop against controllable offline searches."""
from __future__ import annotations

import asyncio
from contextlib import suppress
import json
import logging
from pathlib import Path
import sys
import time
import traceback
from types import MethodType, SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest

from test_hot_config_runtime import _runtime_function
from test_reply_trace_runtime import event, patched_engine, records
from wechatrebot_manager import reply_trace_runtime as trace, search_batch_runtime as search
from wechatrebot_manager.reply_policy_runtime import mark_web_search_turn, is_web_search_turn


WEB = "web_search_tavily"
EXTRACT = "tavily_extract_web_page"
TOOLS = "astrbot.core.tools.web_search_tools"


class Text:
    def __init__(self, s):
        self.text = s


class Result:
    def __init__(self, name):
        self.content = [Text(name)]


class Message(NS):
    def message(self, value):
        self.text = value
        return self


class Stopped(Exception):
    pass


@pytest.fixture
def agent(patched_engine, monkeypatch, caplog):
    core = patched_engine / "astrbot/core"
    src = (core / "agent/runners/tool_loop_agent_runner.py").read_text("utf8")
    assert (core / "wechat_search_batch.py").read_text("utf8") == Path(search.__file__).read_text("utf8")
    monkeypatch.setitem(sys.modules, TOOLS, NS(WEB_SEARCH_TOOL_NAMES=[WEB, EXTRACT]))
    monkeypatch.setitem(sys.modules, "astrbot.core.wechat_reply_trace", trace)
    monkeypatch.setitem(sys.modules, "astrbot.core.wechat_search_batch", search)
    monkeypatch.setitem(sys.modules, "astrbot.core.message.message_event_result", NS(MessageChain=Message))
    caplog.set_level(logging.INFO, logger="wechatrebot.reply_trace")
    item = event(group=True)
    item.is_at_or_wake_command = True
    item.is_stopped = lambda: False

    async def send(_):
        with trace.trace_context(item), trace.trace_stage(None, "send"):
            pass

    item.send = AsyncMock(side_effect=send)
    builtin = type("Search", (), {"__module__": TOOLS, "active": True, "handler": None,
                                  "handler_module_path": None, "is_background_task": False})
    monkeypatch.setitem(sys.modules, "astrbot.core.tools.registry", NS(get_builtin_tool_class=lambda _: builtin))
    tools = {"other": NS(name="other", handler=None)}
    for name in (WEB, EXTRACT):
        tools[name] = builtin()
        tools[name].name = name
    tool_set = NS(get_tool=tools.get, names=lambda: list(tools))
    scope = dict(
        time=time, asyncio=asyncio, suppress=suppress, logger=logging.getLogger(__name__),
        mark_web_search_turn=mark_web_search_turn, traceback=traceback, ToolCallMessageSegment=NS,
        TextContent=Text, CallToolResult=Result, _ToolExecutionInterrupted=Stopped,
        _HandleFunctionToolsResult=NS(from_message_chain=lambda c: c,
                                      from_tool_call_result_blocks=lambda b: NS(blocks=b)),
        MessageChain=Message, Json=NS,
    )
    state = NS(active=0, peak=0, calls=[], closed=[], gate=None, first=asyncio.Event(), tools=tools)

    async def execute(*, tool, run_context, query):
        state.calls.append((tool.name, query))
        state.active += 1
        state.peak = max(state.peak, state.active)
        state.first.set()
        try:
            if state.gate:
                await state.gate.wait()
            await asyncio.sleep(.01 if query == "slow" else 0)
            if query == "error":
                raise ValueError("offline")
            yield Result(query)
        finally:
            state.active -= 1
            state.closed.append(query)

    runner = NS(
        _abort_signal=asyncio.Event(), _track_tool_call_streak=lambda name: 1,
        _merge_follow_up_notice=lambda s: s, _build_repeated_tool_call_guidance=lambda *_: "",
        _materialize_large_tool_result=AsyncMock(side_effect=lambda **kw: kw["content"]),
        agent_hooks=NS(on_tool_start=AsyncMock(), on_tool_end=AsyncMock()),
        tool_executor=NS(execute=execute), tool_schema_mode="full", _skill_like_raw_tool_set=tool_set,
        run_context=NS(context=NS(event=item)),
    )
    runner._is_stop_requested = runner._abort_signal.is_set
    for method in ("_iter_tool_executor_results", "_close_executor", "_handle_function_tools"):
        setattr(runner, method, MethodType(_runtime_function(src, method, scope), runner))

    async def run(queries, names=None):
        resp = NS(tools_call_name=names or [WEB] * len(queries),
                  tools_call_args=[{"query": q} for q in queries],
                  tools_call_ids=[str(i) for i in range(len(queries))])
        return [out async for out in runner._handle_function_tools(NS(func_tool=tool_set), resp)]

    return NS(run=run, state=state, item=item, runner=runner, log=caplog)


@pytest.mark.parametrize("schema", ["full", "skills_like"])
def test_concurrent_dedup_per_batch_keeps_each_id_and_order(agent, schema):
    agent.runner.tool_schema_mode = schema
    queries = ["slow", "q2", "q2", "q3", "q4", "q5"]
    async def run():
        outputs = await agent.run(queries)
        calls = list(agent.state.calls)
        end_count = len([r for r in records(agent.log) if r["stage"] == "search" and r["phase"] == "end"])
        await agent.run(["q2"])
        return outputs, calls, end_count

    outputs, calls, end_count = asyncio.run(run())
    assert is_web_search_turn(agent.item)
    assert agent.state.peak == 3 and len(calls) == 5
    assert agent.state.active == 0
    assert outputs[0].type == "tool_call" and outputs[-2].type == "tool_call_result"
    assert [(b.tool_call_id, b.content) for b in outputs[-1].blocks] == [(str(i), q) for i, q in enumerate(queries)]
    assert agent.runner.agent_hooks.on_tool_start.await_count == 7
    assert agent.runner.agent_hooks.on_tool_end.await_count == 7
    agent.item.send.assert_not_awaited()
    assert end_count == 5
    assert "slow" not in json.dumps(records(agent.log))
    assert len(agent.state.calls) == 6


def test_same_query_different_tool_does_not_coalesce(agent):
    asyncio.run(agent.run(["slow", "slow"], [WEB, EXTRACT]))
    assert len(agent.state.calls) == agent.state.peak == 2


def test_mixed_plugin_batch_remains_serial(agent):
    asyncio.run(agent.run(["slow", "q2", "q3"], [WEB, "other", WEB]))
    assert agent.state.peak == 1
    assert agent.state.calls == [(WEB, "slow"), ("other", "q2"), (WEB, "q3")]


def test_plugin_impersonating_builtin_search_is_never_parallelised(agent):
    tool = agent.state.tools[WEB]
    tool.__class__ = type("Replacement", (tool.__class__,), {"__module__": TOOLS})
    asyncio.run(agent.run(["slow", "slow"]))
    assert agent.state.peak == 1 and len(agent.state.calls) == 2
    assert records(agent.log) == []


@pytest.mark.parametrize("condition", [
    "private", "other_platform", "ambient", "ambient_promoted", "already_sent", "stopped",
])
def test_never_push_unrequested_progress(agent, monkeypatch, condition):
    monkeypatch.setattr(search, "_NOTICE_AFTER", 0)
    if condition == "private":
        agent.item.get_group_id = lambda: ""
    elif condition == "other_platform":
        agent.item.get_platform_id = lambda: "other"
    elif condition == "ambient":
        agent.item.is_at_or_wake_command = False
    elif condition == "ambient_promoted":
        agent.item.set_extra("angelheart_debounce_kind", "secretary")
        agent.item.is_at_or_wake_command = True
    elif condition == "stopped":
        agent.item.is_stopped = lambda: True
    else:
        agent.item._has_send_oper = True
    asyncio.run(agent.run(["slow"]))
    agent.item.send.assert_not_awaited()


@pytest.mark.parametrize("failed", [False, True])
def test_slow_notice_once_per_event_failure_does_not_suppress_answer(agent, monkeypatch, failed):
    assert search._NOTICE_AFTER == 2
    monkeypatch.setattr(search, "_NOTICE_AFTER", 0)
    if failed:
        agent.item.send.side_effect = RuntimeError("unavailable")

    async def run():
        for _ in range(2):
            outputs = await agent.run(["slow"])
            assert outputs[-1].blocks[0].content == "slow"

    asyncio.run(run())
    agent.item.send.assert_awaited_once()
    assert agent.item.send.await_args.args[0].text == "正在联网查询，请稍等一下。"
    if not failed:
        assert [r["stage"] for r in records(agent.log) if r["phase"] == "end"] == [
            "progress", "search", "search"]


def test_stalled_progress_notice_has_a_deadline_and_is_not_retried(agent, monkeypatch):
    monkeypatch.setattr(search, "_NOTICE_AFTER", 0)
    agent.item.set_extra("angelheart_debounce_kind", "assistant")
    cancelled = []

    async def blocked_send(_):
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.append(True)

    agent.item.send.side_effect = blocked_send

    async def run():
        for _ in range(2):
            outputs = await asyncio.wait_for(agent.run(["slow"]), 4)
            assert outputs[-1].blocks[0].content == "slow"

    asyncio.run(run())
    agent.item.send.assert_awaited_once()
    assert cancelled == [True]


def test_failed_search_still_returns_its_sibling(agent):
    out = asyncio.run(agent.run(["error", "q2", "Error: unavailable"]))
    first, second, third = out[-1].blocks
    assert "error" in first.content and second.content == "q2" and "unavailable" in third.content
    assert sum(r["status"] == "failed" for r in records(agent.log)) == 2


@pytest.mark.parametrize("interrupt", ["cancel", "stop"])
def test_stop_closes_executors_and_waiters(agent, interrupt):
    async def run():
        agent.state.gate = asyncio.Event()
        task = asyncio.create_task(agent.run(["slow", "q2", "q3", "q4"]))
        await asyncio.wait_for(agent.state.first.wait(), 2)
        if interrupt == "cancel":
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        else:
            agent.runner._abort_signal.set()
            with pytest.raises(Stopped):
                await asyncio.wait_for(task, 2)
        assert agent.state.active == 0
        assert not [t for t in asyncio.all_tasks() if t != asyncio.current_task() and not t.done()]
        agent.item.send.assert_not_awaited()

    asyncio.run(run())
