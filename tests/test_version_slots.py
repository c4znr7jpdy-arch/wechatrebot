from __future__ import annotations

import hashlib
import importlib.util
import json
import os
from pathlib import Path
import sys
from types import SimpleNamespace

import pytest

from wechatrebot_manager import desktop, launcher, plugin_configuration
from wechatrebot_manager.licensing import runtime_guard
from wechatrebot_manager.version_slots import (
    CURRENT_SLOT_FILE,
    SHELL_EXECUTABLE_NAME,
    VERSION_MANIFEST_FILE,
    active_manager_executable,
    active_release_identity,
    active_version_root,
    cleanup_old_version_slots,
    confirm_slot_startup,
    migrate_legacy_to_version_slot,
    read_current_slot,
    resolve_slot_for_launch,
    rollback_pending_slot,
    slot_name_for_release,
    switch_active_slot,
    version_dir,
)


def _create_slot(root: Path, slot_name: str, marker_text: str = "code") -> Path:
    vdir = version_dir(root, slot_name)
    pkg = vdir / "manager" / "src" / "wechatrebot_manager"
    pkg.mkdir(parents=True, exist_ok=True)
    (pkg / "__init__.py").write_text(f'MARKER = "{marker_text}"\n', encoding="utf-8")
    (vdir / VERSION_MANIFEST_FILE).write_text(
        json.dumps({"schema_version": 1, "version": slot_name, "layers": {}}),
        encoding="utf-8",
    )
    return vdir


def _create_shell(root: Path, shell_id: str, content: bytes = b"MZ-shell") -> Path:
    exe = root / "shells" / shell_id / SHELL_EXECUTABLE_NAME
    exe.parent.mkdir(parents=True, exist_ok=True)
    exe.write_bytes(content)
    return exe


def _load_script(name: str):
    path = Path(__file__).parents[1] / "scripts" / name
    spec = importlib.util.spec_from_file_location(name.removesuffix(".py"), path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_slot_name_for_release_and_validation() -> None:
    assert slot_name_for_release("1.0.34") == "1.0.34"
    assert slot_name_for_release("1.0.34", 0) == "1.0.34"
    assert slot_name_for_release("1.0.34", 7) == "1.0.34-b7"
    with pytest.raises(ValueError):
        slot_name_for_release("../bad")
    with pytest.raises(ValueError):
        slot_name_for_release("CON")


def test_switch_confirm_rollback_and_cleanup(tmp_path: Path) -> None:
    root = tmp_path / "install"
    _create_slot(root, "1.0.33")
    _create_slot(root, "1.0.34")
    _create_slot(root, "1.0.34-b2")
    shell_old = _create_shell(root, "shell-1111111111111111", b"old")
    shell_new = _create_shell(root, "shell-2222222222222222", b"new")

    switch_active_slot(root, version="1.0.33", active_version="1.0.33", shell_id="shell-1111111111111111")
    assert active_version_root(root) == (root / "versions" / "1.0.33").resolve()
    assert active_manager_executable(root) == shell_old.resolve()
    assert active_release_identity(root) == ("1.0.33", 0)

    update_id = "a" * 32
    switch_active_slot(
        root,
        version="1.0.34-b2",
        active_version="1.0.34",
        build=2,
        shell_id="shell-2222222222222222",
        update_id=update_id,
    )
    assert active_release_identity(root) == ("1.0.34", 2)
    assert active_manager_executable(root) == shell_new.resolve()

    # First launch increments pending_attempts 0 -> 1 without rolling back.
    resolved_dir, resolved_exe, slot1 = resolve_slot_for_launch(root)
    assert resolved_dir == (root / "versions" / "1.0.34-b2").resolve()
    assert resolved_exe == shell_new.resolve()
    assert slot1["pending_attempts"] == 1

    # Second unconfirmed launch automatically rolls back to 1.0.33 + previous shell.
    rb_dir, rb_exe, rb_slot = resolve_slot_for_launch(root)
    assert rb_dir == (root / "versions" / "1.0.33").resolve()
    assert rb_exe == shell_old.resolve()
    assert rb_slot["active"] == "1.0.33"
    assert rb_slot["pending_update_id"] == ""
    result = json.loads((root / "updates" / "update-result.json").read_text(encoding="utf-8"))
    assert result["ok"] is False
    assert result["error_code"] == "UPD-1009"
    assert result["recovery_status"] == "restored"
    assert result["version"] == "1.0.34"
    assert result["from_version"] == "1.0.33"

    # Retry switch to 1.0.34-b2 and confirm startup -> cleans up 1.0.33 and 1.0.34 + old shell.
    update_id2 = "b" * 32
    switch_active_slot(
        root,
        version="1.0.34-b2",
        active_version="1.0.34",
        build=2,
        shell_id="shell-2222222222222222",
        update_id=update_id2,
    )
    resolve_slot_for_launch(root)
    committed = confirm_slot_startup(root, update_id=update_id2)
    assert committed is not None and committed["pending_update_id"] == ""
    removed = cleanup_old_version_slots(root)
    assert "1.0.33" in removed
    assert "1.0.34" in removed
    assert "shells/shell-1111111111111111" in removed
    assert (root / "versions" / "1.0.34-b2").is_dir()
    assert shell_new.is_file()


def test_rollback_pending_slot_explicit(tmp_path: Path) -> None:
    root = tmp_path / "install"
    _create_slot(root, "1.0.0")
    _create_slot(root, "1.0.1")
    switch_active_slot(root, version="1.0.0")
    switch_active_slot(root, version="1.0.1", update_id="c" * 32)
    rolled = rollback_pending_slot(root, reason="启动崩溃")
    assert rolled is not None and rolled["active"] == "1.0.0"
    assert (root / "updates" / "update-result.json").is_file()
    assert rollback_pending_slot(root) is None


def test_migrate_legacy_to_version_slot_preserves_user_data_and_is_idempotent(tmp_path: Path) -> None:
    root = tmp_path / "install"
    (root / "manager/src/wechatrebot_manager").mkdir(parents=True)
    (root / "manager/src/wechatrebot_manager/__init__.py").write_text("__version__ = '1.0.33'\n", encoding="utf-8")
    (root / "app/engine/python/astrbot/core.py").mkdir(parents=True)
    (root / "app/engine/python/astrbot/core.py/a.py").write_text("engine", encoding="utf-8")
    (root / "app/bridge/src/hook_bridge").mkdir(parents=True)
    (root / "app/bridge/src/hook_bridge/config.py").write_text("bridge", encoding="utf-8")
    (root / "app/astrbot/data/config").mkdir(parents=True)
    (root / "app/astrbot/data/config/plugin_a_config.json").write_text('{"k":1}', encoding="utf-8")
    (root / "app/astrbot/data/cmd_config.json").write_text('{"user":true}', encoding="utf-8")
    (root / "config").mkdir(parents=True)
    (root / "config/manager.json").write_text('{"user":true}', encoding="utf-8")
    (root / "legal").mkdir()
    env_doc = {"schema_version": 1, "id": "D" * 64}
    (root / "legal/runtime-environment.json").write_text(json.dumps(env_doc), encoding="utf-8")

    slot = migrate_legacy_to_version_slot(root, version="1.0.33", build=5)
    assert slot is not None
    assert slot["active"] == "1.0.33-b5"
    assert slot["active_version"] == "1.0.33"
    assert slot["active_build"] == 5

    vdir = root / "versions" / "1.0.33-b5"
    assert (vdir / VERSION_MANIFEST_FILE).is_file()
    assert (vdir / "manager/src/wechatrebot_manager/__init__.py").is_file()
    assert (vdir / "app/astrbot/data/config/plugin_a_config.json").is_file()
    assert not (vdir / "app/astrbot/data/cmd_config.json").exists()
    assert not (vdir / "config/manager.json").exists()

    # Second call is idempotent even when slot is unchanged.
    slot2 = migrate_legacy_to_version_slot(root, version="1.0.34")
    assert slot2 == slot


def test_shell_entry_self_test_forwarding_and_crash_rollback(
    monkeypatch, tmp_path: Path,
) -> None:
    shell_entry = _load_script("shell_entry.py")
    self_test_out = tmp_path / "self-test.json"
    assert shell_entry.main(["self-test", "--output", str(self_test_out)]) == 0
    report = json.loads(self_test_out.read_text(encoding="utf-8"))
    assert report["ok"] is True and report["mode"] == "shell"
    assert report["cryptography"] is True and report["packaging"] is True

    root = tmp_path / "install"
    _create_slot(root, "1.0.33", "old")
    _create_slot(root, "1.0.34", "new")
    shell_old = _create_shell(root, "shell-1111111111111111")
    shell_new = _create_shell(root, "shell-2222222222222222")
    switch_active_slot(root, version="1.0.33", shell_id="shell-1111111111111111")
    switch_active_slot(root, version="1.0.34", shell_id="shell-2222222222222222", update_id="d" * 32)

    # Launching from old shell forwards to shell_new without consuming pending_attempts.
    spawned: list[tuple[list[str], dict[str, str]]] = []
    monkeypatch.setattr(
        shell_entry.subprocess,
        "Popen",
        lambda argv, **kw: spawned.append((list(argv), dict(kw["env"]))) or object(),
    )
    monkeypatch.setattr(shell_entry.sys, "executable", str(shell_old))
    monkeypatch.delenv("WECHATREBOT_SHELL_FORWARDED", raising=False)
    for var in (
        "WECHATREBOT_INSTALL_ROOT",
        "WECHATREBOT_VERSION_ROOT",
        "WECHATREBOT_FROZEN_SHELL",
        "WECHATREBOT_UPDATE_ID",
        "WECHATREBOT_UPDATE_FROM",
        "WECHATREBOT_UPDATE_TO",
    ):
        monkeypatch.delenv(var, raising=False)
    assert shell_entry.main(["gui", "--install-root", str(root)]) == 0
    assert len(spawned) == 1
    assert spawned[0][0][0] == str(shell_new.resolve())
    assert spawned[0][1]["WECHATREBOT_SHELL_FORWARDED"] == "1"
    assert read_current_slot(root)["pending_attempts"] == 0

    # Running from shell_new when cli raises uncaught crash rolls back to 1.0.33 and relaunches old shell.
    spawned.clear()
    monkeypatch.setattr(shell_entry.sys, "executable", str(shell_new))
    fake_cli = SimpleNamespace(main=lambda _argv: (_ for _ in ()).throw(RuntimeError("boom")))
    fake_pkg = SimpleNamespace(cli=fake_cli)
    monkeypatch.setitem(sys.modules, "wechatrebot_manager", fake_pkg)
    monkeypatch.setitem(sys.modules, "wechatrebot_manager.cli", fake_cli)
    monkeypatch.delenv("WECHATREBOT_SHELL_FORWARDED", raising=False)
    try:
        assert shell_entry.main(["gui", "--install-root", str(root)]) == 1
    finally:
        sys.modules.pop("wechatrebot_manager.cli", None)
        sys.modules.pop("wechatrebot_manager", None)

    rolled = read_current_slot(root)
    assert rolled is not None and rolled["active"] == "1.0.33" and rolled["shell_id"] == "shell-1111111111111111"
    assert len(spawned) == 1 and spawned[0][0][0] == str(shell_old.resolve())
    assert json.loads((root / "updates" / "update-result.json").read_text(encoding="utf-8"))["error_code"] == "UPD-1009"


def test_build_manager_shell_inputs_hash_and_mock_build(monkeypatch, tmp_path: Path) -> None:
    builder = _load_script("build_manager.py")
    real_root = Path(__file__).parents[1]
    hidden = builder.collect_shell_hidden_imports(real_root)
    assert "webview.platforms.edgechromium" in hidden
    assert "cryptography.hazmat.primitives.asymmetric.ed25519" in hidden
    assert "wechatrebot_manager" not in hidden
    assert "astrbot" not in hidden
    assert "System" not in hidden

    # Routine version bump in windows-version-info.txt must NOT invalidate shell inputs hash.
    fake_repo = tmp_path / "repo"
    for rel in (
        "release/build-requirements.lock",
        "scripts/shell_entry.py",
        "release/windows-version-info.txt",
        "src/wechatrebot_manager/app_webui/assets/app-icon.ico",
    ):
        src = real_root / rel
        dst = fake_repo / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_bytes(src.read_bytes())
    h1 = builder.compute_shell_inputs_hash(fake_repo)
    ver_info = fake_repo / "release/windows-version-info.txt"
    ver_info.write_text(
        ver_info.read_text(encoding="utf-8").replace("1.0.33", "1.0.34").replace("(1, 0, 33, 0)", "(1, 0, 34, 0)"),
        encoding="utf-8",
    )
    h2 = builder.compute_shell_inputs_hash(fake_repo)
    assert h1 == h2

    # Build --mode shell with mocked PyInstaller/self-test produces shell-build-manifest.json.
    builder.__file__ = str(real_root / "scripts" / "build_manager.py")
    monkeypatch.setattr(builder, "sys", SimpleNamespace(version_info=(3, 13), executable="python.exe"))
    monkeypatch.setattr(builder.platform, "architecture", lambda: ("64bit", ""))
    build_python = tmp_path / "py.exe"
    build_python.write_bytes(b"MZ")

    def fake_run(argv, **_kw):
        if "PyInstaller" in argv:
            dist = Path(argv[argv.index("--distpath") + 1]) / "WeChatReBotShell"
            (dist / "_internal").mkdir(parents=True)
            (dist / "WeChatReBotShell.exe").write_bytes(b"shell-exe")
            (dist / "_internal" / "dep.dll").write_bytes(b"dll")
        elif "self-test" in argv:
            report = {
                "ok": True, "mode": "shell", "frozen": True, "architecture": 64,
                "timezone_data": True, "webview2_backend": True,
                "cryptography": True, "packaging": True, "no_embedded_manager": True,
            }
            Path(argv[argv.index("--output") + 1]).write_text(json.dumps(report), encoding="utf-8")

    monkeypatch.setattr(builder, "_run", fake_run)
    out = real_root / "artifacts" / f".pytest-shell-{os.getpid()}-{hashlib.sha256(str(tmp_path).encode()).hexdigest()[:8]}"
    try:
        assert builder.main(["--mode", "shell", "--output", str(out), "--build-python", str(build_python)]) == 0
        manifest = json.loads((out / "shell-build-manifest.json").read_text(encoding="utf-8"))
        assert manifest["shell_id"].startswith("shell-")
        assert manifest["file_count"] == 2
        assert manifest["self_test"]["no_embedded_manager"] is True
    finally:
        import shutil
        shutil.rmtree(out, ignore_errors=True)


def test_version_slot_path_resolution_helpers(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.delenv("WECHATREBOT_INSTALL_ROOT", raising=False)
    monkeypatch.delenv("WECHATREBOT_VERSION_ROOT", raising=False)
    root = tmp_path / "install"
    vdir = _create_slot(root, "1.0.34")
    shell_exe = _create_shell(root, "shell-abcdef0123456789")
    switch_active_slot(root, version="1.0.34", shell_id="shell-abcdef0123456789")
    (root / ".wechatrebot-install.json").write_text('{"schema_version":1,"state":"ready"}', encoding="utf-8")

    assert desktop.install_root_from_executable(shell_exe) == root.resolve()

    engine_guard = vdir / "app/engine/python/wechatrebot_manager/licensing/runtime_guard.py"
    engine_guard.parent.mkdir(parents=True)
    engine_guard.write_text("# guard", encoding="utf-8")
    assert runtime_guard.resolve_install_root(engine_guard) == root.resolve()

    manager_guard = vdir / "manager/src/wechatrebot_manager/licensing/runtime_guard.py"
    manager_guard.parent.mkdir(parents=True, exist_ok=True)
    manager_guard.write_text("# guard", encoding="utf-8")
    assert runtime_guard.resolve_install_root(manager_guard) == root.resolve()

    plugin_control_path = Path(__file__).parents[1] / "runtime/jiang_capability_router/plugin_control.py"
    spec = importlib.util.spec_from_file_location("test_slot_plugin_control", plugin_control_path)
    assert spec and spec.loader
    plugin_control = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(plugin_control)
    plugin_file = vdir / "app/astrbot/data/plugins/jiang_capability_router/plugin_control.py"
    plugin_file.parent.mkdir(parents=True)
    plugin_file.write_text("# plugin", encoding="utf-8")
    monkeypatch.setattr(plugin_control, "__file__", str(plugin_file))
    assert plugin_control._install_root() == root.resolve()

    (vdir / "legal").mkdir(exist_ok=True)
    (vdir / "legal/feature-set.json").write_text('{"schema_version":1,"features":[]}', encoding="utf-8")
    (vdir / "legal/hook-binaries.json").write_text(
        json.dumps({
            "schema_version": 1,
            "files": [
                {"path": "x64 inject.exe", "sha256": "0" * 64},
                {"path": "libGLESv1-c2c-video-v2.dll", "sha256": "1" * 64},
            ],
        }),
        encoding="utf-8",
    )
    from wechatrebot_manager import feature_policy
    assert feature_policy.load_delivery_features(root) == ()
    assert plugin_configuration._plugin_root(root) == (vdir / "app/astrbot/data/plugins").resolve()

    (root / "config").mkdir()
    (root / "config/manager.json").write_text('{"wechat_exe_path":"C:/WeChat.exe"}', encoding="utf-8")
    (vdir / "app/engine/python/astrbot/dashboard/build.py").parent.mkdir(parents=True)
    (vdir / "app/bridge/src/hook_bridge/__main__.py").parent.mkdir(parents=True)
    specs = launcher.build_service_specs(root)
    assert any(
        spec.environment.get("WECHATREBOT_VERSION_ROOT") == str(vdir.resolve())
        and spec.environment.get("HOOK_BRIDGE_ASSET_ROOT") == str((vdir / "app/bridge").resolve())
        for spec in specs
    )
    assert any(
        spec.environment.get("ASTRBOT_PLUGIN_PATH") == str((vdir / "app/astrbot/data/plugins").resolve())
        and spec.environment.get("ASTRBOT_DASHBOARD_DIST_PATH") == str((vdir / "app/astrbot/data/dist").resolve())
        for spec in specs
    )

    state_mod_path = Path(__file__).parents[1] / "runtime/jiang_capability_router/state.py"
    state_spec = importlib.util.spec_from_file_location("test_slot_router_state", state_mod_path)
    assert state_spec and state_spec.loader
    state_mod = importlib.util.module_from_spec(state_spec)
    sys.modules[state_spec.name] = state_mod
    try:
        state_spec.loader.exec_module(state_mod)
    finally:
        sys.modules.pop(state_spec.name, None)
    slot_state_file = vdir / "app/astrbot/data/plugins/jiang_capability_router/state.py"
    slot_state_file.parent.mkdir(parents=True, exist_ok=True)
    slot_state_file.write_text("# state", encoding="utf-8")
    assert state_mod._default_state_path(slot_state_file) == (
        root / "app/astrbot/data/plugin_data/jiang_capability_router/recent_actions.json"
    ).resolve()

    sched_mod_path = Path(__file__).parents[1] / "runtime/jiang_schedule/unified_runtime.py"
    sched_text = sched_mod_path.read_text(encoding="utf-8")
    assert "def _default_install_root(" in sched_text
    ns: dict[str, object] = {"Path": Path, "__file__": str(sched_mod_path)}
    start = sched_text.index("def _default_install_root(")
    end = sched_text.index("\n\nclass UnifiedRuntime:")
    exec(sched_text[start:end], ns)
    slot_sched_file = vdir / "app/astrbot/data/plugins/jiang_schedule/unified_runtime.py"
    slot_sched_file.parent.mkdir(parents=True, exist_ok=True)
    slot_sched_file.write_text("# sched", encoding="utf-8")
    assert ns["_default_install_root"](slot_sched_file) == root.resolve()

    # Force migration refreshes current.json when Inno/installer upgrades over an existing A/B install.
    (root / "manager/src/wechatrebot_manager").mkdir(parents=True, exist_ok=True)
    (root / "manager/src/wechatrebot_manager/__init__.py").write_text('__version__ = "1.0.36"\n', encoding="utf-8")
    refreshed = migrate_legacy_to_version_slot(root, version="1.0.36", force=True)
    assert refreshed is not None and refreshed["active"] == "1.0.36"
    assert refreshed["shell_id"] == "shell-abcdef0123456789"

    # Thin shell keeps slot app_webui ahead of _MEIPASS, while legacy frozen keeps _MEIPASS first.
    from wechatrebot_manager import app_shell

    meipass = tmp_path / "meipass"
    bundled_ui = meipass / "wechatrebot_manager" / "app_webui"
    bundled_ui.mkdir(parents=True)
    (bundled_ui / "index.html").write_text("<html>bundled</html>", encoding="utf-8")
    monkeypatch.setattr(sys, "_MEIPASS", str(meipass), raising=False)
    monkeypatch.delenv("WECHATREBOT_FROZEN_SHELL", raising=False)
    assert app_shell._asset_root() == bundled_ui
    monkeypatch.setenv("WECHATREBOT_FROZEN_SHELL", "1")
    assert app_shell._asset_root() == Path(app_shell.__file__).with_name("app_webui")


def test_shell_entry_bootstraps_install_from_native_setup_using_payload_src(
    monkeypatch, tmp_path: Path
) -> None:
    shell_entry = _load_script("shell_entry.py")
    payload = tmp_path / "staging-payload"
    pkg_dir = payload / "manager" / "src" / "wechatrebot_manager"
    pkg_dir.mkdir(parents=True)
    (pkg_dir / "__init__.py").write_text("", encoding="utf-8")
    fresh_install = tmp_path / "brand-new-install"

    seen: list[tuple[list[str], str]] = []
    fake_cli = SimpleNamespace(
        main=lambda argv: seen.append((list(argv), sys.path[0])) or 0
    )
    fake_pkg = SimpleNamespace(cli=fake_cli)
    monkeypatch.setitem(sys.modules, "wechatrebot_manager", fake_pkg)
    monkeypatch.setitem(sys.modules, "wechatrebot_manager.cli", fake_cli)
    monkeypatch.setattr(sys, "path", list(sys.path))
    monkeypatch.delenv("WECHATREBOT_INSTALL_ROOT", raising=False)
    monkeypatch.delenv("WECHATREBOT_VERSION_ROOT", raising=False)

    args = [
        "install-from-native-setup",
        "--payload",
        str(payload),
        "--install-root",
        str(fresh_install),
    ]
    assert shell_entry.main(args) == 0
    assert seen == [(args, str((payload / "manager" / "src").resolve()))]
    assert os.environ["WECHATREBOT_VERSION_ROOT"] == str(payload.resolve())
    assert os.environ["WECHATREBOT_INSTALL_ROOT"] == str(fresh_install.resolve())
