from __future__ import annotations

import ast
import json
from pathlib import Path
import re
import shutil
import subprocess
import sys
from types import SimpleNamespace

import pytest


REPOSITORY = Path(__file__).parents[1]
PROJECT_PLUGINS = Path(__file__).parents[1] / "vendor/data/plugins"


def _patched(tmp_path: Path, module: str, relative: str, *, all_patches: bool = False,
             source_root: Path = PROJECT_PLUGINS) -> str:
    source = source_root / module / relative
    if not source.is_file():
        pytest.fail("Local plugin source checkout is unavailable")
    base_patch = REPOSITORY / "patches" / f"astrbot-plugin-{module}.patch"
    patches = [base_patch]
    if all_patches:
        patches = sorted(
            REPOSITORY.glob(f"patches/astrbot-plugin-{module}*.patch"),
            key=lambda path: (0 if "--" not in path.stem else 1, path.name.casefold()),
        )
    # Each portability patch may also adapt lifecycle code in other files.
    # Use an isolated repository so git does not silently skip paths outside
    # a parent checkout when pytest's temporary directory happens to be in it.
    subprocess.run(["git", "init", "--quiet"], cwd=tmp_path, check=True, capture_output=True)
    for patch in patches:
        for path in re.findall(r"^--- a/(.+)$", patch.read_text(encoding="utf-8"), re.MULTILINE):
            original = source_root / module / path
            destination = tmp_path / path
            if destination.exists():
                continue
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(original, destination)
        subprocess.run(
            ["git", "apply", "--ignore-space-change", str(patch)],
            cwd=tmp_path, check=True, capture_output=True,
        )
    return (tmp_path / relative).read_text(encoding="utf-8")


def _function(source: str, name: str, namespace: dict):
    tree = ast.parse(source)
    selected = next(node for node in ast.walk(tree) if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == name)
    exec(compile(ast.Module(body=[selected], type_ignores=[]), "plugin-test", "exec"), namespace)
    return namespace[name]


def test_youtube_uses_bundled_node_without_global_install(tmp_path: Path, monkeypatch) -> None:
    source = _patched(tmp_path, "astrbot_plugin_parser", "core/download.py")
    playwright_root = tmp_path / "playwright"
    (playwright_root / "driver").mkdir(parents=True)
    node = playwright_root / "driver" / "node.exe"
    node.write_bytes(b"node")
    monkeypatch.setitem(sys.modules, "playwright", SimpleNamespace(__file__=str(playwright_root / "__init__.py")))
    helper = _function(source, "_bundled_node_runtimes", {"Path": Path})
    assert helper() == {"node": {"path": str(node)}}


def test_report_patch_preserves_browser_fallback(tmp_path: Path) -> None:
    source = (REPOSITORY / "runtime/astrbot_plugin_qq_group_daily_analysis/src/infrastructure/reporting/generators.py").read_text("utf-8")
    tree = ast.parse(source)
    launches = [node for node in ast.walk(tree) if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "launch"]
    channels = [[keyword.value.value for keyword in node.keywords if keyword.arg == "channel" and isinstance(keyword.value, ast.Constant)] for node in launches]
    assert channels == [["msedge"], []]


def test_group_member_notice_has_independent_hot_read_switches(tmp_path: Path) -> None:
    source = _patched(tmp_path, "jiang_group_notice", "main.py")
    schema = json.loads((tmp_path / "_conf_schema.json").read_text(encoding="utf-8"))

    assert {
        "notify_join",
        "notify_leave",
        "notify_profile_change",
        "leave_title",
        "leave_body",
        "profile_change_title",
        "profile_change_body",
    } <= set(schema)
    assert schema["notify_leave"]["default"] is True
    assert 'self._is_enabled("notify_join")' in source
    assert 'self._is_enabled("notify_leave")' in source
    assert 'self._is_enabled("notify_profile_change")' in source
    assert 'self._get_config_value("leave_title"' in source
    assert 'self._get_config_value("profile_change_body"' in source
    assert "old_label=old_label" in source


def test_group_member_notice_cards_are_routed_as_reactive_group_events(
    tmp_path: Path,
) -> None:
    source = _patched(tmp_path, "jiang_group_notice", "main.py")
    calls = []

    class Bot:
        async def call_action(self, **kwargs):
            calls.append(kwargs)

    namespace = {
        "AstrMessageEvent": object,
        "logger": SimpleNamespace(info=lambda *_args: None, error=lambda *_args: None),
    }
    send_link_card = _function(source, "_send_link_card", namespace)

    group_event = SimpleNamespace(
        message_obj=SimpleNamespace(group_id="room@chatroom"),
        bot=Bot(),
    )
    numeric_event = SimpleNamespace(
        message_obj=SimpleNamespace(group_id="123456"),
        bot=Bot(),
    )

    __import__("asyncio").run(
        send_link_card(group_event, "title", "desc", "https://example.test", "image")
    )
    __import__("asyncio").run(
        send_link_card(numeric_event, "title", "desc", "https://example.test", "image")
    )

    assert calls[0]["_wechatrebot_delivery"] == "reply"
    assert calls[0]["_wechatrebot_wake"] is True
    assert "_wechatrebot_delivery" not in calls[1]
    assert calls[1]["group_id"] == 123456


def test_group_member_notice_cards_omit_group_nickname_and_default_leave_time(
    tmp_path: Path,
) -> None:
    import asyncio
    from datetime import datetime, timedelta, timezone
    from wechatrebot_manager.runtime_config import sync_startup_plugins

    source = _patched(tmp_path, "jiang_group_notice", "main.py")
    schema = json.loads((tmp_path / "_conf_schema.json").read_text(encoding="utf-8"))
    assert schema["leave_body"]["default"] == "时间：{leave_time}"

    sent_cards: list[dict] = []

    class FakeStar:
        pass

    class FakeCustomFilter:
        def __init__(self, raise_error=False):
            self.raise_error = raise_error

    class FakeFilter:
        @staticmethod
        def custom_filter(_cls, priority=0):
            return lambda fn: fn

    namespace: dict = {}
    fake_astrbot = SimpleNamespace(
        api=SimpleNamespace(
            star=SimpleNamespace(Star=FakeStar, Context=object),
            event=SimpleNamespace(AstrMessageEvent=object, filter=FakeFilter),
        ),
        core=SimpleNamespace(
            star=SimpleNamespace(filter=SimpleNamespace(custom_filter=SimpleNamespace(CustomFilter=FakeCustomFilter))),
            config=SimpleNamespace(AstrBotConfig=dict),
        ),
    )
    saved = {
        k: sys.modules.get(k)
        for k in (
            "astrbot",
            "astrbot.api",
            "astrbot.api.event",
            "astrbot.core",
            "astrbot.core.star",
            "astrbot.core.star.filter",
            "astrbot.core.star.filter.custom_filter",
            "astrbot.core.config",
        )
    }
    sys.modules["astrbot"] = fake_astrbot
    sys.modules["astrbot.api"] = fake_astrbot.api
    sys.modules["astrbot.api.event"] = fake_astrbot.api.event
    sys.modules["astrbot.core"] = fake_astrbot.core
    sys.modules["astrbot.core.star"] = fake_astrbot.core.star
    sys.modules["astrbot.core.star.filter"] = fake_astrbot.core.star.filter
    sys.modules["astrbot.core.star.filter.custom_filter"] = fake_astrbot.core.star.filter.custom_filter
    sys.modules["astrbot.core.config"] = fake_astrbot.core.config
    try:
        exec(compile(source, "jiang_group_notice.py", "exec"), namespace)
    finally:
        for k, v in saved.items():
            if v is None:
                sys.modules.pop(k, None)
            else:
                sys.modules[k] = v

    class Bot:
        async def call_action(self, **kwargs):
            sent_cards.append(kwargs)
            return {"status": "ok"}

    def make_event(raw: dict):
        return SimpleNamespace(
            message_obj=SimpleNamespace(group_id=raw["group_id"], raw_message=raw),
            bot=Bot(),
            stop_event=lambda: None,
        )

    plugin = namespace["Main"](
        context=object(),
        config={
            "notify_join": True,
            "notify_leave": True,
            "welcome_title": "🎉 欢迎新成员加入！",
            "welcome_tail": "欢迎来到 {group_name}~",
            "leave_title": "👋 有成员离开了群聊",
            "leave_body": "离开了 {group_name}",  # legacy persisted default
        },
    )
    # 1. Join card: NO 群昵称 line, line 1 = 名称, line 2 = welcome_tail
    asyncio.run(
        plugin.on_member_joined(
            make_event(
                {
                    "group_id": "88@chatroom",
                    "user_id": "wxid_u1",
                    "wx_nickname": "祈",
                    "wx_display_name": "祈的群名片",
                    "wx_group_name": "WXRebot",
                    "wx_avatar": "https://wx.qlogo.cn/mmhead/ver_1/demo/0",
                    "time": 1798680737,
                }
            )
        )
    )
    join_card = sent_cards[-1]["message"][0]["data"]
    assert join_card["desc"] == "名称: 祈\n欢迎来到 WXRebot~"
    assert "群昵称" not in join_card["desc"]

    # 2. Leave card: NO 群昵称 line, legacy default auto-upgraded to 时间：YYYY-MM-DD HH:MM:SS
    leave_ts = int(datetime(2026, 12, 31, 9, 26, 15, tzinfo=timezone(timedelta(hours=8))).timestamp())
    asyncio.run(
        plugin.on_member_left(
            make_event(
                {
                    "group_id": "88@chatroom",
                    "user_id": "wxid_u1",
                    "wx_nickname": "祈",
                    "wx_display_name": "祈的群名片",
                    "wx_group_name": "WXRebot",
                    "wx_avatar": "https://wx.qlogo.cn/mmhead/ver_1/demo/0",
                    "time": leave_ts,
                }
            )
        )
    )
    leave_card = sent_cards[-1]["message"][0]["data"]
    assert leave_card["desc"] == "名称: 祈\n时间：2026-12-31 09:26:15"
    assert "群昵称" not in leave_card["desc"]
    assert "离开了" not in leave_card["desc"]

    # 3. Custom Feature Center leave_body is respected verbatim on line 2
    plugin.config["leave_body"] = "慢走，时间 {leave_time}"
    asyncio.run(
        plugin.on_member_left(
            make_event(
                {
                    "group_id": "88@chatroom",
                    "user_id": "wxid_u1",
                    "wx_nickname": "祈",
                    "wx_display_name": "",
                    "wx_group_name": "WXRebot",
                    "wx_avatar": "https://wx.qlogo.cn/mmhead/ver_1/demo/0",
                    "time": leave_ts,
                }
            )
        )
    )
    custom_card = sent_cards[-1]["message"][0]["data"]
    assert custom_card["desc"] == "名称: 祈\n慢走，时间 2026-12-31 09:26:15"

    # 4. sync_startup_plugins migrates existing persisted jiang_group_notice_config.json
    install_root = tmp_path / "install"
    cfg_dir = install_root / "app/astrbot/data/config"
    cfg_dir.mkdir(parents=True)
    (install_root / "app/astrbot/data/cmd_config.json").write_text(json.dumps({}), encoding="utf-8")
    gn_cfg = cfg_dir / "jiang_group_notice_config.json"
    gn_cfg.write_text(json.dumps({"leave_body": "离开了 {group_name}"}, ensure_ascii=False), encoding="utf-8")
    sync_startup_plugins(install_root)
    assert json.loads(gn_cfg.read_text(encoding="utf-8"))["leave_body"] == "时间：{leave_time}"


def test_image_generation_common_config_applies_stored_api_keys(tmp_path: Path) -> None:
    source = _patched(tmp_path, "jiang_image", "main.py", all_patches=True)
    schema = json.loads((tmp_path / "_conf_schema.json").read_text(encoding="utf-8"))
    assert {
        "primary_api_key",
        "secondary_api_key",
    } <= set(schema)
    assert all(schema[key]["default"] == "" for key in (
        "primary_api_key", "secondary_api_key"
    ))
    assert "tertiary_api_key" not in schema

    apply_config = _function(
        source,
        "_apply_plugin_config",
        {"re": re, "ImageModelConfigError": ValueError},
    )
    updates = []
    manager = SimpleNamespace(
        public_config=lambda: {
            "active_model": "primary",
            "models": [{
                "id": "primary", "name": "Primary", "enabled": True,
                "base_url": "https://old.invalid/v1", "model": "old-image",
                "fallback_priority": 0, "api_key_source": {"type": "environment", "env_name": "OLD_KEY"},
            }],
        },
        upsert_profile=lambda payload: updates.append(payload),
    )
    plugin = SimpleNamespace(
        config={
            "primary_api_key": "new-secret",
            "primary_base_url": "https://images.example/v1",
            "primary_model": "image-model",
        },
        model_manager=manager,
    )

    apply_config(plugin)

    assert updates[0]["api_key_source"] == {"type": "stored"}
    assert updates[0]["api_key"] == "new-secret"
    assert updates[0]["base_url"] == "https://images.example/v1"
    assert updates[0]["model"] == "image-model"


def test_link_parser_default_template_enables_douyin_without_customer_config() -> None:
    template_path = PROJECT_PLUGINS / "astrbot_plugin_parser" / "default_template.json"
    if not template_path.is_file():
        pytest.fail("Local plugin source checkout is unavailable")
    templates = json.loads(template_path.read_text(encoding="utf-8-sig"))
    douyin = next(item for item in templates if item.get("__template_key") == "douyin")

    assert douyin["enable"] is True


def test_music_command_accepts_wechat_whitespace_and_marks_card_as_reply(
    tmp_path: Path,
) -> None:
    source = _patched(tmp_path, "astrbot_plugin_music", "main.py")
    namespace = {"re": re}
    parser = _function(source, "_parse_music_command", namespace)
    plugin = SimpleNamespace(keywords=["网易点歌"])

    assert parser(plugin, "点歌 七里香") == ("点歌", "七里香")
    assert parser(plugin, "点歌\u2005七里香") == ("点歌", "七里香")
    assert parser(plugin, "七里香") is None
    assert "event.is_at_or_wake_command = True" in source
    assert 'event.plain_result("点歌服务暂时不可用，请稍后再试。")' in source
    assert 'logger.error(f"点歌搜索失败: {type(exc).__name__}")' in source
    assert source.count("event.stop_event()") >= 4
    sender = (tmp_path / "core/sender.py").read_text(encoding="utf-8")
    assert '"_wechatrebot_delivery": "reply"' in sender
    assert '"_wechatrebot_wake": True' in sender
    platform = (tmp_path / "core/platform/__init__.py").read_text(encoding="utf-8")
    assert "except ModuleNotFoundError as exc" in platform
    assert "class MetingMusic" in platform
    compile(platform, "music-platform-init", "exec")


def test_shared_tool_sources_are_part_of_payload() -> None:
    entries = json.loads((REPOSITORY / "release/source-manifest.json").read_text(encoding="utf-8"))["entries"]
    targets = {entry["target"] for entry in entries}
    assert {
        "app/astrbot/nonebot-plugin-mystool/src/nonebot_plugin_mystool",
        "app/astrbot/nonebot-plugin-mystool/LICENSE",
        "app/astrbot/ai_plugin/nonebot_plugin_rocom",
    } <= targets
