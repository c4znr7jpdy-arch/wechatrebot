import asyncio
import importlib
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import threading
import time
from types import SimpleNamespace

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
import pytest

from wechatrebot_manager.licensing.protocol import LicenseError, public_key
from wechatrebot_manager.licensing.runtime_guard import RuntimeGuard, guard_provider_class, resolve_install_root

from test_license_client import activate, setup as license_setup

module = importlib.import_module("wechatrebot_manager.licensing.runtime_guard")


def test_delayed_bridge_health_reads_current_account_without_caching(monkeypatch, tmp_path):
    payload = {
        "service_ready": True, "status_available": True, "hook_ready": True,
        "wechat_logged_in": True, "wechat_identity": "wxid_current",
    }
    requests = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            requests.append(self.path)
            # A healthy bridge can reply outside the old 0.5s deadline.
            time.sleep(.65)
            raw = json.dumps(payload).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def log_message(self, *_args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    monkeypatch.setattr(module, "load_runtime_ports",
                        lambda _root: SimpleNamespace(bridge_callback=server.server_port))
    try:
        assert module.probe_account(tmp_path) == "wxid_current"
        # A cached identity must never turn an authoritative logout into access.
        payload.update(wechat_logged_in=False, wechat_identity="")
        assert module.probe_account(tmp_path) == ""
        assert requests == ["/api/health", "/api/health"]
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


@pytest.mark.parametrize("payload", [
    {"service_ready": True, "status_available": False},
    {"service_ready": True, "status_available": True, "hook_ready": False},
    {"service_ready": True, "status_available": True, "hook_ready": True,
     "wechat_logged_in": True, "wechat_identity": ""},
])
def test_inconclusive_bridge_health_is_distinct_from_logout(monkeypatch, payload):
    class Response:
        status, length = 200, 0

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            pass

        def read(self, _size):
            return json.dumps(payload).encode()

    monkeypatch.setattr(module, "HTTPConnection", lambda *_args, **_kwargs: SimpleNamespace(
        request=lambda *_: None, getresponse=Response, close=lambda: None,
    ))
    with pytest.raises(LicenseError) as error:
        module.probe_account()
    assert error.value.code == "account_status_unavailable"


def test_bridge_health_transport_failure_is_inconclusive(monkeypatch):
    def unavailable(*_args, **_kwargs):
        raise TimeoutError()

    monkeypatch.setattr(module, "HTTPConnection", unavailable)
    with pytest.raises(LicenseError) as error:
        module.probe_account()
    assert error.value.code == "account_status_unavailable"


class FakeClient:
    def __init__(self):
        self.state = {"enabled": True, "can_run": True, "state": "running", "message": "authorized",
                      "run_id": "a" * 32, "run_granted_at": 100, "account": "wxid_actual"}
        self.accounts = []
        self.on_refresh = lambda: None

    def snapshot(self, account=""):
        self.accounts.append(account)
        return {**self.state, "can_run": self.state["can_run"] and account == self.state["account"]}

    def refresh_if_due(self):
        self.on_refresh()
        return {**self.state, "can_run": True}


@pytest.fixture
def runtime(tmp_path, monkeypatch):
    config = tmp_path / "config/licensing.json"
    config.parent.mkdir()
    config.write_text(json.dumps({
        "schema_version": 1, "enabled": True, "service_url": "https://license.example.invalid",
        "public_keys": {"test": public_key(Ed25519PrivateKey.generate())},
    }), encoding="utf-8")
    client = FakeClient()
    identity = {"account": "wxid_actual"}
    guard = RuntimeGuard(tmp_path, client=client, account_source=lambda: identity["account"])
    monkeypatch.setattr(module, "_guard", guard)
    try:
        yield SimpleNamespace(guard=guard, client=client, identity=identity, root=tmp_path)
    finally:
        guard.stop_refresh()


def test_installed_module_path_takes_priority_over_environment(tmp_path):
    module_file = tmp_path / "installed/runtime/python/Lib/site-packages/wechatrebot_manager/licensing/runtime_guard.py"
    assert resolve_install_root(module_file, {"WECHATREBOT_INSTALL_ROOT": str(tmp_path / "wrong")}) == tmp_path / "installed"
    source_file = tmp_path / "source/src/wechatrebot_manager/licensing/runtime_guard.py"
    assert resolve_install_root(source_file, {"WECHATREBOT_INSTALL_ROOT": str(tmp_path / "dev")}) == tmp_path / "dev"
    assert resolve_install_root(source_file, {}) is None
    application = tmp_path / "installed/app/engine/python/wechatrebot_manager/licensing/runtime_guard.py"
    assert resolve_install_root(application, {"WECHATREBOT_INSTALL_ROOT": str(tmp_path / "wrong")}) == tmp_path / "installed"


def test_unconfigured_legacy_mode_never_queries_wechat_or_starts_refresh(tmp_path):
    def unexpected():
        pytest.fail("Legacy mode must not request runtime identity")
    guard = RuntimeGuard(tmp_path, account_source=unexpected)
    assert not guard.require()["enabled"]
    guard.start_refresh()
    assert guard._refresh_thread is None


def test_runtime_requires_explicit_run_permission_and_actual_account(runtime):
    assert runtime.guard.require()["can_run"]
    runtime.client.state["can_run"] = False
    with pytest.raises(LicenseError):
        runtime.guard.require()
    runtime.client.state["can_run"] = True
    runtime.identity["account"] = "wxid_other"
    with pytest.raises(LicenseError):
        runtime.guard.require()
    runtime.identity["account"] = ""
    with pytest.raises(LicenseError):
        runtime.guard.require()


def test_refresh_rechecks_actual_identity_instead_of_trusting_response(runtime):
    runtime.client.on_refresh = lambda: runtime.identity.update(account="wxid_switched")
    assert not runtime.guard.refresh_once()["can_run"]
    assert runtime.client.accounts[-1] == "wxid_switched"


@pytest.mark.parametrize("changes,actual_account,reason", [
    ({"can_run": False, "state": "paused"}, "wxid_actual", "paused"),
    ({"can_run": False, "state": "expired"}, "wxid_actual", "expired"),
    ({"can_run": False, "state": "revoked"}, "wxid_actual", "revoked"),
    ({"run_id": "b" * 32}, "wxid_actual", "run_session_changed"),
    ({"state": "account_mismatch"}, "wxid_other", "account_mismatch"),
    ({}, "", "account_mismatch"),
])
@pytest.mark.parametrize("requested_account", ["", "wxid_old"])
def test_old_core_stays_blocked_after_subscription_restored(
    runtime, monkeypatch, caplog, changes, actual_account, reason, requested_account,
):
    monkeypatch.setattr(runtime.guard, "start_refresh", lambda: None)
    runtime.guard.claim_core_session()
    runtime.client.state.update(changes)
    runtime.identity["account"] = actual_account
    with pytest.raises(LicenseError):
        runtime.guard.require_core(requested_account)
    assert runtime.guard._core_blocked
    runtime.client.state.update(can_run=True, state="running", run_id="a" * 32)
    runtime.identity["account"] = "wxid_actual"
    assert runtime.guard.require()["can_run"]
    with pytest.raises(LicenseError):
        runtime.guard.require_core()
    calls = []

    class Lifecycle:
        async def stop(self):
            calls.append("stop")

    asyncio.run(module.watch_core(Lifecycle(), interval=0.001))
    assert calls == ["stop"]
    assert f"reason={reason}" in caplog.text
    assert "wxid_" not in caplog.text
    assert "a" * 32 not in caplog.text and "b" * 32 not in caplog.text


def test_concurrent_core_denials_preserve_first_recorded_stop_reason(runtime, monkeypatch):
    monkeypatch.setattr(runtime.guard, "start_refresh", lambda: None)
    runtime.guard.claim_core_session()
    current = runtime.guard.status()
    entered, release = threading.Event(), threading.Event()
    original_require = runtime.guard._require_run
    failures, unexpected = [], []

    def status():
        reason = "expired" if threading.current_thread().name == "delayed-denial" else "revoked"
        return {**current, "can_run": False, "state": reason, "run_id": ""}

    def validate(state, *, session):
        if state["state"] == "expired":
            entered.set()
            assert release.wait(2), "Concurrent denial did not release the first validation"
        original_require(state, session=session)

    def check():
        try:
            runtime.guard.require_core()
        except LicenseError as exc:
            failures.append(exc.code)
        except BaseException as exc:
            unexpected.append(exc)

    monkeypatch.setattr(runtime.guard, "status", status)
    monkeypatch.setattr(runtime.guard, "_require_run", validate)
    delayed = threading.Thread(target=check, name="delayed-denial")
    immediate = threading.Thread(target=check, name="first-recorded-denial")
    delayed.start()
    try:
        assert entered.wait(2), "First core check did not enter validation"
        immediate.start()
        immediate.join(2)
        assert not immediate.is_alive()
        assert runtime.guard._core_stop_reason == "revoked"
    finally:
        release.set()
        delayed.join(2)
        if immediate.ident is not None:
            immediate.join(2)
    assert not delayed.is_alive() and not immediate.is_alive()
    assert not unexpected and failures == ["automation_paused", "automation_paused"]
    assert runtime.guard._core_blocked and runtime.guard._core_stop_reason == "revoked"


def test_unconfirmed_account_blocks_work_and_recovers_same_core_session(runtime, monkeypatch):
    monkeypatch.setattr(runtime.guard, "start_refresh", lambda: None)
    runtime.guard.claim_core_session()
    source = runtime.guard.account_source

    def unavailable():
        raise LicenseError("account_status_unavailable", "重新确认连接")

    runtime.guard.account_source = unavailable
    writes = []

    class Provider:
        async def text_chat(self):
            writes.append("model_call")
            return "answer"

    guard_provider_class(Provider)
    for action in (runtime.guard.require_core,
                   lambda: runtime.guard.require_hook("/api/send_text_msg"),
                   lambda: asyncio.run(Provider().text_chat())):
        with pytest.raises(LicenseError) as error:
            action()
        assert error.value.code == "account_status_unavailable"
    assert not writes and not runtime.guard._core_blocked
    assert not runtime.guard.allow_event({"post_type": "message", "self_id": "wxid_actual"})

    runtime.guard.account_source = source
    assert runtime.guard.require_core()["run_id"] == "a" * 32
    assert asyncio.run(Provider().text_chat()) == "answer"
    assert writes == ["model_call"]


@pytest.mark.parametrize("changes", [
    {"can_run": False, "state": "paused"},
    {"can_run": False, "state": "expired"},
    {"can_run": False, "state": "revoked"},
    {"run_id": "b" * 32},
])
def test_unconfirmed_account_cannot_hide_invalid_or_replaced_run(runtime, monkeypatch, changes):
    monkeypatch.setattr(runtime.guard, "start_refresh", lambda: None)
    runtime.guard.claim_core_session()
    source = runtime.guard.account_source

    def unavailable():
        raise LicenseError("account_status_unavailable", "重新确认连接")

    runtime.guard.account_source = unavailable
    runtime.client.state.update(changes)
    with pytest.raises(LicenseError) as error:
        runtime.guard.require_core()
    assert error.value.code == "automation_paused" and runtime.guard._core_blocked
    runtime.guard.account_source = source
    runtime.client.state.update(can_run=True, state="running", run_id="a" * 32)
    with pytest.raises(LicenseError):
        runtime.guard.require_core()


def test_signed_run_grant_survives_unconfirmed_account_without_allowing_sends(license_setup, monkeypatch):
    client, _, _, _ = license_setup
    activate(client)
    client.bind("wxid_actual")
    grant = client.authorize_run("wxid_actual")
    guard = RuntimeGuard(client.root, client=client, account_source=lambda: "wxid_actual")
    monkeypatch.setattr(guard, "start_refresh", lambda: None)
    guard.claim_core_session()

    def unavailable():
        raise LicenseError("account_status_unavailable", "重新确认连接")

    guard.account_source = unavailable
    for action in (guard.require_core, lambda: guard.require_hook("/api/send_text_msg")):
        with pytest.raises(LicenseError) as error:
            action()
        assert error.value.code == "account_status_unavailable"
    assert not guard._core_blocked
    assert client.snapshot("wxid_actual")["run_id"] == grant["run_id"]
    guard.account_source = lambda: "wxid_actual"
    assert guard.require_core()["run_id"] == grant["run_id"]


def test_signed_core_rejects_old_account_event_without_stopping_current_account(license_setup, monkeypatch):
    client, _, _, _ = license_setup
    activate(client)
    client.bind("wxid_actual")
    grant = client.authorize_run("wxid_actual")
    guard = RuntimeGuard(client.root, client=client, account_source=lambda: "wxid_actual")
    monkeypatch.setattr(guard, "start_refresh", lambda: None)
    monkeypatch.setattr(module, "_guard", guard)
    guard.claim_core_session()
    calls = []

    class Provider:
        async def text_chat(self):
            calls.append("model_call")
            return "answer"

    guard_provider_class(Provider)

    async def process(account):
        guard.require_core(account)
        return await Provider().text_chat()

    with pytest.raises(LicenseError):
        asyncio.run(process("wxid_old"))
    assert calls == []
    assert not guard._core_blocked
    assert guard.require_core()["run_id"] == grant["run_id"]
    assert guard.require_core("wxid_actual")["run_id"] == grant["run_id"]
    assert client.snapshot("wxid_actual")["run_id"] == grant["run_id"]
    assert asyncio.run(process("wxid_actual")) == "answer"
    assert calls == ["model_call"]


def test_signed_grant_expiry_stops_core_even_while_account_remains_unconfirmed(license_setup, monkeypatch):
    client, _, clock, _ = license_setup
    activate(client)
    client.bind("wxid_actual")
    client.authorize_run("wxid_actual")
    guard = RuntimeGuard(client.root, client=client, account_source=lambda: "wxid_actual")
    monkeypatch.setattr(guard, "start_refresh", lambda: None)
    monkeypatch.setattr(module, "_guard", guard)
    guard.claim_core_session()
    probes, calls = [], []

    def unavailable():
        probes.append(True)
        if len(probes) == 2:
            clock.advance(3600)
        raise LicenseError("account_status_unavailable", "重新确认连接")

    guard.account_source = unavailable

    class Lifecycle:
        async def stop(self):
            calls.append("graceful_stop")

    async def check():
        async with asyncio.timeout(2):
            await module.watch_core(Lifecycle(), interval=0.001)

    asyncio.run(check())
    assert len(probes) == 2 and calls == ["graceful_stop"]
    assert guard._core_blocked and client.snapshot("wxid_actual")["state"] == "expired"


def test_queued_events_are_bound_to_run_session_and_pre_resume_events_are_dropped(runtime):
    event = {"post_type": "message", "self_id": "wxid_actual", "time": 101, "message": "hello"}
    queued = runtime.guard.queue_event(event)
    assert queued["_wechatrebot_license_run_id"] == "a" * 32
    assert runtime.guard.allow_event(queued, queued=True)
    runtime.client.state.update(run_id="b" * 32, run_granted_at=102)
    assert not runtime.guard.allow_event(queued, queued=True)
    assert runtime.guard.queue_event(event) is None
    runtime.client.state["can_run"] = False
    assert runtime.guard.queue_event({**event, "time": 103}) is None
    assert runtime.guard.allow_event({"post_type": "meta_event"}, queued=True)


@pytest.mark.parametrize("path", ["/api/send_text_msg", "/api/send_app_msg", "/api/send_xml", "/api/revoke_any", "/api/cdn_c2c_video_upload", "/api/unknown_future_write"])
def test_final_hook_requests_block_all_unapproved_writes(runtime, path):
    runtime.client.state["can_run"] = False
    with pytest.raises(LicenseError):
        runtime.guard.require_hook(path)


@pytest.mark.parametrize("path", ["/api/get_profile_cache", "/api/get_contact", "/api/get_room_members", "/api/download_file", "/api/get_cgi_offset"])
def test_data_and_identity_reads_remain_available_after_expiry(runtime, path):
    runtime.client.state["can_run"] = False
    runtime.guard.require_hook(path)


def test_unactivated_identity_connection_allows_login_reads_but_blocks_business(runtime):
    runtime.client.state.update(can_run=False, state="unactivated", run_id="", account="")
    runtime.identity["account"] = ""
    calls = []

    class Actions:
        @module.guard_bridge_action
        async def handle(self, request):
            calls.append(request["action"])
            runtime.guard.require_hook("/api/get_profile_cache")
            return {"account": runtime.identity["account"]}

    async def run():
        runtime.guard.require_hook("/api/health")
        assert await Actions().handle({"action": "get_login_info"}) == {"account": ""}
        runtime.identity["account"] = "wxid_new_trial"
        assert await Actions().handle({"action": "get_login_info"}) == {"account": "wxid_new_trial"}
        with pytest.raises(LicenseError):
            await Actions().handle({"action": "send_group_msg"})
        with pytest.raises(LicenseError):
            runtime.guard.require_hook("/api/send_text_msg")

    asyncio.run(run())
    assert calls == ["get_login_info", "get_login_info"]
    assert runtime.guard.queue_event({"post_type": "message", "self_id": "wxid_new_trial"}) is None
    assert not runtime.guard.status()["can_run"]


def test_provider_wrapper_checks_before_call_and_after_result(runtime):
    calls = []

    class Provider:
        async def text_chat(self):
            calls.append("request")
            runtime.client.state["can_run"] = False
            return "late result"

    guard_provider_class(Provider)
    with pytest.raises(LicenseError):
        asyncio.run(Provider().text_chat())
    assert calls == ["request"]
    with pytest.raises(LicenseError):
        asyncio.run(Provider().text_chat())
    assert calls == ["request"]


def test_stream_wrapper_stops_before_reading_next_chunk_and_closes_generator(runtime):
    calls = []

    class Provider:
        async def text_chat_stream(self):
            try:
                calls.append("first")
                yield "first"
                calls.append("second")
                yield "second"
            finally:
                calls.append("closed")

    guard_provider_class(Provider)

    async def consume():
        stream = Provider().text_chat_stream()
        assert await anext(stream) == "first"
        runtime.client.state["can_run"] = False
        with pytest.raises(LicenseError):
            await anext(stream)

    asyncio.run(consume())
    assert calls == ["first", "closed"]


def test_core_expiry_does_not_wait_for_blocked_network_refresh(runtime):
    started, release = threading.Event(), threading.Event()

    def slow_refresh():
        started.set()
        release.wait(3)

    runtime.client.on_refresh = slow_refresh
    runtime.guard.start_refresh()
    assert started.wait(1)
    runtime.client.state["can_run"] = False
    calls = []

    class Lifecycle:
        async def stop(self):
            calls.append("graceful_stop")

    try:
        asyncio.run(module.watch_core(Lifecycle(), interval=0.001))
        assert calls == ["graceful_stop"] and not release.is_set()
    finally:
        release.set()


def test_core_watch_waits_for_unconfirmed_account_then_recovers(runtime, monkeypatch):
    monkeypatch.setattr(runtime.guard, "start_refresh", lambda: None)
    runtime.guard.claim_core_session()
    calls = []
    probes = []

    def account():
        probes.append(True)
        if len(probes) == 1:
            raise LicenseError("account_status_unavailable", "重新确认连接")
        return "wxid_actual"

    runtime.guard.account_source = account

    class Lifecycle:
        async def stop(self):
            calls.append("stop")

    async def check():
        task = asyncio.create_task(module.watch_core(Lifecycle(), interval=0.001))
        try:
            async with asyncio.timeout(2):
                while len(probes) < 3:
                    await asyncio.sleep(0.001)
            assert not calls and not runtime.guard._core_blocked
            assert runtime.guard.require_core()["can_run"]
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    asyncio.run(check())


def test_missing_or_invalid_runtime_configuration_fails_closed(runtime):
    (runtime.root / "config/licensing.json").write_text("invalid JSON", encoding="utf-8")
    assert not runtime.guard.status()["can_run"]


def test_action_context_reaches_delayed_child_tasks(runtime):
    results = []

    class Actions:
        @module.guard_bridge_action
        async def handle(self, request):
            async def delayed():
                await asyncio.sleep(0)
                runtime.guard.require_hook("/api/revoke_any")
                results.append("write")
            return asyncio.create_task(delayed())

    async def run():
        task = await Actions().handle({"action": "auto_recall_last_msg"})
        runtime.client.state.update(run_id="b" * 32)
        with pytest.raises(LicenseError):
            await task
        # A separate new action gets the new session; no leaked ContextVar.
        task = await Actions().handle({"action": "auto_recall_last_msg"})
        await task

    asyncio.run(run())
    assert results == ["write"]


def test_bridge_action_uses_requested_account_before_business_write(runtime, monkeypatch):
    monkeypatch.setattr(runtime.guard, "start_refresh", lambda: None)
    runtime.guard.claim_core_session()
    calls = []

    class Actions:
        @module.guard_bridge_action
        async def handle(self, request):
            calls.append("write")

    with pytest.raises(LicenseError):
        asyncio.run(Actions().handle({"action": "send_group_msg", "params": {"self_id": "wxid_old"}}))
    assert calls == []
    assert not runtime.guard._core_blocked
    assert runtime.guard.require_core()["can_run"]
    asyncio.run(Actions().handle({"action": "send_group_msg", "params": {"self_id": "wxid_actual"}}))
    assert calls == ["write"]


def test_action_account_is_rechecked_at_hook_after_licensed_account_switch(runtime):
    calls = []

    class Actions:
        @module.guard_bridge_action
        async def handle(self, request):
            runtime.identity["account"] = "wxid_other"
            runtime.client.state["account"] = "wxid_other"
            runtime.guard.require_hook("/api/send_text_msg")
            calls.append("write")

    with pytest.raises(LicenseError):
        asyncio.run(Actions().handle({"action": "send_group_msg", "params": {"self_id": "wxid_actual"}}))
    assert calls == []


def test_legacy_action_account_survives_downloads_and_child_tasks(tmp_path, monkeypatch):
    identity = ["wxid_actual"]
    guard = RuntimeGuard(tmp_path, account_source=lambda: identity[0])
    monkeypatch.setattr(module, "_guard", guard)
    calls = []

    class Actions:
        @module.guard_bridge_action
        async def handle(self, request):
            async def delayed():
                await asyncio.sleep(0)
                guard.require_hook("/api/send_text_msg")
                calls.append("write")
            return asyncio.create_task(delayed())

    async def run():
        task = await Actions().handle({"action": "send_group_msg", "params": {"self_id": "wxid_actual"}})
        identity[0] = "wxid_other"
        with pytest.raises(LicenseError):
            await task
        with pytest.raises(LicenseError):
            await Actions().handle({"action": "send_group_msg", "params": {"self_id": "wxid_actual"}})
        # A new request uses its own account after the previous scope is reset.
        task = await Actions().handle({"action": "send_group_msg", "params": {"self_id": "wxid_other"}})
        await task

    asyncio.run(run())
    assert calls == ["write"]


@pytest.mark.parametrize("failure_state", ["cache_error", "storage_error", "device_error", "authorization_unavailable"])
def test_transient_authorization_errors_fail_closed_and_require_repeated_checks_before_stopping(
    runtime, monkeypatch, caplog, failure_state,
):
    monkeypatch.setattr(runtime.guard, "start_refresh", lambda: None)
    runtime.guard.claim_core_session()
    writes = []

    class Provider:
        async def text_chat(self):
            writes.append("model_call")
            return "answer"

    guard_provider_class(Provider)
    runtime.client.state.update(can_run=False, state=failure_state, run_id="")
    for action in (runtime.guard.require_core,
                   lambda: runtime.guard.require_hook("/api/send_text_msg"),
                   lambda: asyncio.run(Provider().text_chat())):
        with pytest.raises(LicenseError) as error:
            action()
        assert error.value.code == failure_state
    assert not writes and not runtime.guard._core_blocked
    assert not runtime.guard.allow_event({"post_type": "message", "self_id": "wxid_actual"})

    checks, calls = 0, []
    original_status = runtime.guard.status

    def recover_after_four(expected_account=""):
        nonlocal checks
        checks += 1
        if checks == 5:
            runtime.client.state.update(can_run=True, state="running", run_id="a" * 32)
        return original_status(expected_account)

    class Lifecycle:
        async def stop(self):
            calls.append("stop")

    monkeypatch.setattr(runtime.guard, "status", recover_after_four)

    async def run_recovery():
        task = asyncio.create_task(module.watch_core(Lifecycle(), interval=0.001))
        try:
            async with asyncio.timeout(2):
                while checks < 6:
                    await asyncio.sleep(0.001)
            assert not calls and not runtime.guard._core_blocked
            assert runtime.guard.require_core()["can_run"]
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    asyncio.run(run_recovery())

    monkeypatch.setattr(runtime.guard, "status", original_status)
    runtime.client.state.update(can_run=False, state=failure_state, run_id="")
    asyncio.run(module.watch_core(Lifecycle(), interval=0.001))
    assert calls == ["stop"]
    assert runtime.guard._core_blocked and runtime.guard._core_stop_reason == failure_state
    assert f"reason={failure_state}" in caplog.text
    assert "wxid_" not in caplog.text and "a" * 32 not in caplog.text


def test_transient_error_followed_by_definitive_denial_stops_immediately(runtime, monkeypatch):
    monkeypatch.setattr(runtime.guard, "start_refresh", lambda: None)
    runtime.guard.claim_core_session()
    checks, calls = 0, []
    original_status = runtime.guard.status

    def transient_then_expired(expected_account=""):
        nonlocal checks
        checks += 1
        if checks == 1:
            runtime.client.state.update(can_run=False, state="cache_error", run_id="")
        else:
            runtime.client.state.update(can_run=False, state="expired", run_id="")
        return original_status(expected_account)

    class Lifecycle:
        async def stop(self):
            calls.append("stop")

    monkeypatch.setattr(runtime.guard, "status", transient_then_expired)
    asyncio.run(module.watch_core(Lifecycle(), interval=0.001))
    assert checks == 2 and calls == ["stop"]
    assert runtime.guard._core_blocked and runtime.guard._core_stop_reason == "expired"


def test_invalid_runtime_configuration_stops_core_immediately(runtime, monkeypatch):
    monkeypatch.setattr(runtime.guard, "start_refresh", lambda: None)
    runtime.guard.claim_core_session()
    (runtime.root / "config/licensing.json").write_text("invalid JSON", encoding="utf-8")
    assert runtime.guard.status()["state"] == "configuration_invalid"
    calls = []

    class Lifecycle:
        async def stop(self):
            calls.append("stop")

    asyncio.run(module.watch_core(Lifecycle(), interval=0.001))
    assert calls == ["stop"]
    assert runtime.guard._core_blocked and runtime.guard._core_stop_reason == "configuration_invalid"


def test_memory_deadline_stops_core_immediately_when_expired_during_cache_lock(license_setup, monkeypatch):
    client, _, clock, _ = license_setup
    activate(client)
    client.bind("wxid_actual")
    client.authorize_run("wxid_actual")
    guard = RuntimeGuard(client.root, client=client, account_source=lambda: "wxid_actual")
    monkeypatch.setattr(guard, "start_refresh", lambda: None)
    monkeypatch.setattr(module, "_guard", guard)
    guard.claim_core_session()

    def locked_snapshot(_account=""):
        return {
            "enabled": True, "authorized": False, "can_connect": False, "can_run": False,
            "state": "cache_error", "message": "本地授权记录无法验证", "account": "",
        }

    monkeypatch.setattr(client, "snapshot", locked_snapshot)
    assert guard.status()["state"] == "cache_error"
    clock.advance(3600)
    assert guard.status()["state"] == "expired"
    calls = []

    class Lifecycle:
        async def stop(self):
            calls.append("stop")

    asyncio.run(module.watch_core(Lifecycle(), interval=0.001))
    assert calls == ["stop"]
    assert guard._core_blocked and guard._core_stop_reason == "expired"


def test_running_paid_session_survives_offline_past_24h_and_stops_at_subscription_expiry(license_setup, monkeypatch):
    client, service, clock, _ = license_setup
    service.plan = "month"
    service.valid_until = clock.server + 30 * 86400
    activate(client)
    client.bind("wxid_actual")
    client.authorize_run("wxid_actual")
    guard = RuntimeGuard(client.root, client=client, account_source=lambda: "wxid_actual")
    monkeypatch.setattr(guard, "start_refresh", lambda: None)
    monkeypatch.setattr(module, "_guard", guard)
    guard.claim_core_session()

    service.offline = True
    clock.advance(86400 + 3600)
    assert guard.refresh_once()["can_run"]
    assert guard.require_core()["can_run"]

    clock.advance(30 * 86400)
    calls = []

    class Lifecycle:
        async def stop(self):
            calls.append("stop")

    asyncio.run(module.watch_core(Lifecycle(), interval=0.001))
    assert calls == ["stop"]
    assert guard._core_blocked and guard._core_stop_reason == "expired"


@pytest.mark.parametrize("failure", ["redirect", "server-error", "oversized", "declared", "partial", "bad-status"])
def test_local_account_probe_rejects_invalid_responses_and_closes(monkeypatch, failure):
    from http.client import BadStatusLine
    from unittest.mock import Mock

    raw = json.dumps({"service_ready": True, "status_available": True, "hook_ready": True,
                      "wechat_logged_in": True, "wechat_identity": "wxid_current"}).encode()

    class Response:
        status = {"redirect": 302, "server-error": 503}.get(failure, 200)
        length = {"partial": 1, "declared": 16_385}.get(failure, None)

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            pass

        def read(self, size):
            assert failure not in {"redirect", "server-error", "declared"}
            assert size == 16_385
            return raw.ljust(size) if failure == "oversized" else raw

    conn = Mock()
    if failure == "bad-status":
        conn.getresponse.side_effect = BadStatusLine("private")
    else:
        conn.getresponse.return_value = Response()
    factory = Mock(return_value=conn)
    monkeypatch.setattr(module, "HTTPConnection", factory)
    with pytest.raises(LicenseError) as error:
        module.probe_account()
    assert error.value.code == "account_status_unavailable"
    factory.assert_called_once_with("127.0.0.1", 5000, timeout=2.0)
    conn.request.assert_called_once_with("GET", "/api/health")
    conn.close.assert_called_once_with()
