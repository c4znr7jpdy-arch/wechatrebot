from __future__ import annotations

import base64
from copy import deepcopy
from http.client import IncompleteRead
import io
import json
import os
from pathlib import Path
import threading
from types import SimpleNamespace
from urllib.error import HTTPError, URLError
from urllib.request import ProxyHandler

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.serialization import Encoding, NoEncryption, PrivateFormat
import pytest

from wechatrebot_manager import json_io
from wechatrebot_manager.licensing import client as client_module
from wechatrebot_manager.licensing.client import CLOCK_CHECKPOINT_SECONDS, LicenseClient, _NoRedirect, http_transport
from wechatrebot_manager.licensing import config as config_module
from wechatrebot_manager.licensing.device import WindowsProtection, boot_session_id, load_device
from wechatrebot_manager.licensing.protocol import (
    LicenseError, issue_lease, public_key, verify_request,
)
from wechatrebot_manager.single_instance import SingleInstanceLock


class Clock:
    def __init__(self):
        self.wall = self.server = 1_800_000_000
        self.mono = 100_000
        self.boot = "a" * 32

    def time(self):
        return self.wall

    def monotonic(self):
        return self.mono

    def boot_id(self):
        return self.boot

    def advance(self, seconds):
        self.wall += seconds
        self.mono += seconds
        self.server += seconds


class TestProtection:
    __test__ = False

    def __init__(self):
        self.cipher = AESGCM(AESGCM.generate_key(bit_length=256))

    def protect(self, value):
        nonce = os.urandom(12)
        return nonce + self.cipher.encrypt(nonce, value, None)

    def unprotect(self, value):
        return self.cipher.decrypt(value[:12], value[12:], None)


class Service:
    def __init__(self, clock):
        self.clock = clock
        self.key = Ed25519PrivateKey.generate()
        self.calls = []
        self.account = ""
        self.plan = "trial"
        self.valid_until = clock.server + 3600
        self.revision = 1
        self.status = "active"
        self.offline = False
        self.transform = None
        self.error = None

    def __call__(self, url, request):
        self.calls.append((url, deepcopy(request)))
        if self.offline:
            raise OSError("do not expose C:/private/server-key.pem")
        action = url.rsplit("/", 1)[-1]
        device_id, body = verify_request(request, action, int(self.clock.server))
        if self.error:
            return {"ok": False, "error": {"code": self.error, "message": "private-key-secret"}}
        if action == "preview":
            return {"ok": True, "data": {
                "preview_id": "preview-1", "plan": self.plan, "mode": "new",
                "valid_until": self.valid_until, "license_id": "license-1",
                "already_redeemed": False, "message": "确认兑换",
                "expires_at": int(self.clock.server) + 300, "replaces_license_id": "",
            }}
        if action == "bind" and self.account != body["account"]:
            self.account = body["account"]
            self.revision += 1
        payload = {
            "schema_version": 1, "audience": "wechatrebot", "license_id": "license-1",
            "device": device_id, "account": self.account, "plan": self.plan,
            "status": self.status, "issued_at": int(self.clock.server),
            "lease_until": min(self.valid_until, int(self.clock.server) + 86400),
            "valid_until": self.valid_until, "revision": self.revision,
            "request_nonce": request["nonce"],
        }
        if self.transform:
            self.transform(payload)
        return {"ok": True, "data": {"lease": issue_lease(self.key, "test", payload)}}

    def renew(self, seconds=30 * 86400):
        self.plan = "month"
        self.valid_until = max(self.valid_until, self.clock.server) + seconds
        self.revision += 1


@pytest.fixture
def setup(tmp_path):
    clock = Clock()
    service = Service(clock)
    protection = TestProtection()
    config = tmp_path / "config/licensing.json"
    config.parent.mkdir()
    config.write_text(json.dumps({
        "schema_version": 1, "enabled": True, "service_url": "https://license.example.test",
        "public_keys": {"test": public_key(service.key)},
    }), encoding="utf-8")
    client = LicenseClient(tmp_path, transport=service, clock=clock, protection=protection,
                           machine_id_source=lambda root: "a" * 64)
    return client, service, clock, protection


def activate(client):
    preview = client.preview("WRB-TEST-ACTIVATION")
    return client.redeem("WRB-TEST-ACTIVATION", preview["preview_id"])


def running(client):
    activate(client)
    client.bind("wxid_customer")
    return client.authorize_run("wxid_customer")


def renew(client, service):
    service.renew()
    return activate(client)


def offer_migration(client, service, *, corruption=None):
    deadline = int(service.clock.server) + 30 * 86400

    def response_payload(payload):
        payload.update(
            license_id="license-migrated", account="wxid_migrated", plan="month", revision=2,
            valid_until=deadline, lease_until=min(deadline, payload["issued_at"] + 86400),
        )
        if corruption:
            corruption(payload)

    def transport(url, request):
        response = service(url, request)
        if url.endswith("/preview"):
            response["data"].update(mode="migration", license_id="license-migrated",
                                   replaces_license_id="license-1", plan="month", valid_until=deadline)
        return response

    service.transform = response_payload
    client.transport = transport
    return client.preview("WRB-MIGRATION-CODE")


def offer_reactivation(client, service, *, preview_change=None, corruption=None):
    service.plan = "year"
    service.valid_until = int(service.clock.server) + 365 * 86400
    running(client)
    service.status = "revoked"
    service.revision += 1
    assert client.refresh()["state"] == "revoked"
    service.plan = "month"
    service.status = "active"
    service.account = ""
    service.revision = 1
    service.valid_until = int(service.clock.server) + 30 * 86400

    def response_payload(payload):
        payload["license_id"] = "license-new"
        if corruption:
            corruption(payload)

    def transport(url, request):
        response = service(url, request)
        if url.endswith("/preview"):
            response["data"]["license_id"] = ""
            if preview_change:
                preview_change(response["data"])
        return response

    service.transform = response_payload
    client.transport = transport
    return client.preview("WRB-NEW-MONTH-CODE")


@pytest.mark.parametrize("change", [
    lambda p: p.update(mode="renewal", license_id="license-other"),
    lambda p: p.update(mode="recovery", license_id="license-other"),
    lambda p: p.update(mode="migration", license_id="license-other"),
    lambda p: p.update(plan="trial"),
    lambda p: p.update(license_id="license-1", already_redeemed=True),
    lambda p: p.update(license_id="license-new"),
    lambda p: p.update(already_redeemed=True),
])
def test_revoked_license_rejects_unsupported_preview_before_consuming_code(setup, change):
    client, service, _, _ = setup
    with pytest.raises(LicenseError) as error:
        offer_reactivation(client, service, preview_change=change)
    assert error.value.code == "code_unavailable"
    assert service.calls[-1][0].endswith("/preview")
    assert client.snapshot()["state"] == "revoked"


@pytest.mark.parametrize("corruption,error_code", [
    (lambda p: p.update(license_id="license-1"), "identity_mismatch"),
    (lambda p: p.update(plan="year"), "identity_mismatch"),
    (lambda p: p.update(status="revoked"), "identity_mismatch"),
    (lambda p: p.update(issued_at=p["issued_at"] - 1, lease_until=p["lease_until"] - 1), "lease_rollback"),
])
def test_reactivation_requires_expected_fresh_signed_new_license(setup, corruption, error_code):
    client, service, clock, protection = setup
    preview = offer_reactivation(client, service, corruption=corruption)
    assert "license_id" not in service.calls[-1][1]["body"]
    restarted = LicenseClient(client.root, transport=client.transport, clock=clock, protection=protection)
    with pytest.raises(LicenseError) as error:
        restarted.redeem("WRB-NEW-MONTH-CODE", preview["preview_id"])
    assert error.value.code == error_code
    assert restarted.snapshot()["state"] == "revoked"
    assert restarted.snapshot()["license_id"] == "license-1"


@pytest.mark.parametrize("corruption", [
    lambda p: p.update(license_id="different-license"),
    lambda p: p.update(valid_until=p["valid_until"] + 1),
])
def test_reactivation_recovery_requires_previewed_license_and_term(setup, corruption):
    client, service, _, _ = setup
    preview = offer_reactivation(client, service, corruption=corruption, preview_change=lambda p: p.update(
        license_id="license-new", already_redeemed=True,
    ))
    with pytest.raises(LicenseError) as error:
        client.redeem("WRB-NEW-MONTH-CODE", preview["preview_id"])
    assert error.value.code == "identity_mismatch"
    assert client.snapshot()["state"] == "revoked"


def test_reactivation_preview_cannot_authorize_refresh_switch(setup):
    client, service, _, _ = setup
    offer_reactivation(client, service)
    with pytest.raises(LicenseError) as error:
        client.refresh()
    assert error.value.code == "identity_mismatch"
    assert client.snapshot()["state"] == "revoked"


def test_legacy_and_unconfigured_status_do_not_create_device_or_network(tmp_path):
    client = LicenseClient(tmp_path, transport=lambda *_: pytest.fail("unexpected network"))
    result = client.snapshot()
    assert result["state"] == "legacy"
    assert not result["authorized"] and result["can_run"] and result["can_connect"]
    assert not client.directory.exists()
    assert [(p["id"], p["price_fen"], p["seconds"]) for p in result["plans"]] == [
        ("trial", 0, 172800), ("month", 6900, 0), ("year", 58800, 0),
    ]
    config = tmp_path / "config/licensing.json"
    config.parent.mkdir()
    config.write_text('{"schema_version":1,"enabled":true}', encoding="utf-8")
    assert client.snapshot()["state"] == "configuration_pending"
    assert not client.snapshot()["can_run"]
    with pytest.raises(LicenseError, match="尚未配置"):
        client.preview("WRB-TEST-ACTIVATION")
    assert not client.directory.exists()


def test_malformed_channel_fails_closed(tmp_path):
    config = tmp_path / "config/licensing.json"
    config.parent.mkdir()
    config.write_text("{broken", encoding="utf-8")
    result = LicenseClient(tmp_path).snapshot()
    assert result["enabled"] and not result["can_run"]
    assert result["state"] == "configuration_invalid"


@pytest.mark.parametrize("local_override", [
    '{"schema_version":1,"enabled":false}',
    '{"schema_version":1,"enabled":true,"service_url":"https://attacker.example"}',
    "{broken",
])
def test_commercial_package_ignores_local_disable_and_service_override(setup, monkeypatch, local_override):
    client, service, _, _ = setup
    config = client.root / "config/licensing.json"
    packaged = client.root / "packaged-channel.json"
    packaged.write_bytes(config.read_bytes())
    monkeypatch.setattr(config_module, "PACKAGED_CHANNEL", packaged)
    config.write_text(local_override, encoding="utf-8")
    result = client.snapshot()
    assert result["enabled"] and result["configured"] and not result["can_run"]
    assert activate(client)["authorized"]
    assert all(url.startswith("https://license.example.test/v1/") for url, _ in service.calls)


def test_commercial_package_does_not_trust_customer_supplied_signing_key(setup, monkeypatch):
    client, service, _, _ = setup
    config = client.root / "config/licensing.json"
    packaged = client.root / "packaged-channel.json"
    packaged.write_bytes(config.read_bytes())
    monkeypatch.setattr(config_module, "PACKAGED_CHANNEL", packaged)
    value = json.loads(config.read_text(encoding="utf-8"))
    service.key = Ed25519PrivateKey.generate()
    value["public_keys"] = {"test": public_key(service.key)}
    config.write_text(json.dumps(value), encoding="utf-8")
    with pytest.raises(LicenseError) as error:
        activate(client)
    assert error.value.code == "invalid_lease"
    assert not client.snapshot()["authorized"]


def test_activation_requires_account_binding_and_explicit_run(setup):
    client, service, _, _ = setup
    assert client.snapshot()["state"] == "unactivated"
    assert not client.directory.exists()
    result = activate(client)
    assert result["state"] == "active_unbound" and result["can_connect"]
    assert result["authorized"] and not result["can_run"]
    assert client.bind("wxid_customer")["state"] == "ready"
    assert not client.snapshot("wxid_customer")["can_run"]
    assert client.authorize_run("wxid_customer")["can_run"]
    call_count = len(service.calls)
    assert client.snapshot("wxid_customer")["can_run"]
    assert not client.snapshot()["can_run"]
    assert len(service.calls) == call_count


def test_prepare_device_is_explicit_stable_and_does_not_activate_or_network(setup):
    client, service, _, _ = setup
    assert not client.snapshot()["device_id"] and not client.directory.exists()
    first = client.prepare_device()
    assert first["device_id"] and not first["authorized"] and not first["can_run"]
    assert client.prepare_device()["device_id"] == first["device_id"]
    assert not service.calls


def test_protection_failure_never_writes_a_plaintext_fallback(setup, monkeypatch):
    client, _, _, protection = setup

    def unavailable(_):
        raise OSError("do not expose private-device-key-path")

    monkeypatch.setattr(protection, "protect", unavailable)
    with pytest.raises(LicenseError) as error:
        client.prepare_device()
    assert error.value.code == "storage_error"
    assert "private-device" not in str(error.value)
    assert not (client.directory / "device.json").exists()
    assert not client.snapshot()["authorized"]


def test_account_change_pauses_and_does_not_resume_when_account_returns(setup):
    client, _, _, _ = setup
    running(client)
    result = client.snapshot("wxid_other")
    assert result["state"] == "account_mismatch" and not result["can_run"]
    assert client.snapshot("wxid_customer")["state"] == "paused"
    assert client.authorize_run("wxid_customer")["can_run"]


def test_expiry_at_exact_boundary_preserves_data_and_requires_manual_resume(setup):
    client, service, clock, _ = setup
    running(client)
    customer_data = client.root / "data/customer.json"
    customer_data.write_text("do not delete", encoding="utf-8")
    clock.advance(3599)
    assert client.snapshot("wxid_customer")["can_run"]
    clock.advance(1)
    result = client.snapshot("wxid_customer")
    assert result["state"] == "expired" and not result["can_connect"] and not result["can_run"]
    result = renew(client, service)
    assert result["authorized"] and result["state"] == "paused" and not result["can_run"]
    assert customer_data.read_text(encoding="utf-8") == "do not delete"
    assert client.authorize_run("wxid_customer")["can_run"]


def test_renewal_after_unobserved_expiry_does_not_resurrect_run_grant(setup):
    client, service, clock, _ = setup
    running(client)
    clock.advance(3700)
    assert not renew(client, service)["can_run"]
    assert not client.snapshot("wxid_customer")["can_run"]


def test_early_renewal_preserves_only_an_existing_run_grant(setup):
    client, service, clock, _ = setup
    started = running(client)
    clock.advance(100)
    renewed = renew(client, service)
    assert renewed["can_run"]
    assert renewed["run_id"] == started["run_id"]
    assert renewed["run_granted_at"] == started["run_granted_at"]
    client.pause()
    clock.advance(100)
    result = renew(client, service)
    assert result["state"] == "paused" and not result["can_run"]
    assert service.calls[-2][1]["body"]["license_id"] == "license-1"


def test_migration_switch_is_bound_to_saved_preview_and_uses_target_revision_history(setup):
    client, service, _, _ = setup
    started = running(client)
    service.revision = 20  # The old trial can have a longer administrative history.
    client.refresh()
    preview = offer_migration(client, service)
    result = client.redeem("WRB-MIGRATION-CODE", preview["preview_id"])
    assert result["license_id"] == "license-migrated" and result["plan"] == "month"
    assert result["valid_until"] == preview["valid_until"] and not result["can_run"]
    state = client.cache.read(result["device_id"])
    assert state["revision"] == 2 and state["run_grant"] is None
    assert client.authorize_run("wxid_migrated")["run_id"] != started["run_id"]


@pytest.mark.parametrize("code,preview_id", [
    ("WRB-MIGRATION-DIFFERENT", "preview-1"),
    ("WRB-MIGRATION-CODE", "another-preview"),
])
def test_migration_code_or_preview_substitution_is_blocked_before_remote_consumption(setup, code, preview_id):
    client, service, _, _ = setup
    running(client)
    offer_migration(client, service)
    count = len(service.calls)
    with pytest.raises(LicenseError) as error:
        client.redeem(code, preview_id)
    assert error.value.code == "preview_required" and len(service.calls) == count
    assert client.snapshot("wxid_customer")["license_id"] == "license-1"


def test_saved_migration_preview_does_not_authorize_a_refresh_to_switch_license(setup):
    client, service, _, _ = setup
    running(client)
    offer_migration(client, service)
    with pytest.raises(LicenseError) as error:
        client.refresh()
    assert error.value.code == "identity_mismatch"
    assert client.snapshot("wxid_customer")["license_id"] == "license-1"


def test_latest_preview_replaces_old_code_confirmation_across_restart(setup):
    client, service, _, protection = setup
    running(client)
    preview = offer_migration(client, service)
    client.preview("WRB-ANOTHER-MIGRATION")
    restarted = LicenseClient(client.root, transport=client.transport, clock=client.clock, protection=protection)
    count = len(service.calls)
    with pytest.raises(LicenseError) as error:
        restarted.redeem("WRB-MIGRATION-CODE", preview["preview_id"])
    assert error.value.code == "preview_required" and len(service.calls) == count
    state = restarted.cache.read(restarted.snapshot()["device_id"])
    assert state["pending_preview"]["code_hash"]
    assert "WRB-ANOTHER-MIGRATION" not in json.dumps(state)


@pytest.mark.parametrize("corruption,error_code", [
    (lambda p: p.update(license_id="different-target"), "identity_mismatch"),
    (lambda p: p.update(valid_until=p["valid_until"] + 1), "migration_mismatch"),
    (lambda p: p.update(plan="year"), "migration_mismatch"),
    (lambda p: p.update(request_nonce="0" * 32), "lease_replayed"),
    (lambda p: p.update(issued_at=p["issued_at"] - 1,
                        lease_until=p["lease_until"] - 1), "lease_rollback"),
])
def test_migration_requires_exact_signed_target_term_and_fresh_response(setup, corruption, error_code):
    client, service, _, protection = setup
    running(client)
    preview = offer_migration(client, service, corruption=corruption)
    restarted = LicenseClient(client.root, transport=client.transport, clock=client.clock, protection=protection)
    with pytest.raises(LicenseError) as error:
        restarted.redeem("WRB-MIGRATION-CODE", preview["preview_id"])
    assert error.value.code == error_code
    result = restarted.snapshot("wxid_customer")
    assert result["license_id"] == "license-1"
    assert restarted.cache.read(result["device_id"])["pending_preview"]["preview_id"] == preview["preview_id"]


def test_pause_and_restart_within_same_second_create_distinct_run_sessions(setup):
    client, _, _, _ = setup
    started = running(client)
    assert len(started["run_id"]) == 32
    stopped = client.pause()
    assert stopped["run_id"] == "" and stopped["run_granted_at"] == 0
    resumed = client.authorize_run("wxid_customer")
    assert resumed["run_granted_at"] == started["run_granted_at"]
    assert resumed["run_id"] != started["run_id"]


def test_repeated_start_while_authorized_keeps_existing_in_flight_session(setup):
    client, _, clock, _ = setup
    started = running(client)
    clock.advance(10)
    repeated = client.authorize_run("wxid_customer")
    assert repeated["can_run"] and repeated["run_id"] == started["run_id"]
    assert repeated["run_granted_at"] == started["run_granted_at"]


def test_network_failure_keeps_valid_lease_but_never_extends_offline_window(setup):
    client, service, clock, _ = setup
    service.plan = "month"
    service.valid_until = clock.server + 30 * 86400
    running(client)
    service.offline = True
    clock.advance(1800)
    with pytest.raises(LicenseError) as error:
        client.refresh()
    assert "server-key" not in str(error.value)
    assert client.snapshot("wxid_customer")["can_run"]
    assert client.snapshot("wxid_customer")["can_restart_offline"]
    # An already-running session keeps running offline past 24h until valid_until.
    clock.advance(86400)
    clock.advance(86400)
    still_running = client.snapshot("wxid_customer")
    assert still_running["state"] == "running" and still_running["can_run"]
    assert not still_running["can_restart_offline"]
    assert "停止后须联网验证" in still_running["message"]
    assert still_running["remaining_seconds"] > 0
    service.offline = False
    refreshed = client.refresh()
    assert refreshed["state"] == "running" and refreshed["can_run"]
    assert refreshed["lease_until"] > still_running["lease_until"]

    # Stopped/new runs still enforce the 24h offline lease limit.
    client.pause()
    service.offline = True
    clock.advance(86400)
    result = client.snapshot("wxid_customer")
    assert result["state"] == "offline_expired" and not result["can_run"]
    assert result["remaining_seconds"] > 0
    with pytest.raises(LicenseError) as offline_error:
        client.authorize_run("wxid_customer")
    assert offline_error.value.code == "offline_expired"
    service.offline = False
    assert not client.refresh()["can_run"]
    assert client.authorize_run("wxid_customer")["can_run"]


def test_active_run_offline_still_stops_at_subscription_valid_until(setup):
    client, service, clock, _ = setup
    service.plan = "month"
    service.valid_until = clock.server + 30 * 86400
    running(client)
    service.offline = True
    clock.advance(30 * 86400)
    expired = client.snapshot("wxid_customer")
    assert expired["state"] == "expired" and not expired["can_run"]


def test_trial_never_gets_an_extra_offline_day(setup):
    client, service, clock, _ = setup
    running(client)
    clock.advance(3500)
    result = client.refresh()
    assert result["lease_until"] == result["valid_until"] == service.valid_until
    service.offline = True
    clock.advance(100)
    assert client.snapshot("wxid_customer")["state"] == "expired"


def test_network_latency_does_not_extend_signed_expiry(setup):
    client, service, clock, _ = setup

    def delayed_transport(url, request):
        response = service(url, request)
        clock.advance(3)
        return response

    client.transport = delayed_transport
    result = activate(client)
    assert result["remaining_seconds"] <= service.valid_until - clock.server
    clock.advance(service.valid_until - clock.server)
    assert client.snapshot()["state"] == "expired"


@pytest.mark.parametrize("mutation,code", [
    (lambda p: p.update(request_nonce="0" * 32), "lease_replayed"),
    (lambda p: p.update(device="0" * 64), "invalid_lease"),
    (lambda p: p.update(license_id="other-license"), "identity_mismatch"),
    (lambda p: p.update(revision=0), "lease_rollback"),
    (lambda p: p.update(issued_at=p["issued_at"] - 1), "lease_rollback"),
    (lambda p: p.update(valid_until=p["valid_until"] + 1), "lease_rollback"),
    (lambda p: p.update(lease_until=p["valid_until"] + 1), "invalid_lease"),
])
def test_signed_but_replayed_or_wrong_identity_responses_are_rejected(setup, mutation, code):
    client, service, _, _ = setup
    running(client)
    service.transform = mutation
    with pytest.raises(LicenseError) as error:
        client.refresh()
    assert error.value.code == code
    assert client.snapshot("wxid_customer")["can_run"]


def test_forged_signature_is_rejected_without_overwriting_valid_lease(setup):
    client, service, _, _ = setup
    running(client)
    service.key = Ed25519PrivateKey.generate()
    with pytest.raises(LicenseError) as error:
        client.refresh()
    assert error.value.code == "invalid_lease"
    assert client.snapshot("wxid_customer")["can_run"]


def test_longer_than_24_hour_lease_is_rejected_even_with_valid_server_signature(setup):
    client, service, clock, _ = setup
    service.plan = "month"
    service.valid_until = clock.server + 30 * 86400
    service.transform = lambda p: p.update(lease_until=p["issued_at"] + 86401)
    with pytest.raises(LicenseError) as error:
        activate(client)
    assert error.value.code == "invalid_lease"
    assert not client.snapshot()["authorized"]


def test_protected_files_do_not_expose_raw_device_private_key_or_run_permission(setup):
    client, _, _, protection = setup
    running(client)
    identity = load_device(client.directory, protection)
    raw = identity.key.private_bytes(Encoding.Raw, PrivateFormat.Raw, NoEncryption())
    device_text = (client.directory / "device.json").read_text(encoding="utf-8")
    state_text = (client.directory / "state.json").read_text(encoding="utf-8")
    assert base64.b64encode(raw).decode("ascii") not in device_text
    assert "run_grant" not in state_text and "wxid_customer" not in state_text
    assert "private_key" not in json.dumps(client.snapshot("wxid_customer"))


def test_corrupt_device_is_not_silently_replaced(setup):
    client, _, _, _ = setup
    running(client)
    device_file = client.directory / "device.json"
    device_file.write_text("corrupt", encoding="utf-8")
    assert client.snapshot()["state"] == "device_error"
    with pytest.raises(LicenseError):
        client.preview("WRB-TEST-ACTIVATION")
    assert device_file.read_text(encoding="utf-8") == "corrupt"


def test_missing_device_with_existing_license_requires_migration(setup):
    client, _, _, _ = setup
    running(client)
    device_file = client.directory / "device.json"
    device_file.unlink()
    assert client.snapshot()["state"] == "device_missing"
    with pytest.raises(LicenseError) as error:
        client.preview("WRB-TEST-ACTIVATION")
    assert error.value.code == "device_missing"
    assert not device_file.exists()


def test_device_failure_preserves_channel_status(setup):
    client, _, _, _ = setup
    running(client)
    (client.directory / "device.json").unlink()
    result = client.snapshot()
    assert result["state"] == "device_missing"
    assert result["configured"]


def test_corrupt_cache_cannot_enable_automation_or_reset_identity(setup):
    client, _, _, _ = setup
    running(client)
    cache_file = client.directory / "state.json"
    cache_file.write_text('{"schema_version":1,"protected":"broken"}', encoding="utf-8")
    result = client.snapshot("wxid_customer")
    assert result["state"] == "cache_error" and not result["can_run"]
    with pytest.raises(LicenseError):
        client.preview("WRB-TEST-ACTIVATION")


def test_clock_rollback_latches_pause_until_online_validation(setup):
    client, _, clock, protection = setup
    running(client)
    clock.advance(60)
    client.snapshot("wxid_customer")
    clock.wall -= 3600
    assert client.snapshot("wxid_customer")["state"] == "clock_error"
    clock.wall = clock.server
    # New clients and corrected clocks alone cannot clear a rollback latch.
    other = LicenseClient(client.root, transport=client.transport, clock=clock, protection=protection)
    assert other.snapshot("wxid_customer")["state"] == "clock_error"
    assert not other.refresh()["can_run"]
    assert other.authorize_run("wxid_customer")["can_run"]


def test_monotonic_time_expires_a_lease_when_wall_clock_stops(setup):
    client, _, clock, _ = setup
    running(client)
    clock.mono += 3600
    clock.server += 3600
    assert client.snapshot("wxid_customer")["state"] == "expired"


def test_monotonic_reset_requires_online_even_when_boot_identifier_is_unchanged(setup):
    client, _, clock, protection = setup
    running(client)
    clock.advance(1800)
    client.snapshot("wxid_customer")
    clock.advance(1800)
    clock.mono = 10
    other = LicenseClient(client.root, transport=client.transport, clock=clock, protection=protection)
    assert other.snapshot("wxid_customer")["state"] == "clock_error"
    assert other.refresh()["state"] == "expired"


def test_restored_cache_after_reboot_and_wall_rollback_cannot_revive_expired_trial(setup):
    client, service, clock, protection = setup
    running(client)
    cache_path = client.directory / "state.json"
    backup = cache_path.read_bytes()
    clock.advance(3600)
    assert client.snapshot("wxid_customer")["state"] == "expired"
    cache_path.write_bytes(backup)
    clock.wall -= 3600
    clock.mono = 10
    clock.boot = "b" * 32
    restarted = LicenseClient(client.root, transport=service, clock=clock, protection=protection)
    result = restarted.snapshot("wxid_customer")
    assert result["state"] == "clock_error" and not result["can_run"]
    assert result["run_id"] == ""
    with pytest.raises(LicenseError) as error:
        restarted.refresh()
    assert error.value.code == "invalid_request"
    clock.wall = clock.server
    assert restarted.refresh()["state"] == "expired"


def test_new_boot_is_detected_even_when_its_uptime_exceeds_cached_uptime(setup):
    client, _, clock, _ = setup
    running(client)
    clock.mono += 10
    clock.wall += 10
    clock.boot = "b" * 32
    result = client.snapshot("wxid_customer")
    assert result["state"] == "clock_error" and not result["can_run"]


def test_boot_change_refreshes_immediately_and_requires_explicit_resume(setup):
    client, service, clock, _ = setup
    running(client)
    calls = len(service.calls)
    clock.advance(10)
    clock.boot = "b" * 32
    clock.mono = 10
    result = client.refresh_if_due()
    assert len(service.calls) == calls + 1
    assert result["authorized"] and not result["can_run"]
    assert client.snapshot("wxid_customer")["state"] == "paused"
    assert client.authorize_run("wxid_customer")["can_run"]


def test_unreadable_boot_identity_fails_closed_without_consuming_codes(setup, monkeypatch):
    client, service, _, _ = setup

    def unavailable():
        raise OSError("private boot environment error")

    monkeypatch.setattr(client, "_boot_reader", unavailable)
    with pytest.raises(LicenseError) as error:
        activate(client)
    assert error.value.code == "boot_identity"
    assert "private boot" not in str(error.value)
    assert not service.calls and not client.snapshot()["authorized"]


def test_lost_boot_identity_latches_pause_and_background_refresh_retries_with_backoff(setup, monkeypatch):
    client, service, clock, _ = setup
    running(client)
    calls = len(service.calls)

    def unavailable():
        raise OSError("unavailable")

    monkeypatch.setattr(client, "_boot_reader", unavailable)
    assert client.refresh_if_due()["state"] == "clock_error"
    assert len(service.calls) == calls
    monkeypatch.setattr(client, "_boot_reader", clock.boot_id)
    assert client.snapshot("wxid_customer")["state"] == "clock_error"
    client.refresh_if_due()
    assert len(service.calls) == calls
    clock.advance(30)
    assert client.refresh_if_due()["authorized"]
    assert len(service.calls) == calls + 1
    assert not client.snapshot("wxid_customer")["can_run"]


def test_background_refresh_is_shared_and_retries_with_backoff(setup):
    client, service, clock, protection = setup
    running(client)
    calls = len(service.calls)
    client.refresh_if_due()
    assert len(service.calls) == calls
    service.offline = True
    clock.advance(1800)
    client.refresh_if_due()
    assert len(service.calls) == calls + 1
    other = LicenseClient(client.root, transport=service, clock=clock, protection=protection)
    other.refresh_if_due()
    assert len(service.calls) == calls + 1
    clock.advance(30)
    other.refresh_if_due()
    assert len(service.calls) == calls + 2
    assert other.snapshot("wxid_customer")["can_run"]


def test_operation_lock_serializes_mutations_but_preserves_cached_runtime_checks(setup):
    client, _, _, _ = setup
    running(client)
    lock = SingleInstanceLock(client.lock_key)
    try:
        assert lock.acquire()
        with pytest.raises(LicenseError) as error:
            client.pause()
        assert error.value.code == "busy"
        assert client.snapshot("wxid_customer")["can_run"]
    finally:
        lock.release()


def test_lock_creation_failure_is_a_safe_denial(setup, monkeypatch):
    client, _, _, _ = setup

    def unavailable(_):
        raise OSError("private install path")

    monkeypatch.setattr(SingleInstanceLock, "acquire", unavailable)
    result = client.snapshot()
    assert result["state"] == "storage_error" and not result["can_run"]
    assert "private install" not in result["message"]


def test_signed_revocation_and_online_migration_denial_pause_immediately(setup):
    client, service, _, _ = setup
    running(client)
    service.status = "revoked"
    service.revision += 1
    assert client.refresh()["state"] == "revoked"
    assert not client.snapshot("wxid_customer")["can_run"]
    service.status = "active"
    service.revision += 1
    assert not client.refresh()["can_run"]
    client.authorize_run("wxid_customer")
    service.error = "license_unavailable"
    with pytest.raises(LicenseError) as error:
        client.refresh()
    assert "private-key" not in str(error.value)
    assert client.snapshot("wxid_customer")["state"] == "license_unavailable"
    assert not client.snapshot("wxid_customer")["can_run"]


def test_online_ownership_denial_while_binding_also_clears_run_permission(setup):
    client, service, _, _ = setup
    running(client)
    service.error = "license_unavailable"
    with pytest.raises(LicenseError):
        client.bind("wxid_customer")
    result = client.snapshot("wxid_customer")
    assert result["state"] == "license_unavailable" and not result["can_run"]


@pytest.mark.skipif(os.name != "nt", reason="DPAPI is a Windows integration")
def test_windows_protection_round_trip_never_returns_plaintext():
    protection = WindowsProtection()
    plaintext = b"only-for-dpapi-unit-test"
    ciphertext = protection.protect(plaintext)
    assert ciphertext != plaintext
    assert plaintext not in ciphertext
    assert protection.unprotect(ciphertext) == plaintext


@pytest.mark.skipif(os.name != "nt", reason="Windows boot identity integration")
def test_windows_boot_identity_is_stable_within_the_current_boot():
    identifier = boot_session_id()
    assert len(identifier) == 32 and int(identifier, 16) > 0
    assert boot_session_id() == identifier


@pytest.mark.parametrize("filename", ["state.json", "device.json"])
def test_transient_file_lock_retries_and_preserves_run_permission(setup, monkeypatch, filename):
    client, _, _, _ = setup
    running(client)
    target = client.directory / filename
    original_open = Path.open
    attempts = 0

    def transient_lock(self, mode="r", *args, **kwargs):
        nonlocal attempts
        if self == target and mode == "rb":
            attempts += 1
            if attempts <= 2:
                error = PermissionError(13, "temporarily locked")
                error.winerror = 32
                raise error
        return original_open(self, mode, *args, **kwargs)

    monkeypatch.setattr(Path, "open", transient_lock)
    monkeypatch.setattr(json_io.time, "sleep", lambda _seconds: None)
    result = client.snapshot("wxid_customer")
    assert attempts == 3
    assert result["state"] == "running" and result["can_run"]


@pytest.mark.parametrize("filename,expected_state", [
    ("state.json", "cache_error"),
    ("device.json", "device_error"),
])
def test_persistent_file_lock_fails_closed_without_misreporting_missing(
    setup, monkeypatch, filename, expected_state,
):
    client, _, _, _ = setup
    running(client)
    target = client.directory / filename
    original_open = Path.open

    def persistent_lock(self, mode="r", *args, **kwargs):
        if self == target and mode == "rb":
            error = PermissionError(13, "locked")
            error.winerror = 32
            raise error
        return original_open(self, mode, *args, **kwargs)

    monkeypatch.setattr(Path, "open", persistent_lock)
    monkeypatch.setattr(json_io.time, "sleep", lambda _seconds: None)
    result = client.snapshot("wxid_customer")
    assert result["state"] == expected_state and not result["can_run"]


def test_checkpoint_write_storage_error_preserves_running_until_security_change(setup, monkeypatch):
    client, _, clock, _ = setup
    running(client)
    clock.advance(CLOCK_CHECKPOINT_SECONDS + 5)
    monkeypatch.setattr(
        client.cache,
        "write",
        lambda _state: (_ for _ in ()).throw(LicenseError("storage_error", "locked")),
    )
    snap = client.snapshot("wxid_customer")
    assert snap["state"] == "running" and snap["can_run"]
    refreshed = client.refresh_if_due()
    assert refreshed["state"] == "running" and refreshed["can_run"]

    clock.advance(3600)
    expired = client.snapshot("wxid_customer")
    assert expired["state"] == "storage_error" and not expired["can_run"]


def test_concurrent_snapshot_and_refresh_across_checkpoints_stays_running(setup):
    client, service, clock, protection = setup
    service.plan = "month"
    service.valid_until = clock.server + 30 * 86400
    running(client)
    stop = threading.Event()
    errors = []

    def poll_snapshots():
        local_client = LicenseClient(
            client.root, transport=service, clock=clock, protection=protection,
            machine_id_source=lambda _root: "a" * 64,
        )
        while not stop.is_set():
            result = local_client.snapshot("wxid_customer")
            if result["state"] != "running" or not result["can_run"]:
                errors.append(("snapshot", result["state"], result["can_run"]))

    def refresh_and_tick():
        local_client = LicenseClient(
            client.root, transport=service, clock=clock, protection=protection,
            machine_id_source=lambda _root: "a" * 64,
        )
        for _ in range(15):
            clock.advance(CLOCK_CHECKPOINT_SECONDS + 1)
            result = local_client.refresh_if_due()
            if not result["authorized"] or result["state"] not in {"running", "ready"}:
                errors.append(("refresh", result["state"], result["authorized"]))

    readers = [threading.Thread(target=poll_snapshots) for _ in range(4)]
    maintainer = threading.Thread(target=refresh_and_tick)
    for thread in readers:
        thread.start()
    maintainer.start()
    maintainer.join(timeout=10)
    stop.set()
    for thread in readers:
        thread.join(timeout=5)
    assert not errors


def test_refresh_accept_writes_cache_once_after_checkpoint_interval(setup, monkeypatch):
    client, _, clock, _ = setup
    running(client)
    clock.advance(CLOCK_CHECKPOINT_SECONDS + 5)
    writes = 0
    original_write = client.cache.write

    def counted_write(state):
        nonlocal writes
        writes += 1
        return original_write(state)

    monkeypatch.setattr(client.cache, "write", counted_write)
    result = client.refresh()
    assert writes == 1
    assert result["state"] == "running" and result["can_run"]


def test_http_transport_connects_directly_without_requiring_proxy(monkeypatch):
    calls = []

    def fake_opener(*handlers):
        def open_request(request, *, timeout):
            calls.append((handlers, request.full_url, request.get_method(), timeout))
            return io.BytesIO(b'{"ok":true,"data":{}}')
        return SimpleNamespace(open=open_request)

    monkeypatch.setattr(client_module, "build_opener", fake_opener)
    monkeypatch.setattr(client_module, "proxy_bypass", lambda _host: False)

    monkeypatch.setattr(client_module, "getproxies", lambda: {})
    assert http_transport("https://ss.yyslss.online/wechatrebot-license/v1/refresh", {"a": 1}) == {"ok": True, "data": {}}
    handlers, url, method, timeout = calls[-1]
    assert len(handlers) == 2 and isinstance(handlers[0], _NoRedirect)
    assert isinstance(handlers[1], ProxyHandler) and handlers[1].proxies == {}
    assert url == "https://ss.yyslss.online/wechatrebot-license/v1/refresh" and method == "POST" and timeout == 10

    # Even when Windows/env configures a dead or active proxy, direct public internet runs first.
    calls.clear()
    monkeypatch.setattr(client_module, "getproxies", lambda: {"https": "http://127.0.0.1:7892"})
    assert http_transport("https://ss.yyslss.online/wechatrebot-license/v1/refresh", {"a": 1})["ok"] is True
    assert len(calls) == 1
    assert isinstance(calls[0][0][1], ProxyHandler) and calls[0][0][1].proxies == {}
    assert calls[0][3] == 6.0


def test_http_transport_falls_back_to_http_proxy_only_on_direct_transport_error(monkeypatch):
    attempts = []

    def fake_opener(*handlers):
        direct = any(isinstance(h, ProxyHandler) and h.proxies == {} for h in handlers)

        def open_request(request, *, timeout):
            attempts.append((direct, timeout, handlers))
            if direct:
                raise URLError("direct blocked by corporate firewall")
            return io.BytesIO(b'{"ok":true,"data":{"via":"proxy"}}')

        return SimpleNamespace(open=open_request)

    monkeypatch.setattr(client_module, "build_opener", fake_opener)
    monkeypatch.setattr(client_module, "proxy_bypass", lambda _host: False)
    monkeypatch.setattr(client_module, "getproxies", lambda: {"https": "http://proxy.corp.local:8080"})

    result = http_transport("https://ss.yyslss.online/wechatrebot-license/v1/refresh", {"a": 1})
    assert result == {"ok": True, "data": {"via": "proxy"}}
    assert [(direct, timeout) for direct, timeout, _ in attempts] == [(True, 6.0), (False, 4.0)]
    assert len(attempts[1][2]) == 1 and isinstance(attempts[1][2][0], _NoRedirect)

    # Unsupported SOCKS proxies must not trigger a fallback attempt.
    attempts.clear()
    monkeypatch.setattr(client_module, "getproxies", lambda: {"all": "socks5://127.0.0.1:7891"})
    with pytest.raises(LicenseError) as error:
        http_transport("https://ss.yyslss.online/wechatrebot-license/v1/refresh", {"a": 1})
    assert error.value.code == "service_unavailable"
    assert [(direct, timeout) for direct, timeout, _ in attempts] == [(True, 10)]


@pytest.mark.parametrize("kind", ["http_error", "redirect", "truncated"])
def test_http_transport_never_falls_back_after_server_reply_or_redirect(monkeypatch, kind):
    attempts = 0

    class TruncatedResponse(io.BytesIO):
        def read(self, _size=-1):
            raise IncompleteRead(b'{"ok":')

    def fake_opener(*handlers):
        def open_request(request, *, timeout):
            nonlocal attempts
            attempts += 1
            if kind == "http_error":
                raise HTTPError(
                    request.full_url, 401, "Unauthorized", {},
                    io.BytesIO(b'{"ok":false,"error":{"code":"invalid_request","message":"clock"}}'),
                )
            if kind == "redirect":
                return handlers[0].redirect_request(request, None, 302, "Found", {}, "https://other.invalid")
            return TruncatedResponse()
        return SimpleNamespace(open=open_request)

    monkeypatch.setattr(client_module, "build_opener", fake_opener)
    monkeypatch.setattr(client_module, "proxy_bypass", lambda _host: False)
    monkeypatch.setattr(client_module, "getproxies", lambda: {"https": "http://127.0.0.1:7892"})

    if kind == "http_error":
        response = http_transport("https://ss.yyslss.online/wechatrebot-license/v1/refresh", {"a": 1})
        assert response["ok"] is False and response["error"]["code"] == "invalid_request"
    else:
        with pytest.raises(LicenseError) as error:
            http_transport("https://ss.yyslss.online/wechatrebot-license/v1/refresh", {"a": 1})
        assert error.value.code == "service_unavailable"
    assert attempts == 1
