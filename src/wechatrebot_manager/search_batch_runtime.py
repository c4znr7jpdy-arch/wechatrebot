"""Bounded, turn-local scheduling for the engine's read-only web tools."""

from __future__ import annotations

import asyncio
import json

_MAX_PARALLEL = 3
_NOTICE_AFTER = 2.0
_NOTICE_KEY = "_wechatrebot_search_notice"


def is_builtin_search(tool, names):
    # Tool names alone are not a safe way to identify a plugin's side effects.
    from astrbot.core.tools.registry import get_builtin_tool_class

    return (
        type(tool).__module__ == "astrbot.core.tools.web_search_tools"
        and tool.name in names
        and type(tool) is get_builtin_tool_class(tool.name)
        and tool.active
        and not tool.handler
        and not tool.handler_module_path
        and not tool.is_background_task
    )


async def _notice(runner, event):
    from astrbot.core.message.message_event_result import MessageChain
    from astrbot.core.wechat_reply_trace import trace_search_progress

    # AngelHeart promotes ambient replies to "awake" before invoking the LLM.
    # Its original queue kind preserves whether someone actually summoned us.
    if (not event.get_group_id() or not event.is_at_or_wake_command
            or event.get_extra("angelheart_debounce_kind") == "secretary"
            or event.is_stopped() or event.get_extra(_NOTICE_KEY)
            or getattr(event, "_has_send_oper", False) or runner._is_stop_requested()):
        return
    event.set_extra(_NOTICE_KEY, True)
    # Use the same authorized send path as the final answer. Never include a
    # query, URL or result. Failure of this optional notice must not retry it.
    with trace_search_progress():
        await event.send(MessageChain(type="tool_call").message("正在联网查询，请稍等一下。"))


async def run_searches(runner, calls):
    """Receive validated (tool, arguments) pairs, return results in call order.

    Only executor reads are concurrent. Hooks and conversation writes are
    performed by the runner in model order. No cache survives this batch.
    """
    from astrbot.core.wechat_reply_trace import trace_stage

    event = runner.run_context.context.event
    slots = asyncio.Semaphore(_MAX_PARALLEL)

    async def fetch(tool, args):
        async with slots:
            with trace_stage(event, "search") as outcome:
                executor = runner.tool_executor.execute(
                    tool=tool, run_context=runner.run_context, **args,
                )
                results = [item async for item in runner._iter_tool_executor_results(executor)]
                if not results or any(
                    getattr(item, "isError", False) or not getattr(item, "content", None)
                    or any(str(getattr(part, "text", "")).lower().startswith("error:")
                           for part in item.content)
                    for item in results
                ):
                    outcome["status"] = "failed"
                return results

    groups = {}
    indices = []
    for tool, args in calls:
        try:
            key = (tool.name, json.dumps(args, sort_keys=True, ensure_ascii=False, allow_nan=False))
        except (TypeError, ValueError, RecursionError):
            key = object()
        indices.append(groups.setdefault(key, (len(groups), tool, args))[0])

    # Never leave a network request or delayed notice running after the turn.
    tasks = [asyncio.create_task(fetch(tool, args)) for _, tool, args in groups.values()]
    try:
        if tasks and not event.get_extra(_NOTICE_KEY):
            _, pending = await asyncio.wait(tasks, timeout=_NOTICE_AFTER)
            if pending:
                try:
                    async with asyncio.timeout(1.5):
                        await _notice(runner, event)
                except Exception:
                    pass
        outcomes = await asyncio.gather(*tasks, return_exceptions=True)
        return [outcomes[index] for index in indices]
    finally:
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


async def replay_search(outcome):
    """Keep the normal per-call result, error and interruption handling."""
    if isinstance(outcome, BaseException):
        raise outcome
    for result in outcome:
        yield result
