"""Offline checks for the exact installed dispatch, debounce and trace boundaries."""
from __future__ import annotations

import asyncio
import importlib.util
import json
import logging
import sys
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest

from test_plugin_portability import _patched
from test_reply_trace_runtime import event, patched_engine
from test_response_trace import FIRST, SECOND, completed, log, record
from wechatrebot_manager.response_trace import ResponseTraceService
from wechatrebot_manager import group_feature_runtime as policy, reply_trace_runtime as trace
from wechatrebot_manager.runtime_config import _sync_angel_heart_model, sync_startup_plugins

PLUGIN = "astrbot_plugin_angel_heart"


@pytest.fixture
def debounce(tmp_path, monkeypatch):
    plugin = tmp_path / "plugin"
    plugin.mkdir()
    _patched(plugin, PLUGIN, "core/debounce_manager.py", all_patches=True)
    spec = importlib.util.spec_from_file_location("shipped_wait", plugin / "core/debounce_manager.py")
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, module)
    spec.loader.exec_module(module)
    schema = json.loads((plugin / "_conf_schema.json").read_text("utf8"))["timing"]["items"]
    assert schema["mention_timing_v2"]["invisible"] and schema["mention_timing_v2"]["default"]
    timing = NS(**{name: item["default"] for name, item in schema.items()})
    assert timing.assistant_debounce_time == timing.accelerate_debounce_time == .25
    return module.DebounceManager(NS(for_chat=lambda _: timing))


async def schedule(manager, item, user, msg, wake=False):
    return await manager.schedule(chat_id="g", event=item, sender_id=user, message_id=msg,
                                  is_wake=wake, is_present=True)


@pytest.mark.parametrize("patrol", [False, True])
def test_group_chatter_cannot_replace_wake_or_extend_its_deadline(debounce, patrol):
    async def run():
        if patrol:
            old = await schedule(debounce, event(), "other", "before")
            assert debounce._secretary["g"].delay == 30
        direct = event(group=True)
        ticket = await schedule(debounce, direct, "requester", "mention", True)
        if patrol:
            assert await old == "KILL"
        rec = debounce._assistant["g", "requester"]
        initial_timer = rec.timer
        assert rec.event is direct and rec.must_reply and rec.delay == .25
        assert await schedule(debounce, event(), "requester", "supplement") is None
        for i in range(3):
            assert await schedule(debounce, event(), "other", str(i)) is None
        assert rec.timer is initial_timer and not debounce._secretary
        assert await asyncio.wait_for(ticket, 2) == "PROCESS"
        assert direct.get_extra("angelheart_debounce_end_message_id") == "supplement"
        assert direct.get_extra("angelheart_debounce_kind") == "assistant"
        assert direct.get_extra("angelheart_must_reply") is True
        await debounce.cleanup()

    asyncio.run(run())


def test_cancelled_mention_never_holds_group_dispatch(debounce):
    async def run():
        ticket = await schedule(debounce, event(), "requester", "mention", True)
        timer = debounce._assistant["g", "requester"].timer
        ticket.cancel()
        await asyncio.wait_for(timer, 2)
        assert not debounce._secretary_dispatching and not debounce._assistant
        await debounce.cleanup()
    asyncio.run(run())


@pytest.mark.parametrize(("previous", "expected"), [
    (None, (.25, .25)), ((1, 1.0), (.25, .25)), ((.7, 1), (.7, 1)), ((1.0, .4), (1.0, .4)),
])
def test_default_pair_migrates_but_custom_timing_survives(tmp_path, previous, expected):
    (tmp_path / "plugins" / PLUGIN).mkdir(parents=True)
    (tmp_path / "config").mkdir()
    path = tmp_path / "config" / (PLUGIN + "_config.json")
    keys = ["assistant_debounce_time", "accelerate_debounce_time"]
    if previous:
        path.write_text(json.dumps({"timing": {**dict(zip(keys, previous)), "waiting_time": 47}}), "utf8")
    for _ in range(2):
        _sync_angel_heart_model(tmp_path, None)
        timing = json.loads(path.read_text("utf8"))["timing"]
        assert tuple(timing[key] for key in keys) == expected
        if previous:
            assert timing["waiting_time"] == 47


def test_upgrade_without_settings_edit_migrates_once_and_respects_restored_delay(tmp_path):
    data = tmp_path / "app/astrbot/data"
    (data / "config").mkdir(parents=True)
    (data / "cmd_config.json").write_text("{}", "utf8")
    path = data / "config" / (PLUGIN + "_config.json")
    old = dict(assistant_debounce_time=1, accelerate_debounce_time=1.0)
    path.write_text(json.dumps({"timing": old, "analyzer_model": "custom"}), "utf8")
    sync_startup_plugins(tmp_path)
    payload = json.loads(path.read_text("utf8"))
    assert payload["analyzer_model"] == "custom"
    assert all(payload["timing"][key] == .25 for key in old)
    payload["timing"].update(old)
    path.write_text(json.dumps(payload), "utf8")
    previous = path.stat().st_mtime_ns
    sync_startup_plugins(tmp_path)
    assert path.stat().st_mtime_ns == previous
    (data / "plugins" / PLUGIN).mkdir(parents=True)
    _sync_angel_heart_model(data, None)
    assert json.loads(path.read_text("utf8"))["timing"] == payload["timing"]


def test_startup_migration_does_not_overwrite_invalid_plugin_settings(tmp_path):
    data = tmp_path / "app/astrbot/data"
    (data / "config").mkdir(parents=True)
    (data / "cmd_config.json").write_text("{}", "utf8")
    path = data / "config" / (PLUGIN + "_config.json")
    for invalid in ('{"timing": null}', "{invalid"):
        path.write_text(invalid, "utf8")
        sync_startup_plugins(tmp_path)
        assert path.read_text("utf8") == invalid


@pytest.mark.parametrize("feature", ["jiang_commands", "jiang_commands.setu"])
def test_dispatch_reads_grants_once_and_later_revocation_wins(tmp_path, monkeypatch, feature):
    path = tmp_path / "data/manager/group-policies.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"schema_version": 1, "accounts": {"bot": {"groups": {
        "room@chatroom": {"allowed_features": [feature, "voice"]}}}}}), "utf8")
    disabled = AsyncMock(return_value=frozenset({"voice"}))
    enabled = AsyncMock(return_value=False)
    monkeypatch.setitem(sys.modules, "astrbot.core.star.session_plugin_manager",
                        NS(SessionPluginManager=NS(disabled_for_session=disabled, is_plugin_enabled_for_session=enabled)))
    item = NS(unified_msg_origin="session", get_platform_name=lambda: "aiocqhttp",
              get_self_id=lambda: "bot", get_group_id=lambda: "room@chatroom", plugins_name=None)
    grants = {"stale"}
    stars = [NS(root_dir_name=n, name=n, activated=True, reserved=False)
             for n in ("jiang_commands", "voice", PLUGIN)]
    allowed = asyncio.run(policy.event_plugins(item, ["*"], stars, policy_path=path,
                                               command_grants=grants, dispatch=True))
    assert set(allowed) == {PLUGIN, "jiang_commands"}
    assert grants == {feature}
    disabled.assert_awaited_once_with("session")
    enabled.assert_not_awaited()
    assert asyncio.run(policy.event_plugins(item, ["*"], stars, policy_path=path)) == []
    assert enabled.await_count == 3


def test_logger_survives_adapter_removing_root_handlers_and_marks_only_bot_at(patched_engine):
    path = patched_engine / "astrbot/core/wechat_reply_trace.py"
    ns = {"__name__": "astrbot.core.wechat_reply_trace"}
    exec(compile(path.read_bytes(), str(path), "exec"), ns)
    core = logging.getLogger("astrbot")
    lines = []
    handler = logging.Handler()
    handler.emit = lambda rec: lines.append(rec.getMessage())
    prior = core.level, core.propagate
    core.addHandler(handler)
    core.setLevel(logging.INFO)
    core.propagate = False
    try:
        for target in ("bot", "other"):
            item = event(group=True)
            item.get_self_id = lambda: "bot"
            item.get_messages = lambda: [type("At", (), {"qq": target})()]
            ns["trace_received"](item)
    finally:
        core.removeHandler(handler)
        core.setLevel(prior[0])
        core.propagate = prior[1]
    emitted = [json.loads(s.removeprefix("WRB_REPLY_TRACE ")) for s in lines]
    assert [value.get("mentioned") for value in emitted] == [True, None]
    assert not any(secret in str(emitted) for secret in ("bot", "secret", "other"))


def test_overlapping_search_and_progress_never_double_count_or_claim_a_reply(tmp_path):
    rows = [record(FIRST, 1, "received", "point", 0, mentioned=True),
            record(FIRST, 2, "pipeline", "begin", 0, operation=2),
            record(FIRST, 3, "memory", "begin", 50, operation=3),
            record(FIRST, 4, "memory", "end", 1250, operation=3, duration=1200),
            record(FIRST, 5, "search", "begin", 1500, operation=5),
            record(FIRST, 6, "search", "begin", 1600, operation=6),
            record(FIRST, 7, "progress", "begin", 3500, operation=7),
            record(FIRST, 8, "progress", "end", 3550, operation=7, duration=50),
            record(FIRST, 9, "search", "end", 3800, operation=6, duration=2200),
            record(FIRST, 10, "search", "end", 4200, operation=5, duration=2700)]
    no_send = log(tmp_path / "notice", rows + [record(FIRST, 11, "pipeline", "end", 4500, operation=2, duration=4500)])[0]
    assert no_send["status"] == "skipped" and no_send["first_send_seconds"] is None
    rows += [record(FIRST, 11, "send", "begin", 4700, operation=11),
             record(FIRST, 12, "send", "end", 4800, operation=11, duration=100),
             record(FIRST, 13, "pipeline", "end", 4900, operation=2, duration=4900)]
    reply = log(tmp_path, rows)[0]
    assert reply["title"] == "群聊 @ 回复" and reply["status"] == "success"
    assert (reply["search_count"], reply["search_seconds"]) == (2, 2.7)
    assert reply["first_send_seconds"] == 4.8
    assert log(tmp_path / "short", rows[1:])[0]["search_seconds"] is None


def test_real_history_filters_passive_chatter_before_limiting_and_preserves_explicit_mentions(tmp_path):
    lines = completed(FIRST)
    lines += [record(SECOND, 1, "received", "point", 0, timestamp="2026-12-17T01:00:00+00:00"),
              record(SECOND, 2, "pipeline", "begin", 0, operation=2),
              record(SECOND, 3, "pipeline", "end", 2000, operation=2, duration=2000,
                     status="skipped", timestamp="2026-12-17T01:00:02+00:00")]
    log(tmp_path, lines)
    service = ResponseTraceService(tmp_path)
    assert service.recent(1)[0]["trace_id"] == SECOND
    assert service.recent(1, replies_only=True)[0]["before_model_seconds"] == 1
    lines[-3] = record(SECOND, 1, "received", "point", 0, mentioned=True)
    log(tmp_path / "mention", lines)
    assert ResponseTraceService(tmp_path / "mention").recent(1, replies_only=True)[0]["trace_id"] == SECOND


def test_session_lock_timing_ends_before_work_and_unlocks_on_error(caplog):
    caplog.set_level(logging.INFO, logger="wechatrebot.reply_trace")
    lock = asyncio.Lock()

    async def run():
        with pytest.raises(ValueError):
            async with trace.trace_session_lock(event(), lock):
                assert lock.locked()
                assert json.loads(caplog.records[-1].getMessage().split(" ", 1)[1])["phase"] == "end"
                raise ValueError()
        assert not lock.locked()

    asyncio.run(run())
