"""Privacy-safe reply events; copied verbatim into the pinned engine patch.

Only random correlation IDs, fixed stage names and measured times leave the
event. The normal engine logger owns storage and rotation. Never pass request,
response, exception text, provider metadata or chat identity to this boundary.
"""
from __future__ import annotations

from contextlib import asynccontextmanager, contextmanager, nullcontext
from contextvars import ContextVar
from datetime import datetime, timezone
import logging
import time
from uuid import UUID, uuid4


_EXTRA = "_wechatrebot_reply_trace"
_CURRENT = ContextVar("wechatrebot_reply_trace_event", default=None)
_PROGRESS = ContextVar("wechatrebot_search_progress", default=False)
# The adapter removes the root handlers at startup. The core logger owns a
# dedicated handler and preserves this module's source name in the log.
_LOGGER = logging.getLogger("astrbot" if __name__.startswith("astrbot.") else "wechatrebot.reply_trace")
_STAGES = frozenset({"received", "policy", "debounce", "decision", "session", "prepare",
                     "memory", "model", "search", "progress", "send", "pipeline",
                     "intake", "entry_check", "organize", "transition", "response_hooks", "decorate"})
_STATUSES = frozenset({"pending", "success", "failed", "cancelled", "skipped"})
_MAX_EVENTS = 512


def _state(event):
    if event is None:
        event = _CURRENT.get()
    platform = getattr(event, "get_platform_id", None)
    if not callable(platform) or platform() != "aiocqhttp_hook41827":
        return None
    state = event.get_extra(_EXTRA)
    if state is None:
        # The engine already gives each event a random UUID. Reuse only that
        # UUID, never TraceSpan's identity/body fields or protocol message IDs.
        try:
            identifier = UUID(str(getattr(getattr(event, "trace", None), "span_id", "")))
            if identifier.version != 4:
                raise ValueError("not a random event UUID")
        except (ValueError, AttributeError):
            identifier = uuid4()
        state = {"trace_id": identifier.hex, "start": time.monotonic(), "sequence": 0,
                 "kind": "group" if event.get_group_id() else "private"}
        event.set_extra(_EXTRA, state)
    return state


def _emit(state, stage, phase, status, *, operation=0, started=None, duration=None, cleanup_status=None):
    if state is None or state["sequence"] >= _MAX_EVENTS:
        return
    import json

    now = time.monotonic()
    state["sequence"] += 1
    payload = {
        "schema": 1, "trace_id": state["trace_id"], "sequence": state["sequence"],
        "operation": operation, "kind": state["kind"], "stage": stage,
        "phase": phase, "status": status,
        "elapsed_ms": round(max(0.0, now - state["start"]) * 1000, 3),
        "time": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
    }
    if duration is not None or started is not None:
        payload["duration_ms"] = round(max(0.0, duration if duration is not None else now - started) * 1000, 3)
    if stage == "received" and state.get("mentioned"):
        payload["mentioned"] = True
    if cleanup_status in {"failed", "cancelled"}:
        payload["cleanup_status"] = cleanup_status
    try:
        _LOGGER.info("WRB_REPLY_TRACE %s", json.dumps(payload, separators=(",", ":")))
    except (OSError, RuntimeError):
        # A broken log sink must not turn a successfully submitted reply into a
        # retry. The missing record remains visibly incomplete in diagnostics.
        return


def trace_received(event):
    state = _state(event)
    if state is not None and state["sequence"] == 0:
        if state["kind"] == "group":
            try:
                bot = str(event.get_self_id() or "")
                state["mentioned"] = bool(bot) and any(
                    type(item).__name__ == "At" and str(item.qq) == bot
                    for item in event.get_messages() or ()
                )
                # Capture the original At before plugins can rewrite the wake flag.
                event.set_extra("_wechatrebot_direct_mention", state["mentioned"])
            except (AttributeError, TypeError, ValueError):
                pass
        _emit(state, "received", "point", "success")


async def trace_pipeline(scheduler, event):
    """Observe the existing scheduler without changing permission or cleanup."""
    with trace_stage(event, "pipeline") as outcome:
        await scheduler.execute(event)
        if event.is_stopped():
            outcome["status"] = "skipped"


async def trace_model_responses(event, provider, payload, *, streaming):
    """Time provider awaits, excluding a streaming consumer's send/tool work."""
    import asyncio

    state = _state(event)
    operation = state["sequence"] + 1 if state is not None else 0
    _emit(state, "model", "begin", "pending", operation=operation)
    duration, status = 0.0, "success"
    responses, primary_error, cleanup_status = None, None, None
    final_response = not streaming
    try:
        if not streaming:
            started = time.monotonic()
            try:
                response = await provider.text_chat(**payload)
            finally:
                duration += time.monotonic() - started
            if getattr(response, "role", None) == "err":
                status = "failed"
        else:
            responses = provider.text_chat_stream(**payload).__aiter__()
            while True:
                started = time.monotonic()
                try:
                    response = await anext(responses)
                except StopAsyncIteration:
                    break
                finally:
                    duration += time.monotonic() - started
                if getattr(response, "role", None) == "err":
                    status = "failed"
                if getattr(response, "is_chunk", None) is False:
                    # The runner returns immediately after the final response.
                    # Finish and close before yielding it so a completed request
                    # cannot be left open or later misclassified as cancelled.
                    final_response = True
                    break
                yield response
    except BaseException as exc:
        primary_error = exc
        status = "cancelled" if isinstance(exc, (asyncio.CancelledError, GeneratorExit)) else "failed"
        raise
    finally:
        try:
            close = getattr(responses, "aclose", None)
            if callable(close):
                await close()
        except BaseException as exc:
            cleanup_status = "cancelled" if isinstance(exc, (asyncio.CancelledError, GeneratorExit)) else "failed"
            # Preserve the original provider error/cancellation. A second close
            # failure has its own fixed enum, never private exception text.
            if primary_error is None:
                status = cleanup_status
                raise
        finally:
            _emit(state, "model", "end", status, operation=operation,
                  duration=duration, cleanup_status=cleanup_status)
    if final_response:
        yield response


@contextmanager
def trace_context(event):
    """Bind only an actual event.send call, not unrelated background tasks."""
    token = _CURRENT.set(event)
    try:
        yield
    finally:
        _CURRENT.reset(token)


@contextmanager
def trace_search_progress():
    """Distinguish the notice's send action from delivery of the answer."""
    token = _PROGRESS.set(True)
    try:
        yield
    finally:
        _PROGRESS.reset(token)


@asynccontextmanager
async def trace_session_lock(event, lock):
    """Time acquisition alone while retaining the lock's normal exit path."""
    from contextlib import AsyncExitStack

    async with AsyncExitStack() as stack:
        with trace_stage(event, "session"):
            await stack.enter_async_context(lock)
        yield


def trace_mention_stage(event, stage):
    """Only expand an already identified @ trace, without logging other group chatter."""
    state = event.get_extra(_EXTRA) if hasattr(event, "get_extra") else None
    if isinstance(state, dict) and state.get("mentioned") is True:
        return trace_stage(event, stage)
    return nullcontext()


@contextmanager
def trace_stage(event, stage):
    """Measure one real operation, including failures and task cancellation."""
    if stage not in _STAGES:
        raise ValueError("unsupported reply trace stage")
    if stage == "send" and _PROGRESS.get():
        stage = "progress"
    state = _state(event)
    started = time.monotonic()
    operation = state["sequence"] + 1 if state is not None else 0
    outcome = {"status": "success"}
    _emit(state, stage, "begin", "pending", operation=operation)
    try:
        yield outcome
    except BaseException as exc:
        import asyncio

        outcome["status"] = "cancelled" if isinstance(exc, (asyncio.CancelledError, GeneratorExit)) else "failed"
        raise
    finally:
        status = outcome.get("status", "success")
        if status not in _STATUSES - {"pending"}:
            status = "failed"
        _emit(state, stage, "end", status, operation=operation, started=started)
