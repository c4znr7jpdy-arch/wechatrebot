"""Unexpected exits retain process facts before the supervisor clears them."""

from dataclasses import replace
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from wechatrebot_manager.activity_service import ActivityService
from wechatrebot_manager.customer_maintenance import CustomerMaintenanceService
from wechatrebot_manager.events import EventStore
from wechatrebot_manager.launcher import AdoptedProcess, ProcessIdentity
from wechatrebot_manager.lifecycle import LifecycleController, LifecycleState
from wechatrebot_manager.runtime_status import RuntimeSnapshot

from test_lifecycle import _environment
from test_license_lifecycle import setup_controller


def service(name, code):
    process = SimpleNamespace(code=code, argv=["token=private-argument"])
    process.poll = lambda: process.code
    label = "微信连接" if name == "new-hook-bridge" else "回复引擎"
    return SimpleNamespace(spec=SimpleNamespace(name=name, label=label, environment={"TOKEN": "private-env"}), process=process)


def controller_with_services(tmp_path, services, *, stop_fails=False):
    def stop(**kwargs):
        if stop_fails:
            raise OSError("cannot stop live service")
        for item in tuple(supervisor.running):
            item.process.code = -15
        supervisor.running.clear()

    supervisor = SimpleNamespace(running=list(services), stop=stop)
    controller = LifecycleController(
        tmp_path, environment_checker=lambda _: _environment(tmp_path),
        snapshotter=lambda: RuntimeSnapshot(False, False, ""),
        supervisor_factory=lambda _: supervisor,
        license_client=SimpleNamespace(snapshot=lambda _: {"enabled": False}),
    )
    controller._supervisor = supervisor
    return controller, supervisor


@pytest.mark.parametrize("exit_code", [0, 1, -9, 0xC0000005])
def test_bridge_exit_records_original_code_before_cleanup(tmp_path, exit_code):
    bridge = service("new-hook-bridge", exit_code)
    survivor = service("astrbot", None)
    controller, supervisor = controller_with_services(tmp_path, [bridge, survivor])

    failed = controller.refresh()

    assert failed.error.code == "13002" and failed.state == LifecycleState.ERROR
    assert not supervisor.running and survivor.process.code == -15
    controller.refresh()
    errors = [record for record in controller.events.recent() if record.get("event") == "APP_ERROR"]
    assert len(errors) == 1
    assert errors[0]["message"] == "托管服务意外退出。"
    assert errors[0]["details"] == {
        "operation": "runtime_supervision",
        "technical": {"exited_services": [{"service": "微信连接", "exit_code": exit_code}]},
    }
    report = next(item["report"] for item in ActivityService(tmp_path).recent() if item["id"] == errors[0]["event_id"])
    assert '"exit_code": ' + str(exit_code) in report
    assert "runtime_supervision" in report
    assert "private-argument" not in report and "private-env" not in report


def test_simultaneous_exits_record_each_service_once(tmp_path):
    controller, _ = controller_with_services(tmp_path, [service("astrbot", 2), service("new-hook-bridge", 3)])
    controller.refresh()
    error = next(record for record in controller.events.recent() if record.get("code") == "13002")
    assert error["details"]["technical"]["exited_services"] == [
        {"service": "回复引擎", "exit_code": 2}, {"service": "微信连接", "exit_code": 3},
    ]


def test_failed_cleanup_keeps_stop_error_and_process_ownership(tmp_path, monkeypatch):
    controller, supervisor = controller_with_services(
        tmp_path, [service("new-hook-bridge", 1), service("astrbot", None)], stop_fails=True,
    )
    failed = controller.refresh()
    assert failed.error.code == "13008" and failed.can_stop and not failed.can_start
    assert controller._supervisor is supervisor and len(supervisor.running) == 2
    assert not any(record.get("code") == "13002" for record in controller.events.recent())
    controller.refresh()
    first, = controller.events.runtime_outcomes()
    assert first["event"] == "exit_observed"
    assert first["service"] == "new-hook-bridge" and first["exit_code"] == 1

    from wechatrebot_manager import events

    recorded = events.log_timestamp(first["time"])
    monkeypatch.setattr(events.time, "time", lambda: recorded + 3 * 24 * 60 * 60)
    assert EventStore(tmp_path).recent() == ()
    export = CustomerMaintenanceService(tmp_path).export_diagnostics(include_activity=True)
    report = json.loads(Path(export["path"]).read_text(encoding="utf-8"))
    assert report["runtime_outcomes"] == [first]
    assert "private-argument" not in json.dumps(first) and "private-env" not in json.dumps(first)


def test_licensed_core_exit_preserves_bridge_and_exit_evidence(tmp_path):
    controller, license, world, holders = setup_controller(tmp_path)
    controller.connect_wechat()
    world["account"] = license.bound = "wxid_private_account"
    controller.start()
    core = next(item for item in holders[0].running if item.spec.name == "astrbot")
    core.process.code = 7
    failed = controller.refresh()
    assert failed.error.code == "13004" and failed.can_start and world["bridge"]
    error = next(record for record in controller.events.recent() if record.get("code") == "13004")
    assert error["details"]["technical"]["exited_services"] == [{"service": "回复引擎", "exit_code": 7}]
    assert "wxid_private_account" not in json.dumps(error)
    outcome, = controller.events.runtime_outcomes()
    assert outcome["exit_code"] == 7 and outcome["authorization"] == "running"
    assert "wxid_private_account" not in json.dumps(outcome)


@pytest.mark.parametrize("exit_code,event", [(0, "exit_observed"), (None, "authorization_stop_requested")])
def test_licensed_core_retains_evidence_when_authorization_expires(tmp_path, exit_code, event):
    controller, license, world, holders = setup_controller(tmp_path)
    controller.connect_wechat()
    world["account"] = license.bound = "wxid_a"
    controller.start()
    core = next(item for item in holders[0].running if item.spec.name == "astrbot")
    core.process.code = exit_code
    license.valid = False

    assert controller.refresh().state == LifecycleState.LICENSE_PAUSED
    controller.refresh()
    outcome, = controller.events.runtime_outcomes()
    assert outcome["event"] == event and outcome["authorization"] == "expired"
    assert outcome["exit_code"] == exit_code and outcome["service"] == "astrbot"
    assert world["bridge"] and not world["core"]


@pytest.mark.parametrize("authorization", ["expired", "paused", "account_status_unavailable"])
def test_core_exit_uses_effective_grant_when_account_probe_is_unavailable(
    tmp_path, monkeypatch, authorization,
):
    controller, license, world, holders = setup_controller(tmp_path)
    controller.connect_wechat()
    world["account"] = license.bound = "wxid_a"
    controller.start()
    core = next(item for item in holders[0].running if item.spec.name == "astrbot")
    core.process.code = 0
    live = controller.fresh_runtime_snapshot()
    monkeypatch.setattr(controller, "_snapshotter", lambda: replace(
        live, wechat_identity="", account_status_available=False,
    ))
    snapshot = license.snapshot

    def snapshot_at_exit(account):
        status = snapshot(account)
        if account and authorization != "account_status_unavailable":
            status.update(can_run=False, state=authorization)
        return status

    monkeypatch.setattr(license, "snapshot", snapshot_at_exit)
    controller.refresh()

    outcome, = controller.events.runtime_outcomes()
    assert outcome["event"] == "exit_observed" and outcome["exit_code"] == 0
    assert outcome["authorization"] == authorization


def test_explicit_stop_does_not_record_an_exit(tmp_path):
    controller, license, world, _ = setup_controller(tmp_path)
    controller.connect_wechat()
    world["account"] = license.bound = "wxid_a"
    controller.start()
    controller.request_stop()
    controller.refresh()

    assert controller.events.runtime_outcomes() == ()


def test_adopted_exit_records_unknown_status(tmp_path):
    bridge = service("new-hook-bridge", None)
    bridge.process = AdoptedProcess(1, ProcessIdentity("python.exe", 100), lambda _: None)
    controller, _ = controller_with_services(tmp_path, [bridge], stop_fails=True)
    controller.refresh()

    outcome, = controller.events.runtime_outcomes()
    assert outcome["event"] == "process_no_longer_owned"
    assert outcome["exit_code"] is None


def test_live_services_do_not_emit_exit_errors(tmp_path):
    controller, supervisor = controller_with_services(tmp_path, [service("new-hook-bridge", None)])
    controller.refresh()
    assert controller._supervisor is supervisor and supervisor.running
    assert not any(record.get("event") == "APP_ERROR" for record in controller.events.recent())


@pytest.mark.parametrize("failure_state", [
    "cache_error", "storage_error", "device_error", "authorization_unavailable", "unactivated",
])
def test_licensed_authorization_stop_retains_specific_failure_state(tmp_path, monkeypatch, failure_state):
    controller, license, world, _ = setup_controller(tmp_path)
    controller.connect_wechat()
    world["account"] = license.bound = "wxid_a"
    controller.start()

    monkeypatch.setattr(license, "snapshot", lambda _account="": {
        "enabled": True,
        "authorized": False,
        "can_connect": False,
        "can_run": False,
        "state": failure_state,
        "message": "授权状态异常",
        "account": "",
    })
    if failure_state == "unactivated":
        stopped = controller.refresh()
        assert stopped.state == LifecycleState.LICENSE_PAUSED and not world["core"]
    else:
        for _ in range(4):
            pending = controller.refresh()
            assert pending.state == LifecycleState.VERIFYING_CONNECTION
            assert not pending.online and world["core"]
            assert controller.events.runtime_outcomes() == ()
        stopped = controller.refresh()
        assert stopped.state == LifecycleState.LICENSE_PAUSED and not world["core"]

    outcome, = controller.events.runtime_outcomes()
    assert outcome["event"] == "authorization_stop_requested"
    assert outcome["service"] == "astrbot"
    assert outcome["authorization"] == failure_state
    assert outcome["exit_code"] is None


def test_transient_authorization_failure_recovers_without_stopping_core(tmp_path, monkeypatch):
    controller, license, world, holders = setup_controller(tmp_path)
    controller.connect_wechat()
    world["account"] = license.bound = "wxid_a"
    controller.start()
    original_snapshot = license.snapshot
    transient = True

    def flaky_snapshot(account=""):
        if transient:
            return {
                "enabled": True, "authorized": False, "can_connect": False, "can_run": False,
                "state": "cache_error", "message": "本地授权记录无法验证", "account": "",
            }
        return original_snapshot(account)

    monkeypatch.setattr(license, "snapshot", flaky_snapshot)
    for _ in range(4):
        view = controller.refresh()
        assert view.state == LifecycleState.VERIFYING_CONNECTION
        assert not view.online and world["core"] and not holders[0].stopped
    transient = False
    recovered = controller.refresh()
    assert recovered.state == LifecycleState.RUNNING and recovered.online
    assert license.granted and not holders[0].stopped
    assert controller.events.runtime_outcomes() == ()

    # A subsequent definitive denial still stops immediately on first observation.
    monkeypatch.setattr(license, "snapshot", flaky_snapshot)
    transient = True
    assert controller.refresh().state == LifecycleState.VERIFYING_CONNECTION
    transient = False
    license.valid = False
    expired = controller.refresh()
    assert expired.state == LifecycleState.LICENSE_PAUSED and not world["core"]
    outcome, = controller.events.runtime_outcomes()
    assert outcome["authorization"] == "expired"
