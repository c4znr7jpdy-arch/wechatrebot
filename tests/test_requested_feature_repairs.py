from __future__ import annotations
from webui_source import manager_script

import json
from pathlib import Path
import re
import shutil
import subprocess

from wechatrebot_manager import app_shell
from wechatrebot_manager.group_feature_runtime import DEFAULT_GROUP_FEATURES
from wechatrebot_manager.group_policy import DEFAULT_GROUP_FEATURES as MANAGER_DEFAULTS
from wechatrebot_manager.plugin_center import _group_analysis_schedule_schema, _setu_schema
from wechatrebot_manager.plugin_guides import get_plugin_guide


ROOT = Path(__file__).parents[1]
PROJECT_PLUGINS = ROOT / "vendor/data/plugins"


def _apply_plugin_patches(tmp_path: Path, module: str) -> Path:
    source_root = PROJECT_PLUGINS / module
    patches = sorted(
        ROOT.glob(f"patches/astrbot-plugin-{module}--*.patch"),
        key=lambda path: path.name.casefold(),
    )
    paths: set[str] = set()
    for patch in patches:
        paths.update(re.findall(r"^--- a/(.+)$", patch.read_text(encoding="utf-8"), re.MULTILINE))
    for relative in paths:
        destination = tmp_path / relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source_root / relative, destination)
    subprocess.run(["git", "init", "--quiet"], cwd=tmp_path, check=True)
    subprocess.run(["git", "add", "."], cwd=tmp_path, check=True)
    subprocess.run(
        ["git", "-c", "user.name=check", "-c", "user.email=check@example.invalid", "commit", "--quiet", "-m", "check"],
        cwd=tmp_path,
        check=True,
    )
    for patch in patches:
        subprocess.run(["git", "apply", "--check", str(patch)], cwd=tmp_path, check=True)
        subprocess.run(["git", "apply", str(patch)], cwd=tmp_path, check=True)
    return tmp_path


def test_setu_runtime_and_schema_patches_apply(tmp_path: Path) -> None:
    checkout = _apply_plugin_patches(tmp_path, "jiang_commands")
    source = (checkout / "main.py").read_text(encoding="utf-8")
    schema = json.loads((checkout / "_conf_schema.json").read_text(encoding="utf-8"))
    assert "setu_recall_enabled" in schema
    assert "auto_recall_delay" in source
    assert "_wechatrebot_delivery" in source
    assert "self.config.get(\"setu_recall_enabled\", True)" in source
    assert "event.is_at_or_wake_command = True" in source
    assert r'r"图来(?:\s*(\d{1,3})\s*秒?)?"' in source

    # Execute random_image + _send_random_image_with_recall directly to verify
    # default configured recall, explicit "图来 15秒" override, recall disabled,
    # and failed action dict handling.
    import ast
    import asyncio
    import tempfile as _tempfile
    from types import SimpleNamespace

    tree = ast.parse(source)
    main_cls = next(
        node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == "Main"
    )
    methods = {
        node.name: node
        for node in main_cls.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        and node.name in {"random_image", "_send_random_image_with_recall"}
    }
    for fn in methods.values():
        fn.decorator_list = []
    stub_cls = ast.ClassDef(
        name="StubMain", bases=[], keywords=[], body=list(methods.values()), decorator_list=[]
    )
    ast.fix_missing_locations(stub_cls)
    calls: list[dict] = []
    ns = {
        "AstrMessageEvent": object,
        "re": re,
        "tempfile": _tempfile,
        "logger": SimpleNamespace(info=lambda *a: None, warning=lambda *a: None, debug=lambda *a: None, exception=lambda *a: None),
        "_strip_system_identity_prefix": lambda s: s,
        "_random_image_proxy_override": lambda: None,
        "_fetch_random_image": lambda *_a, **_k: SimpleNamespace(
            status_code=200, headers={"Content-Type": "image/jpeg"}, content=b"\xff\xd8" + b"0" * 2048
        ),
        "_is_valid_random_image_response": lambda _r: True,
    }
    exec(compile(ast.Module(body=[stub_cls], type_ignores=[]), "setu-test", "exec"), ns)
    plugin = ns["StubMain"]()
    plugin.config = {"setu_recall_enabled": True, "setu_recall_seconds": 25}

    class FakeBot:
        def __init__(self, response):
            self._response = response

        async def call_action(self, action, **kwargs):
            calls.append({"action": action, **kwargs})
            return self._response

    async def run_cmd(text: str, response=None):
        ev = SimpleNamespace(
            message_str=text,
            is_at_or_wake_command=False,
            stop_event=lambda: None,
            get_group_id=lambda: "88@chatroom",
            get_sender_id=lambda: "wxid_u1",
            bot=FakeBot({"status": "ok", "retcode": 0} if response is None else response),
            image_result=lambda p: ("fallback_image", p),
            plain_result=lambda t: ("plain", t),
        )
        out = []
        async for item in plugin.random_image(ev):
            out.append(item)
        return ev, out

    ev1, out1 = asyncio.run(run_cmd("图来"))
    assert ev1.is_at_or_wake_command is True and out1 == []
    assert calls[-1]["auto_recall_delay"] == 25
    assert calls[-1]["_wechatrebot_delivery"] == "reply"
    assert calls[-1]["_wechatrebot_wake"] is True

    ev2, out2 = asyncio.run(run_cmd("图来 15秒"))
    assert ev2.is_at_or_wake_command is True and out2 == []
    assert calls[-1]["auto_recall_delay"] == 15

    plugin.config["setu_recall_enabled"] = False
    ev3, out3 = asyncio.run(run_cmd("图来"))
    assert ev3.is_at_or_wake_command is True and out3 == []
    assert "auto_recall_delay" not in calls[-1]
    assert calls[-1]["_wechatrebot_wake"] is True

    # Failed OneBot dict falls back cleanly (and event is marked wake-allowed).
    ev4, out4 = asyncio.run(run_cmd("图来 10", response={"status": "failed", "retcode": 10002}))
    assert ev4.is_at_or_wake_command is True and len(out4) == 1 and out4[0][0] == "fallback_image"
    Path(out4[0][1]).unlink(missing_ok=True)
    for c in calls:
        img_p = Path(c["message"][0]["data"]["file"])
        img_p.unlink(missing_ok=True)


def test_proactive_labels_patch_removes_internal_umo_term(tmp_path: Path) -> None:
    checkout = _apply_plugin_patches(tmp_path, "astrbot_plugin_proactive_chat")
    schema = (checkout / "_conf_schema.json").read_text(encoding="utf-8")
    assert "UMO" not in schema
    assert "私聊对象列表" in schema
    assert "群聊对象列表" in schema


def test_feature_center_and_history_contracts_are_exposed() -> None:
    webui = Path(app_shell.__file__).with_name("app_webui")
    script = manager_script()
    markup = (webui / "index.html").read_text(encoding="utf-8")
    assert "jiang_commands.setu" not in script  # generated by the manager API, not a hard-coded preview
    assert 'value="group_analysis"' in markup
    assert "renderGroupAnalysisMigration" in script
    assert 'openScheduledEditor(null, false, action)' in script
    assert 'group_analysis: {days: 1}' in script
    assert "确认迁移为草稿" in script
    assert "historyAutoDate" not in script
    assert "input.showPicker()" in script


def test_group_analysis_schedule_is_removed_from_feature_form() -> None:
    schema = {
        "basic": {"type": "object", "items": {
            "analysis_days": {"type": "int"},
            "group_list_mode": {"type": "string"},
            "group_list": {"type": "list"},
        }},
        "auto_analysis": {
            "type": "object",
            "items": {
                "scheduled_group_list": {"type": "list"},
                "auto_analysis_time": {"type": "list"},
                "scheduled_group_list_mode": {"type": "string"},
            },
        }
    }
    schedule = _group_analysis_schedule_schema(schema)
    assert set(schedule["auto_analysis"]["items"]) == {
        "scheduled_group_list",
        "auto_analysis_time",
        "scheduled_group_list_mode",
    }
    assert set(schedule["basic"]["items"]) == {"analysis_days", "group_list_mode", "group_list"}
    assert set(_setu_schema({})) == {"setu_recall_enabled", "setu_recall_seconds"}
    assert "jiang_mystool" in DEFAULT_GROUP_FEATURES
    assert DEFAULT_GROUP_FEATURES == MANAGER_DEFAULTS


def test_game_plugin_commands_are_visible_in_feature_guides() -> None:
    mystool = get_plugin_guide("jiang_mystool")
    rocom = get_plugin_guide("jiang_rocom")
    mystool_commands = [item[0] for group in mystool["commands"] for item in group["items"]]
    rocom_commands = [item[0] for group in rocom["commands"] for item in group["items"]]
    assert "/登录状态" in mystool_commands
    assert "/兑换 +/- 商品ID" in mystool_commands
    assert "/账号设置 [账户ID] …" in mystool_commands
    assert "/洛克绑定列表" in rocom_commands
    assert "/洛克配种 <精灵A> <精灵B>" in rocom_commands
    assert "/订阅家园菜园 [UID]" in rocom_commands
