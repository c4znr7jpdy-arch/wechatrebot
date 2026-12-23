"""Manager API authorization boundaries without launching processes or WeChat."""

import threading
from types import SimpleNamespace

import pytest

from wechatrebot_manager import app_shell
from wechatrebot_manager.events import EventStore
from wechatrebot_manager.licensing import api as licensing_api
from wechatrebot_manager.licensing.contact import create_contact
from wechatrebot_manager.licensing.contact_client import ContactClient
from wechatrebot_manager.licensing.protocol import LicenseError
from wechatrebot_manager.lifecycle import LifecycleController
from wechatrebot_manager.runtime_status import RuntimeSnapshot

from test_license_client import activate, setup
from test_lifecycle import _environment
from test_license_lifecycle import setup_controller


def make_api(client, *, account=""):
    api = app_shell.ApplicationApi.__new__(app_shell.ApplicationApi)
    api._install_root = client.root
    api._mandatory_update = False
    runtime = SimpleNamespace(wechat_identity=account, account_status_available=True)
    api._lifecycle = SimpleNamespace(licenses=client, events=EventStore(client.root),
                                     refresh=lambda: SimpleNamespace(runtime=runtime),
                                     fresh_runtime_snapshot=lambda: runtime)
    actions = []

    def queue(action, _message, _error_code="19000"):
        actions.append(action)
        return api._ok({"accepted": True})

    api._queue_robot_action = queue
    return api, runtime, actions


def test_public_api_exposes_subscription_actions_without_raw_credential_helpers():
    assert {
        "get_license_status", "prepare_license_device", "preview_activation_code",
        "redeem_activation_code", "refresh_license", "sync_license_status",
        "connect_license_wechat", "bind_license_account", "get_license_contact",
    } <= set(app_shell.PUBLIC_API_METHODS)
    assert not {"_license_client", "_check_license_start", "authorize_run"} & set(app_shell.PUBLIC_API_METHODS)
    assert "open_license_group" not in app_shell.PUBLIC_API_METHODS


def test_status_reads_actual_account_without_license_network_or_device_creation(setup):
    client, service, _, _ = setup
    api, _, actions = make_api(client, account="wxid_actual")
    result = api.get_license_status()
    assert result["ok"] and result["data"]["current_account"] == "wxid_actual"
    assert result["data"]["state"] == "unactivated"
    assert not service.calls and not actions and not client.directory.exists()


@pytest.mark.parametrize("expected", ["wxid_previous", "", None, 123])
def test_account_changed_since_confirmation_is_rejected_before_remote_binding(setup, expected):
    client, service, _, _ = setup
    activate(client)
    api, _, actions = make_api(client, account="wxid_current")
    calls = len(service.calls)
    result = api.bind_license_account(expected)
    assert not result["ok"] and result["error"]["code"] == "LIC-account_changed"
    assert len(service.calls) == calls and not actions
    assert client.snapshot()["account"] == ""


def test_unavailable_actual_wechat_identity_cannot_be_replaced_with_ui_input(setup):
    client, service, _, _ = setup
    activate(client)
    api, runtime, actions = make_api(client, account="wxid_cached")
    runtime.account_status_available = False
    calls = len(service.calls)
    result = api.bind_license_account("wxid_cached")
    assert result["error"]["code"] == "LIC-account_required"
    assert len(service.calls) == calls and not actions
    assert api.get_license_status()["data"]["current_account"] == ""


def test_binding_uses_confirmed_fresh_account_but_never_starts_automation(setup):
    client, service, _, _ = setup
    activate(client)
    api, _, actions = make_api(client, account="wxid_current")
    result = api.bind_license_account("wxid_current")
    assert result["ok"] and result["data"]["account"] == "wxid_current"
    assert service.calls[-1][1]["body"]["account"] == "wxid_current"
    assert not result["data"]["can_run"] and not actions


def test_redemption_and_renewal_leave_start_as_an_explicit_user_action(setup):
    client, service, clock, _ = setup
    api, runtime, actions = make_api(client)
    preview = api.preview_activation_code("WRB-TEST-ACTIVATION")
    result = api.redeem_activation_code("WRB-TEST-ACTIVATION", preview["data"]["preview_id"])
    assert result["ok"] and result["data"]["state"] == "active_unbound"
    assert not result["data"]["can_run"] and not actions
    assert api.connect_license_wechat()["ok"] and actions == ["connect_wechat"]
    runtime.wechat_identity = "wxid_current"
    assert api.bind_license_account("wxid_current")["ok"]
    client.authorize_run("wxid_current")
    clock.advance(3600)
    assert api.get_license_status()["data"]["state"] == "expired"
    service.renew()
    preview = api.preview_activation_code("WRB-TEST-RENEWAL")
    result = api.redeem_activation_code("WRB-TEST-RENEWAL", preview["data"]["preview_id"])
    assert result["ok"] and not result["data"]["can_run"]
    assert actions == ["connect_wechat"]
    assert api.start_robot()["ok"] and actions == ["connect_wechat", "start"]


def test_missing_service_configuration_cannot_connect_wechat(setup):
    client, service, _, _ = setup
    config = client.root / "config/licensing.json"
    config.write_text('{"schema_version":1,"enabled":true}', encoding="utf-8")
    api, _, actions = make_api(client)
    result = api.connect_license_wechat()
    assert not result["ok"] and result["error"]["code"] == "LIC-configuration_pending"
    assert not service.calls and not actions and not client.directory.exists()


@pytest.mark.parametrize("stage", ["unactivated", "unbound", "other_account", "expired"])
def test_calling_start_api_directly_cannot_bypass_authorization(setup, stage):
    client, _, clock, _ = setup
    if stage != "unactivated":
        activate(client)
    if stage in {"other_account", "expired"}:
        client.bind("wxid_bound")
    if stage == "expired":
        clock.advance(3600)
    api, _, actions = make_api(client, account="wxid_actual" if stage == "other_account" else "wxid_bound")
    result = api.start_robot()
    assert not result["ok"] and result["error"]["code"].startswith("LIC-")
    assert not actions


def test_calling_lifecycle_start_directly_still_requires_signed_authorization(setup):
    client, service, _, _ = setup
    controller = LifecycleController(
        client.root, license_client=client,
        environment_checker=lambda _: _environment(client.root),
        environment_saver=lambda *_: None, preflight=lambda _: (), process_probe=lambda: (),
        snapshotter=lambda: RuntimeSnapshot(False, True, "wxid_current", account_status_available=True),
        supervisor_factory=lambda *_: pytest.fail("must not construct a process supervisor"),
    )
    with pytest.raises(LicenseError):
        controller.start()
    assert not service.calls


def test_bound_license_can_queue_start_to_reconnect_without_a_current_account(setup):
    client, service, _, _ = setup
    activate(client)
    client.bind("wxid_bound")
    api, _, actions = make_api(client)
    calls = len(service.calls)

    assert api.start_robot()["ok"]
    assert actions == ["start"]
    assert not client.snapshot()["can_run"]
    assert len(service.calls) == calls


def test_environment_check_keeps_waiting_start_cancellable_until_login(tmp_path):
    controller, license, world, holders = setup_controller(tmp_path)
    license.bound = "wxid_a"
    assert controller.start().start_pending
    api, _, actions = make_api(SimpleNamespace(root=tmp_path))
    api._lifecycle = controller

    response = api.check_environment()

    assert response["ok"]
    status = response["data"]
    assert status["state"] == "WAITING_WECHAT"
    assert status["title"] == "等待登录微信"
    assert "自动继续，无需再次点击" in status["message"]
    assert status["start_pending"] and status["can_stop"]
    assert not status["busy"] and not status["can_start"] and not status["online"]
    assert not actions and not license.grants and not world["core"]
    assert holders[0].started == ["new-hook-bridge"]
    assert not controller.request_stop().start_pending


@pytest.mark.parametrize("stage", ["unactivated", "unbound", "expired"])
def test_missing_current_account_cannot_queue_unauthorized_reconnect(setup, stage):
    client, _, clock, _ = setup
    if stage != "unactivated":
        activate(client)
    if stage == "expired":
        client.bind("wxid_bound")
        clock.advance(3600)
    api, _, actions = make_api(client)

    assert not api.start_robot()["ok"]
    assert not actions and not client.snapshot()["can_run"]


def test_contact_api_reads_anonymous_data_without_license_or_runtime_side_effects(setup, monkeypatch):
    client, service, clock, _ = setup
    api, _, actions = make_api(client)
    record = create_contact(b"\x89PNG\r\n\x1a\nqr", "WXRebot", clock.server + 3600)
    calls = []

    def fetch(url):
        calls.append(url)
        return {"ok": True, "data": record, "server_time": clock.server}

    api._license_contacts = ContactClient(client.root, clock=clock, transport=fetch)
    monkeypatch.setattr(api, "_license_client", lambda: pytest.fail("contact must not use licensing identity"))
    monkeypatch.setattr(api._lifecycle, "refresh", lambda: pytest.fail("contact must not probe WeChat"))
    monkeypatch.setattr(api._lifecycle, "fresh_runtime_snapshot", lambda: pytest.fail("contact must not probe WeChat"))
    configuration = (client.root / "config/licensing.json").read_bytes()
    result = api.get_license_contact()
    assert result["ok"] and result["data"]["source"] == "remote"
    assert result["data"]["group_name"] == "WXRebot"
    assert api.get_license_contact()["data"] == result["data"] and len(calls) == 1
    assert api.get_license_contact(True)["ok"] and len(calls) == 2
    assert not service.calls and not actions and not client.directory.exists()
    assert (client.root / "config/licensing.json").read_bytes() == configuration


def test_contact_api_lazily_reuses_one_client_and_validates_force(setup, monkeypatch):
    client, _, clock, _ = setup
    api, _, _ = make_api(client)
    constructed = []

    def factory(root):
        constructed.append(root)
        return ContactClient(root, clock=clock, transport=lambda _: {
            "ok": True, "data": None, "server_time": clock.server,
        })

    monkeypatch.setattr(licensing_api, "ContactClient", factory)
    assert api.get_license_contact()["data"]["state"] == "unavailable"
    assert api.get_license_contact(True)["data"]["state"] == "unavailable"
    assert constructed == [client.root]
    assert api.get_license_contact("true")["error"]["code"] == "LIC-invalid_data"
    assert not client.directory.exists()


def test_backend_io_error_does_not_expose_private_data(setup, monkeypatch):
    client, _, _, _ = setup
    api, _, _ = make_api(client)

    def unavailable(_):
        raise OSError("private-client-key-location")

    monkeypatch.setattr(client, "preview", unavailable)
    result = api.preview_activation_code("WRB-TEST-ACTIVATION")
    assert result["error"]["code"] == "LIC-operation_failed"
    assert "private-client" not in result["error"]["message"]


@pytest.mark.parametrize("method", ["start_robot", "connect_license_wechat"])
@pytest.mark.parametrize("unavailable", [False, True])
def test_license_start_and_connect_preserve_pending_task_migration_gate(setup, monkeypatch, method, unavailable):
    client, _, _, _ = setup
    activate(client)
    client.bind("wxid_current")
    api, _, _ = make_api(client, account="wxid_current")
    del api._queue_robot_action
    api._action_lock = threading.Lock()
    def pending(root):
        assert root == client.root and api._action_lock.locked()
        if unavailable:
            raise OSError("private migration path")
        return True
    monkeypatch.setattr(app_shell, "has_pending_migrations", pending)
    monkeypatch.setattr(app_shell.threading, "Thread", lambda **_kwargs: pytest.fail("must not start a service worker"))
    result = getattr(api, method)()
    assert result["ok"] and result["data"]["accepted"] is False
    assert "迁移" in result["message"] and "private" not in result["message"]
    assert not api._action_lock.locked()
    assert not client.snapshot("wxid_current")["can_run"]


def test_sync_license_status_auto_verifies_reboot_and_offline_expiry_without_error_spam(setup):
    client, service, clock, _ = setup
    service.plan = "year"
    service.valid_until = clock.server + 365 * 86400
    api, _, actions = make_api(client, account="wxid_current")
    recorded = []
    api._record_error = lambda *args, **kwargs: (recorded.append((args, kwargs)) or ("evt-1", True))

    # Unactivated installs never call the network or create device state.
    unactivated = api.sync_license_status(True)
    assert unactivated["ok"] and unactivated["data"]["state"] == "unactivated"
    assert not service.calls and not client.directory.exists()

    activate(client)
    client.bind("wxid_current")
    calls = len(service.calls)

    # Already valid subscriptions do not make redundant network calls.
    steady = api.sync_license_status(True)
    assert steady["ok"] and steady["data"]["authorized"]
    assert len(service.calls) == calls

    # After a Windows reboot (boot_id + monotonic reset), offline auto-sync stays quiet.
    clock.advance(10)
    clock.boot = "b" * 32
    clock.mono = 10
    service.offline = True
    offline = api.sync_license_status(True)
    assert offline["ok"] and offline["data"]["state"] == "clock_error"
    assert offline["data"]["last_error"] == "service_unavailable"
    assert not recorded and len(service.calls) == calls + 1

    # Background sync (force=False) obeys exponential backoff while offline.
    throttled = api.sync_license_status(False)
    assert throttled["ok"] and throttled["data"]["state"] == "clock_error"
    assert len(service.calls) == calls + 1

    # Once online, startup/recovery sync (force=True) recovers immediately without auto-starting.
    service.offline = False
    recovered = api.sync_license_status(True)
    assert recovered["ok"] and recovered["data"]["authorized"]
    assert recovered["data"]["state"] == "paused" and not recovered["data"]["can_run"]
    assert not actions and not recorded and len(service.calls) == calls + 2

    # 24-hour offline lease expiry while stopped also recovers silently.
    clock.advance(86400 + 10)
    assert client.snapshot("wxid_current")["state"] == "offline_expired"
    renewed = api.sync_license_status(False)
    assert renewed["ok"] and renewed["data"]["authorized"] and not renewed["data"]["can_run"]

    # Non-boolean force is rejected cleanly.
    assert api.sync_license_status("true")["error"]["code"] == "LIC-invalid_data"


def test_start_robot_and_connect_auto_verify_after_reboot_before_blocking(setup):
    client, service, clock, _ = setup
    service.plan = "year"
    service.valid_until = clock.server + 365 * 86400
    activate(client)
    client.bind("wxid_current")
    api, _, actions = make_api(client, account="wxid_current")
    api._record_error = lambda *args, **kwargs: ("evt-1", True)

    clock.advance(10)
    clock.boot = "b" * 32
    clock.mono = 10
    service.offline = True
    blocked = api.start_robot()
    assert not blocked["ok"] and blocked["error"]["code"] == "LIC-clock_error"
    assert not actions

    service.offline = False
    started = api.start_robot()
    assert started["ok"] and actions == ["start"]
    assert client.snapshot("wxid_current")["authorized"]

    clock.advance(10)
    clock.boot = "c" * 32
    clock.mono = 10
    connected = api.connect_license_wechat()
    assert connected["ok"] and actions == ["start", "connect_wechat"]


def test_open_subscription_shop_uses_fixed_shop_url(monkeypatch):
    from wechatrebot_manager import app_shell

    opened = []
    monkeypatch.setattr(app_shell.webbrowser, "open", lambda url: (opened.append(url), True)[1])
    api = app_shell.ApplicationApi.__new__(app_shell.ApplicationApi)
    assert "open_subscription_shop" in app_shell.PUBLIC_API_METHODS
    result = api.open_subscription_shop()
    assert result == {"ok": True, "data": {"opened": True, "url": "https://wzyp.cn/shop/3TTR9XK4"}, "message": ""}
    assert opened == ["https://wzyp.cn/shop/3TTR9XK4"]
