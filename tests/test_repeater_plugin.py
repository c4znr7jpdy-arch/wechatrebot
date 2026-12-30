"""Regression tests for standalone configurable jiang_repeater plugin and AngelHeart echo removal."""
from __future__ import annotations

import asyncio
import importlib.util
import json
import sys
import types
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

from wechatrebot_manager.core_settings import RobotCoreSettingsService
from wechatrebot_manager.plugin_center import PluginCenterError, PluginCenterService


def _load_repeater_module(patched_plugins: Path, module_name: str = "test_patched_jiang_repeater"):
    path = patched_plugins / "jiang_repeater" / "main.py"
    assert path.is_file()

    # Provide minimal AstrBot stubs so the plugin module imports cleanly without the engine runtime.
    astrbot_mod = types.ModuleType("astrbot")
    api_mod = types.ModuleType("astrbot.api")
    star_mod = types.ModuleType("astrbot.api.star")
    event_mod = types.ModuleType("astrbot.api.event")
    filter_mod = types.ModuleType("astrbot.api.event.filter")

    class _FakeStar:
        def __init__(self, context=None):
            self.context = context

    class _FakeContext:
        pass

    class _FakeAstrBotConfig(dict):
        pass

    class _FakeEventMessageType:
        GROUP_MESSAGE = "group"

    def _event_message_type(_msg_type):
        def _decorator(fn):
            return fn
        return _decorator

    star_mod.Star = _FakeStar
    star_mod.Context = _FakeContext
    filter_mod.EventMessageType = _FakeEventMessageType
    filter_mod.event_message_type = _event_message_type
    event_mod.AstrMessageEvent = object
    event_mod.filter = filter_mod
    api_mod.star = star_mod
    api_mod.AstrBotConfig = _FakeAstrBotConfig
    astrbot_mod.api = api_mod

    saved = {
        name: sys.modules.get(name)
        for name in (
            "astrbot",
            "astrbot.api",
            "astrbot.api.star",
            "astrbot.api.event",
            "astrbot.api.event.filter",
            module_name,
        )
    }
    try:
        sys.modules["astrbot"] = astrbot_mod
        sys.modules["astrbot.api"] = api_mod
        sys.modules["astrbot.api.star"] = star_mod
        sys.modules["astrbot.api.event"] = event_mod
        sys.modules["astrbot.api.event.filter"] = filter_mod
        spec = importlib.util.spec_from_file_location(module_name, path)
        assert spec and spec.loader
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module
    finally:
        for name, original in saved.items():
            if original is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = original


class _FakeClock:
    def __init__(self, now: float = 1000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def _group_event(
    text: str,
    *,
    sender: str = "wxid_u1",
    group: str = "room1@chatroom",
    self_id: str = "wxid_bot",
    components=None,
    is_at: bool = False,
    raw_message=None,
):
    if components is None:
        components = [NS(type="plain", text=text)]
    return NS(
        get_message_str=lambda: text,
        get_group_id=lambda: group,
        get_sender_id=lambda: sender,
        get_self_id=lambda: self_id,
        get_messages=lambda: list(components),
        is_at_or_wake_command=is_at,
        message_obj=NS(raw_message=raw_message),
        plain_result=lambda value: ("plain", value),
    )


def _send(plugin, event) -> list[tuple[str, str]]:
    async def _collect():
        out = []
        async for item in plugin.on_group_message(event):
            out.append(item)
        return out

    return asyncio.run(_collect())


def test_repeater_schema_defaults_and_bounds(patched_plugins: Path) -> None:
    schema_path = patched_plugins / "jiang_repeater" / "_conf_schema.json"
    schema = json.loads(schema_path.read_text(encoding="utf-8"))
    assert schema["repeat_threshold"]["type"] == "int"
    assert schema["repeat_threshold"]["default"] == 2
    assert schema["repeat_threshold"]["slider"] == {"min": 2, "max": 20, "step": 1}
    assert schema["cooldown_seconds"]["default"] == 120
    assert schema["cooldown_seconds"]["slider"]["min"] == 0
    assert schema["window_seconds"]["default"] == 120
    assert schema["require_distinct_users"]["type"] == "bool"
    assert schema["require_distinct_users"]["default"] is True


def test_repeater_configurable_threshold_excludes_self_and_enforces_2min_cooldown(
    patched_plugins: Path,
) -> None:
    mod = _load_repeater_module(patched_plugins)
    clock = _FakeClock(1000.0)
    cfg = {
        "repeat_threshold": 3,
        "cooldown_seconds": 120,
        "window_seconds": 120,
        "require_distinct_users": True,
    }
    plugin = mod.Main(NS(), cfg, clock=clock)

    # 1. Bot's own message never counts toward threshold.
    assert _send(plugin, _group_event("哈哈", sender="wxid_bot")) == []
    assert _send(plugin, _group_event("哈哈", sender="wxid_u1")) == []
    assert _send(plugin, _group_event("哈哈", sender="wxid_u2")) == []
    # Same user repeating themselves does not add a 3rd distinct user.
    clock.advance(2)
    assert _send(plugin, _group_event("哈哈", sender="wxid_u1")) == []
    # 3rd distinct user triggers exactly once.
    clock.advance(2)
    assert _send(plugin, _group_event("哈哈", sender="wxid_u3")) == [("plain", "哈哈")]

    # 2. Bot's own echo callback and further messages inside 2 minutes do not repeat.
    clock.advance(1)
    assert _send(plugin, _group_event("哈哈", sender="wxid_bot")) == []
    clock.advance(5)
    assert _send(plugin, _group_event("哈哈", sender="wxid_u4")) == []
    clock.advance(10)
    assert _send(plugin, _group_event("换一句话", sender="wxid_u1")) == []
    assert _send(plugin, _group_event("换一句话", sender="wxid_u2")) == []
    assert _send(plugin, _group_event("换一句话", sender="wxid_u3")) == []

    # 3. Still in cooldown at 119s since trigger (1004 + 119 = 1123): no trigger and no pre-fill.
    clock.now = 1123.0
    assert _send(plugin, _group_event("新梗", sender="wxid_u1")) == []
    assert _send(plugin, _group_event("新梗", sender="wxid_u2")) == []

    # 4. At 120s (1124s), cooldown ends; requires a fresh 3 messages (prior cooldown msgs not counted).
    clock.now = 1124.0
    assert _send(plugin, _group_event("新梗", sender="wxid_u3")) == []
    assert _send(plugin, _group_event("新梗", sender="wxid_u4")) == []
    assert _send(plugin, _group_event("新梗", sender="wxid_u5")) == [("plain", "新梗")]


def test_repeater_self_message_flags_and_interruptions(patched_plugins: Path) -> None:
    mod = _load_repeater_module(patched_plugins)
    clock = _FakeClock(2000.0)
    plugin = mod.Main(NS(), {"repeat_threshold": 2, "cooldown_seconds": 120}, clock=clock)

    # raw_message message_sent / is_self are treated as self_message and break streak.
    assert _send(plugin, _group_event("早安", sender="wxid_u1")) == []
    assert _send(
        plugin,
        _group_event("早安", sender="wxid_other", raw_message={"post_type": "message_sent"}),
    ) == []
    assert _send(plugin, _group_event("早安", sender="wxid_u2")) == []  # streak was broken

    # Bot self message interrupts streak too.
    assert _send(plugin, _group_event("早安", sender="wxid_bot")) == []
    assert _send(plugin, _group_event("早安", sender="wxid_u3")) == []
    # Next non-self user triggers.
    assert _send(plugin, _group_event("早安", sender="wxid_u4")) == [("plain", "早安")]


def test_repeater_same_wave_does_not_repeat_twice_even_without_cooldown(
    patched_plugins: Path,
) -> None:
    mod = _load_repeater_module(patched_plugins)
    clock = _FakeClock(3000.0)
    plugin = mod.Main(
        NS(),
        {"repeat_threshold": 2, "cooldown_seconds": 0, "window_seconds": 120},
        clock=clock,
    )

    assert _send(plugin, _group_event("收到", sender="wxid_u1")) == []
    assert _send(plugin, _group_event("收到", sender="wxid_u2")) == [("plain", "收到")]
    # Bot's own echo callback with same text must not reset wave suppression.
    clock.advance(1)
    assert _send(plugin, _group_event("收到", sender="wxid_bot")) == []
    # Ongoing unbroken wave of "收到" must not repeat again.
    clock.advance(2)
    assert _send(plugin, _group_event("收到", sender="wxid_u3")) == []
    clock.advance(2)
    assert _send(plugin, _group_event("收到", sender="wxid_u4")) == []
    # Different message breaks the wave, allowing a new repeat.
    clock.advance(2)
    assert _send(plugin, _group_event("好的", sender="wxid_u5")) == []
    assert _send(plugin, _group_event("好的", sender="wxid_u6")) == [("plain", "好的")]


def test_repeater_window_expiration_and_account_isolation(patched_plugins: Path) -> None:
    mod = _load_repeater_module(patched_plugins)
    clock = _FakeClock(4000.0)
    cfg = {
        "repeat_threshold": 2,
        "cooldown_seconds": 120,
        "window_seconds": 30,
        "require_distinct_users": True,
    }
    plugin = mod.Main(NS(), cfg, clock=clock)

    assert _send(plugin, _group_event("测试", sender="wxid_u1", self_id="bot_a")) == []
    # Exceed window_seconds (30s): first message expires.
    clock.advance(35)
    assert _send(plugin, _group_event("测试", sender="wxid_u2", self_id="bot_a")) == []
    # Within 30s of second message: triggers.
    clock.advance(10)
    assert _send(plugin, _group_event("测试", sender="wxid_u3", self_id="bot_a")) == [("plain", "测试")]

    # Account B in the same room ID is isolated from Account A's cooldown.
    assert _send(plugin, _group_event("测试", sender="wxid_u1", self_id="bot_b")) == []
    assert _send(plugin, _group_event("测试", sender="wxid_u2", self_id="bot_b")) == [("plain", "测试")]

    # Turning off require_distinct_users dynamically allows same user consecutive messages.
    cfg["require_distinct_users"] = False
    clock.advance(130)
    assert _send(plugin, _group_event("自说自话", sender="wxid_u1", self_id="bot_a")) == []
    assert _send(plugin, _group_event("自说自话", sender="wxid_u1", self_id="bot_a")) == [("plain", "自说自话")]


def test_angel_heart_patch_removes_echo_reply_schema_migration_and_runtime(
    patched_plugins: Path,
    tmp_path: Path,
) -> None:
    ah = patched_plugins / "astrbot_plugin_angel_heart"
    schema = json.loads((ah / "_conf_schema.json").read_text(encoding="utf-8"))
    leave_reply = schema["leave_reply"]
    assert "复读" not in leave_reply["description"]
    assert "leave_echo_reply" not in leave_reply["items"]
    assert "echo_detection_threshold" not in leave_reply["items"]
    assert "echo_detection_window" not in leave_reply["items"]
    assert "leave_dense_reply" in leave_reply["items"]
    assert "复读" not in leave_reply["items"]["familiarity_cooldown_duration"]["hint"]

    # ChatProfileStore whitelist & readback filtering.
    cp_spec = importlib.util.spec_from_file_location("test_patched_chat_profile", ah / "core" / "chat_profile.py")
    assert cp_spec and cp_spec.loader
    cp_mod = importlib.util.module_from_spec(cp_spec)
    cp_spec.loader.exec_module(cp_mod)
    assert "leave_echo_reply" not in cp_mod.TEMPLATE_GROUPS["leave_reply"]
    assert "echo_detection_threshold" not in cp_mod.TEMPLATE_GROUPS["leave_reply"]
    assert "echo_detection_window" not in cp_mod.TEMPLATE_GROUPS["leave_reply"]
    assert "leave_dense_reply" in cp_mod.TEMPLATE_GROUPS["leave_reply"]

    store_dir = tmp_path / "profiles"
    store_dir.mkdir()
    (store_dir / "chat_profiles.json").write_text(
        json.dumps(
            {
                "version": 1,
                "templates": [
                    {
                        "id": "tpl_legacy",
                        "name": "旧模板",
                        "description": "",
                        "created_at": 1,
                        "updated_at": 1,
                        "config": {
                            "leave_reply": {
                                "leave_echo_reply": True,
                                "echo_detection_threshold": 2,
                                "echo_detection_window": 60,
                                "leave_dense_reply": True,
                            }
                        },
                    }
                ],
                "bindings": {},
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    store = cp_mod.ChatProfileStore(str(store_dir))
    tpl = store.get_template("tpl_legacy")
    assert tpl is not None
    assert tpl["config"] == {"leave_reply": {"leave_dense_reply": True}}

    # Config migration removes both flat and grouped legacy echo keys.
    mig_spec = importlib.util.spec_from_file_location("test_patched_config_migration", ah / "core" / "config_migration.py")
    assert mig_spec and mig_spec.loader
    mig_mod = importlib.util.module_from_spec(mig_spec)
    mig_spec.loader.exec_module(mig_mod)
    cfg_file = tmp_path / "astrbot_plugin_angel_heart_config.json"
    cfg_file.write_text(
        json.dumps(
            {
                "leave_echo_reply": True,
                "leave_reply": {
                    "leave_echo_reply": True,
                    "echo_detection_threshold": 3,
                    "echo_detection_window": 30,
                    "leave_dense_reply": True,
                },
            }
        ),
        encoding="utf-8",
    )
    mig_mod._find_config_path = lambda: str(cfg_file)
    mig_mod.run_migration()
    migrated = json.loads(cfg_file.read_text(encoding="utf-8-sig"))
    assert "leave_echo_reply" not in migrated
    assert migrated["leave_reply"] == {"leave_dense_reply": True}

    # Runtime StatusChecker never triggers echo_chamber even if leave_echo_reply is true.
    st_text = (ah / "core" / "angel_heart_status.py").read_text(encoding="utf-8")
    assert 'return "echo_chamber"' not in st_text
    cm_text = (ah / "core" / "config_manager.py").read_text(encoding="utf-8")
    assert 'def leave_echo_reply(self) -> bool:\n        # 复读功能统一交由独立复读插件处理，核心离场应答不再触发复读。\n        return False' in cm_text


def test_manager_exposes_repeater_config_and_hides_core_echo_fields(
    patched_plugins: Path,
    tmp_path: Path,
) -> None:
    install = tmp_path / "install"
    plugins_dir = install / "app" / "astrbot" / "data" / "plugins"
    legal_dir = install / "legal"
    legal_dir.mkdir(parents=True)
    (plugins_dir / "jiang_repeater").mkdir(parents=True)
    (plugins_dir / "jiang_repeater" / "_conf_schema.json").write_text(
        (patched_plugins / "jiang_repeater" / "_conf_schema.json").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    # Simulate an older legal/feature-set.json where jiang_repeater still declared configuration=none.
    (legal_dir / "feature-set.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "features": [
                    {
                        "module": "astrbot_plugin_angel_heart",
                        "display_name": "群聊上下文",
                        "configuration": "schema-and-page",
                        "default_enabled": True,
                    },
                    {
                        "module": "jiang_repeater",
                        "display_name": "复读功能",
                        "configuration": "none",
                        "default_enabled": True,
                    },
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    # Simulate an older AngelHeart plugin on disk that still contains echo fields in its schema & whitelist.
    ah_dir = plugins_dir / "astrbot_plugin_angel_heart"
    (ah_dir / "core").mkdir(parents=True)
    (ah_dir / "pages" / "chat-config").mkdir(parents=True)
    (ah_dir / "pages" / "chat-config" / "index.html").write_text("<h1>core</h1>", encoding="utf-8")
    (ah_dir / "core" / "chat_profile.py").write_text(
        'TEMPLATE_GROUPS = {"leave_reply": {"leave_echo_reply": None, "leave_dense_reply": None}}',
        encoding="utf-8",
    )
    (ah_dir / "_conf_schema.json").write_text(
        json.dumps(
            {
                "analyzer_model": {"type": "string", "default": "", "_special": "select_provider"},
                "personality": {
                    "type": "object",
                    "items": {
                        "ai_self_identity": {"type": "text", "default": "你是小妹"},
                    },
                },
                "leave_reply": {
                    "type": "object",
                    "description": "[离场应答] 复读或多人热聊时回复一次",
                    "items": {
                        "leave_echo_reply": {"type": "bool", "description": "复读时回复一次", "default": False},
                        "echo_detection_threshold": {"type": "int", "default": 3},
                        "echo_detection_window": {"type": "int", "default": 30},
                        "leave_dense_reply": {"type": "bool", "description": "多人热聊时回复一次", "default": False},
                        "familiarity_cooldown_duration": {
                            "type": "int",
                            "hint": "因复读或热聊回复一次后，这段时间内不会再触发下一次离场应答。",
                            "default": 1800,
                        },
                    },
                },
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    features = PluginCenterService(install)
    features.engine.is_available = lambda: False

    catalog = features.catalog()["plugins"]
    repeater_entry = next(item for item in catalog if item["display_name"] == "复读功能")
    assert repeater_entry["configuration"] == "schema"
    assert repeater_entry["configurable"] is True
    assert repeater_entry["field_count"] == 4

    detail = features.detail(repeater_entry["id"])
    assert set(detail["basic_schema"]) == {
        "repeat_threshold",
        "window_seconds",
        "require_distinct_users",
        "cooldown_seconds",
    }
    assert detail["advanced_schema"] == {}
    assert detail["config"]["repeat_threshold"] == 2
    assert detail["config"]["cooldown_seconds"] == 120

    # Validation rejects out-of-range repeat_threshold (< 2) and saves valid values.
    with pytest.raises(PluginCenterError, match="不能小于 2"):
        features.save(
            repeater_entry["id"],
            {**detail["config"], "repeat_threshold": 1},
            detail["revision"],
        )

    saved = features.save(
        repeater_entry["id"],
        {**detail["config"], "repeat_threshold": 3, "cooldown_seconds": 180},
        detail["revision"],
    )
    assert saved["saved"] is True
    reloaded = features.detail(repeater_entry["id"])
    assert reloaded["config"]["repeat_threshold"] == 3
    assert reloaded["config"]["cooldown_seconds"] == 180

    # Core settings hides all echo fields and sanitizes legacy template payloads.
    core = RobotCoreSettingsService(features)
    core_detail = core.detail()
    for key in ("basic_schema", "model_schema", "advanced_schema", "template_schema"):
        dumped = json.dumps(core_detail[key], ensure_ascii=False)
        assert "leave_echo_reply" not in dumped
        assert "echo_detection_threshold" not in dumped
        assert "echo_detection_window" not in dumped
    assert "复读" not in core_detail["advanced_schema"]["leave_reply"]["description"]
    assert "leave_dense_reply" in core_detail["template_schema"]["leave_reply"]["items"]

    # Legacy templates containing leave_echo_reply can still be read & updated cleanly.
    recorded = []
    core.features.extension_path = lambda _id, endpoint: "/core/" + endpoint

    def _fake_request(method, path, body=None):
        recorded.append((method, path, body))
        if path == "/core/profiles":
            return {
                "templates": [
                    {
                        "id": "tpl_1",
                        "updated_at": 1,
                        "config": {"leave_reply": {"leave_echo_reply": True, "leave_dense_reply": True}},
                    }
                ]
            }
        return {"id": "tpl_1", "config": body.get("config", {}) if isinstance(body, dict) else {}}

    core.features.engine.request = _fake_request
    profiles = core.request("GET", "profiles")
    assert profiles["templates"][0]["config"] == {"leave_reply": {"leave_dense_reply": True}}

    updated = core.request(
        "POST",
        "profiles/update",
        {
            "id": "tpl_1",
            "updated_at": 1,
            "config": {"leave_reply": {"leave_echo_reply": True, "leave_dense_reply": True}},
        },
    )
    assert updated["config"] == {"leave_reply": {"leave_dense_reply": True}}
    assert recorded[-1][2]["config"] == {"leave_reply": {"leave_dense_reply": True}}


def test_repeater_sends_with_temporary_wake_for_mention_only_groups_and_restores_flag(
    patched_plugins: Path,
    tmp_path: Path,
) -> None:
    mod = _load_repeater_module(patched_plugins)
    clock = _FakeClock(5000.0)
    plugin = mod.Main(NS(), {"repeat_threshold": 2, "cooldown_seconds": 120}, clock=clock)

    class _FakeReply:
        def __init__(self, id: str) -> None:
            self.type = "reply"
            self.id = id

    class _FakeResult:
        def __init__(self, text: str) -> None:
            self.chain = [NS(type="plain", text=text)]

    comp_mod = types.ModuleType("astrbot.api.message_components")
    comp_mod.Reply = _FakeReply
    sent_records: list[dict] = []

    def _make_live_event(text: str, sender: str, msg_id: str, *, fail_send: bool = False):
        event = NS(
            get_message_str=lambda: text,
            get_group_id=lambda: "room_mention@chatroom",
            get_sender_id=lambda: sender,
            get_self_id=lambda: "wxid_bot",
            get_messages=lambda: [NS(type="plain", text=text)],
            is_at_or_wake_command=False,
            message_obj=NS(raw_message=None, message_id=msg_id),
            plain_result=lambda value: _FakeResult(value),
        )

        async def _send_fn(result):
            sent_records.append(
                {
                    "wake_during_send": event.is_at_or_wake_command,
                    "chain": list(result.chain),
                }
            )
            if fail_send:
                raise RuntimeError("simulated outbound failure")

        event.send = _send_fn
        return event

    saved_mods = {
        name: sys.modules.get(name)
        for name in ("astrbot", "astrbot.api", "astrbot.api.message_components")
    }
    try:
        sys.modules["astrbot"] = types.ModuleType("astrbot")
        sys.modules["astrbot.api"] = types.ModuleType("astrbot.api")
        sys.modules["astrbot.api.message_components"] = comp_mod

        ev1 = _make_live_event("哈哈", "wxid_u1", "101")
        ev2 = _make_live_event("哈哈", "wxid_u2", "102")
        assert _send(plugin, ev1) == []
        assert sent_records == []
        # Direct event.send delivers without yielding to ResultDecorateStage/AngelHeart.
        assert _send(plugin, ev2) == []
        assert len(sent_records) == 1
        assert sent_records[0]["wake_during_send"] is True
        assert isinstance(sent_records[0]["chain"][0], _FakeReply)
        assert sent_records[0]["chain"][0].id == "102"
        assert sent_records[0]["chain"][1].text == "哈哈"
        # Flag must be restored to False immediately so later handlers (AngelHeart/LLM) do not wake.
        assert ev2.is_at_or_wake_command is False

        # Send error must not leak unhandled exception or leave is_at_or_wake_command stuck True.
        clock.advance(130)
        ev3 = _make_live_event("早安", "wxid_u1", "103")
        ev4 = _make_live_event("早安", "wxid_u2", "104", fail_send=True)
        assert _send(plugin, ev3) == []
        assert _send(plugin, ev4) == []
        assert len(sent_records) == 2
        assert sent_records[1]["wake_during_send"] is True
        assert ev4.is_at_or_wake_command is False
    finally:
        for name, original in saved_mods.items():
            if original is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = original

    # Generator-only fallback (no event.send) also sets wake during yield and restores after.
    clock.advance(130)
    ev5 = _group_event("晚安", sender="wxid_u1", group="room_mention@chatroom")
    ev6 = _group_event("晚安", sender="wxid_u2", group="room_mention@chatroom")
    assert _send(plugin, ev5) == []
    seen_wake_at_yield: list[bool] = []

    async def _collect_with_wake_check():
        out = []
        async for item in plugin.on_group_message(ev6):
            seen_wake_at_yield.append(ev6.is_at_or_wake_command)
            out.append(item)
        return out

    assert asyncio.run(_collect_with_wake_check()) == [("plain", "晚安")]
    assert seen_wake_at_yield == [True]
    assert ev6.is_at_or_wake_command is False

    # Verify patched OutboundGroupPolicy authorizes reply+wake=True in mention mode,
    # denies reply+wake=False in mention mode, and still denies off / bot_enabled=False.
    import subprocess as _sp

    patch_root = Path(__file__).resolve().parents[1]
    bridge_dir = tmp_path / "bridge"
    (bridge_dir / "hook_41827_astrbot_bridge" / "src" / "hook_bridge").mkdir(parents=True)
    # Extract outbound_policy.py from hook-bridge-outbound-policy.patch using git apply into tmp_path
    patch_text = (patch_root / "patches" / "hook-bridge-outbound-policy.patch").read_text("utf-8")
    first_file = patch_text.split("\ndiff --git ", 1)[0] + "\n"
    (tmp_path / "outbound_only.patch").write_text(first_file, encoding="utf-8", newline="\n")
    _sp.run(["git", "init", "--quiet"], cwd=bridge_dir, check=True)
    _sp.run(["git", "apply", str(tmp_path / "outbound_only.patch")], cwd=bridge_dir, check=True)
    op_path = bridge_dir / "hook_41827_astrbot_bridge" / "src" / "hook_bridge" / "outbound_policy.py"
    op_spec = importlib.util.spec_from_file_location("test_repeater_outbound_policy", op_path)
    assert op_spec and op_spec.loader
    op_mod = importlib.util.module_from_spec(op_spec)
    sys.modules["test_repeater_outbound_policy"] = op_mod
    try:
        op_spec.loader.exec_module(op_mod)
    finally:
        sys.modules.pop("test_repeater_outbound_policy", None)

    policy_file = tmp_path / "group-policies.json"
    policy_file.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "accounts": {
                    "wxid_bot": {
                        "groups": {
                            "room_mention@chatroom": {"bot_enabled": True, "reply_mode": "mention"},
                            "room_off@chatroom": {"bot_enabled": True, "reply_mode": "off"},
                            "room_disabled@chatroom": {"bot_enabled": False, "reply_mode": "mention"},
                        }
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    policy = op_mod.OutboundGroupPolicy(policy_file)
    blocked = asyncio.run(policy.authorize("wxid_bot", "room_mention@chatroom", delivery="reply", wake=False))
    allowed = asyncio.run(policy.authorize("wxid_bot", "room_mention@chatroom", delivery="reply", wake=True))
    off_res = asyncio.run(policy.authorize("wxid_bot", "room_off@chatroom", delivery="reply", wake=True))
    dis_res = asyncio.run(policy.authorize("wxid_bot", "room_disabled@chatroom", delivery="reply", wake=True))
    assert blocked.allowed is False
    assert allowed.allowed is True
    assert off_res.allowed is False
    assert dis_res.allowed is False
