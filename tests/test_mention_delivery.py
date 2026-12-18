"""Replay actual agent and send functions with synthetic text and no external services."""
import asyncio
from dataclasses import dataclass, field
import logging
import re
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest

from test_hot_config_runtime import _runtime_function
from test_reply_trace_runtime import event, patched_engine  # noqa: F401
from wechatrebot_manager import reply_trace_runtime as trace


def test_mention_marker_is_set_before_plugins_rewrite_the_wake_flag():
    for group, target, expected in [(True, "bot", True), (True, "else", False),
                                    (True, "all", False), (False, "bot", False)]:
        item = event(group=group)
        item.get_self_id = lambda: "bot"
        item.get_messages = lambda: [type("At", (), {"qq": target})()]
        trace.trace_received(item)
        item.is_at_or_wake_command = True
        assert bool(item.get_extra("_wechatrebot_direct_mention")) is expected


def test_time_of_selection_respects_tool_and_response_settings(patched_engine):
    path = "astrbot/core/pipeline/process_stage/method/agent_sub_stages/internal.py"
    source = (patched_engine / path).read_text("utf8")
    can_stream = _runtime_function(source, "_can_stream_mention", {})
    assert source.index("EventType.OnLLMRequestEvent") < source.index("self._can_stream_mention(")
    conf = {}
    stage = NS(mention_fast_streaming=True, show_reasoning=False, buffer_intermediate_messages=False,
               unsupported_streaming_strategy="realtime_segmenting", ctx=NS(astrbot_config=conf))
    provider = NS(provider_config={"type": "openai_chat_completion"})
    req = NS(func_tool=None, tool_calls_result=None)
    extra = {"_wechatrebot_direct_mention": True}
    item = NS(get_extra=extra.get)

    def eligible():
        return can_stream(stage, item, req, provider)

    assert eligible()
    calls = []
    req.func_tool = NS(empty=lambda: not calls)
    assert eligible()
    # The request hook may install a plugin even if build_main_agent saw no tools.
    calls.append("plugin")
    assert not eligible() and calls == ["plugin"]
    req.func_tool = None
    req.tool_calls_result = ["prior result"]
    assert not eligible()
    req.tool_calls_result = None
    for key, value in [
        ("content_safety", {"also_use_in_response": True}), ("provider_tts_settings", {"enable": True}),
        ("platform_settings", {"segmented_reply": {"enable": True}}), ("t2i", True)
    ]:
        conf[key] = value
        assert not eligible()
        del conf[key]
    for key, value in [("action_type", "live"), ("enable_streaming", True),
                       ("enable_streaming", False), ("_wechatrebot_direct_mention", False)]:
        assert not can_stream(stage, NS(get_extra={**extra, key: value}.get), req, provider)
    stage.mention_fast_streaming = False
    assert not eligible()
    stage.mention_fast_streaming = True
    provider.provider_config = {}
    assert not eligible()


@dataclass
class Plain:
    text: str
    type: str = "plain"


@dataclass
class Chain:
    chain: list = field(default_factory=list)
    result_content_type: str = "llm"
    type: str = ""

    def derive(self, chain):
        return Chain(chain)

    def get_plain_text(self):
        return "".join(c.text for c in self.chain)


def pipeline(patched_engine, item, after):
    core = patched_engine / "astrbot/core"
    types = NS(LLM_RESULT="llm", GENERAL_RESULT="general", STREAMING_RESULT="stream",
               STREAMING_FINISH="finish")
    ns = dict(asyncio=asyncio, re=re, MessageEventResult=Chain, MessageChain=Chain, Plain=Plain, Comp=NS(Plain=Plain),
              ComponentType=NS(Reply="quote", At="at", Plain="plain", Record="record"),
              logger=logging.getLogger("delivery"), EventType=NS(OnAfterMessageSentEvent="post"),
              ResultContentType=types, call_event_hook=after)
    source = (core / "astr_agent_run_util.py").read_text("utf8")
    for name in ("_should_stop_agent", "_should_buffer_llm_result", "_watch_agent_stop_signal"):
        ns[name] = _runtime_function(source, name, ns)
    run = _runtime_function(source, "run_agent", ns)
    respond = _runtime_function((core / "pipeline/respond/stage.py").read_text("utf8"), "process", ns)
    stage = NS(platform_settings={}, _is_empty_message_chain=AsyncMock(return_value=False),
               is_seg_reply_required=lambda _: False, _extract_comp=lambda *a, **kw: [])
    item.result = None
    item._has_send_oper = False
    item.get_sender_id = item.get_sender_name = item.get_platform_name = lambda: "wx"
    item._outline_chain = lambda _: ""
    item.set_result = lambda value: setattr(item, "result", value)
    item.get_result = lambda: item.result
    item.clear_result = lambda: item.set_result(None)
    item.is_stopped = lambda: False
    return run, lambda: respond(stage, item)


@pytest.mark.parametrize("deltas,expected", [
    (["一", "句话。"], ["一句话。"]),
    (["第一", "句。", "接下来", "是第二句。第三句。"], ["第一句。", "接下来是第二句。第三句。"]),
    (["不分段", "的内容"], ["不分段的内容"]),
    (["第一行？", "！是的。"], ["第一行？！", "是的。"]),
    (["含`代码。", "还是代码`。"], ["含`代码。还是代码`。"]),
    ([], ["仅有完整返回"]),
])
def test_actual_agent_through_respond_delivers_text_once_and_posts_once(patched_engine, deltas, expected):
    async def exercise():
        extra = {"_wechatrebot_direct_mention": True}
        item = NS(get_extra=extra.get, set_extra=extra.__setitem__)
        operations = []
        complete = "".join(deltas) or "仅有完整返回"
        response = Chain([Plain(complete)])

        async def send(chain):
            operations.append(chain.get_plain_text())
            item._has_send_oper = True

        async def post(event, kind):
            assert kind == "post" and event is item
            operations.append("post")

        async def step():
            yield NS(type="streaming_delta", data={"chain": Chain([Plain("hidden")], type="reasoning")})
            for delta in deltas:
                yield NS(type="streaming_delta", data={"chain": Chain([Plain(delta)])})
            assert operations == expected[:-1]
            runner.finished = True
            yield NS(type="llm_result", data={"chain": response})

        item.send = send
        run, respond = pipeline(patched_engine, item, post)
        runner = NS(run_context=NS(context=NS(event=item)), streaming=True, step=step, req=NS(func_tool=None),
                    finished=False, done=lambda: runner.finished)
        async for part in run(runner, stream_to_general=True, mention_first_segment=True):
            await respond()
        assert response.get_plain_text() == complete
        assert operations == expected + ["post"]
        assert not item.get_extra("_wechatrebot_first_part")
    asyncio.run(exercise())


def test_explicit_stream_finish_triggers_post_once_without_resending(patched_engine):
    async def exercise():
        extra = {"_wechatrebot_direct_mention": True}
        item = NS(get_extra=extra.get, set_extra=extra.__setitem__, send=AsyncMock())
        after = AsyncMock(return_value=False)
        _, respond = pipeline(patched_engine, item, after)
        item.set_result(Chain([Plain("done")], result_content_type="finish"))
        await respond()
        await respond()
        after.assert_awaited_once_with(item, "post")
        item.send.assert_not_awaited()
    asyncio.run(exercise())


def test_tool_added_by_agent_begin_suppresses_provisional_text(patched_engine):
    async def exercise():
        extra = {"_wechatrebot_direct_mention": True}
        item = NS(get_extra=extra.get, set_extra=extra.__setitem__)
        run, respond = pipeline(patched_engine, item, AsyncMock(return_value=False))
        item.send = AsyncMock()

        async def step():
            runner.req.func_tool = NS(empty=lambda: False)
            yield NS(type="streaming_delta", data={"chain": Chain([Plain("临时内容。继续查询")])})
            item.send.assert_not_awaited()
            runner.finished = True
            yield NS(type="llm_result", data={"chain": Chain([Plain("最终结果")])})

        runner = NS(run_context=NS(context=NS(event=item)), streaming=True, req=NS(func_tool=None),
                    finished=False, done=lambda: runner.finished, step=step)
        async for _ in run(runner, stream_to_general=True, mention_first_segment=True):
            await respond()
        item.send.assert_awaited_once()
        assert item.send.await_args.args[0].get_plain_text() == "最终结果"
    asyncio.run(exercise())


def test_close_during_first_sentence_clears_flags_and_stop_watcher(patched_engine):
    async def exercise():
        extra = {"_wechatrebot_direct_mention": True}
        item = NS(get_extra=extra.get, set_extra=extra.__setitem__)
        after = AsyncMock(return_value=False)
        run, _ = pipeline(patched_engine, item, after)

        async def step():
            yield NS(type="streaming_delta", data={"chain": Chain([Plain("第一句。后文")])})

        runner = NS(run_context=NS(context=NS(event=item)), streaming=True, req=NS(func_tool=None),
                    done=lambda: False, step=step)
        pending = asyncio.all_tasks()
        stream = run(runner, stream_to_general=True, mention_first_segment=True)
        assert (await anext(stream)).get_plain_text() == "第一句。"
        assert item.get_extra("_wechatrebot_first_part") is True
        await stream.aclose()
        assert item.get_extra("_wechatrebot_first_part") is False
        assert item.get_result() is None
        assert not any(task.get_coro().__name__ == "_watch_agent_stop_signal"
                       for task in asyncio.all_tasks() - pending)
        after.assert_not_awaited()
    asyncio.run(exercise())
