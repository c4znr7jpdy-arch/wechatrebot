from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from test_launcher import _layout, _FakeProcess
from wechatrebot_manager import launcher
from wechatrebot_manager.runtime_config import sync_startup_plugins
from wechatrebot_manager.version_slots import switch_active_slot

ROOT = Path(__file__).resolve().parents[1]
MODULES = ["jiang_bili", "jiang_knowledge_base", "jiang_instant_memo"]


def test_slot_imports_replace_legacy_without_loading_other_modules(tmp_path):
    old = tmp_path / "app/astrbot"
    slot = tmp_path / "versions/1.0.41/app/astrbot/data/plugins"
    legacy = old / "data/plugins"
    for folder in (legacy, slot):
        (folder / "shared").mkdir(parents=True)
    (legacy / "shared/main.py").write_text("raise ImportError('legacy')", encoding="utf-8")
    (legacy / "stale").mkdir()
    (legacy / "stale/main.py").write_text("raise RuntimeError('retired')", encoding="utf-8")
    for name in ["shared", *MODULES]:
        folder = slot / name
        folder.mkdir(exist_ok=True)
        (folder / "main.py").write_text("from .helper import VALUE", encoding="utf-8")
        (folder / "helper.py").write_text("VALUE = 41", encoding="utf-8")

    script = """
import importlib, importlib.util, sys
from pathlib import Path
sys.path[:0] = [sys.argv[1],sys.argv[2]]
from slot_plugins import bind_plugin_namespace
plugins = Path(sys.argv[3])
bind_plugin_namespace(str(plugins))
bind_plugin_namespace(str(plugins))
for name in sys.argv[4:]:
    mod = importlib.import_module('data.plugins.'+name+'.main')
    assert mod.VALUE == 41 and Path(mod.__file__) == plugins / name / 'main.py'
sys.path.insert(0, sys.argv[1])
importlib.invalidate_caches()
assert importlib.util.find_spec('data.plugins.stale') is None
for name in list(sys.modules):
    if name.startswith("data.plugins"):
        del sys.modules[name]
assert importlib.import_module("data.plugins.shared.main").VALUE == 41
try:
    bind_plugin_namespace(str(Path(sys.argv[1]) / 'data/plugins'))
except ImportError:
    pass
else:
    raise AssertionError("loaded data namespace was redirected")
"""
    subprocess.run([sys.executable, "-I", "-B", "-c", script, str(old),
                    str(ROOT / "runtime/jiang_shared"), str(slot), "shared", *MODULES],
                   check=True, cwd=old)


def _delivery(root: Path, names: list[str]) -> None:
    path = root / "legal/feature-set.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    rows = [{"module": name, "configuration": "page", "display_name": name} for name in names]
    rows.append({"module": "hidden", "display_name": "hidden", "configuration": "none",
                 "visible": False, "default_enabled": False})
    path.write_text(json.dumps({"features": rows}), encoding="utf-8")


def test_supervisor_reconciles_current_allowlist_before_spawn(tmp_path, monkeypatch):
    _layout(tmp_path)
    _delivery(tmp_path, ["legacy"])
    target = tmp_path / "versions/1.0.41"
    _layout(target)
    _delivery(target, ["shared", *MODULES])
    cmd = tmp_path / "app/astrbot/data/cmd_config.json"
    cmd.write_text(json.dumps({"plugin_set": ["shared"], "wechatrebot_feature_scope_version": 2,
                               "other": {"custom": 42}}), encoding="utf-8")
    switch_active_slot(tmp_path, version="1.0.41")
    specs = launcher.build_service_specs(tmp_path)[:1]
    monkeypatch.setattr(launcher, "port_accepting", lambda *args: False)
    monkeypatch.setattr(launcher.ProcessSupervisor, "_check_authorization", lambda *args: None)
    events = []

    def popen(argv, **kwargs):
        payload = json.loads(cmd.read_text(encoding="utf-8"))
        assert payload["plugin_set"] == ["shared", *MODULES]
        assert payload["other"] == {"custom": 42}
        events.append("checked")
        return _FakeProcess("astrbot", events)

    supervisor = launcher.ProcessSupervisor(specs, popen_factory=popen,
                                            readiness_waiter=lambda *args: True)
    supervisor.start()
    supervisor.stop()
    assert events[0] == "checked"
    before = cmd.stat().st_mtime_ns
    sync_startup_plugins(tmp_path)
    assert cmd.stat().st_mtime_ns == before


def test_invalid_settings_do_not_get_replaced(tmp_path):
    _layout(tmp_path)
    _delivery(tmp_path, MODULES)
    path = tmp_path / "app/astrbot/data/cmd_config.json"
    path.write_text("{broken")
    with pytest.raises(ValueError):
        sync_startup_plugins(tmp_path)
    assert path.read_text() == "{broken"
