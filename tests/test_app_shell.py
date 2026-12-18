from webui_source import manager_script
import copy
from dataclasses import replace
from io import BytesIO
import json
from pathlib import Path
import shutil
import subprocess
import sys
import threading
from types import SimpleNamespace

import pytest

from wechatrebot_manager import app_shell, chat_api, group_directory, model_api, schedule_api, update_api
from wechatrebot_manager.customer_config import ProviderService
from wechatrebot_manager.error_catalog import load_error_catalog
from wechatrebot_manager.launcher import ServiceStopError
from wechatrebot_manager.licensing.protocol import LicenseError
from wechatrebot_manager.payload import PayloadError
from wechatrebot_manager.updates import UpdateChannel, UpdateRelease
from wechatrebot_manager.update_logger import UpdateLogger
from wechatrebot_manager.ui_skins import load_ui_skin


class _Events:
    def __init__(self) -> None:
        self.items = []

    def emit(self, *args, **kwargs) -> None:
        self.items.append((args, kwargs))


def _api(tmp_path: Path) -> app_shell.ApplicationApi:
    value = app_shell.ApplicationApi.__new__(app_shell.ApplicationApi)
    value._install_root = tmp_path
    value._development = False
    value._build_number = 0
    value._update_logger = UpdateLogger(tmp_path)
    value._catalog = load_error_catalog()
    value._action_lock = threading.Lock()
    value._update_lock = threading.Lock()
    value._update_status_lock = threading.Lock()
    value._update_status = {
        "state": "idle",
        "phase": "idle",
        "completed": 0,
        "total": 0,
        "percent": 0,
        "message": "",
        "error": None,
    }
    value._available_update = None
    value._prepared_update = None
    value._update_confirmation_token = ""
    value._update_installing = False
    value._update_helper = None
    value._update_close_pending = False
    value._update_close_generation = 0
    value._mandatory_update = False
    value._update_channel_error = ""
    value._update_result = None
    value._update_channel = UpdateChannel(
        manifest_url="https://updates.example.test/stable.json",
        channel="stable",
        key_id="test",
        public_key=b"0" * 32,
    )
    value._lifecycle = SimpleNamespace(events=_Events())
    value._window = None
    value._tray = None
    return value


def test_theme_preference_survives_new_api_instances_and_preserves_other_preferences(tmp_path: Path) -> None:
    path = tmp_path / "data/manager/ui-preferences.json"
    model_api.write_json_atomic(path, {"other": "keep"})
    assert app_shell.load_ui_theme(tmp_path) == ""
    for theme in ("dark", "light"):
        assert _api(tmp_path).save_theme(theme) == {"ok": True, "data": {"theme": theme}, "message": ""}
        assert app_shell.load_ui_theme(tmp_path) == theme
        assert json.loads(path.read_text(encoding="utf-8"))["other"] == "keep"
    assert _api(tmp_path).save_theme("invalid")["ok"] is False
    assert app_shell.load_ui_theme(tmp_path) == "light"


def test_group_qrcode_api_preserves_account_scope_and_reports_errors(tmp_path):
    api = _api(tmp_path)
    expected = {"account_id": "wxid_bot", "group_id": "room@chatroom", "image_data_url": "data:image/png;base64,aQ=="}

    def qrcode(account_id, group_id):
        assert (account_id, group_id) == ("wxid_bot", "room@chatroom")
        return expected

    api._groups = SimpleNamespace(qrcode=qrcode)
    assert "get_group_qrcode" in app_shell.PUBLIC_API_METHODS
    assert api.get_group_qrcode("wxid_bot", "room@chatroom")["data"] == expected

    def failed(*args):
        raise group_directory.GroupDirectoryError("群二维码读取失败")

    api._groups.qrcode = failed
    result = api.get_group_qrcode("wxid_bot", "room@chatroom")
    assert result["ok"] is False
    assert "群二维码读取失败" in result["error"]["message"]


@pytest.mark.parametrize("code,recorded", [("automation_paused", None), ("license_revoked", True)])
def test_group_qrcode_license_denial_reuses_license_response_and_only_silences_manual_pause(tmp_path, code, recorded):
    api = _api(tmp_path)

    def denied(*_args):
        raise LicenseError(code, "请在运行中心启动机器人后重试。")

    api._groups = SimpleNamespace(qrcode=denied)
    result = api.get_group_qrcode("wxid_bot", "room@chatroom")
    assert result["ok"] is False and result["error"]["code"] == f"LIC-{code}"
    assert result["error"]["recorded"] is recorded
    assert bool(api._lifecycle.events.items) is bool(recorded)
    if recorded is None:
        assert result["error"]["retryable"] is False


def test_group_qrcode_expected_pause_does_not_show_ui_recording_failure(tmp_path):
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js is required to execute the delivered API error handler")
    api = _api(tmp_path)
    error = LicenseError("automation_paused", "请在运行中心启动机器人后重试。")
    responses = [api._license_failed(error, record=False)]
    api._record_error = lambda *_args, **_kwargs: ("", False)
    responses.append(api._license_failed(error))
    script = manager_script()
    source = script[script.index("  async function api(method, ...args)"):script.index("  function debounce(fn, wait = 280)")]
    probe = r"""
const payload = JSON.parse(require('node:fs').readFileSync(0, 'utf8'));
const run = new Function('window', 'toast', 'subscription', 'state', payload.source +
  '\nreturn api("get_group_qrcode", "wxid_bot", "room@chatroom").catch(reportError);');
(async () => {
  const messages = [];
  for (const response of payload.responses) {
    const toasts = [];
    await run({pywebview:{api:{get_group_qrcode:async () => response}}},
      message => toasts.push(message), {formatMessage: error => error.message}, {activePage:'history'});
    messages.push(toasts);
  }
  process.stdout.write(JSON.stringify(messages));
})();
"""
    result = subprocess.run([node, "-e", probe], input=json.dumps({"source": source, "responses": responses}),
                            capture_output=True, text=True, encoding="utf-8", check=True)
    expected_pause, failed_recording = json.loads(result.stdout)
    assert len(expected_pause) == 1 and "运行中心" in expected_pause[0]
    assert len(failed_recording) == 2 and "错误记录未能保存" in failed_recording[1]


def test_theme_save_failure_is_not_reported_as_success(monkeypatch, tmp_path: Path) -> None:
    def fail(*args):
        raise OSError("write failed")

    monkeypatch.setattr(app_shell, "save_ui_theme", fail)
    assert _api(tmp_path).save_theme("dark")["ok"] is False


def test_window_theme_api_is_optional_and_rejects_invalid_colors(tmp_path):
    api = _api(tmp_path)
    assert api.sync_window_theme("light", "#ffffff", "#14181f") == {
        "ok": True, "data": {"applied": False}, "message": "",
    }
    assert api.sync_window_theme("light", "invalid", "#14181f")["ok"] is False
    assert not (tmp_path / "data/manager/ui-preferences.json").exists()


def test_skin_preference_survives_new_api_instances_and_preserves_theme(tmp_path: Path) -> None:
    path = tmp_path / "data/manager/ui-preferences.json"
    model_api.write_json_atomic(path, {"theme": "dark", "other": "keep"})
    assert "save_skin" in app_shell.PUBLIC_API_METHODS
    assert load_ui_skin(tmp_path) == ""
    for skin in ("soft", "default"):
        assert _api(tmp_path).save_skin(skin) == {"ok": True, "data": {"skin": skin}, "message": ""}
        assert load_ui_skin(tmp_path) == skin
        assert json.loads(path.read_text(encoding="utf-8")) == {"theme": "dark", "other": "keep", "skin": skin}
    assert _api(tmp_path).save_theme("light")["ok"] is True
    assert load_ui_skin(tmp_path) == "default"
    assert _api(tmp_path).save_skin("invalid")["ok"] is False
    assert load_ui_skin(tmp_path) == "default"


def test_skin_save_failure_is_not_reported_as_success(monkeypatch, tmp_path: Path) -> None:
    def fail(*args):
        raise OSError("write failed")

    monkeypatch.setattr(app_shell, "save_ui_skin", fail)
    assert _api(tmp_path).save_skin("soft")["ok"] is False


def test_unified_scheduled_task_api_is_explicit_and_keeps_user_errors(tmp_path: Path) -> None:
    api = _api(tmp_path)
    calls = []

    class Service:
        def context(self):
            return {"account_id": "wxid_robot", "items": []}

        def save(self, payload):
            calls.append(payload)
            if not payload.get("name"):
                raise ValueError("请填写任务名称。")
            return {"item": payload}

    api._scheduled_tasks = Service()
    required = {
        "get_scheduled_task_context", "save_scheduled_task",
        "set_scheduled_task_enabled", "delete_scheduled_task",
        "preview_scheduled_task", "get_scheduled_task_runs",
        "test_scheduled_task",
        "preview_group_analysis_migration", "migrate_group_analysis",
        "cancel_group_analysis_migration",
        "parse_scheduled_command", "preview_scheduled_times",
    }

    assert required <= set(app_shell.PUBLIC_API_METHODS)
    assert api.get_scheduled_task_context()["data"]["items"] == []
    assert api.save_scheduled_task({"name": "提醒"})["ok"] is True
    failure = api.save_scheduled_task({"name": ""})
    assert failure == {
        "ok": False,
        "error": {"code": "18001", "title": "任务尚未完成配置", "message": "请填写任务名称。", "event_id": "", "recorded": True},
    }
    parsed = api.parse_scheduled_command("青岛天气 明天")
    assert parsed["data"]["arguments"]["output"] == "image"
    assert parsed["data"]["status"] == "supported"
    blocked = api.parse_scheduled_command("签到")
    assert blocked["data"]["status"] == "unsupported"
    assert blocked["data"]["recognized"] is False


def test_feature_command_reference_shows_scheduleability_status() -> None:
    webui = Path(app_shell.__file__).with_name("app_webui")
    script = manager_script()
    styles = (webui / "app.css").read_text(encoding="utf-8")

    assert "function featureCommandScheduleHint" in script
    assert "支持定时" in script
    assert "需要补充条件" in script
    assert "不支持定时" in script
    assert "command-schedule-status" in styles


@pytest.mark.parametrize("operation,args,method", [
    ("get_schedules", (), "list"),
    ("set_schedule_enabled", ("job", False), "set_enabled"),
    ("update_schedule_time", ("job", "09:00"), "update_time"),
    ("delete_schedule", ("job",), "delete"),
])
@pytest.mark.parametrize("error", [app_shell.PluginCenterError("service unavailable"), schedule_api.sqlite3.OperationalError("database is locked")])
def test_legacy_schedule_errors_return_a_webui_error(tmp_path, operation, args, method, error):
    api = _api(tmp_path)
    def fail(*_args):
        raise error
    api._schedules = SimpleNamespace(**{method: fail})
    result = getattr(api, operation)(*args)
    assert result["ok"] is False
    assert result["error"]["message"]


def test_policy_errors_expose_user_validation_but_not_raw_io_failures(tmp_path):
    api = _api(tmp_path)
    for error, code in [
        (app_shell.GroupPolicyError('安静时段的时区不可用。'), '15001'),
        (app_shell.PrivatePolicyError('联系人规则已在其他窗口修改，请刷新后重试。'), '15002'),
        (app_shell.ConfigConflictError('同一项设置已在其他窗口修改。'), '15005'),
    ]:
        result = api._failed(error, code)
        assert result['error']['code'] == code
        assert result['error']['detail'] == str(error)
    result = api._failed(PermissionError('secret filesystem path and credential'), '15001')
    assert 'detail' not in result['error']
    assert 'secret' not in str(result['error'])


def test_bootstrap_exposes_update_check_interval(monkeypatch, tmp_path: Path) -> None:
    api = _api(tmp_path)
    api._lifecycle.refresh = lambda: SimpleNamespace(to_dict=lambda: {"state": "STOPPED"})
    monkeypatch.setattr(
        app_shell,
        "load_robot_settings",
        lambda _root: SimpleNamespace(
            profile=SimpleNamespace(to_dict=lambda: {"display_name": "测试机器人"}),
            admin_id="wxid_admin",
        ),
    )
    monkeypatch.setattr(app_shell, "load_provider_profile", lambda _root, **_kwargs: None)

    result = api.bootstrap()

    assert result["ok"] is True
    assert result["data"]["update"]["enabled"] is True
    assert result["data"]["update"]["check_interval_seconds"] == 600
    assert result["data"]["provider"] == {
        "configured": False,
        "api_base": "https://api.yyslss.online/v1",
        "model": "grok-4.6",
        "api_key_configured": False,
    }


def test_bootstrap_reuses_status_and_reports_stage_timings(monkeypatch, tmp_path):
    api = _api(tmp_path)
    calls = []

    def refresh():
        calls.append("status")
        return SimpleNamespace(to_dict=lambda: {"state": "STOPPED"})

    api._lifecycle.refresh = refresh
    clock = iter([1, 1.01, 1.03, 1.04, 1.10])
    monkeypatch.setattr(app_shell.time, "perf_counter", lambda: next(clock))
    result = api.bootstrap()
    assert result["ok"] is True
    assert calls == ["status"]
    assert result["data"]["startup_timing_ms"] == {
        "configuration": 10, "status": 20, "experience": 10, "readiness": 60, "total": 100,
    }


def test_bootstrap_uses_one_provider_snapshot_and_next_request_refreshes_it(monkeypatch, tmp_path):
    api = _api(tmp_path)
    api._lifecycle.refresh = lambda: SimpleNamespace(to_dict=lambda: {"state": "STOPPED"})
    loaded = []

    def services(_root, **_options):
        model = f"model-{len(loaded)}"
        loaded.append(model)
        return (ProviderService(
            provider_id=f"example/{model}", source_id="example", display_name=model,
            api_base="https://example.test/v1", model=model, api_key="synthetic-key",
            is_default=True, is_recommended=False,
        ),)

    monkeypatch.setattr(app_shell, "load_provider_services", services)
    for expected in ("model-0", "model-1"):
        result = api.bootstrap()
        assert result["ok"] is True
        data = result["data"]
        provider_check = next(item for item in data["readiness"]["items"] if item["id"] == "provider")
        assert data["provider"]["model"] == expected
        assert data["providers"][0]["model"] == expected
        assert provider_check["detail"] == expected
        assert provider_check["status"] == "ready"
        assert "synthetic-key" not in json.dumps(data)
    assert loaded == ["model-0", "model-1"]


def test_independent_readiness_still_loads_current_provider_settings(monkeypatch, tmp_path):
    api = _api(tmp_path)
    refreshes = []
    loads = []

    def refresh():
        refreshes.append(True)
        return SimpleNamespace(to_dict=lambda: {"state": "STOPPED"})

    api._lifecycle.refresh = refresh
    monkeypatch.setattr(app_shell, "load_provider_services", lambda root, **_options: loads.append(root) or ())
    assert api.get_onboarding_readiness()["ok"] is True
    assert refreshes == [True]
    assert loads == [tmp_path]


@pytest.mark.parametrize("account,available,directory_result,expected,calls_expected", [
    ("", False, None, "offline", 0),
    ("", True, None, "offline", 0),
    ("wxid_old", False, None, "offline", 0),
    ("wxid_current", True, app_shell.GroupDirectoryError("unavailable"), "offline", 1),
    ("wxid_current", True, OSError("timeout"), "offline", 1),
    ("wxid_current", True, {"account_id": "wxid_old", "items": [{}], "stale": False}, "offline", 1),
    ("wxid_current", True, {"account_id": "wxid_current", "items": [{}], "stale": False}, "ready", 1),
])
def test_bootstrap_survives_offline_directory_without_cross_account_counts(
    tmp_path, monkeypatch, account, available, directory_result, expected, calls_expected
):
    api = _api(tmp_path)
    view = {"state": "STOPPED", "can_start": True, "online": False,
            "runtime": {"wechat_identity": account, "account_status_available": available}}
    api._lifecycle.refresh = lambda: SimpleNamespace(to_dict=lambda: view)
    calls = []

    def directory(force):
        calls.append(force)
        if isinstance(directory_result, Exception):
            raise directory_result
        assert directory_result is not None, "Unverified account must not query groups"
        return directory_result

    api._groups = SimpleNamespace(list=directory)
    monkeypatch.setattr(app_shell, "load_provider_profile", lambda _, **_kwargs: None)
    result = api.bootstrap()
    assert result["ok"] is True
    assert result["data"]["version"] == app_shell.__version__
    assert result["data"]["status"]["can_start"] is True
    items = {item["id"]: item for item in result["data"]["readiness"]["items"]}
    assert items["groups"]["status"] == expected
    assert len(calls) == calls_expected
    if not available:
        assert items["account"]["status"] != "ready"
    assert api._lifecycle.events.items == []


def test_first_provider_save_uses_jyjapi_grok_source(
    monkeypatch, tmp_path: Path
) -> None:
    api = _api(tmp_path)
    captured = {}
    monkeypatch.setattr(model_api, "load_provider_profile", lambda _root: None)

    def fake_save(_root, profile, *, make_default=True, create_new=False):
        captured["profile"] = profile.normalized()
        captured["make_default"] = make_default
        return captured["profile"]

    monkeypatch.setattr(model_api, "save_provider_profile", fake_save)

    result = api.save_provider(
        {
            "api_key": "customer-secret",
            "api_base": "https://api.yyslss.online/v1",
            "model": "grok-4.6",
        }
    )

    assert result["ok"] is True
    assert captured["profile"].source_id == "jyjapi"
    assert captured["profile"].model_id == "jyjapi/grok-4.6"
    assert captured["make_default"] is True


def test_every_new_model_passes_selected_thinking_mode_to_save(monkeypatch, tmp_path: Path) -> None:
    api = _api(tmp_path)
    captured = {}
    monkeypatch.setattr(model_api, "load_provider_services", lambda _root: ())
    monkeypatch.setattr(model_api, "load_provider_profile", lambda _root: None)
    monkeypatch.setattr(model_api, "EngineApiClient", lambda _root: SimpleNamespace(is_available=lambda: False))

    def fake_save(_root, profile, *, make_default=True, create_new=False):
        captured["profile"] = profile
        return profile.normalized()

    monkeypatch.setattr(model_api, "save_provider_profile", fake_save)
    result = api.save_provider({
        "api_key": "mimo-secret",
        "api_base": "https://token-plan-cn.xiaomimimo.com/v1",
        "model": "mimo-v2.5",
        "thinking_enabled": False,
    })
    assert result["ok"] is True
    assert captured["profile"].thinking_enabled is False
    generic = api.save_provider({
        "api_key": "secret", "api_base": "https://example.com/v1",
        "model": "other", "thinking_enabled": False,
    })
    assert generic["ok"] is True
    assert captured["profile"].thinking_enabled is False


def test_custom_chat_service_save_preserves_declared_multimodal_input(
    monkeypatch, tmp_path: Path
) -> None:
    api = _api(tmp_path)
    captured = {}
    monkeypatch.setattr(model_api, "load_provider_services", lambda _root: ())
    monkeypatch.setattr(model_api, "load_provider_profile", lambda _root: None)
    monkeypatch.setattr(
        model_api,
        "EngineApiClient",
        lambda _root: SimpleNamespace(is_available=lambda: False),
    )

    def fake_save(_root, profile, *, make_default=True, create_new=False):
        captured["profile"] = profile.normalized()
        return captured["profile"]

    monkeypatch.setattr(model_api, "save_provider_profile", fake_save)

    result = api.save_provider({
        "api_key": "multimodal-secret",
        "api_base": "https://models.example.com/v1",
        "model": "vendor-model",
        "service_kind": "chat",
        "modalities": "text,image,audio",
    })

    assert result["ok"] is True
    assert captured["profile"].modalities == ("text", "image", "audio")
    assert result["data"]["modalities"] == ["text", "image", "audio"]
    assert result["data"]["modality_label"] == "对话"


def test_web_search_settings_hot_apply_and_startup_fallback(monkeypatch, tmp_path: Path) -> None:
    api = _api(tmp_path)
    config = {
        "provider_settings": {
            "web_search": False,
            "websearch_provider": "tavily",
            "websearch_tavily_key": [],
        }
    }
    calls = []

    class HotClient:
        @staticmethod
        def is_available() -> bool:
            return True

        @staticmethod
        def request(method, path, payload=None):
            calls.append((method, path))
            if path == "/api/v1/plugins":
                return []
            if method == "GET":
                return {"config": copy.deepcopy(config)}
            config.clear()
            config.update(copy.deepcopy(payload))
            return {}

    monkeypatch.setattr(model_api, "EngineApiClient", lambda _root: HotClient())
    result = api.save_web_search_settings(
        {"enabled": True, "provider": "bocha", "link_enabled": True, "key": "bocha-key"}
    )
    assert result["ok"] is True
    assert result["data"]["apply_state"] == "applied"
    assert config["provider_settings"]["websearch_provider"] == "bocha"
    assert config["provider_settings"]["websearch_bocha_key"] == ["bocha-key"]
    assert calls == [
        ("GET", "/api/v1/system-config"),
        ("PUT", "/api/v1/system-config"),
        ("GET", "/api/v1/system-config"),
    ]
    live = api.get_web_search_settings()
    assert live["ok"] is True
    assert live["data"]["apply_state"] == "applied"
    assert live["data"]["provider"] == "bocha"
    assert calls[-2:] == [
        ("GET", "/api/v1/system-config"),
        ("GET", "/api/v1/system-config"),
    ]

    captured = {}
    monkeypatch.setattr(
        model_api, "EngineApiClient", lambda _root: SimpleNamespace(is_available=lambda: False)
    )
    monkeypatch.setattr(
        model_api,
        "save_web_search_settings",
        lambda _root, values: captured.setdefault("values", values) or {
            "enabled": False,
            "provider": "tavily",
            "link_enabled": False,
            "providers": {},
        },
    )
    fallback = api.save_web_search_settings(
        {"enabled": False, "provider": "tavily", "link_enabled": False}
    )
    assert fallback["ok"] is True
    assert fallback["data"]["apply_state"] == "saved_for_start"
    assert captured["values"]["provider"] == "tavily"


@pytest.mark.parametrize("ignored", ["web_search", "websearch_provider", "web_search_link", "websearch_bocha_key"])
def test_web_search_hot_apply_requires_requested_values_in_readback(monkeypatch, tmp_path, ignored):
    api = _api(tmp_path)
    config = {"provider_settings": {
        "web_search": False, "websearch_provider": "tavily", "web_search_link": False,
        "websearch_bocha_key": ["synthetic-old-key"],
    }}

    class Client:
        @staticmethod
        def is_available():
            return True

        @staticmethod
        def request(method, _path, payload=None):
            if method == "PUT":
                previous = config["provider_settings"][ignored]
                config.update(copy.deepcopy(payload))
                config["provider_settings"][ignored] = previous
            return {"config": copy.deepcopy(config)}

    monkeypatch.setattr(model_api, "EngineApiClient", lambda _root: Client())
    result = api.save_web_search_settings({
        "enabled": True, "provider": "bocha", "link_enabled": True,
        "key": "synthetic-new-key",
    })
    assert result["ok"] is False
    assert result["error"]["code"] == "15006"
    assert "synthetic" not in str(result)


def test_web_search_hot_apply_preserves_unspecified_secrets_and_unrelated_changes(monkeypatch, tmp_path):
    api = _api(tmp_path)
    config = {"provider_settings": {"websearch_bocha_key": ["synthetic-saved-key"]}}

    class Client:
        @staticmethod
        def is_available():
            return True

        @staticmethod
        def request(method, _path, payload=None):
            if method == "PUT":
                config.update(copy.deepcopy(payload))
                config["provider_settings"]["unrelated_setting"] = "changed"
            return {"config": copy.deepcopy(config)}

    monkeypatch.setattr(model_api, "EngineApiClient", lambda _root: Client())
    result = api.save_web_search_settings({"enabled": True, "provider": "bocha", "link_enabled": False})
    assert result["ok"] is True
    assert result["data"]["providers"]["bocha"]["configured"] is True
    assert "synthetic" not in str(result)


@pytest.mark.parametrize("phase", ["before_submit", "submit", "readback"])
def test_web_search_submission_uncertainty_uses_readback_guidance(monkeypatch, tmp_path, phase):
    api = _api(tmp_path)
    calls = []

    class Client:
        @staticmethod
        def is_available():
            return True

        @staticmethod
        def request(method, _path, payload=None):
            calls.append(method)
            if (phase == "before_submit" and calls == ["GET"]
                    or phase == "submit" and method == "PUT"
                    or phase == "readback" and calls == ["GET", "PUT", "GET"]):
                raise model_api.EngineUnavailableError("synthetic-private-transport-details")
            return {"config": {"provider_settings": {}}}

    monkeypatch.setattr(model_api, "EngineApiClient", lambda _root: Client())
    result = api.save_web_search_settings({"enabled": True, "provider": "bocha", "link_enabled": False})
    assert result["ok"] is False
    assert result["error"]["code"] == ("15001" if phase == "before_submit" else "15006")
    if phase != "before_submit":
        assert "重新读取" in result["error"]["message"]
        assert result["error"]["retryable"] is False
    assert "synthetic-private" not in str(result)


def test_card_thinking_switch_reports_hot_effect_only_after_readback(monkeypatch, tmp_path: Path) -> None:
    api = _api(tmp_path)
    provider_id = "custom_mimo/mimo-v2.5"
    state = {"enabled": True}
    calls = []

    class FakeClient:
        @staticmethod
        def is_available():
            return True

        @staticmethod
        def set_provider_thinking(target, enabled):
            calls.append((target, enabled))
            state["enabled"] = enabled
            return True

    monkeypatch.setattr(model_api, "EngineApiClient", lambda _root: FakeClient())
    monkeypatch.setattr(
        model_api, "load_provider_services",
        lambda _root: (SimpleNamespace(provider_id=provider_id, thinking_enabled=state["enabled"]),),
    )
    result = api.set_provider_thinking(provider_id, False)
    assert result["ok"] is True
    assert result["data"]["apply_state"] == "applied"
    assert calls == [(provider_id, False)]
    state["enabled"] = True
    monkeypatch.setattr(FakeClient, "set_provider_thinking", staticmethod(lambda *_args: None))
    assert api.set_provider_thinking(provider_id, False)["ok"] is False


def test_new_provider_keeps_the_existing_reply_model(
    monkeypatch, tmp_path: Path
) -> None:
    api = _api(tmp_path)
    captured = {}
    existing = SimpleNamespace(
        provider_id="jyjapi/grok-4.6",
        is_default=True,
    )
    monkeypatch.setattr(
        model_api, "load_provider_services", lambda _root: (existing,)
    )
    monkeypatch.setattr(model_api, "load_provider_profile", lambda _root: None)

    class AvailableClient:
        @staticmethod
        def is_available():
            return True

        @staticmethod
        def save_provider(profile, **kwargs):
            captured["profile"] = profile.normalized()
            captured.update(kwargs)
            return captured["profile"]

    monkeypatch.setattr(model_api, "EngineApiClient", lambda _root: AvailableClient())

    result = api.save_provider(
        {
            "api_key": "second-secret",
            "api_base": "https://api.deepseek.com/v1",
            "model": "deepseek-v4-flash",
        }
    )

    assert result["ok"] is True
    assert result["data"]["is_default"] is False
    assert result["data"]["apply_state"] == "applied"
    assert captured["make_default"] is False
    assert captured["original_provider_id"] is None
    assert "当前回复模型保持不变" in result["message"]


def test_switching_an_existing_service_preset_uses_the_new_source(
    monkeypatch, tmp_path: Path
) -> None:
    api = _api(tmp_path)
    captured = {}
    selected = SimpleNamespace(
        provider_id="deepseek/deepseek-v4-flash",
        source_id="deepseek",
        api_base="https://api.deepseek.com/v1",
        model="deepseek-v4-flash",
        api_key="developer-key",
        is_default=False,
    )
    monkeypatch.setattr(model_api, "load_provider_services", lambda _root: (selected,))
    monkeypatch.setattr(model_api, "load_provider_profile", lambda _root: None)
    monkeypatch.setattr(
        model_api,
        "EngineApiClient",
        lambda _root: SimpleNamespace(is_available=lambda: False),
    )

    def fake_save(_root, profile, *, make_default=True, create_new=False):
        captured["profile"] = profile.normalized()
        captured["make_default"] = make_default
        return captured["profile"]

    monkeypatch.setattr(model_api, "save_provider_profile", fake_save)

    result = api.save_provider(
        {
            "provider_id": selected.provider_id,
            "api_key": "customer-secret",
            "api_base": "https://api.yyslss.online/v1",
            "model": "grok-4.6",
        }
    )

    assert result["ok"] is True
    assert captured["profile"].source_id == "jyjapi"
    assert captured["make_default"] is False


@pytest.mark.parametrize("online", [False, True])
@pytest.mark.parametrize("operation", ["save", "default"])
@pytest.mark.parametrize("binding", ["", "custom/analysis"])
def test_model_settings_preserve_explicit_analysis_binding(
    monkeypatch, tmp_path: Path, online: bool, operation: str, binding: str,
) -> None:
    api = _api(tmp_path)
    api._lifecycle.maintenance_stopped = lambda: not online
    profile = model_api.OpenAIProviderProfile(
        api_key="test-key", api_base="https://example.test/v1", model="chat-model",
    ).normalized()
    model_api.save_provider_profile(tmp_path, profile)
    data_root = tmp_path / "app" / "astrbot" / "data"
    (data_root / "plugins" / "astrbot_plugin_angel_heart").mkdir(parents=True)
    path = data_root / "config" / "astrbot_plugin_angel_heart_config.json"
    config = {"analyzer_model": binding, "wake_interaction": {"enter_on_mention_only": False}}
    model_api.write_json_atomic(path, config)
    calls = []

    class Client(model_api.EngineApiClient):
        def is_available(self):
            return online

        def probe_plugins(self):
            return [] if online else None

        def save_provider(self, profile, **kwargs):
            calls.append("provider")
            return profile.normalized()

        def set_default_provider(self, provider_id, *, switch):
            assert switch
            calls.append("provider")
            return profile.model_id

        def get_config(self, module, *, plugins=None):
            return {"config": copy.deepcopy(config), "revision": "before"}

        def save_config(self, module, values, revision):
            assert revision == "before"
            assert module == "astrbot_plugin_angel_heart"
            calls.append("analysis")
            config.update(values)
            return {"verified": True, "state": "applied"}

    monkeypatch.setattr(model_api, "EngineApiClient", Client)
    if operation == "save":
        result = api.save_provider({
            "provider_id": profile.model_id, "api_key": "",
            "api_base": profile.api_base, "model": profile.model,
        })
    else:
        result = api.set_default_provider(profile.model_id)
    assert result["ok"] is True
    actual = config if online else json.loads(path.read_text(encoding="utf-8"))
    assert actual["analyzer_model"] == (binding or profile.model_id)
    assert actual["wake_interaction"]["enter_on_mention_only"] is False
    if online:
        assert ("analysis" in calls) == (not binding)
        assert json.loads(path.read_text(encoding="utf-8"))["analyzer_model"] == binding


def test_analysis_binding_failure_reports_model_already_saved(monkeypatch, tmp_path: Path) -> None:
    api = _api(tmp_path)
    profile = model_api.OpenAIProviderProfile(
        api_key="test-key", api_base="https://example.test/v1", model="chat-model",
    ).normalized()
    model_api.save_provider_profile(tmp_path, profile)
    (tmp_path / "app/astrbot/data/plugins/astrbot_plugin_angel_heart").mkdir(parents=True)
    calls = []

    def reject(*args):
        raise model_api.PluginCenterError("未收到生效确认")

    client = SimpleNamespace(
        probe_plugins=lambda: [],
        set_default_provider=lambda provider_id, *, switch: calls.append(provider_id) or "",
        get_config=lambda module, *, plugins: {"config": {}, "revision": "before"},
        save_analysis_binding=reject,
    )
    monkeypatch.setattr(model_api, "EngineApiClient", lambda _root: client)
    result = api.set_default_provider(profile.model_id)
    assert result["ok"] is False
    assert calls == [profile.model_id]
    assert "模型已保存，但主动接话模型自动绑定未完成" in result["error"]["message"]


@pytest.mark.parametrize("online", [False, True])
@pytest.mark.parametrize("explicit", [False, True])
def test_switching_default_model_updates_automatic_core_bindings(
    monkeypatch, tmp_path: Path, online: bool, explicit: bool,
) -> None:
    api = _api(tmp_path)
    api._lifecycle.maintenance_stopped = lambda: not online
    old = model_api.OpenAIProviderProfile(
        api_key="old-key", api_base="https://example.test/v1", model="old-chat",
    ).normalized()
    new = model_api.OpenAIProviderProfile(
        api_key="new-key", api_base="https://example.test/v1", model="new-chat",
    ).normalized()
    model_api.save_provider_profile(tmp_path, old)
    new = model_api.save_provider_profile(tmp_path, new, make_default=False)
    data_root = tmp_path / "app" / "astrbot" / "data"
    (data_root / "plugins" / "astrbot_plugin_angel_heart").mkdir(parents=True)
    path = data_root / "config" / "astrbot_plugin_angel_heart_config.json"
    config = {
        "analyzer_model": "custom/analysis" if explicit else old.model_id,
        "image_caption_provider_id": old.model_id,
    }
    model_api.write_json_atomic(path, config)

    class Client(model_api.EngineApiClient):
        def probe_plugins(self):
            return [] if online else None

        def set_default_provider(self, provider_id, *, switch):
            assert switch
            assert provider_id == new.model_id
            return old.model_id

        def get_config(self, module, *, plugins):
            assert module == "astrbot_plugin_angel_heart"
            return {"config": copy.deepcopy(config), "revision": "before"}

        def save_config(self, module, values, revision):
            assert module == "astrbot_plugin_angel_heart"
            assert revision == "before"
            config.update(values)
            return {"verified": True, "state": "applied"}

    monkeypatch.setattr(model_api, "EngineApiClient", Client)
    result = api.set_default_provider(new.model_id)

    assert result["ok"] is True
    actual = config if online else json.loads(path.read_text(encoding="utf-8"))
    assert actual["analyzer_model"] == ("custom/analysis" if explicit else new.model_id)
    assert actual["image_caption_provider_id"] == old.model_id


@pytest.mark.parametrize("kind", ["chat", "image", "embedding", "voice"])
def test_adding_extra_model_keeps_analysis_on_default_chat(
    monkeypatch, tmp_path: Path, kind: str,
) -> None:
    api = _api(tmp_path)
    default = model_api.save_provider_profile(tmp_path, model_api.OpenAIProviderProfile(
        api_key="test-key", api_base="https://example.test/v1", model="default-chat",
    ))
    (tmp_path / "app/astrbot/data/plugins/astrbot_plugin_angel_heart").mkdir(parents=True)
    monkeypatch.setattr(model_api, "EngineApiClient", lambda _root: SimpleNamespace(is_available=lambda: False))
    result = api.save_provider({
        "api_key": "test-key", "api_base": "https://example.test/v1",
        "model": "extra-model", "service_kind": kind,
    })
    assert result["ok"] is True
    path = tmp_path / "app/astrbot/data/config/astrbot_plugin_angel_heart_config.json"
    config = json.loads(path.read_text(encoding="utf-8"))
    assert config.get("analyzer_model", "") == (default.model_id if kind == "chat" else "")


def test_model_test_explains_how_to_start_robot_and_recovers_after_start(
    monkeypatch, tmp_path: Path,
) -> None:
    api = _api(tmp_path)
    monkeypatch.setattr(model_api, "load_provider_services", lambda _root: (
        ProviderService("test/chat", "test", "Chat", "https://example.test/v1", "chat",
                        "synthetic-key", True, False),
    ))
    online = False
    calls = []
    probe_calls = []
    expected = {
        "id": "test/chat", "model": "chat", "status": "available",
        "test_kind": "chat", "response_text": "测试回复", "elapsed_ms": 12,
    }

    def available():
        probe_calls.append(online)
        return online

    def test(provider_id):
        calls.append(provider_id)
        return expected

    monkeypatch.setattr(model_api, "EngineApiClient", lambda _root: SimpleNamespace(
        is_available=available, test_provider=test,
    ))

    stopped = api.test_provider("test/chat")

    assert stopped["ok"] is False
    assert stopped["error"]["code"] == "13002"
    assert "运行中心" in stopped["error"]["message"]
    assert "启动机器人" in stopped["error"]["message"]
    assert "测试模型" in stopped["error"]["message"]
    assert stopped["error"]["detail"] == stopped["error"]["message"]
    assert stopped["error"]["retryable"] is True
    assert calls == []
    assert probe_calls == [False]

    online = True
    started = api.test_provider("test/chat")

    assert started["ok"] is True
    assert {key: started["data"][key] for key in expected} == expected
    assert started["data"]["last_test"]["status"] == "success"
    assert calls == ["test/chat"]
    assert probe_calls == [False, True]


def test_model_test_preserves_provider_failure_codes_and_hides_unexpected_errors(
    monkeypatch, tmp_path: Path,
) -> None:
    api = _api(tmp_path)
    monkeypatch.setattr(model_api, "load_provider_services", lambda _root: (
        ProviderService("test/chat", "test", "Chat", "https://example.test/v1", "chat",
                        "synthetic-key", True, False),
    ))

    def denied(_provider_id):
        raise model_api.ProviderTestError("API Key 未通过验证，请检查密钥。", code="16002")

    monkeypatch.setattr(model_api, "EngineApiClient", lambda _root: SimpleNamespace(
        is_available=lambda: True, test_provider=denied,
    ))
    result = api.test_provider("test/chat")
    assert result["ok"] is False
    assert result["error"]["code"] == "16002"
    assert "API Key" in result["error"]["detail"]

    def broken_probe():
        raise ValueError("synthetic-private-configuration")

    monkeypatch.setattr(model_api, "EngineApiClient", lambda _root: SimpleNamespace(
        is_available=broken_probe, test_provider=denied,
    ))
    unexpected = api.test_provider("test/chat")
    assert unexpected["ok"] is False
    assert unexpected["error"]["code"] == "19000"
    assert "detail" not in unexpected["error"]
    assert "synthetic-private-configuration" not in json.dumps(unexpected)


def test_model_discovery_reuses_saved_key_without_exposing_it(
    monkeypatch, tmp_path: Path
) -> None:
    api = _api(tmp_path)
    selected = SimpleNamespace(
        provider_id="deepseek/deepseek-chat",
        api_base="https://api.deepseek.com/v1",
        api_key="saved-secret",
    )
    captured = {}
    monkeypatch.setattr(model_api, "load_provider_services", lambda _root: (selected,))

    def fake_discover(**values):
        captured.update(values)
        return ("deepseek-chat", "deepseek-reasoner")

    monkeypatch.setattr(model_api, "discover_openai_models", fake_discover)

    result = api.discover_provider_models(
        {
            "provider_id": selected.provider_id,
            "api_base": "https://api.deepseek.com/v1",
            "api_key": "",
        }
    )

    assert result["ok"] is True
    assert result["data"]["items"] == ["deepseek-chat", "deepseek-reasoner"]
    assert captured["api_key"] == "saved-secret"


@pytest.mark.parametrize("operation,editing,endpoint", [
    ("save_provider", False, "https://other.example.test/v1"),
    ("save_provider", False, "https://saved.example.test/v1"),
    ("save_provider", True, "https://other.example.test/v1"),
    ("discover_provider_models", True, "https://other.example.test/v1"),
])
def test_model_credentials_are_not_inherited_by_new_or_changed_endpoints(
    monkeypatch, tmp_path: Path, operation: str, editing: bool, endpoint: str,
) -> None:
    api = _api(tmp_path)
    selected = ProviderService(
        provider_id="saved/chat", source_id="saved", display_name="Saved",
        api_base="https://saved.example.test/v1", model="chat",
        api_key="synthetic-saved-secret", is_default=True, is_recommended=False,
    )
    monkeypatch.setattr(model_api, "load_provider_services", lambda _root: (selected,))
    monkeypatch.setattr(model_api, "load_provider_profile", lambda _root: model_api.OpenAIProviderProfile(
        api_key=selected.api_key, api_base=selected.api_base,
        model=selected.model, source_id=selected.source_id,
    ))
    monkeypatch.setattr(model_api, "EngineApiClient", lambda _root: SimpleNamespace(is_available=lambda: False))
    calls = []

    def save(_root, profile, **kwargs):
        calls.append(profile.api_key)
        return profile.normalized()

    def discover(**values):
        calls.append(values["api_key"])
        return ("chat",)

    monkeypatch.setattr(model_api, "save_provider_profile", save)
    monkeypatch.setattr(model_api, "discover_openai_models", discover)
    result = getattr(api, operation)({
        "provider_id": selected.provider_id if editing else "",
        "api_base": endpoint, "api_key": "", "model": "chat",
    })

    assert result["ok"] is False
    assert result["error"]["code"] == "15004"
    assert "API Key / Token Plan" in result["error"]["message"]
    assert calls == []
    assert selected.api_key not in json.dumps(result)
    assert selected.api_key not in repr(api._lifecycle.events.items)


@pytest.mark.parametrize("operation", ["save_provider", "discover_provider_models"])
@pytest.mark.parametrize("changed_endpoint", [False, True])
def test_model_credentials_reuse_requires_same_endpoint_or_explicit_key(
    monkeypatch, tmp_path: Path, operation: str, changed_endpoint: bool,
) -> None:
    api = _api(tmp_path)
    selected = ProviderService(
        provider_id="saved/chat", source_id="saved", display_name="Saved",
        api_base="https://saved.example.test/v1", model="chat",
        api_key="synthetic-saved-secret", is_default=True, is_recommended=False,
    )
    monkeypatch.setattr(model_api, "load_provider_services", lambda _root: (selected,))
    monkeypatch.setattr(model_api, "load_provider_profile", lambda _root: None)
    monkeypatch.setattr(model_api, "EngineApiClient", lambda _root: SimpleNamespace(is_available=lambda: False))
    keys = []

    def save(_root, profile, **kwargs):
        keys.append(profile.api_key)
        return profile.normalized()

    def discover(**values):
        keys.append(values["api_key"])
        return ("chat",)

    monkeypatch.setattr(model_api, "save_provider_profile", save)
    monkeypatch.setattr(model_api, "discover_openai_models", discover)
    result = getattr(api, operation)({
        "provider_id": selected.provider_id,
        "api_base": "https://other.example.test/v1" if changed_endpoint else f"{selected.api_base}/",
        "api_key": "synthetic-new-secret" if changed_endpoint else "",
        "model": "chat",
    })

    assert result["ok"] is True
    assert keys == ["synthetic-new-secret" if changed_endpoint else selected.api_key]


@pytest.mark.parametrize("operation", ["save_provider", "discover_provider_models"])
@pytest.mark.parametrize("saved_base,submitted_base", [
    ("https://saved.example.test/v1", "https://saved.example.test"),
    ("https://saved.example.test", "https://saved.example.test/v1/v1/"),
])
def test_equivalent_api_bases_keep_saved_credentials_and_source_id(
    monkeypatch, tmp_path: Path, operation: str, saved_base: str, submitted_base: str,
) -> None:
    api = _api(tmp_path)
    selected = ProviderService(
        provider_id="legacy/chat", source_id="legacy", display_name="Saved",
        api_base=saved_base, model="chat", api_key="synthetic-saved-secret",
        is_default=True, is_recommended=False,
    )
    monkeypatch.setattr(model_api, "load_provider_services", lambda _root: (selected,))
    monkeypatch.setattr(model_api, "load_provider_profile", lambda _root: None)
    monkeypatch.setattr(model_api, "EngineApiClient", lambda _root: SimpleNamespace(is_available=lambda: False))
    calls = []

    def save(_root, profile, **kwargs):
        calls.append(profile)
        return profile.normalized()

    def discover(**values):
        calls.append(values)
        return ("chat",)

    monkeypatch.setattr(model_api, "save_provider_profile", save)
    monkeypatch.setattr(model_api, "discover_openai_models", discover)
    result = getattr(api, operation)({
        "provider_id": selected.provider_id, "api_base": submitted_base,
        "api_key": "", "model": "chat",
    })

    assert result["ok"] is True
    assert result["data"]["api_base"] == "https://saved.example.test/v1"
    assert selected.api_key not in json.dumps(result)
    if operation == "save_provider":
        assert result["data"]["id"] == selected.provider_id
        assert calls[0].source_id == selected.source_id
        assert calls[0].api_key == selected.api_key
        assert calls[0].api_base == "https://saved.example.test/v1"
    else:
        assert calls == [{"api_key": selected.api_key, "api_base": "https://saved.example.test/v1"}]


def test_model_discovery_explains_missing_key_without_echoing_misplaced_credentials(
    monkeypatch, tmp_path: Path,
) -> None:
    api = _api(tmp_path)
    monkeypatch.setattr(model_api, "load_provider_services", lambda _root: ())
    misplaced_key = "sk-test-misplaced-credential"

    result = api.discover_provider_models({
        "api_base": "https://models.example.test/v1",
        "api_key": "", "model": misplaced_key,
    })

    assert result["ok"] is False
    assert result["error"]["code"] == "15004"
    assert result["error"]["message"] == "模型 API Key / Token Plan 不能为空。"
    assert result["error"]["detail"] == result["error"]["message"]
    assert result["error"]["recorded"] is True
    assert misplaced_key not in json.dumps(result)
    assert misplaced_key not in repr(api._lifecycle.events.items)


def test_model_discovery_does_not_expose_unexpected_configuration_errors(
    monkeypatch, tmp_path: Path,
) -> None:
    api = _api(tmp_path)

    def invalid_config(_root):
        raise ValueError("config-secret at private-path")

    monkeypatch.setattr(model_api, "load_provider_services", invalid_config)
    result = api.discover_provider_models({"api_base": "https://models.example.test/v1"})

    assert result["ok"] is False
    assert result["error"]["code"] == "19000"
    assert "detail" not in result["error"]
    assert "config-secret" not in json.dumps(result)
    assert "private-path" not in json.dumps(result)


def test_deleting_current_provider_requires_and_applies_replacement(
    monkeypatch, tmp_path: Path
) -> None:
    api = _api(tmp_path)
    current = SimpleNamespace(
        provider_id="jyjapi/grok-4.6",
        source_id="jyjapi",
        configured=True,
        is_default=True,
    )
    replacement = SimpleNamespace(
        provider_id="deepseek/deepseek-chat",
        source_id="deepseek",
        configured=True,
        is_default=False,
    )
    calls = []
    monkeypatch.setattr(
        model_api, "load_provider_services", lambda _root: (current, replacement)
    )
    monkeypatch.setattr(
        model_api,
        "EngineApiClient",
        lambda _root: SimpleNamespace(is_available=lambda: False),
    )
    monkeypatch.setattr(
        model_api,
        "set_default_provider",
        lambda _root, provider_id: calls.append(("default", provider_id)),
    )
    monkeypatch.setattr(
        model_api,
        "delete_provider_profile",
        lambda _root, provider_id: calls.append(("delete", provider_id)),
    )

    rejected = api.delete_provider(current.provider_id)
    assert rejected["ok"] is False

    result = api.delete_provider(current.provider_id, replacement.provider_id)
    assert result["ok"] is True
    assert calls == [
        ("default", replacement.provider_id),
        ("delete", current.provider_id),
    ]


def test_deleting_referenced_provider_hot_migrates_feature_config(
    monkeypatch, tmp_path: Path
) -> None:
    api = _api(tmp_path)
    current = SimpleNamespace(
        provider_id="jyjapi/grok-4.6",
        source_id="jyjapi",
        configured=True,
        is_default=False,
    )
    replacement = SimpleNamespace(
        provider_id="deepseek/deepseek-chat",
        source_id="deepseek",
        configured=True,
        is_default=True,
    )
    calls = []

    class FakeClient:
        @staticmethod
        def is_available() -> bool:
            return True

        @staticmethod
        def get_config(module_name: str):
            calls.append(("read", module_name))
            return {
                "config": {
                    "provider_id": current.provider_id,
                    "nested": [current.provider_id, "unchanged"],
                },
                "revision": "before",
            }

        @staticmethod
        def save_config(module_name: str, config, base_revision=None):
            calls.append(("save", module_name, config, base_revision))
            return {"revision": "after"}

        @staticmethod
        def set_default_provider(_provider_id: str) -> None:
            raise AssertionError("非默认服务不应切换机器人回复模型")

        @staticmethod
        def delete_provider(provider_id: str, source_id: str) -> None:
            calls.append(("delete", provider_id, source_id))

    monkeypatch.setattr(
        model_api, "load_provider_services", lambda _root: (current, replacement)
    )
    monkeypatch.setattr(
        model_api,
        "provider_reference_modules",
        lambda _root, _provider_id, strict=False: ("astrbot_plugin_livingmemory",),
    )
    monkeypatch.setattr(model_api, "EngineApiClient", lambda _root: FakeClient())

    rejected = api.delete_provider(current.provider_id)
    assert rejected["ok"] is False

    result = api.delete_provider(current.provider_id, replacement.provider_id)
    assert result["ok"] is True
    assert result["data"]["updated_features"] == ["astrbot_plugin_livingmemory"]
    assert calls == [
        ("read", "astrbot_plugin_livingmemory"),
        (
            "save",
            "astrbot_plugin_livingmemory",
            {
                "provider_id": replacement.provider_id,
                "nested": [replacement.provider_id, "unchanged"],
            },
            "before",
        ),
        ("delete", current.provider_id, current.source_id),
    ]


@pytest.mark.parametrize("kind", ["all", "group"])
@pytest.mark.parametrize("filters", [
    {},
    {"search": "图来"},
    {"search": "图来", "start": "2026-11-01", "end": "2026-11-17"},
])
def test_conversations_merge_current_group_directory_including_empty_groups(
    tmp_path: Path, kind: str, filters: dict,
) -> None:
    api = _api(tmp_path)
    api._history_account_id = lambda: "wxid_bot"
    api._history = SimpleNamespace(
        conversations=lambda **_filters: {
            "items": [
                {
                    "conversation_id": "active@chatroom",
                    "type": "group",
                    "display_name": "旧群名",
                    "message_count": 2,
                    "last_timestamp": 100,
                    "avatar": "",
                }
            ],
            "summary": {"messages": 2},
        }
    )
    api._groups = SimpleNamespace(
        list=lambda _refresh: {
            "account_id": "wxid_bot",
            "items": [
                {
                    "group_id": "active@chatroom",
                    "name": "现在的群名",
                    "avatar": "https://example.test/active.jpg",
                    "member_count": 3,
                },
                {
                    "group_id": "empty@chatroom",
                    "name": "还没有消息的群",
                    "avatar": "https://example.test/empty.jpg",
                    "member_count": 5,
                },
            ]
        }
    )

    result = api.get_conversations({"kind": kind, **filters})

    assert result["ok"] is True
    items = result["data"]["items"]
    assert [item["conversation_id"] for item in items] == (
        ["active@chatroom"] if filters else ["active@chatroom", "empty@chatroom"]
    )
    assert items[0]["display_name"] == "现在的群名"
    assert items[0]["avatar"] == "https://example.test/active.jpg"
    assert items[0]["member_count"] == 3
    assert items[0]["message_count"] == 2
    if not filters:
        assert items[1]["message_count"] == 0
        assert items[1]["member_count"] == 5
    assert result["data"]["summary"]["directory_groups"] == 2


def test_conversations_can_refresh_group_directory_on_page_entry(tmp_path: Path) -> None:
    api = _api(tmp_path)
    api._history_account_id = lambda: "wxid_bot"
    api._history = SimpleNamespace(
        conversations=lambda **_filters: {
            "items": [{
                "conversation_id": "new@chatroom",
                "type": "group",
                "display_name": "微信 群",
                "message_count": 2,
                "last_timestamp": 100,
                "avatar": "",
            }],
            "summary": {"messages": 2},
        }
    )
    reads = []

    def groups(refresh: bool):
        reads.append(refresh)
        return {"account_id": "wxid_bot", "items": [
            {"group_id": "new@chatroom", "name": "新加入的群", "avatar": "https://example.test/new.jpg"}
        ]}

    api._groups = SimpleNamespace(list=groups)
    result = api.get_conversations({"kind": "group", "refresh_groups": True})

    assert reads == [True]
    assert result["data"]["items"][0]["avatar"] == "https://example.test/new.jpg"


@pytest.fixture
def group_membership_history(tmp_path: Path):
    api = _api(tmp_path)
    api._history_account_id = lambda: "wxid_bot"
    api._history = SimpleNamespace(conversations=lambda **_filters: {
        "items": [
            {"conversation_id": "active@chatroom", "type": "group", "message_count": 2},
            {"conversation_id": "departed@chatroom", "type": "group", "message_count": 480},
            {"conversation_id": "wxid_friend", "type": "private", "message_count": 1},
        ],
        "summary": {"messages": 483},
    })
    directory = {
        "account_id": "wxid_bot", "stale": False, "truncated": False,
        "updated_at": "2026-11-13T00:00:00+00:00", "total": 2,
        "items": [
            {"group_id": "active@chatroom", "name": "当前群"},
            {"group_id": "empty@chatroom", "name": "无消息的当前群"},
        ],
    }
    api._groups = SimpleNamespace(list=lambda _refresh: directory)
    return api, directory


@pytest.mark.parametrize("search", ["", "只出现在历史消息正文中的关键词"])
def test_history_group_membership_uses_full_directory_and_updates_after_rejoin(
    group_membership_history, search,
):
    api, directory = group_membership_history
    filters = {"kind": "all", "search": search, "refresh_groups": True}
    result = api.get_conversations(filters)
    assert result["ok"] is True
    items = {item["conversation_id"]: item for item in result["data"]["items"]}
    assert items["active@chatroom"]["group_membership"] == "joined"
    assert items["departed@chatroom"]["group_membership"] == "left"
    assert items["departed@chatroom"]["message_count"] == 480
    assert "group_membership" not in items["wxid_friend"]
    if not search:
        assert items["empty@chatroom"]["group_membership"] == "joined"

    directory["items"].append({"group_id": "departed@chatroom", "name": "重新加入的群"})
    directory["total"] = 3
    result = api.get_conversations(filters)
    assert result["ok"] is True
    rejoined = next(item for item in result["data"]["items"]
                    if item["conversation_id"] == "departed@chatroom")
    assert rejoined["group_membership"] == "joined"
    assert rejoined["message_count"] == 480


@pytest.mark.parametrize("changes", [
    {"stale": True}, {"stale": None}, {"truncated": True}, {"truncated": None},
    {"updated_at": None}, {"updated_at": ""}, {"updated_at": 123},
    {"items": [], "total": 0}, {"total": 3}, {"total": None},
    {"items": [{"group_id": "active@chatroom"}, None]},
    {"items": [{"group_id": "active@chatroom"}, {"group_id": ""}]},
    {"items": [{"group_id": "active@chatroom"}, {"group_id": "wxid_friend"}]},
    {"items": [{"group_id": "active@chatroom"}, {"group_id": "active@chatroom"}]},
])
def test_history_group_membership_stays_unknown_without_complete_fresh_directory(
    group_membership_history, changes,
):
    api, directory = group_membership_history
    directory.update(changes)
    result = api.get_conversations({"kind": "all"})
    assert result["ok"] is True
    items = result["data"]["items"]
    assert all(item["group_membership"] == "unknown" for item in items if item["type"] == "group")
    assert next(item for item in items if item["conversation_id"] == "departed@chatroom")["message_count"] == 480


def test_conversation_search_matches_group_without_local_messages(tmp_path: Path) -> None:
    api = _api(tmp_path)
    api._history_account_id = lambda: "wxid_bot"
    api._history = SimpleNamespace(
        conversations=lambda **_filters: {"items": [], "summary": {"messages": 0}}
    )
    api._groups = SimpleNamespace(
        list=lambda _refresh: {
            "account_id": "wxid_bot",
            "items": [
                {"group_id": "family@chatroom", "name": "爱人们"},
                {"group_id": "work@chatroom", "name": "工作群"},
            ]
        }
    )

    result = api.get_conversations({"kind": "all", "search": "爱人"})

    assert result["ok"] is True
    assert [item["conversation_id"] for item in result["data"]["items"]] == [
        "family@chatroom"
    ]


def test_history_api_returns_no_data_without_a_logged_in_robot(tmp_path: Path) -> None:
    api = _api(tmp_path)
    calls = []
    api._history_account_id = lambda: ""
    api._groups = SimpleNamespace(
        list=lambda *_args: calls.append(("groups", "wxid_previous"))
    )
    api._history = SimpleNamespace(
        conversations=lambda **filters: calls.append(("conversations", filters)),
        messages=lambda *args, **filters: calls.append(("messages", args, filters)),
        delete_conversation=lambda *args, **filters: calls.append(("delete", args, filters)),
        delete_before=lambda *args, **filters: calls.append(("clean", args, filters)),
    )

    conversations = api.get_conversations({"kind": "all"})
    messages = api.get_messages("old@chatroom", {"paged": True})
    deleted = api.delete_conversation("old@chatroom")
    cleaned = api.delete_history_before("2026-09-01")
    exported = api.export_history("csv")

    assert conversations["data"]["items"] == []
    assert conversations["data"]["requires_login"] is True
    assert messages["data"] == {
        "items": [],
        "has_more": False,
        "account_id": "",
        "requires_login": True,
    }
    assert deleted["data"] == {"deleted": 0, "requires_login": True}
    assert cleaned["data"] == {"deleted": 0, "requires_login": True}
    assert exported["data"] == {"cancelled": True, "requires_login": True}
    assert calls == []


def test_history_account_uses_a_fresh_runtime_identity(tmp_path: Path) -> None:
    api = _api(tmp_path)
    api._lifecycle = SimpleNamespace(
        view=lambda: SimpleNamespace(
            runtime=SimpleNamespace(wechat_identity="wxid_cached")
        ),
        fresh_runtime_snapshot=lambda: SimpleNamespace(wechat_identity="wxid_current"),
        refresh=lambda: pytest.fail("History reads must not wait for lifecycle refresh"),
    )

    assert api._history_account_id() == "wxid_current"


def test_unknown_account_refuses_history_reads_and_mutations_without_logout(tmp_path):
    api = _api(tmp_path)
    api._lifecycle.fresh_runtime_snapshot = lambda: SimpleNamespace(
        wechat_identity="wxid_cached", account_status_available=False,
    )
    # No repositories are installed: touching history while unverified must fail.
    results = [
        api.get_conversations({"account_id": "wxid_cached"}),
        api.get_messages("chat", {"paged": True}),
        api.delete_conversation("chat", "wxid_cached"),
        api.delete_history_before("2026-09-01", "wxid_cached"),
        api.export_history("csv", "wxid_cached"),
    ]
    assert all(result["ok"] is False for result in results)
    assert all(result["error"]["code"] == "11007" for result in results)
    assert all(result["error"]["level"] == "warning" for result in results)
    assert all("requires_login" not in result.get("data", {}) for result in results)
    assert all(result["error"]["recorded"] is False for result in results)
    assert api._lifecycle.events.items == []


@pytest.mark.parametrize("operation", ["get_conversations", "get_groups"])
@pytest.mark.parametrize("unavailable_probe", [0, 1], ids=["before_request", "after_request"])
def test_directory_account_verification_race_retains_retryable_state(
    tmp_path, monkeypatch, operation, unavailable_probe,
):
    api = _api(tmp_path)
    api._lifecycle.fresh_runtime_snapshot = lambda: SimpleNamespace(
        wechat_identity="wxid_current", account_status_available=True,
    )
    config = tmp_path / "app/bridge/config.json"
    config.parent.mkdir(parents=True)
    config.write_text(json.dumps({
        "callback_port": 5000, "manager_query_token": "a" * 40,
    }), encoding="utf-8")
    api._groups = group_directory.GroupDirectoryService(tmp_path)
    api._groups._account = "wxid_current"
    original = {"account_id": "wxid_current", "items": [{"group_id": "cached@chatroom"}], "total": 1}
    api._groups._snapshot = copy.deepcopy(original)
    monkeypatch.setattr(api._groups._portraits, "enrich", lambda _account, item, *_args, **_kw: item)
    probes = []

    def health(**_kwargs):
        available = len(probes) != unavailable_probe
        probes.append(available)
        return SimpleNamespace(
            status_available=available, wechat_logged_in=available,
            wechat_identity="wxid_current" if available else "",
        )

    monkeypatch.setattr(group_directory, "probe_bridge_health", health)
    requests = []
    fresh = {"account_id": "wxid_current", "items": [{"group_id": "fresh@chatroom"}], "total": 1}

    def open_request(request, **_kwargs):
        requests.append(request)
        return BytesIO(json.dumps({"ok": True, "data": fresh}).encode("utf-8"))

    monkeypatch.setattr(group_directory, "build_opener", lambda *_args: SimpleNamespace(open=open_request))
    history_reads = []

    def conversations(**filters):
        history_reads.append(filters)
        return {"items": [], "summary": {"messages": 0}}

    api._history = SimpleNamespace(conversations=conversations)
    args = ({"kind": "group", "refresh_groups": True},) if operation == "get_conversations" else (True,)
    result = getattr(api, operation)(*args)

    assert result["ok"] is False
    assert result["error"]["code"] == "11007"
    assert result["error"]["level"] == "warning"
    assert result["error"]["recorded"] is False
    assert "data" not in result
    assert api._lifecycle.events.items == []
    assert history_reads == []
    assert len(requests) == unavailable_probe
    assert api._groups._snapshot == original

    recovered = getattr(api, operation)(*args)
    assert recovered["ok"] is True
    assert recovered["data"]["account_id"] == "wxid_current"
    assert api._groups._snapshot["items"] == fresh["items"]
    assert all(item["account_id"] == "wxid_current" for item in history_reads)
    assert api._lifecycle.events.items == []


def test_schedule_polling_unknown_account_does_not_persist_warning(tmp_path):
    api = _api(tmp_path)
    api._lifecycle.fresh_runtime_snapshot = lambda: SimpleNamespace(
        wechat_identity="", account_status_available=False,
    )
    api._schedules = app_shell.ScheduleService(tmp_path, account_hint=api._history_account_id)
    for _ in range(20):
        result = api.get_schedules()
        assert result["ok"] is False
        assert result["error"]["code"] == "11007"
        assert result["error"]["recorded"] is False
    assert api._lifecycle.events.items == []


def test_scheduled_task_unknown_account_retains_specific_error_without_warning(tmp_path):
    api = _api(tmp_path)
    def unavailable():
        raise chat_api.AccountStatusUnavailableError("微信账号状态暂时不可用，请稍后重试。")
    result = api._scheduled_call(unavailable)
    assert result["error"]["code"] == "11007"
    assert result["error"]["recorded"] is False
    assert api._lifecycle.events.items == []


def test_history_rejects_a_group_directory_from_another_robot(tmp_path: Path) -> None:
    api = _api(tmp_path)
    calls = []
    api._history_account_id = lambda: "wxid_current"
    api._history = SimpleNamespace(
        conversations=lambda **filters: calls.append(filters)
    )
    api._groups = SimpleNamespace(list=lambda _refresh: {
        "account_id": "wxid_previous",
        "items": [{"group_id": "old@chatroom", "name": "旧账号群"}],
    })

    result = api.get_conversations({"kind": "group"})

    assert result["ok"] is False
    assert result["error"]["code"] == "11007"
    assert "data" not in result
    assert calls == []


def test_history_api_rejects_actions_from_a_stale_account_page(tmp_path: Path) -> None:
    api = _api(tmp_path)
    calls = []
    api._history_account_id = lambda: "wxid_current"
    api._history = SimpleNamespace(
        conversations=lambda **filters: calls.append(("conversations", filters)),
        messages=lambda *args, **filters: calls.append(("messages", args, filters)),
        delete_conversation=lambda *args, **filters: calls.append(("delete", args, filters)),
        delete_before=lambda *args, **filters: calls.append(("clean", args, filters)),
    )

    conversations = api.get_conversations({
        "kind": "private", "account_id": "wxid_previous"
    })
    messages = api.get_messages("same@chatroom", {
        "paged": True, "account_id": "wxid_previous"
    })
    deleted = api.delete_conversation("same@chatroom", "wxid_previous")
    cleaned = api.delete_history_before("2026-09-01", "wxid_previous")
    exported = api.export_history("csv", "wxid_previous")

    assert conversations["data"]["account_changed"] is True
    assert messages["data"]["account_changed"] is True
    assert deleted["data"] == {"deleted": 0, "account_changed": True}
    assert cleaned["data"] == {"deleted": 0, "account_changed": True}
    assert exported["data"] == {"cancelled": True, "account_changed": True}
    assert calls == []


def test_dated_group_history_still_uses_directory_avatar_without_adding_empty_groups(
    tmp_path: Path,
) -> None:
    api = _api(tmp_path)
    api._history_account_id = lambda: "wxid_bot"
    api._history = SimpleNamespace(
        conversations=lambda **_filters: {
            "items": [{
                "conversation_id": "active@chatroom",
                "type": "group",
                "display_name": "旧群名",
                "message_count": 1,
                "last_timestamp": 100,
                "avatar": "",
            }],
            "summary": {"messages": 1},
        }
    )
    api._groups = SimpleNamespace(
        list=lambda _refresh: {
            "account_id": "wxid_bot",
            "items": [
                {"group_id": "active@chatroom", "name": "当前群名", "avatar": "https://example.test/group.jpg"},
                {"group_id": "empty@chatroom", "name": "空群", "avatar": "https://example.test/empty.jpg"},
            ],
        }
    )
    result = api.get_conversations({"kind": "group", "start": "2026-09-14", "end": "2026-09-15"})

    assert result["ok"] is True, result
    assert [item["conversation_id"] for item in result["data"]["items"]] == ["active@chatroom"]
    assert result["data"]["items"][0]["display_name"] == "当前群名"
    assert result["data"]["items"][0]["avatar"] == "https://example.test/group.jpg"


def test_check_update_returns_customer_safe_release(monkeypatch, tmp_path: Path) -> None:
    release = UpdateRelease(
        version="0.9.0",
        title="体验升级",
        notes=("聊天记录更易查找",),
        published_at="2026-09-03T00:00:00Z",
        package_url="https://updates.example.test/0.9.0.zip",
        package_size=1234,
        package_sha256="A" * 64,
        mandatory=False,
    )
    monkeypatch.setattr(update_api, "check_for_update", lambda *_args, **_kwargs: release)
    api = _api(tmp_path)

    result = api.check_update()

    assert result["ok"] is True
    assert result["data"]["release"] == {
        "release_id": api._release_id(release),
        "version": "0.9.0",
        "title": "体验升级",
        "notes": ["聊天记录更易查找"],
        "published_at": "2026-09-03T00:00:00Z",
        "package_size": 1234,
        "environment_size": 0,
        "package_kind": "default",
        "mandatory": False,
        "build": None,
        "minimum_supported_version": "",
    }
    assert "package_url" not in result["data"]["release"]
    assert "package_sha256" not in result["data"]["release"]


def test_check_update_provides_installation_root_for_incremental_selection(monkeypatch, tmp_path):
    api = _api(tmp_path)
    checked = []
    monkeypatch.setattr(update_api, "check_for_update", lambda *_args, **kwargs: checked.append(kwargs))
    assert api.check_update()["ok"] is True
    assert checked[0]["install_root"] == api._install_root


def test_component_only_install_advances_checks_and_display_without_replacing_manager(monkeypatch, tmp_path):
    import base64
    import hashlib
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    from wechatrebot_manager.payload import install_payload, installed_payload_fingerprint, sha256_file
    from wechatrebot_manager.updates import PRODUCT_ID, canonical_manifest_bytes, parse_update_manifest

    api = _api(tmp_path)
    api._lifecycle.refresh = lambda: SimpleNamespace(to_dict=lambda: {"state": "STOPPED"})
    files = {"manager/WeChatReBot.exe": b"unchanged manager", "app/shared/main.py": b"old plugin"}
    for relative, content in files.items():
        target = tmp_path / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)
    (tmp_path / "config").mkdir()
    inventory = tmp_path / "config/installed-payload.json"
    inventory.write_text(json.dumps({"schema_version": 1, "release_version": app_shell.__version__, "release_build": 999,
        "files": [{"path": name, "sha256": sha256_file(tmp_path / name)} for name in files]}), encoding="utf-8")
    private = Ed25519PrivateKey.generate()
    public = private.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    channel = replace(api._update_channel, public_key=public, key_id=hashlib.sha256(public).hexdigest().upper()[:16])
    api._update_channel = channel
    metadata = {"schema_version": 1, "product": PRODUCT_ID, "channel": "stable", "version": "2.0.0",
        "package": {"url": "https://updates.example.test/component.zip", "size": 100, "sha256": "A" * 64}}
    metadata["signature"] = {"algorithm": "ed25519", "key_id": channel.key_id,
        "value": base64.b64encode(private.sign(canonical_manifest_bytes(metadata))).decode("ascii")}
    monkeypatch.setattr(update_api, "check_for_update", lambda channel, **kwargs: parse_update_manifest(metadata, channel, **kwargs))
    assert api.check_update()["data"]["release"]["version"] == "2.0.0"

    delta = tmp_path / "candidate"
    changed = delta / "app/shared/main.py"
    changed.parent.mkdir(parents=True)
    changed.write_bytes(b"new plugin")
    (delta / "release-manifest.json").write_text(json.dumps({
        "schema_version": 2, "update_kind": "incremental", "release_version": "2.0.0",
        "base_fingerprint": installed_payload_fingerprint(tmp_path),
        "files": [{"path": "app/shared/main.py", "sha256": sha256_file(changed)}],
    }), encoding="utf-8")
    install_payload(delta, tmp_path)
    assert (tmp_path / "manager/WeChatReBot.exe").read_bytes() == files["manager/WeChatReBot.exe"]
    assert api.check_update()["data"]["release"] is None
    boot = api.bootstrap()["data"]
    assert boot["version"] == "2.0.0" and boot["update"]["build"] == 0


def test_unavailable_mandatory_update_keeps_robot_start_blocked(
    monkeypatch, tmp_path: Path
) -> None:
    api = _api(tmp_path)

    def unavailable(*_args, **_kwargs):
        raise update_api.MandatoryUpdateUnavailable("清单缺少可用更新。")

    monkeypatch.setattr(update_api, "check_for_update", unavailable)

    result = api.check_update()

    assert result["ok"] is False
    assert result["error"]["code"] == "UPD-1016"
    assert api._mandatory_update is True
    assert api.start_robot()["error"]["code"] == "UPD-1016"


def test_mandatory_update_blocks_robot_start(monkeypatch, tmp_path: Path) -> None:
    api = _api(tmp_path)
    api._mandatory_update = True

    result = api.start_robot()

    assert result["ok"] is False
    assert result["error"]["code"] == "UPD-1016"


@pytest.mark.parametrize("journal_locked", [False, True])
def test_update_startup_confirmation_leaves_transaction_cleanup_to_helper(
    monkeypatch, tmp_path: Path, journal_locked: bool,
) -> None:
    api = _api(tmp_path)
    update_id = "a" * 32
    api._startup_update_id = update_id
    api._startup_update_from = "1.0.4"
    api._startup_update_to = "1.0.5"
    updates = tmp_path / "updates"
    rollback = updates / f".rollback-{update_id}"
    rollback.mkdir(parents=True)
    backup = rollback / "old-manager"
    backup.write_bytes(b"previous manager")
    journal = updates / "update-journal.json"
    journal.write_text(json.dumps({
        "update_id": update_id,
        "state": "awaiting_startup",
        "rollback_root": rollback.relative_to(tmp_path).as_posix(),
    }), encoding="utf-8")
    original_journal = journal.read_bytes()
    read_attempts = []
    original_read_text = Path.read_text

    def read_text(path, *args, **kwargs):
        if path == journal:
            read_attempts.append(path)
            if journal_locked:
                raise PermissionError("update helper owns the journal")
        return original_read_text(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", read_text)

    api.confirm_update_startup()

    assert read_attempts == []
    assert journal.read_bytes() == original_journal
    assert backup.read_bytes() == b"previous manager"
    flag = updates / f"startup-success-{update_id}.json"
    assert json.loads(flag.read_text(encoding="utf-8")) == {
        "schema_version": 1, "update_id": update_id, "ok": True, "version": "1.0.5",
    }
    assert api._update_result == {
        "schema_version": 1, "ok": True, "status": "success",
        "from_version": "1.0.4", "version": "1.0.5", "message": "更新已完成。",
    }


def _downloadable_update(monkeypatch, tmp_path: Path):
    api = _api(tmp_path)
    release = UpdateRelease(
        version=app_shell.__version__, title="体验升级", notes=(),
        published_at="2026-09-03T00:00:00Z",
        package_url=f"https://updates.example.test/{app_shell.__version__}.zip",
        package_size=100, package_sha256="A" * 64, mandatory=False, build=1,
    )
    api._available_update = release
    payload = tmp_path / "payload"
    payload.mkdir()
    archive = tmp_path / "update.zip"
    archive.write_bytes(b"verified fixture")
    prepared = SimpleNamespace(release=release, payload_root=payload, archive_path=archive)
    events = []
    monkeypatch.setattr(update_api.sys, "frozen", True, raising=False)

    def prepare(*_args, progress_callback, **_kwargs):
        events.append("download")
        progress_callback("download", 50, 100)
        progress_callback("verify", 4, 4)
        return prepared

    monkeypatch.setattr(update_api, "prepare_update", prepare)
    monkeypatch.setattr(update_api, "create_update_plan", lambda *_a, **_kw: events.append("verify_plan") or "plan")
    monkeypatch.setattr(update_api, "assert_update_runtime_stopped", lambda *_a: events.append("verify_stopped"))
    helper = SimpleNamespace(poll=lambda: None, args=[str(tmp_path / "helper.exe")])
    monkeypatch.setattr(update_api, "launch_update_helper", lambda _plan: events.append("launch") or helper)
    api._lifecycle.force_stop_for_update = lambda: events.append("stop_all")
    return api, prepared, events


def _wait_update_worker(api):
    assert api._update_lock.acquire(timeout=3)
    api._update_lock.release()
    return api.get_update_status()["data"]


def _download_ready(api):
    release = api._available_update
    result = api.download_update(release.version, api._release_id(release))
    assert result["ok"] is True and result["data"]["accepted"] is True
    status = _wait_update_worker(api)
    assert status["state"] == "ready"
    assert status["phase"] == "ready_to_install"
    assert status["confirmation_token"]
    return status


def test_update_download_waits_for_explicit_confirmation(monkeypatch, tmp_path):
    api, prepared, events = _downloadable_update(monkeypatch, tmp_path)
    close_timers = []
    api._window = SimpleNamespace()
    monkeypatch.setattr(
        update_api.threading, "Timer",
        lambda delay, callback: SimpleNamespace(start=lambda: close_timers.append((delay, callback))),
    )
    status = _download_ready(api)
    assert events == ["download"]
    assert status["percent"] == 100
    assert status["release_id"] == api._release_id(prepared.release)
    assert status["version"] == prepared.release.version
    assert api._update_installing is False
    assert close_timers == []

    result = api.install_update(prepared.release.version, status["confirmation_token"])
    assert result["data"]["accepted"] is True
    assert _wait_update_worker(api)["state"] == "restarting"
    assert events == ["download", "verify_plan", "stop_all", "verify_stopped", "launch"]
    assert api.get_update_status()["data"]["confirmation_token"] == ""
    assert api._update_installing is True
    assert len(close_timers) == 1 and close_timers[0][0] == 0.35
    assert api.start_robot()["data"]["accepted"] is False
    assert api._queue_robot_action("connect_wechat", "连接")["data"]["accepted"] is False
    assert api.install_update(prepared.release.version, status["confirmation_token"])["data"]["accepted"] is False
    assert api._update_installing is True
    assert events.count("launch") == 1


@pytest.mark.parametrize("token", ["", "wrong", "错误确认"])
def test_update_rejects_missing_or_invalid_confirmation(monkeypatch, tmp_path, token):
    api, prepared, events = _downloadable_update(monkeypatch, tmp_path)
    _download_ready(api)
    result = api.install_update(prepared.release.version, token)
    assert result["ok"] is False
    assert events == ["download"]
    assert api.get_update_status()["data"]["state"] == "ready"
    assert api._update_installing is False


def test_install_request_while_downloading_never_queues_shutdown(monkeypatch, tmp_path):
    api, prepared, events = _downloadable_update(monkeypatch, tmp_path)
    started, finish = threading.Event(), threading.Event()

    def prepare(*_args, **_kwargs):
        started.set()
        assert finish.wait(3)
        return prepared

    monkeypatch.setattr(update_api, "prepare_update", prepare)
    try:
        assert api.download_update(prepared.release.version)["data"]["accepted"] is True
        assert started.wait(2)
        result = api.install_update(prepared.release.version, "premature-confirmation")
        assert result["data"]["accepted"] is False
    finally:
        finish.set()
    status = _wait_update_worker(api)
    assert status["state"] == "ready"
    assert events == []
    assert api._update_installing is False


def test_update_confirmation_waits_for_robot_action_and_can_retry(monkeypatch, tmp_path):
    api, prepared, events = _downloadable_update(monkeypatch, tmp_path)
    status = _download_ready(api)
    with api._action_lock:
        result = api.install_update(prepared.release.version, status["confirmation_token"])
        assert result["data"]["accepted"] is False
        assert api._update_installing is False
    assert events == ["download"]
    assert api.install_update(prepared.release.version, status["confirmation_token"])["data"]["accepted"] is True
    assert _wait_update_worker(api)["state"] == "restarting"


@pytest.mark.parametrize("change", ["build", "package_url", "package_sha256", "package_size", "package_kind", "base_fingerprint"])
def test_update_cache_is_bound_to_exact_release(monkeypatch, tmp_path, change):
    api, prepared, events = _downloadable_update(monkeypatch, tmp_path)
    old_status = _download_ready(api)
    changes = {"build": 2, "package_url": "https://updates.example.test/repacked.zip",
               "package_sha256": "B" * 64, "package_size": 200,
               "package_kind": "incremental", "base_fingerprint": "C" * 64}
    newer = replace(prepared.release, **{change: changes[change]})
    monkeypatch.setattr(update_api, "check_for_update", lambda *_a, **_kw: newer)
    assert api.check_update()["data"]["release"]["release_id"] != old_status["release_id"]
    assert api.get_update_status()["data"]["confirmation_token"] == ""
    assert api.install_update(newer.version, old_status["confirmation_token"])["ok"] is False
    assert api.download_update(newer.version, old_status["release_id"])["ok"] is False
    assert events == ["download"]
    prepared.release = newer
    _download_ready(api)
    assert events == ["download", "download"]


def test_ready_cache_refresh_replaces_confirmation_token(monkeypatch, tmp_path):
    api, prepared, events = _downloadable_update(monkeypatch, tmp_path)
    first = _download_ready(api)
    second = _download_ready(api)
    assert first["confirmation_token"] != second["confirmation_token"]
    assert events == ["download"]
    assert api.install_update(prepared.release.version, first["confirmation_token"])["ok"] is False


def test_update_rechecks_payload_before_stopping_anything(monkeypatch, tmp_path):
    api, prepared, events = _downloadable_update(monkeypatch, tmp_path)
    status = _download_ready(api)

    def corrupt_payload(*_args, **_kwargs):
        raise PayloadError("下载后文件被修改")

    monkeypatch.setattr(update_api, "create_update_plan", corrupt_payload)
    assert api.install_update(prepared.release.version, status["confirmation_token"])["data"]["accepted"] is True
    result = _wait_update_worker(api)
    assert result["state"] == "failed"
    assert result["error"]["code"] == "UPD-1003"
    assert events == ["download"]
    assert api._update_installing is False
    assert api._action_lock.acquire(blocking=False)
    api._action_lock.release()
    assert api._prepared_update is None
    _download_ready(api)
    assert events == ["download", "download"]


def test_independent_configuration_window_blocks_shutdown_and_reuses_download(monkeypatch, tmp_path):
    from wechatrebot_manager import updates, windows_file_holders
    from wechatrebot_manager.launcher import ProcessIdentity

    api, prepared, events = _downloadable_update(monkeypatch, tmp_path)
    status = _download_ready(api)
    blocked = [True]
    closes = []
    api._window = SimpleNamespace(destroy=lambda: closes.append(True))
    monkeypatch.setattr(updates, "os", SimpleNamespace(name="nt", getpid=lambda: 999))
    monkeypatch.setattr(updates, "_update_wait_pids", lambda *_args, **_kwargs: ())
    monkeypatch.setattr(updates, "payload_relative_paths", lambda _: (Path("manager/WeChatReBot.exe"),))
    monkeypatch.setattr(windows_file_holders, "file_holders", lambda _: (
        ((123, ProcessIdentity(str(tmp_path / "manager/WeChatReBot.exe"), 456)),) if blocked[0] else ()
    ))

    def plan(*_args, **_kwargs):
        updates._assert_manager_executable_available(
            prepared.payload_root, tmp_path, source_executable=tmp_path / "manager/WeChatReBot.exe",
        )
        events.append("verify_plan")
        return "plan"

    monkeypatch.setattr(update_api, "create_update_plan", plan)
    assert api.install_update(prepared.release.version, status["confirmation_token"])["data"]["accepted"]
    failed = _wait_update_worker(api)
    assert failed["state"] == "failed" and failed["error"]["code"] == "UPD-1005"
    assert "配置窗口" in failed["error"]["message"]
    assert "已下载的更新会保留" in failed["error"]["message"]
    assert events == ["download"] and not closes
    assert api._prepared_update is prepared and not api._update_installing
    blocked[0] = False
    retry = _download_ready(api)
    assert retry["confirmation_token"] != status["confirmation_token"]
    api._window = None
    assert api.install_update(prepared.release.version, retry["confirmation_token"])["data"]["accepted"]
    assert _wait_update_worker(api)["state"] == "restarting"
    assert events == ["download", "verify_plan", "stop_all", "verify_stopped", "launch"]


@pytest.mark.parametrize("newer_version", [False, True])
def test_update_rechecks_installed_release_before_stopping_anything(monkeypatch, tmp_path, newer_version):
    api, prepared, events = _downloadable_update(monkeypatch, tmp_path)
    status = _download_ready(api)
    major, minor, patch = map(int, prepared.release.version.split("."))
    installed_version = f"{major}.{minor}.{patch + 1}" if newer_version else prepared.release.version
    (tmp_path / "config").mkdir()
    (tmp_path / "config/installed-payload.json").write_text(json.dumps({
        "schema_version": 1, "release_version": installed_version, "release_build": 1, "files": [],
    }), encoding="utf-8")
    assert api.install_update(prepared.release.version, status["confirmation_token"])["data"]["accepted"] is True
    result = _wait_update_worker(api)
    assert result["state"] == "failed" and result["error"]["code"] == "UPD-1003"
    assert events == ["download"]
    assert api._prepared_update is None


@pytest.mark.parametrize(
    ("service_name", "error_code"),
    [("new-hook-bridge", "UPD-1006"), ("astrbot", "UPD-1011"), ("wechat", "UPD-1014")],
)
def test_update_maps_managed_service_stop_failures(monkeypatch, tmp_path, service_name, error_code):
    api, prepared, events = _downloadable_update(monkeypatch, tmp_path)
    status = _download_ready(api)

    def cannot_stop():
        raise ServiceStopError(service_name, service_name)

    api._lifecycle.force_stop_for_update = cannot_stop
    assert api.install_update(prepared.release.version, status["confirmation_token"])["data"]["accepted"] is True
    result = _wait_update_worker(api)
    assert result["state"] == "failed"
    assert result["error"]["code"] == error_code
    assert events == ["download", "verify_plan"]
    assert api._update_installing is False


def test_update_helper_start_failure_keeps_manager_open_with_accurate_retry_feedback(monkeypatch, tmp_path):
    api, prepared, events = _downloadable_update(monkeypatch, tmp_path)
    status = _download_ready(api)
    closes = []
    api._window = SimpleNamespace(destroy=lambda: closes.append(True))

    def cannot_launch(_plan):
        events.append("helper_failed")
        raise OSError("synthetic process startup failure")

    monkeypatch.setattr(update_api, "launch_update_helper", cannot_launch)
    assert api.install_update(prepared.release.version, status["confirmation_token"])["data"]["accepted"]
    failed = _wait_update_worker(api)
    assert failed["state"] == "failed" and failed["error"]["code"] == "UPD-1007"
    assert "安装程序未能启动" in failed["error"]["message"]
    assert "原版本文件未更改" in failed["error"]["message"]
    assert "手动启动机器人" in failed["error"]["message"]
    assert "恢复原版本" not in failed["error"]["message"]
    assert events == ["download", "verify_plan", "stop_all", "verify_stopped", "helper_failed"]
    assert not closes and not api._update_installing
    assert api._prepared_update is prepared
    assert api._action_lock.acquire(blocking=False)
    api._action_lock.release()
    retry = _download_ready(api)
    assert retry["confirmation_token"] != status["confirmation_token"]
    assert events.count("download") == 1


@pytest.mark.parametrize("error,code", [(PayloadError("坏文件"), "UPD-1003"),
                                      (PermissionError("目录只读"), "UPD-1015")])
def test_update_download_failure_never_stops_robot(monkeypatch, tmp_path, error, code):
    api, prepared, events = _downloadable_update(monkeypatch, tmp_path)

    def failed(*_args, **_kwargs):
        raise error

    monkeypatch.setattr(update_api, "prepare_update", failed)
    assert api.download_update(prepared.release.version)["data"]["accepted"] is True
    status = _wait_update_worker(api)
    assert status["state"] == "failed"
    assert status["error"]["code"] == code
    assert status["confirmation_token"] == ""
    assert events == []


@pytest.mark.parametrize("operation", ["install", "download"])
def test_update_worker_start_failure_releases_both_locks(monkeypatch, tmp_path, operation):
    api, prepared, events = _downloadable_update(monkeypatch, tmp_path)
    status = _download_ready(api)

    def cannot_start(_thread):
        raise RuntimeError("cannot start thread")

    monkeypatch.setattr(update_api.threading.Thread, "start", cannot_start)
    if operation == "install":
        result = api.install_update(prepared.release.version, status["confirmation_token"])
    else:
        api._prepared_update = None
        result = api.download_update(prepared.release.version)
    assert result["ok"] is False
    assert _wait_update_worker(api)["state"] == "failed"
    assert api._update_installing is False
    assert api._action_lock.acquire(blocking=False)
    api._action_lock.release()
    assert events == ["download"]


def test_public_api_allowlist_matches_frontend_calls() -> None:
    webui = Path(app_shell.__file__).with_name("app_webui")
    script = manager_script()
    called = {
        match for match in __import__("re").findall(
            r'(?:api|runtimeAction|boundedRequest)\("([a-z_]+)"', script)
    }

    # Compatibility APIs remain available but are no longer exposed as settings controls.
    assert called | {"start_robot", "stop_robot", "force_stop_robot", "record_ui_error",
                     "save_memory_settings", "save_emotion_settings", "preview_experience"} == set(
        app_shell.PUBLIC_API_METHODS
    )
    assert "_attach_window" not in app_shell.PUBLIC_API_METHODS


def test_run_center_stop_control_reuses_the_primary_action_while_waiting() -> None:
    webui = Path(app_shell.__file__).with_name("app_webui")
    script = manager_script()
    markup = (webui / "index.html").read_text(encoding="utf-8")
    assert markup.count('id="primaryAction"') == 1
    assert 'id="forceStopAction"' not in markup
    assert 'id="stageCoreStop"' not in markup
    assert 'id="stageConnectionStop"' not in markup
    assert 'api("force_stop_robot")' in script
    assert '$("#forceStopAction")' not in script
    assert '["STOP_WAIT_WECHAT", "LICENSE_READY", "LICENSE_PAUSED"].includes(state.status?.state)' in script
    assert '$("#stopRetainedConnection").addEventListener("click", runForceStop)' in script
    assert 'primary.disabled = current === "STOP_WAIT_WECHAT"' not in script
    assert "保留微信窗口" in script


def test_stop_actions_preserve_licensed_restart_and_complete_shutdown() -> None:
    if shutil.which("node") is None:
        pytest.skip("Node.js is unavailable")
    script = manager_script()
    start = script.index('    const primary = $("#primaryAction");')
    controls = script[start:script.index('    const alert = $("#environmentAlert");', start)]
    actions = script[script.index("  async function runPrimaryAction()"):script.index("  async function checkEnvironment()")]
    harness = r"""
const assert = require('node:assert/strict');
const nodes = new Map();
const $ = selector => {
  if (!nodes.has(selector)) nodes.set(selector, {dataset:{}, setAttribute(){}, querySelector(){ return null; }});
  return nodes.get(selector);
};
const state = {mandatoryUpdate:false};
const icon = () => '';
const subscription = {beforeStart:async () => true};
const calls = [];
let rejectForce = false;
const api = async name => {calls.push(name); return {accepted:!(rejectForce && name === 'force_stop_robot')};};
const window = {setTimeout(){}};
const refreshStatus = async () => {};
const reportError = error => {throw error;};
let dialog;
const confirmAction = options => {dialog = options;};
const startingStatus = status => ({...status, state:'CORE_STARTING', busy:true, can_start:false, can_stop:false});
const select = (current, can_start=true, can_stop=true, busy=false) => {
  state.stopPending = false;
  renderStatus({state:current, can_start, can_stop, busy});
};
(async () => {
  for (const current of ['LICENSE_READY', 'LICENSE_PAUSED']) {
    select(current);
    assert.equal($('#primaryAction').dataset.action, 'start');
    assert.equal($('#primaryAction').disabled, false);
    assert.equal($('#stopRetainedConnection').hidden, false);
    assert.equal($('#stopRetainedConnection').disabled, false);
    const before = calls.length;
    runForceStop();
    assert.equal(calls.length, before, 'showing or canceling confirmation must not stop services');
    assert.match(dialog.message, /保留微信窗口/);
    await dialog.onConfirm();
    assert.equal(calls.at(-1), 'force_stop_robot');
    assert.equal($('#primaryAction').disabled, true, 'a stop awaiting status must stay disabled');
    select(current);
    await runPrimaryAction();
    assert.equal(calls.at(-1), 'start_robot');
    assert.equal($('#stopRetainedConnection').hidden, true, 'starting must not offer force stop');
    select(current, false);
    assert.equal($('#primaryAction').dataset.action, 'stop');
    assert.equal($('#stopRetainedConnection').hidden, true, 'only one stop button may be shown');
    const stoppedBefore = calls.length;
    await runPrimaryAction();
    assert.equal(calls.length, stoppedBefore);
    await dialog.onConfirm();
    assert.equal(calls.at(-1), 'force_stop_robot');
  }
  select('RUNNING', false);
  assert.equal($('#stopRetainedConnection').hidden, true);
  await runPrimaryAction();
  assert.equal(calls.at(-1), 'stop_robot');
  select('VERIFYING_CONNECTION', false, true, true);
  assert.equal($('#primaryAction').dataset.action, 'stop');
  assert.equal($('#primaryAction').disabled, false, 'unknown connection state must keep safe stop available');
  const verificationStopBefore = calls.length;
  await runPrimaryAction();
  assert.equal(calls.length, verificationStopBefore + 1);
  assert.equal(calls.at(-1), 'stop_robot', 'verification stop must not force-kill services');
  select('STOP_WAIT_WECHAT', false);
  assert.equal($('#primaryAction').disabled, false);
  const before = calls.length;
  await runPrimaryAction();
  assert.equal(calls.length, before);
  await dialog.onConfirm();
  assert.equal(calls.at(-1), 'force_stop_robot');
  select('LICENSE_PAUSED', true, true, true);
  assert.equal($('#stopRetainedConnection').hidden, true);
  assert.equal($('#primaryAction').disabled, true);
  select('LICENSE_PAUSED', true, false);
  assert.equal($('#stopRetainedConnection').hidden, true, 'no stop without owned services');
  select('LICENSE_READY');
  runForceStop();
  rejectForce = true;
  await assert.rejects(dialog.onConfirm());
  assert.equal(state.stopPending, false);
  assert.equal($('#primaryAction').disabled, false, 'rejected force stop must restore the primary action');
  process.stdout.write('ok');
})().catch(error => {console.error(error); process.exitCode = 1;});
"""
    render = (
        "function renderStatus(status) {state.status = status;"
        "const current = status.state, online = false, starting = Boolean(status.busy);"
        "const licenseWaiting = ['LICENSE_READY', 'LICENSE_PAUSED'].includes(current);"
        + controls + "}\n"
    )
    result = subprocess.run(
        ["node"], input=render + actions + harness, text=True, encoding="utf-8",
        capture_output=True, check=True, timeout=10,
    )
    assert result.stdout == "ok"


def test_environment_actions_render_only_responses_from_the_current_robot_action() -> None:
    if shutil.which("node") is None:
        pytest.skip("Node.js is unavailable")
    script = manager_script()
    actions = script[script.index("  async function checkEnvironment()"):script.index("  const PAGE_TITLES =")]
    harness = r"""
const assert = require('node:assert/strict');
const state = {startActionRevision:0};
const rendered = [], errors = [], notices = [];
const renderStatus = status => rendered.push(status);
const reportError = error => errors.push(error.message);
const toast = message => notices.push(message);
let complete;
const api = () => new Promise((resolve, reject) => {complete = {resolve, reject};});
(async () => {
  for (const run of [checkEnvironment, chooseWechat]) {
    const before = rendered.length;
    const stale = run();
    state.startActionRevision++;
    complete.resolve({state:'CORE_STARTING', start_pending:true});
    await stale;
    assert.equal(rendered.length, before, 'an environment response from before stop must be ignored');
    const current = run();
    complete.resolve({state:'STOPPED'});
    await current;
    assert.equal(rendered.length, before + 1, 'a current response must still render');
    assert.equal(rendered.at(-1).state, 'STOPPED');
    const failed = run();
    complete.reject(new Error('expected environment failure'));
    await failed;
    assert.equal(errors.at(-1), 'expected environment failure');
  }
  const before = rendered.length;
  const cancelled = chooseWechat();
  complete.resolve({cancelled:true});
  await cancelled;
  assert.equal(rendered.length, before);
  process.stdout.write('ok');
})().catch(error => {console.error(error); process.exitCode = 1;});
"""
    result = subprocess.run(["node"], input=actions + harness, text=True, encoding="utf-8",
                            capture_output=True, check=True, timeout=10)
    assert result.stdout == "ok"


def test_running_status_distinguishes_an_unverified_connection_from_a_restart() -> None:
    if shutil.which("node") is None:
        pytest.skip("Node.js is unavailable")
    script = manager_script()
    render = script[script.index("  function renderStatus("):script.index("  async function refreshStatus()")]
    harness = r"""
const nodes = new Map();
const $ = selector => {
  if (!nodes.has(selector)) nodes.set(selector, {dataset:{}, setAttribute(){}, querySelector(){ return null; }});
  return nodes.get(selector);
};
const state = {historyAccount:"", historyReadyAccount:"", activePage:"home"};
const subscription = {updateRuntime(){}};
const contactProfile = {updateAccount(){}};
const reconcileStartPending = status => status;
const renderRuntimeEnvironment = () => {};
const invalidateHistoryState = () => {};
const renderHistoryAccountGate = () => {};
const invalidateScheduledContext = () => {};
const invalidateChatManagementContext = () => {};
const suspendHistoryReads = () => {};
const updateChatManagementAccount = () => false;
const refreshVisibleChatData = async () => {};
const reportError = error => { throw error; };
const setHistoryActionsEnabled = () => {};
const escapeHtml = value => value;
const icon = () => "";
const setStage = (node, mode, label) => {node.textContent = label; node.mode = mode;};
const base = {
  state:"RUNNING", title:"机器人可用", message:"微信连接和全部功能运行正常。",
  online:false, busy:false, can_start:false, can_stop:true,
  environment:{ready:true}, runtime:{account_status_available:false, engine_ready:true}
};
const cases = [
  {},
  {runtime:{account_status_available:true, engine_ready:true}},
  {online:true, runtime:{account_status_available:true, engine_ready:true}},
  {state:"STOPPED", title:"机器人未启动", can_start:true, can_stop:false},
  {state:"ERROR", title:"机器人启动失败", error:{title:"错误", message:"托管服务退出"}},
  {state:"STOP_WAIT_WECHAT", title:"请先关闭微信"},
  {state:"STOPPING", title:"正在停止机器人", busy:true, can_stop:false},
  {error:{title:"错误", message:"连接失败"}},
  {state:"LICENSE_READY", title:"机器人未启动", can_start:true, runtime:{connection_ready:true}},
  {state:"LICENSE_PAUSED", title:"自动化已暂停", can_start:true, runtime:{connection_ready:false}},
  {state:"LICENSE_READY", title:"机器人未启动", can_start:true,
    runtime:{connection_ready:true, account_status_available:true, wechat_identity:'wxid_current'}},
  {state:"CORE_STARTING", busy:true, runtime:{connection_ready:true, hook_ready:true,
    account_status_available:true, wechat_identity:'wxid_current', upstream_connected:false, heartbeat_fresh:false}},
  {state:"CORE_READY", busy:true, runtime:{engine_ready:true, connection_ready:true, hook_ready:true,
    account_status_available:true, wechat_identity:'wxid_current', upstream_connected:false, heartbeat_fresh:false}},
  {runtime:{engine_ready:true, connection_ready:true, hook_ready:true,
    account_status_available:true, wechat_identity:'wxid_current', upstream_connected:true, heartbeat_fresh:false}},
  {runtime:{engine_ready:true, connection_ready:true, hook_ready:true,
    account_status_available:true, wechat_identity:'wxid_current', upstream_connected:true, heartbeat_fresh:true}},
  {state:"CORE_STARTING", busy:true, runtime:{connection_ready:true, hook_ready:false,
      account_status_available:true, wechat_identity:'wxid_current', upstream_connected:true, heartbeat_fresh:true}},
    {state:"VERIFYING_CONNECTION", title:"正在确认连接", busy:true,
      runtime:{engine_ready:false, connection_ready:true, hook_ready:true,
      account_status_available:true, wechat_identity:'wxid_current', upstream_connected:false, heartbeat_fresh:false}},
    {state:"VERIFYING_CONNECTION", title:"正在确认连接", busy:true,
      runtime:{engine_ready:true, connection_ready:true, hook_ready:true,
      account_status_available:true, wechat_identity:'wxid_current', upstream_connected:false, heartbeat_fresh:false}},
    {state:"VERIFYING_CONNECTION", title:"正在确认连接", busy:true,
      runtime:{engine_ready:true, connection_ready:true, hook_ready:true,
      account_status_available:true, wechat_identity:'wxid_current', upstream_connected:true, heartbeat_fresh:false}},
    {state:"VERIFYING_CONNECTION", title:"正在确认连接", busy:true,
      runtime:{engine_ready:true, connection_ready:true, hook_ready:true,
      account_status_available:false, wechat_identity:'wxid_stale', upstream_connected:true, heartbeat_fresh:true}},
    {state:"ERROR", title:"机器人核心服务已停止", error:{title:"错误", message:"核心服务退出"},
      runtime:{engine_ready:false, connection_ready:true, hook_ready:true,
      account_status_available:true, wechat_identity:'wxid_current', upstream_connected:false, heartbeat_fresh:false}}
];
process.stdout.write(JSON.stringify(cases.map(changes => {
  renderStatus({...base, ...changes});
  return {...Object.fromEntries([
    "stateTitle", "stateMessage", "globalStatus", "sideHealthText",
    "stageConnection", "signalMessage", "primaryAction"
  ].map(id => [id, $("#" + id).textContent || $("#" + id).innerHTML])),
    connectionMode: $('#stageConnection').mode};
})));
"""
    result = subprocess.run(
        ["node"], input=render + harness, text=True, encoding="utf-8",
        capture_output=True, check=True, timeout=10,
    )
    (pending, offline, online, stopped, error, waiting, stopping, failed, retained,
     paused, logged_in, core_starting, core_ready, stale_heartbeat, connected,
     hook_missing, verifying_core, verifying_upstream, verifying_heartbeat,
     verifying_stale_account, logged_in_error) = json.loads(result.stdout)
    assert pending["stateTitle"] == pending["sideHealthText"] == "正在确认连接"
    assert "正在确认连接" in pending["globalStatus"]
    assert "暂时无法确认" in pending["stateMessage"]
    assert pending["stageConnection"] == "确认中"
    assert pending["signalMessage"] == "正在确认连接"
    assert "停止运行" in pending["primaryAction"]
    assert offline["signalMessage"] == "未连接"
    assert online["stateTitle"] == "机器人可用"
    assert online["signalMessage"] == "通信正常"
    assert stopped["stateTitle"] == "机器人未启动"
    assert error["stateTitle"] == "机器人启动失败"
    assert waiting["stateTitle"] == "请先关闭微信"
    assert "再次点击" in waiting["stateMessage"]
    assert stopping["stateTitle"] == "正在停止机器人"
    assert failed["stateTitle"] != "正在确认连接"
    assert retained["stageConnection"] == retained["signalMessage"] == "连接已保留"
    assert retained["connectionMode"] == "current"
    assert "等待启动" in retained["globalStatus"]
    assert paused["stageConnection"] == "未连接"
    assert logged_in["signalMessage"] == "微信已登录，机器人未启动"
    assert logged_in["stageConnection"] == "待启动"
    assert logged_in["connectionMode"] == "current"
    assert core_starting["stageConnection"] == core_starting["signalMessage"] == "等待功能就绪"
    assert core_ready["stageConnection"] == core_ready["signalMessage"] == "建立消息连接"
    assert stale_heartbeat["stageConnection"] == stale_heartbeat["signalMessage"] == "确认消息通信"
    assert hook_missing["stageConnection"] == hook_missing["signalMessage"] == "确认微信连接"
    for incomplete in (core_starting, core_ready, stale_heartbeat, hook_missing):
        assert incomplete["connectionMode"] == "current"
    assert connected["connectionMode"] == "done"
    assert connected["stageConnection"] == "已连接"
    assert verifying_core["stateTitle"] == "微信已登录，正在启动机器人功能"
    assert verifying_core["sideHealthText"] == "等待功能就绪"
    assert "等待功能就绪" in verifying_core["globalStatus"]
    assert verifying_upstream["stateTitle"] == verifying_heartbeat["stateTitle"] == "微信已登录，正在连接消息服务"
    for status, label in ((verifying_core, "等待功能就绪"), (verifying_upstream, "建立消息连接"),
                          (verifying_heartbeat, "确认消息通信")):
        assert status["stageConnection"] == status["signalMessage"] == status["sideHealthText"] == label
        assert status["connectionMode"] == "current"
        assert "暂时无法确认" not in status["stateMessage"]
        assert "停止机器人" in status["primaryAction"]
    assert "消息连接已建立" in verifying_heartbeat["stateMessage"]
    assert verifying_stale_account["stateTitle"] == verifying_stale_account["signalMessage"] == "正在确认连接"
    assert verifying_stale_account["stageConnection"] == "确认中"
    assert logged_in_error["stateTitle"] == "机器人核心服务已停止"
    assert logged_in_error["sideHealthText"] == "需要处理"


def test_provider_thinking_mode_has_create_and_hot_update_controls() -> None:
    webui = Path(app_shell.__file__).with_name("app_webui")
    script = manager_script()
    markup = (webui / "index.html").read_text(encoding="utf-8")
    styles = (webui / "app.css").read_text(encoding="utf-8")

    assert 'name="thinking_enabled"' in markup
    assert 'data-provider-thinking="${escapeHtml(item.id)}"' in script
    assert 'api("set_provider_thinking", providerId, !service.thinking_enabled)' in script
    assert 'role="switch"' in script
    assert '已开启 · 模型支持时生效' not in script
    assert 'button.setAttribute("aria-busy", "true")' in script
    assert ".provider-thinking-switch:focus-visible" in styles


def test_cached_feature_switch_revalidates_and_model_discovery_keeps_selection() -> None:
    script = manager_script()
    feature_loader = script[
        script.index("async function openFeature") : script.index(
            "function getAtPath"
        )
    ]
    model_discovery = script[
        script.index("async function discoverProviderModels") : script.index(
            "function deleteSelectedProvider"
        )
    ]

    assert "if (!force) return;" not in feature_loader
    assert "正在重新读取最新设置" in feature_loader
    assert 'await api("get_feature", featureId)' in feature_loader
    assert "form.elements.model.value = items[0]" not in model_discovery


def test_feature_detail_guards_optional_model_bindings_without_a_form() -> None:
    script = manager_script()
    feature_renderer = script[
        script.index("function renderFeatureDetail") : script.index(
            "function helpAudienceMatch"
        )
    ]

    assert 'const featureForm = $("#featureForm");' in feature_renderer
    assert "if (featureForm) {" in feature_renderer
    assert "$$('[data-optional-group-toggle]', featureForm)" in feature_renderer
    assert "$$('[data-optional-group-toggle]', $(\"#featureForm\"))" not in feature_renderer


def test_feature_details_are_warmed_but_revalidated_before_editing() -> None:
    script = manager_script()

    assert "async function prefetchFeatureDetails(generation)" in script
    assert "void prefetchFeatureDetails(++state.featurePrefetch);" in script
    assert "Math.min(3, pending.length)" in script
    open_feature = script.split("async function openFeature", 1)[1].split(
        "\n  function getAtPath", 1
    )[0]
    assert "if (!force) return;" not in open_feature
    assert "Never expose a cached revision for edit" in open_feature
    assert "readOnlyFeatures.add(featureId);" in open_feature
    assert "readOnlyFeatures.delete(featureId);" in open_feature
    feature_renderer = script[
        script.index("function renderFeatureDetail") : script.index(
            "function helpAudienceMatch"
        )
    ]
    assert "if (readOnlyFeatures.has(state.selectedFeature))" in feature_renderer
    assert "input.disabled = true" in feature_renderer
    assert "当前仅显示上次内容，请重新读取后再修改" in feature_renderer


def test_feature_filters_show_all_then_common_and_default_to_all() -> None:
    webui = Path(app_shell.__file__).with_name("app_webui")
    script = manager_script()
    markup = (webui / "index.html").read_text(encoding="utf-8")
    audience = markup[markup.index('id="featureAudience"'):markup.index('</div>', markup.index('id="featureAudience"'))]

    assert 'featureAudience: "all"' in script
    assert audience.index('data-audience="all"') < audience.index('data-audience="common"')
    assert ">全部<" in audience and ">常用<" in audience
    assert 'data-audience="optional"' not in audience
    assert 'data-audience="advanced"' not in audience
    assert 'previewFeature("feature-parser", "链接解析", "none"' in script
    assert 'configuration_profile: "image-service-selection"' in script
    assert 'id="manageImageModels"' in script
    assert "管理图片模型" in script
    assert 'primary_api_key: {description: "主生图 API Key"' not in script
    assert 'advanced_schema: {}' in script
    assert '.filter(([key]) => Object.keys(schemas[key]).length)' in script


def test_feature_save_actions_do_not_shift_with_status_copy() -> None:
    styles = (
        Path(app_shell.__file__).with_name("app_webui") / "app.css"
    ).read_text(encoding="utf-8")

    assert ".feature-savebar #featureNote" in styles
    assert ".feature-save-actions { display: flex; align-items: center; justify-self: start;" in styles


def test_feature_center_refreshes_enabled_state_after_specialized_settings() -> None:
    script = manager_script()

    assert "async function refreshVisibleFeatureState()" in script
    assert 'window.addEventListener("focus", () => { refreshVisibleFeatureState().catch(reportError); });' in script
    assert "const preserveTab = state.selectedFeature === featureId;" in script
    assert "useFeatureDetail(detail, afterSave, preserveTab);" in script


def test_feature_center_reloads_offline_cache_after_robot_becomes_online() -> None:
    script = manager_script()

    assert "const wasOnline = Boolean(state.status?.online);" in script
    assert "state.featureDetails = {};" in script
    assert "!wasOnline" in script and "void openFeature(state.selectedFeature, false, true);" in script
    open_feature = script.split("async function openFeature", 1)[1].split(
        "\n  function getAtPath", 1
    )[0]
    cache_refresh = open_feature.split("const cacheNeedsRefresh = ", 1)[1].split(";", 1)[0]
    assert "cached &&" in cache_refresh
    assert "readOnlyFeatures.has(featureId) ||" in cache_refresh
    assert "state.status?.online && !cached.engine_online" in cache_refresh
    assert "if (!force && !cacheNeedsRefresh) return;" in script
    assert "if (!detail.engine_online && !state.status?.online)" in script


def test_feature_page_uses_lifecycle_online_state_for_transient_engine_probe() -> None:
    source = Path(app_shell.__file__).read_text(encoding="utf-8")

    assert "def _runtime_online(self) -> bool:" in source
    assert "if not detail.get(\"engine_online\") and not self._runtime_online():" in source


def test_feature_page_opens_when_lifecycle_is_online_but_engine_probe_lags(tmp_path: Path) -> None:
    api = _api(tmp_path)
    api._features = SimpleNamespace(
        detail=lambda _feature_id: {
            "engine_online": False,
            "enabled": True,
            "pages": ("subscriptions",),
        },
        page_entry=lambda _feature_id, _page: {"content_path": "/page.html"},
    )
    api._lifecycle.refresh = lambda: SimpleNamespace(online=True)
    api._ensure_feature_page_server = lambda: SimpleNamespace(server_port=4321)

    result = api.get_feature_page("feature-twitter")

    assert result["ok"] is True
    assert result["data"] == {
        "url": "http://127.0.0.1:4321/plugin-center?feature=feature-twitter&embedded=1",
        "origin": "http://127.0.0.1:4321",
    }


def test_response_trace_is_rendered_as_a_duration_scaled_gantt_chart() -> None:
    webui = Path(app_shell.__file__).with_name("app_webui")
    script = manager_script()
    markup = (webui / "index.html").read_text(encoding="utf-8")
    styles = (webui / "app.css").read_text(encoding="utf-8")

    assert "<h2>发送耗时</h2>" in markup
    assert "测试会向微信团队发送“发送路径测试”。" in markup
    assert "stage.offset_seconds" in script
    assert "const numericDuration = (stage)" in script
    assert 'class="gantt-track"' in script
    assert 'class="gantt-duration"' in script
    assert "本图显示从测试发送请求到微信返回结果的耗时" in script
    assert ".gantt-bar.skipped" in styles
    assert ".gantt-bar.pending" in styles
    assert ".gantt-bar.failed" in styles
    assert "@media (max-width: 880px)" in styles


def test_group_directory_page_is_silent_account_scoped_and_beginner_friendly() -> None:
    webui = Path(app_shell.__file__).with_name("app_webui")
    script = manager_script()
    markup = (webui / "index.html").read_text(encoding="utf-8")
    styles = (webui / "app.css").read_text(encoding="utf-8")

    assert 'data-page="groups"' in markup
    assert 'id="refreshGroups"' in markup
    assert '<h1 id="groupHeading">群聊&amp;私聊配置</h1>' in markup
    assert 'id="chatManagementDescription"' not in markup
    assert 'api("get_groups", refresh)' in script
    assert 'api("get_group_members", request.groupId)' in script
    assert '<span>微信号</span>' in script
    assert '<span>微信标识</span>' in script
    assert 'item.wechat_id || "未提供"' in script
    assert 'item.user_id || "未提供"' in script
    assert 'previousAccount !== state.groupAccount' in script
    assert "group-list-count" in script
    assert "从群聊列表添加" in script
    assert "无需在群里发送命令" in script
    assert "群聊数量暂不可用" in script
    assert "等待读取群聊" in markup
    assert ".group-table { min-width: 620px; table-layout: fixed; }" in styles
    assert ".group-table thead { position: static; }" in styles
    assert ".contact-table thead { position: static; }" in styles


def test_chat_management_adds_private_directory_profile_and_feature_scope() -> None:
    webui = Path(app_shell.__file__).with_name("app_webui")
    script = manager_script()
    markup = (webui / "index.html").read_text(encoding="utf-8")
    styles = (webui / "app.css").read_text(encoding="utf-8")

    assert '>群聊&amp;私聊配置</span>' in markup
    assert '>消息中心</span>' in markup
    assert '<h1 id="groupHeading">群聊&amp;私聊配置</h1>' in markup
    assert '<h1 id="historyHeading">消息中心</h1>' in markup
    assert 'role="tablist" aria-label="群聊与私聊配置分类"' in markup
    assert 'groups: "群聊&私聊配置", history: "消息中心"' in script
    assert 'data-chat-management-tab="private"' in markup
    assert 'id="privateManagementPanel" role="tabpanel"' in markup
    assert 'id="contactSearch"' in markup
    assert 'id="contactInspector"' in markup
    assert 'api("get_contacts", refresh)' in script
    assert 'api("get_contact_detail", contactId)' in script
    assert 'api("get_private_policy", account, contactId)' in script
    assert '"save_private_policy"' in script
    assert "CONTACT_PAGE_SIZE = 100" in script
    assert "资料只在当前运行期间保存在内存中" in script
    assert ".contact-layout" in styles
    assert ".contact-facts" in styles
    assert ".private-feature-options" in styles


def test_group_counts_hydrate_in_background_and_history_scrolls_inside_chat() -> None:
    webui = Path(app_shell.__file__).with_name("app_webui")
    script = manager_script()
    styles = (webui / "app.css").read_text(encoding="utf-8")

    assert "void hydrateGroupMemberCounts" in script
    assert "Promise.all" in script
    assert "group.member_count = count" in script
    assert 'memberData?.loading ? "读取中" : "待刷新"' in script
    assert 'content.classList.toggle("history-active", page === "history")' in script
    assert ".content-scroll.history-active { overflow-x: hidden; overflow-y: auto; scrollbar-gutter: stable; }" in styles
    assert "#page-history.active" in styles
    assert "flex: 1 0 540px; min-height: 540px; overflow: hidden;" in styles
    assert 'if (/<emoji\\b/i.test(content)) return summary("[表情]");' in script
    assert 'if (appType === "6") return withTitle("[文件]");' in script
    assert 'return withTitle("[卡片消息]");' in script
    assert "item.last_content ? displayMessageContent(item.last_content)" in script
    assert "function quotedMessageContent(refermsg)" in script
    assert 'presentation.messageKind === "quote"' in script
    assert 'presentation.messageKind === "revoke"' in script
    assert ".message-bubble-quote blockquote" in styles
    assert ".message-bubble-notice" in styles


def test_message_center_clears_data_when_the_robot_account_changes() -> None:
    webui = Path(app_shell.__file__).with_name("app_webui")
    script = manager_script()

    assert 'historyAccount: ""' in script
    assert 'historyReadyAccount: ""' in script
    assert "historyAccount !== state.historyAccount" in script
    assert "invalidateHistoryState();" in script
    assert "requestAccount !== state.historyAccount" in script
    assert "data.account_id !== requestAccount" in script
    assert "page.account_id !== requestAccount" in script
    assert 'account_id: state.historyAccount' in script
    assert 'api("delete_conversation", item.conversation_id, accountId)' in script
    assert 'api("delete_history_before", value, accountId)' in script
    assert 'api("export_history", "csv", accountId)' in script
    assert "请先完成订阅授权，并登录授权绑定的机器人微信账号" in script
    assert 'setHistoryActionsEnabled(false);' in script


def test_message_center_reentry_reuses_loaded_page() -> None:
    script = manager_script()
    start = script.index('    if (page === "history") {')
    end = script.index('    if (page === "schedules")', start)
    history_entry = script[start:end]

    assert "await loadConversations({refreshGroups: true});" in history_entry
    assert "state.historyReadyAccount !== state.historyAccount" in history_entry
    assert "if (!state.historyConversationsLoading)" in history_entry
    assert 'void loadConversations({silent: true});' not in history_entry


def test_091_history_and_group_layout_regressions_are_covered() -> None:
    webui = Path(app_shell.__file__).with_name("app_webui")
    script = manager_script()
    markup = (webui / "index.html").read_text(encoding="utf-8")
    styles = (webui / "app.css").read_text(encoding="utf-8")

    assert "function initializeHistoryDates()" not in script
    assert '$("#historyStart").value = today' not in script
    assert '$("#historyEnd").value = today' not in script
    assert "input.showPicker()" in script
    assert 'class="group-inspector panel empty"' in markup
    assert 'class="group-inspector-empty"' in markup
    assert 'avatarMarkup(`group-avatar tone-${avatarTone}`, item.name || "群", item.avatar)' in script
    assert 'avatarMarkup("group-avatar tone-0", group.name || "群", group.avatar)' in script
    assert 'bindAvatarFallbacks($("#groupRows"));' in script
    assert "const AVATAR_RETRY_DELAYS_MS = [1200, 4000];" in script
    assert "data-avatar-source" in script
    assert "async function refreshVisibleChatData()" in script
    assert 'document.addEventListener("visibilitychange"' in script
    assert "if (!background || previousGroups !== JSON.stringify(state.groups)" in script
    assert ".group-inspector.empty" in styles
    assert '.group-policy-form input[type="time"]' in styles
    assert ".message-pane > header > .status-badge" in styles
    assert "flex-basis: 36px" in styles
    assert "width: fit-content; max-width: 100%" in styles
    assert "max-width: min(68%, 560px)" in styles


def test_history_message_avatars_select_sender_in_inspector() -> None:
    webui = Path(app_shell.__file__).with_name("app_webui")
    script = manager_script()
    styles = (webui / "app.css").read_text(encoding="utf-8")

    assert 'selectedSenderKey: ""' in script
    assert "function messageSenderKey(message)" in script
    assert 'class="message-avatar-button${selected ? " selected" : ""}"' in script
    assert 'aria-label="选中消息发送者：${escapeHtml(name)}"' in script
    assert "function bindMessageSenderSelection" in script
    assert "selectMessageSender(button.dataset.senderKey || \"\")" in script
    assert "const selectedSender = state.selectedSenderKey" in script
    assert "const currentSender = selectedSender || latestSender;" in script
    assert ".message-avatar-button:hover" in styles
    assert ".message-avatar-button:focus-visible" in styles
    assert ".message-avatar-button.selected" in styles


def test_history_date_filters_remain_user_selected() -> None:
    script = manager_script()

    assert "historyAutoDate" not in script
    assert "rollHistoryDatesForward" not in script
    assert 'start: $("#historyStart").value' in script


def test_history_messages_load_in_invisible_twenty_item_pages(tmp_path: Path) -> None:
    api = _api(tmp_path)
    api._history_account_id = lambda: "wxid_robot"
    received: dict[str, object] = {}

    def messages(_conversation_id: str, **filters: object):
        received.update(filters)
        return tuple(
            {
                "id": message_id,
                "role": "assistant",
                "sender_id": "robot",
                "sender_name": "机器人",
                "content": f"消息 {message_id}",
                "timestamp": float(message_id),
            }
            for message_id in range(1, 22)
        )

    api._history = SimpleNamespace(messages=messages)

    result = api.get_messages(
        "wxid_friend",
        {
            "paged": True,
            "page_size": 100,
            "before": {"timestamp": 50.0, "id": 50},
        },
    )

    assert result["ok"] is True
    assert result["data"]["has_more"] is True
    assert len(result["data"]["items"]) == 20
    assert result["data"]["items"][0]["id"] == 2
    assert received["limit"] == 21
    assert received["before"] == 50.0
    assert received["before_id"] == 50

    webui = Path(app_shell.__file__).with_name("app_webui")
    script = manager_script()
    markup = (webui / "index.html").read_text(encoding="utf-8")
    styles = (webui / "app.css").read_text(encoding="utf-8")
    assert "const HISTORY_PAGE_SIZE = 20;" in script
    assert "async function loadOlderMessages()" in script
    assert 'list.scrollTop = previousScroll + (list.scrollHeight - previousHeight);' in script
    assert 'id="olderMessagesStatus" role="status" aria-live="polite" hidden' in markup
    assert ".older-messages-status" in styles


def test_open_uninstaller_provisions_and_launches(monkeypatch, tmp_path: Path) -> None:
    api = _api(tmp_path)
    calls: list[tuple[str, object]] = []
    monkeypatch.setattr(
        app_shell,
        "load_robot_settings",
        lambda _root: SimpleNamespace(
            profile=SimpleNamespace(display_name="测试机器人")
        ),
    )
    monkeypatch.setattr(
        app_shell,
        "provision_uninstaller",
        lambda root, **kwargs: calls.append(("provision", (root, kwargs))) or True,
    )
    monkeypatch.setattr(
        app_shell,
        "launch_installed_uninstaller",
        lambda root: calls.append(("launch", root)),
    )

    result = api.open_uninstaller()

    assert result["ok"] is True
    assert [name for name, _value in calls] == ["provision", "launch"]


def test_start_action_shows_pending_state_before_bridge_returns() -> None:
    webui = Path(app_shell.__file__).with_name("app_webui")
    script = manager_script()
    markup = (webui / "index.html").read_text(encoding="utf-8")
    styles = (webui / "app.css").read_text(encoding="utf-8")
    handler = script[
        script.index("async function runPrimaryAction") : script.index(
            "async function checkEnvironment"
        )
    ]

    assert handler.index("state.startPending = true") < handler.index("await api(")
    assert '["STOPPED", "LICENSE_READY"].includes(current) && status?.environment?.ready' in script
    assert '"启动中…"' in script
    assert "const wechatLoggedIn = accountStatusAvailable && Boolean(runtime.wechat_identity);" in script
    assert 'wechatLoggedIn ? (active ? "连接中" : "待启动")' in script
    assert 'coreStarted ? "正在连接消息服务" : "已登录，功能启动中"' in script
    assert 'role="status" aria-live="polite" aria-atomic="true"' in markup
    assert '.status-orbit[data-state="starting"] .power-button' in styles


def test_webui_schedules_startup_and_recurring_update_checks() -> None:
    script = manager_script()

    assert "function automaticUpdateIntervalMs()" in script
    assert "state.bootstrap?.update?.check_interval_seconds" in script
    assert "scheduleAutomaticUpdateCheck(automaticUpdateIntervalMs())" in script
    assert "scheduleAutomaticUpdateCheck(1800)" in script
    assert "if (state.updateChecking) return" in script


def test_webui_keeps_update_progress_and_errors_visible() -> None:
    webui = Path(app_shell.__file__).with_name("app_webui")
    script = manager_script()
    markup = (webui / "index.html").read_text(encoding="utf-8")

    assert 'api("get_update_status")' in script
    assert 'pendingText: "正在下载…"' in script
    assert 'state.status?.state !== "STOPPED"' not in script
    assert 'id="modalProgress"' in markup
    assert 'id="modalError" role="alert"' in markup
    assert 'update.result.ok === true || update.result.status === "success"' in script
    assert "failureDetail" in script


def test_model_service_starts_empty_and_opens_a_dedicated_editor() -> None:
    webui = Path(app_shell.__file__).with_name("app_webui")
    script = manager_script()
    markup = (webui / "index.html").read_text(encoding="utf-8")

    assert 'id="providerOverview"' in markup
    assert 'id="providerEditorPage" hidden' in markup
    assert "let previewProviders = [];" in script
    assert "还没有模型服务" in script
    assert "data-provider-create" in script
    assert "function showProviderEditor" in script
    assert "function requestProviderOverview" in script
    assert "放弃模型配置？" in script
    assert "showProviderOverview(true);" in script
    assert 'previewParams.get("demo") === "model-services"' in script


def test_voice_clone_only_directs_users_to_its_dedicated_configuration_page() -> None:
    root = Path(app_shell.__file__).parents[2]
    script = manager_script()
    features = json.loads(
        (root / "release" / "feature-set.json").read_text(encoding="utf-8")
    )["features"]
    voice = next(
        item for item in features if item["module"] == "astrbot_plugin_mimo_tts_clone"
    )

    assert voice["configuration"] == "page"
    assert 'previewFeature("feature-voice-clone", "语音克隆", "page"' in script
    assert "const pageOnly = Boolean(detail.pages?.length);" in script
    assert 'id="featurePageFrame"' in script
    assert "if (pageOnly) void openEmbeddedFeaturePage(detail);" in script


def test_short_drama_uses_scheduled_tasks_without_a_dedicated_configuration_page() -> None:
    root = Path(app_shell.__file__).parents[2]
    script = manager_script()
    features = json.loads(
        (root / "release" / "feature-set.json").read_text(encoding="utf-8")
    )["features"]
    drama = next(item for item in features if item["module"] == "jiang_short_drama")

    assert drama["configuration"] == "none"
    assert 'previewFeature("feature-drama", "短剧", "none"' in script
    assert 'page: "recommendation-schedules"' not in script
    assert "管理旧版短剧计划" not in script
    assert 'scheduledAction: "short_drama"' in script
    assert 'id="featureScheduledTask"' in script
    assert 'addEventListener("click", () => openScheduledFromFeature())' in script


def test_twitter_is_embedded_in_feature_center_without_generic_configuration() -> None:
    webui = Path(app_shell.__file__).with_name("app_webui")
    script = manager_script()
    features = json.loads(
        (webui.parents[2] / "release" / "feature-set.json").read_text(encoding="utf-8")
    )["features"]
    twitter = next(item for item in features if item["module"] == "astrbot_plugin_twitter")

    assert twitter["configuration"] == "page"
    assert 'id="featurePageFrame"' in script
    assert 'api("get_feature_page", detail.id)' in script
    assert 'api("request_feature_page", state.selectedFeature, "POST"' in script
    assert "const pageOnly = Boolean(detail.pages?.length);" in script
    assert "get_feature_page" in app_shell.PUBLIC_API_METHODS
    assert "request_feature_page" in app_shell.PUBLIC_API_METHODS


def test_feature_page_bridge_unwraps_plugin_page_success_and_error_envelopes() -> None:
    source = Path(app_shell.__file__).read_text(encoding="utf-8")

    assert 'result.get("status") == "error"' in source
    assert 'result.get("status") == "ok"' in source
    assert 'result = result["data"]' in source


def test_model_combobox_opens_the_complete_discovered_list_before_filtering() -> None:
    webui = Path(app_shell.__file__).with_name("app_webui")
    script = manager_script()
    styles = (webui / "app.css").read_text(encoding="utf-8")

    assert "providerModelFiltering: false" in script
    assert "state.providerModelFiltering = false;\n      state.providerModelFocus = -1;\n      renderProviderModelOptions(true);" in script
    assert "const keyword = state.providerModelFiltering" in script
    assert "if (event.isComposing) return;" in script
    assert 'combobox.classList.toggle("open-above"' in script
    assert ".model-combobox.open-above .model-options" in styles
    assert 'discover_provider_models: () => ok({items: ["deepseek-flash", "glm-4.6v", "gemini-3.8-flash", "qwen-plus", "doubao-seed-2-0-lite-260215"], total: 5}' in script
    assert '"grok-4.6"' not in script[script.index("discover_provider_models: () => ok("):]


def test_model_editor_keeps_natural_height_and_default_save_action() -> None:
    webui = Path(app_shell.__file__).with_name("app_webui")
    script = manager_script()
    styles = (webui / "app.css").read_text(encoding="utf-8")
    markup = (webui / "index.html").read_text(encoding="utf-8")

    assert "#page-settings .provider-editor-layout { flex: none; min-height: auto; align-items: start; }" in styles
    assert 'id="providerSaveIntentTitle"' not in markup
    assert 'id="saveProvider"' in markup
    assert 'providerWillBeDefault(form.elements.service_kind.value, "")' in script
    assert 'if (serviceKind !== "chat") return false;' in script
    assert 'renderProviderSaveIntent(Boolean(service.is_default), service.service_kind || "chat");' in script
    assert '"模型服务已保存，当前回复模型保持不变。"' in script


def test_model_editor_defaults_chat_services_to_multimodal_input() -> None:
    webui = Path(app_shell.__file__).with_name("app_webui")
    script = manager_script()
    markup = (webui / "index.html").read_text(encoding="utf-8")

    assert '<span>模型供应商</span>' in markup
    assert '<span class="field-label-action">Base URL</span>' in markup
    assert '<span>API Key / Token Plan</span>' in markup
    assert 'escapeHtml(preset.name)}</option>' in script
    assert ' · ${kind}</option>' not in script
    assert 'id="providerModalities"' not in markup
    assert 'values.modalities = "text,image,audio";' in script
    assert 'return ["text", "image", "audio"];' in script
    assert '{id: "gemini_proxy", name: "Gemini"' in script
    assert 'Gemini / 中转站' not in script
    assert 'name: "其他兼容服务"' in script


def test_model_services_use_responsive_grid_cards_with_an_aligned_add_card() -> None:
    webui = Path(app_shell.__file__).with_name("app_webui")
    script = manager_script()
    styles = (webui / "app.css").read_text(encoding="utf-8")
    markup = (webui / "index.html").read_text(encoding="utf-8")

    assert 'class="provider-card-header"' in script
    assert 'class="provider-add-card"' in script
    assert 'data-provider-delete="${escapeHtml(item.id)}"' in script
    assert 'function providerCardIdentity(service)' in script
    # Column count, equal widths and right-edge alignment are covered in the browser.
    assert ".provider-service-cards { padding: 16px; }" in styles
    assert 'id="i-more"' in markup
    assert 'id="i-plus"' in markup


def test_image_settings_reveal_one_optional_fallback_in_both_shells() -> None:
    webui = Path(app_shell.__file__).with_name("app_webui")
    app_script = manager_script()
    app_styles = (webui / "app.css").read_text(encoding="utf-8")
    plugin_webui = Path(app_shell.__file__).with_name("plugin_webui")
    plugin_script = (plugin_webui / "app.js").read_text(encoding="utf-8")
    plugin_styles = (plugin_webui / "app.css").read_text(encoding="utf-8")

    assert '_ui_disclosure: "添加备用模型"' in app_script
    assert 'button.textContent = controller.checked ? "不使用备用模型" : "添加备用模型";' in app_script
    assert ".form-field.disclosure-controller { display: none; }" in app_styles
    assert 'controller.dispatchEvent(new Event("change", { bubbles: true }));' in plugin_script
    assert ".optional-group-heading" in plugin_styles
    assert "tertiary_enabled" not in app_script


def test_web_search_settings_show_only_selected_provider() -> None:
    webui = Path(app_shell.__file__).with_name("app_webui")
    script = manager_script()
    markup = (webui / "index.html").read_text(encoding="utf-8")
    styles = (webui / "app.css").read_text(encoding="utf-8")

    assert 'id="webSearchProviderSummary"' in markup
    assert 'id="webSearchProviderList"' not in markup
    assert "web-search-provider-summary" in styles
    assert "webSearchProviderSummary" in script
    assert 'Object.values(state.webSearch.providers || {}).map' not in script


def test_online_stop_action_uses_a_quiet_default_and_danger_hover() -> None:
    webui = Path(app_shell.__file__).with_name("app_webui")
    script = manager_script()
    styles = (webui / "app.css").read_text(encoding="utf-8")

    assert '"停止运行"' in script
    assert ': stopMode ? "安全停止机器人" : primaryLabel;' in script
    assert '.status-orbit[data-state="online"] .power-button:hover:not(:disabled)' in styles


def test_088_preview_lists_simplified_group_analysis_without_checkin_task() -> None:
    webui = Path(app_shell.__file__).with_name("app_webui")
    script = manager_script()
    markup = (webui / "index.html").read_text(encoding="utf-8")

    assert 'previewFeature("feature-group-analysis", "群聊分析"' in script
    assert 'fieldCount: 10, modelFieldCount: 1' in script
    assert 'simplified: true' in script
    assert 'scheduledAction: "group_analysis"' in script
    assert '配置自动日报' in script
    assert 'id="groupAnalysisSchedulePanel"' not in markup
    assert '<option value="group_analysis">群聊分析</option>' in markup
    assert 'groupAnalysisConfigFromEditor' not in script
    assert 'id="scheduledAnalysisDays"' in script
    assert 'data-task-action="runs"' in script
    assert 'preview_group_analysis_migration' in script
    assert 'groupAnalysisScheduledTask' not in script
    assert 'data-config-section="${escapeHtml(path.join("."))}"' in script
    assert 'if (editor.action === "group_analysis")' in script
    assert '确认迁移为草稿' in script
    assert 'class="feature-quick-reference"' in script
    assert 'id="featureQuickReference"' in script
    assert 'detail.guide?.commands' in script
    assert '_ui_control: "line-list"' in script
    assert '_ui_control: "time-list"' in script
    assert '手账风（示例样式）' in script
    assert '渲染、重试、并发和提示词等专业参数继续使用推荐值' in script
    assert 'name: "每日签到"' not in script
    assert 'version: "1.0.0"' in script


def test_run_application_uses_explicit_webview_api_allowlist(
    monkeypatch, tmp_path: Path
) -> None:
    exposed: list[str] = []
    create_options: dict[str, object] = {}
    handlers: dict[str, list] = {"before_show": [], "shown": [], "closing": [], "closed": []}

    class FakeHook:
        def __init__(self, name: str) -> None:
            self.name = name

        def __iadd__(self, callback):
            handlers[self.name].append(callback)
            return self

    class FakeWindow:
        def __init__(self) -> None:
            self.events = SimpleNamespace(
                before_show=FakeHook("before_show"),
                shown=FakeHook("shown"),
                closing=FakeHook("closing"),
                closed=FakeHook("closed"),
            )

        def expose(self, *functions) -> None:
            exposed.extend(item.__name__ for item in functions)

    class FakeTray:
        def __init__(self, window, title: str) -> None:
            self.window = window
            self.title = title

        def start(self) -> None:
            return None

        def handle_window_closing(self):
            return False

        def stop(self) -> None:
            return None

    class FakeWebview:
        @staticmethod
        def create_window(*_args, **kwargs):
            create_options.update(kwargs)
            return FakeWindow()

        @staticmethod
        def start(**_kwargs) -> None:
            return None

    api = app_shell.ApplicationApi.__new__(app_shell.ApplicationApi)
    api._ensure_feature_page_server = lambda: SimpleNamespace(server_port=4321)
    api._close_feature_page_server = lambda: None
    monkeypatch.setattr(app_shell, "ApplicationApi", lambda _root: api)
    monkeypatch.setattr(
        app_shell,
        "load_robot_settings",
        lambda _root: SimpleNamespace(
            profile=SimpleNamespace(display_name="测试机器人")
        ),
    )
    monkeypatch.setitem(sys.modules, "webview", FakeWebview)
    monkeypatch.setattr(app_shell, "WindowsTrayController", FakeTray)

    assert app_shell.run_application(tmp_path) == 0
    assert "js_api" not in create_options
    assert (create_options["width"], create_options["height"]) == (1520, 900)
    assert create_options["min_size"] == (1080, 680)
    assert exposed == list(app_shell.PUBLIC_API_METHODS)
    assert api._window is not None
    assert isinstance(api._tray, FakeTray)
    assert api._tray.title == "WxRebot"
    fit_calls = []
    monkeypatch.setattr(app_shell, "_fit_window_to_work_area", fit_calls.append)
    assert len(handlers["before_show"]) == 1
    handlers.pop("before_show")[0]()
    assert fit_calls == [api._window]
    assert handlers == {
        "shown": [api.confirm_update_startup, api._tray.start],
        "closing": [api._tray.handle_window_closing],
        "closed": [api._tray.stop],
    }


@pytest.mark.parametrize("work_area,size,position,minimum,expected", [
    ((0, 0, 1920, 1040), (1520, 900), (200, 70), (1080, 680), (1520, 900, 200, 70)),
    ((0, 0, 1920, 1040), (1900, 1125), (10, -23), (1350, 850), (1900, 1040, 10, 0)),
    ((-1280, 40, 1280, 680), (1520, 900), (-1400, 0), (1080, 680), (1280, 680, -1280, 40)),
    ((0, 0, 1024, 600), (1520, 900), (-248, -150), (1080, 680), (1024, 600, 0, 0)),
])
def test_default_window_fits_monitor_work_area_without_hiding_controls(
    monkeypatch, work_area, size, position, minimum, expected,
):
    left, top, width, height = work_area
    area = SimpleNamespace(Left=left, Top=top, Width=width, Height=height,
                           Right=left + width, Bottom=top + height)

    class Native:
        def __init__(self):
            self.Size = SimpleNamespace(Width=size[0], Height=size[1])
            self.Location = SimpleNamespace(X=position[0], Y=position[1])
            self.MinimumSize = SimpleNamespace(Width=minimum[0], Height=minimum[1])

        Width = property(lambda self: self.Size.Width)
        Height = property(lambda self: self.Size.Height)
        Left = property(lambda self: self.Location.X)
        Top = property(lambda self: self.Location.Y)

    native = Native()
    monkeypatch.setitem(sys.modules, "System.Drawing", SimpleNamespace(
        Size=lambda w, h: SimpleNamespace(Width=w, Height=h),
        Point=lambda x, y: SimpleNamespace(X=x, Y=y),
    ))
    monkeypatch.setitem(sys.modules, "System.Windows.Forms", SimpleNamespace(
        Screen=SimpleNamespace(FromControl=lambda control: SimpleNamespace(WorkingArea=area)),
    ))
    app_shell._fit_window_to_work_area(SimpleNamespace(native=native))
    assert (native.Width, native.Height, native.Left, native.Top) == expected
    assert native.MinimumSize.Width <= width
    assert native.MinimumSize.Height <= height


def test_update_close_bypasses_minimize_to_tray(tmp_path: Path) -> None:
    api = _api(tmp_path)
    calls: list[str] = []
    api._tray = SimpleNamespace(
        permit_programmatic_close=lambda: calls.append("permit")
    )
    api._window = SimpleNamespace(destroy=lambda: calls.append("destroy"))
    api._update_installing = True
    api._update_helper = SimpleNamespace(poll=lambda: None)

    api._close_window_for_update(api._update_helper, api._update_close_generation)

    assert calls == ["permit", "destroy"]


@pytest.mark.parametrize("code", ["13001", "13002", "13008"])
def test_failed_stop_reuses_force_stop_confirmation_before_retrying(code) -> None:
    if shutil.which("node") is None:
        pytest.skip("Node.js is unavailable")
    script = manager_script()
    action = script[script.index("  async function runPrimaryAction()"):script.index("  function runForceStop()")]
    harness = r"""
const assert = require('node:assert/strict');
const state = {status:{state:'ERROR', can_start:false, can_stop:true,
  error:{code:'13008'}}, startPreparing:false, stopPending:false};
const $ = () => ({dataset:{action:'stop'}});
let confirmations = 0;
const runForceStop = () => {confirmations++;};
const api = () => {throw new Error('a retry requires explicit force-stop confirmation');};
(async () => {
  await runPrimaryAction();
  assert.equal(confirmations, 1);
  assert.equal(state.stopPending, false);
  process.stdout.write('ok');
})().catch(error => {console.error(error); process.exitCode = 1;});
"""
    result = subprocess.run(["node"], input=action + harness.replace("13008", code), text=True, encoding="utf-8",
                            capture_output=True, check=True, timeout=10)
    assert result.stdout == "ok"
