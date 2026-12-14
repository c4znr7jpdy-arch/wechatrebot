import json
from io import BytesIO
from types import SimpleNamespace
from urllib.error import HTTPError

import pytest

from wechatrebot_manager import group_directory as directory
from wechatrebot_manager.runtime_config import write_runtime_configs


def service(tmp_path, monkeypatch):
    config = tmp_path / "app/bridge/config.json"
    config.parent.mkdir(parents=True)
    config.write_text(json.dumps({"callback_port": 5000, "manager_query_token": "a" * 40}), encoding="utf-8")
    account = ["test-account"]
    monkeypatch.setattr(directory, "probe_bridge_health", lambda **kw: SimpleNamespace(
        wechat_logged_in=bool(account[0]), wechat_identity=account[0]))
    obj = directory.GroupDirectoryService(tmp_path)
    monkeypatch.setattr(obj._portraits, "enrich", lambda account, item, entity, fetch, **kw: item)
    calls = []
    def request(port, token, identity, path, **_options):
        calls.append(path)
        return {"account_id": identity, "items": [{"group_id": "test@chatroom", "group_name": "测试群"}], "total": 1}
    monkeypatch.setattr(obj, "_request", request)
    return obj, account, calls


def test_directory_manual_refresh_requeries_without_messages(tmp_path, monkeypatch):
    obj, _, calls = service(tmp_path, monkeypatch)
    assert obj.list()["total"] == 1
    obj.list()
    assert len(calls) == 1
    obj.list(True)
    assert calls == ["/api/manager/groups"] * 2


def test_directory_without_portraits_keeps_names_and_default_portrait_loading(tmp_path, monkeypatch):
    obj, _, calls = service(tmp_path, monkeypatch)
    enriched = []

    def enrich(account, item, entity, fetch, **_options):
        enriched.append(entity)
        return {**item, "avatar": "cached-avatar"}

    monkeypatch.setattr(obj._portraits, "enrich", enrich)

    result = obj.list(include_portraits=False)

    assert result["items"] == [{"group_id": "test@chatroom", "group_name": "测试群"}]
    assert not result["stale"]
    assert enriched == []
    assert calls == ["/api/manager/groups"]
    assert obj.list()["items"][0]["avatar"] == "cached-avatar"
    assert enriched == ["test@chatroom"]


@pytest.mark.parametrize("outcome", ["current", "wrong-account", "conflict"])
def test_background_portrait_uses_account_verified_bridge_response(
    tmp_path, monkeypatch, outcome
):
    obj, account, calls = service(tmp_path, monkeypatch)
    monkeypatch.delattr(obj, "_request")
    health_probe = directory.probe_bridge_health

    def tracked_probe(**options):
        calls.append("health")
        return health_probe(**options)

    def open_contact(request, *, timeout):
        assert request.full_url.endswith("/api/manager/contacts/test%40chatroom")
        assert request.get_header("X-wechatrebot-account") == "test-account"
        calls.append("detail")
        if outcome == "conflict":
            account[0] = "other-account"
            raise HTTPError(request.full_url, 409, "conflict", None, None)
        return BytesIO(json.dumps({
            "ok": True,
            "data": {
                "account_id": "other-account" if outcome == "wrong-account" else "test-account",
                "items": [],
                "item": {"avatar": "cached-avatar"},
            },
        }).encode("utf-8"))

    monkeypatch.setattr(directory, "probe_bridge_health", tracked_probe)
    monkeypatch.setattr(
        directory, "build_opener", lambda *_handlers: SimpleNamespace(open=open_contact)
    )
    monkeypatch.setattr(obj._portraits, "enrich", lambda _account, item, _entity, fetch, **options: {
        **item, **fetch()
    })
    with obj._lock:
        port, token, identity = obj._connection()
        generation = obj._account_generation
    items = [{"group_id": "test@chatroom"}]

    if outcome == "current":
        result = obj._enrich_portraits(identity, generation, items, port=port, token=token)
        assert result[0]["avatar"] == "cached-avatar"
    else:
        with pytest.raises(directory.GroupDirectoryError):
            obj._enrich_portraits(identity, generation, items, port=port, token=token)
    assert calls == (["health", "detail", "health"] if outcome == "conflict" else ["health", "detail"])


def test_directory_without_portraits_preserves_fallback_and_account_checks(tmp_path, monkeypatch):
    obj, account, _ = service(tmp_path, monkeypatch)
    original = obj.list(include_portraits=False)
    monkeypatch.setattr(obj._portraits, "enrich", lambda *_args, **_kw: pytest.fail("unexpected portrait load"))

    def failure(*_args, **_kwargs):
        raise directory.GroupDirectoryError("读取失败")

    monkeypatch.setattr(obj, "_request", failure)
    result = obj.list(True, include_portraits=False)
    assert result["stale"]
    assert result["items"] == original["items"]
    with monkeypatch.context() as patch:
        patch.setattr(directory, "probe_bridge_health", lambda **_kw: SimpleNamespace(
            status_available=False, wechat_logged_in=False, wechat_identity="",
        ))
        with pytest.raises(directory.GroupDirectoryUnavailable):
            obj.list(include_portraits=False)
    account[0] = "different-account"
    assert obj.list(include_portraits=False)["items"] == []


def test_temporary_health_failure_does_not_return_or_destroy_cached_directory(tmp_path, monkeypatch):
    obj, account, _ = service(tmp_path, monkeypatch)
    original = obj.list()
    with monkeypatch.context() as patch:
        patch.setattr(directory, "probe_bridge_health", lambda **kw: SimpleNamespace(
            status_available=False, wechat_logged_in=False, wechat_identity="",
        ))
        with pytest.raises(directory.GroupDirectoryUnavailable):
            obj.list()
        assert obj._snapshot["items"] == original["items"]
    assert obj.list()["items"] == original["items"]
    account[0] = ""
    assert obj.list()["items"] == []


@pytest.mark.parametrize("account_after", [None, "test-account", "", "different-account"],
                         ids=["unknown", "recovered-same-account", "logout", "account-switch"])
@pytest.mark.parametrize("operation", ["list", "members"])
def test_bridge_account_conflict_only_discards_confirmed_changed_account(
    tmp_path, monkeypatch, account_after, operation,
):
    obj, _, _ = service(tmp_path, monkeypatch)
    original = obj.list()
    obj._qrcodes["test@chatroom"] = (float("inf"), {"image_data_url": "cached"})
    monkeypatch.setattr(obj, "_request", directory.GroupDirectoryService._request.__get__(obj))
    probes = iter([
        SimpleNamespace(status_available=True, wechat_logged_in=True, wechat_identity="test-account"),
        SimpleNamespace(status_available=account_after is not None,
                        wechat_logged_in=bool(account_after), wechat_identity=account_after or ""),
    ])
    probe_calls = []

    def probe(**kwargs):
        probe_calls.append(kwargs)
        return next(probes)

    class Opener:
        def open(self, request, **_kwargs):
            raise HTTPError(request.full_url, 409, "conflict", {}, BytesIO(b"{}"))

    monkeypatch.setattr(directory, "probe_bridge_health", probe)
    monkeypatch.setattr(directory, "build_opener", lambda *_args: Opener())
    read = (lambda: obj.list(True)) if operation == "list" else (lambda: obj.members("test@chatroom"))

    if account_after in {None, "test-account"}:
        with pytest.raises(directory.GroupDirectoryUnavailable):
            read()
        assert obj._account == "test-account"
        assert obj._snapshot["items"] == original["items"]
        assert obj._snapshot["updated_at"] == original["updated_at"]
        assert obj._qrcodes
    else:
        if operation == "list":
            result = read()
            assert result["stale"] and result["items"] == []
        else:
            with pytest.raises(directory.GroupDirectoryError, match="账号已变化") as caught:
                read()
            assert not isinstance(caught.value, directory.GroupDirectoryUnavailable)
        assert obj._account == "" and obj._snapshot is None
        assert not obj._qrcodes
    assert probe_calls == [{"port": 5000}] * 2


def test_directory_automatically_refreshes_stale_snapshot(tmp_path, monkeypatch):
    now = [100.0]
    monkeypatch.setattr(directory.time, "monotonic", lambda: now[0])
    obj, _, calls = service(tmp_path, monkeypatch)
    groups = [[{"group_id": "old@chatroom", "avatar": "old.jpg"}]]

    def request(_port, _token, identity, path, **_options):
        calls.append(path)
        return {"account_id": identity, "items": groups[0], "total": len(groups[0])}

    monkeypatch.setattr(obj, "_request", request)
    assert [item["group_id"] for item in obj.list()["items"]] == ["old@chatroom"]
    groups[0] = [
        {"group_id": "old@chatroom", "avatar": "old.jpg"},
        {"group_id": "new@chatroom", "avatar": "new.jpg"},
    ]
    now[0] += 14
    assert len(obj.list()["items"]) == 1
    now[0] += 1
    assert obj.list()["items"][1]["avatar"] == "new.jpg"
    assert calls == ["/api/manager/groups"] * 2


def test_failed_automatic_refresh_retries_later_and_manual_refresh_bypasses_delay(tmp_path, monkeypatch):
    now = [100.0]
    monkeypatch.setattr(directory.time, "monotonic", lambda: now[0])
    obj, _, calls = service(tmp_path, monkeypatch)
    assert obj.list()["stale"] is False

    def failure(*_args, **_kwargs):
        calls.append("failed")
        raise directory.GroupDirectoryError("读取失败")

    monkeypatch.setattr(obj, "_request", failure)
    now[0] += 60
    assert obj.list()["stale"] is True
    assert obj.list()["stale"] is True
    assert calls.count("failed") == 1
    assert obj.list(True)["stale"] is True
    assert calls.count("failed") == 2
    now[0] += 15
    assert obj.list()["stale"] is True
    assert calls.count("failed") == 3


def test_failed_refresh_preserves_same_account_snapshot(tmp_path, monkeypatch):
    obj, _, _ = service(tmp_path, monkeypatch)
    original = obj.list()
    def failure(*args, **kwargs):
        raise directory.GroupDirectoryError("读取失败")
    monkeypatch.setattr(obj, "_request", failure)
    result = obj.list(True)
    assert result["stale"] is True
    assert result["items"] == original["items"]
    assert result["updated_at"] == original["updated_at"]


@pytest.mark.parametrize("new_account", ["", "different-account"])
def test_identity_change_never_exposes_previous_groups(tmp_path, monkeypatch, new_account):
    obj, account, _ = service(tmp_path, monkeypatch)
    obj.list()
    account[0] = new_account
    def failure(*args, **kwargs):
        raise directory.GroupDirectoryError("读取失败")
    monkeypatch.setattr(obj, "_request", failure)
    assert obj.list(True)["items"] == []


def test_members_require_valid_current_directory_selection(tmp_path, monkeypatch):
    obj, _, calls = service(tmp_path, monkeypatch)
    with pytest.raises(directory.GroupDirectoryError):
        obj.members("unknown@chatroom")
    with pytest.raises(directory.GroupDirectoryError):
        obj.members("../send_msg")
    assert calls == []
    obj.list()
    obj.members("test@chatroom")
    assert calls[-1] == "/api/manager/groups/test%40chatroom/members"


def test_member_request_releases_directory_lock_before_network_io(tmp_path, monkeypatch):
    obj, _, _ = service(tmp_path, monkeypatch)
    obj.list()

    def request_without_directory_lock(port, token, identity, path):
        acquired = obj._lock.acquire(blocking=False)
        assert acquired is True
        obj._lock.release()
        return {"account_id": identity, "items": [], "total": 0}

    monkeypatch.setattr(obj, "_request", request_without_directory_lock)

    assert obj.members("test@chatroom")["total"] == 0


def test_late_member_request_cannot_clear_a_new_account_snapshot(tmp_path, monkeypatch):
    obj, _, _ = service(tmp_path, monkeypatch)
    obj._account = "new-account"
    obj._snapshot = {"account_id": "new-account", "items": []}

    obj._clear_current_account("old-account", state_locked=False)

    assert obj._account == "new-account"
    assert obj._snapshot == {"account_id": "new-account", "items": []}


def test_query_credential_generated_once_and_preserved(tmp_path):
    write_runtime_configs(tmp_path)
    path = tmp_path / "app/bridge/config.json"
    first = json.loads(path.read_text("utf-8"))["manager_query_token"]
    assert len(first) >= 32
    write_runtime_configs(tmp_path)
    assert json.loads(path.read_text("utf-8"))["manager_query_token"] == first


def test_qrcode_cache_expiry_and_account_isolation(tmp_path, monkeypatch):
    now = [100.0]
    monkeypatch.setattr(directory.time, "monotonic", lambda: now[0])
    obj, account, calls = service(tmp_path, monkeypatch)
    obj.list()

    def request(port, token, identity, path):
        assert obj._lock.acquire(blocking=False)
        obj._lock.release()
        calls.append(path)
        return {"account_id": identity, "items": [{
            "group_id": "test@chatroom", "image_data_url": "data:image/png;base64,aQ==",
        }]}

    monkeypatch.setattr(obj, "_request", request)
    expected = obj.qrcode(account[0], "test@chatroom")
    assert expected["account_id"] == "test-account"
    obj.qrcode(account[0], "test@chatroom")["image_data_url"] = "changed"
    assert obj.qrcode(account[0], "test@chatroom") == expected
    assert len(calls) == 2
    now[0] += 300
    assert obj.qrcode(account[0], "test@chatroom") == expected
    assert len(calls) == 3
    account[0] = "another-account"
    with pytest.raises(directory.GroupDirectoryError, match="账号已变化"):
        obj.qrcode("test-account", "test@chatroom")
    assert not obj._qrcodes
    assert len(calls) == 3


def test_qrcode_requires_verified_account_and_current_group(tmp_path, monkeypatch):
    obj, account, calls = service(tmp_path, monkeypatch)
    for account_id, group_id in [(account[0], "../private"), ("", "test@chatroom"),
                                  (account[0], "unknown@chatroom")]:
        with pytest.raises(directory.GroupDirectoryError):
            obj.qrcode(account_id, group_id)
    assert calls == []
    obj.list()
    obj._qrcodes["test@chatroom"] = (float("inf"), {"image_data_url": "cached"})
    monkeypatch.setattr(directory, "probe_bridge_health", lambda **kw: SimpleNamespace(
        status_available=False, wechat_logged_in=False, wechat_identity="",
    ))
    with pytest.raises(directory.GroupDirectoryUnavailable):
        obj.qrcode(account[0], "test@chatroom")
    assert len(calls) == 1


def test_qrcode_failures_never_cache_or_return_stale_data(tmp_path, monkeypatch):
    obj, account, _ = service(tmp_path, monkeypatch)
    obj.list()
    calls = []

    def request(*args):
        calls.append(args)
        if len(calls) == 1:
            raise directory.GroupDirectoryError("读取失败")
        return {"items": [{"group_id": "another@chatroom", "image_data_url": "data:image/png;base64,aQ=="}]}

    monkeypatch.setattr(obj, "_request", request)
    for _ in range(2):
        with pytest.raises(directory.GroupDirectoryError):
            obj.qrcode(account[0], "test@chatroom")
        assert not obj._qrcodes
    assert len(calls) == 2


def test_late_qrcode_response_cannot_populate_a_new_account_cache(tmp_path, monkeypatch):
    obj, account, _ = service(tmp_path, monkeypatch)
    obj.list()

    def request(*args):
        obj._account = "new-account"
        return {"items": [{"group_id": "test@chatroom", "image_data_url": "data:image/png;base64,aQ=="}]}

    monkeypatch.setattr(obj, "_request", request)
    with pytest.raises(directory.GroupDirectoryError, match="账号已变化"):
        obj.qrcode(account[0], "test@chatroom")
    assert not obj._qrcodes


@pytest.mark.parametrize("status,body,paused", [
    (403, {"ok": False, "error": {"code": "LIC-automation_paused", "retryable": False,
                                 "message": "untrusted transport detail"}}, True),
    (403, {"ok": False, "error": "untrusted transport detail"}, False),
    (403, {"ok": False, "error": {"code": "LIC-license_revoked", "retryable": False}}, False),
    (403, {"ok": True, "error": {"code": "LIC-automation_paused", "retryable": False}}, False),
    (403, {"ok": False, "error": {"code": "LIC-automation_paused", "retryable": True}}, False),
    (502, {"ok": False, "error": {"code": "LIC-automation_paused", "retryable": False}}, False),
    (403, "malformed", False),
    (403, "x" * 5000, False),
    (403, "[" * 1200 + "]" * 1200, False),
])
def test_qrcode_request_only_accepts_bounded_explicit_paused_denial(tmp_path, monkeypatch, status, body, paused):
    obj = directory.GroupDirectoryService(tmp_path)
    raw = json.dumps(body).encode("utf-8") if not isinstance(body, str) else body.encode("utf-8")

    class Opener:
        def open(self, request, **_kwargs):
            raise HTTPError(request.full_url, status, "denied", {}, BytesIO(raw))

    monkeypatch.setattr(directory, "build_opener", lambda *_args: Opener())
    error = directory.LicenseError if paused else directory.GroupDirectoryError
    with pytest.raises(error) as caught:
        obj._request(5000, "local-test-token", "wxid_actual", "/api/manager/groups/room%40chatroom/qrcode")
    assert "untrusted" not in str(caught.value)
    if paused:
        assert caught.value.code == "automation_paused"
        assert "运行中心" in str(caught.value)


def test_list_releases_directory_lock_before_request_and_rejects_stale_account(
    tmp_path, monkeypatch
):
    import threading
    from types import SimpleNamespace

    obj, _, _ = service(tmp_path, monkeypatch)
    current = ["wxid_first"]
    lock_free_during_request = []

    monkeypatch.setattr(
        directory,
        "probe_bridge_health",
        lambda *_args, **_kw: SimpleNamespace(
            port=5000,
            status_available=True,
            wechat_logged_in=True,
            wechat_identity=current[0],
            reason="",
        ),
    )

    def request(_port, _token, account, path, **_kw):
        assert path == "/api/manager/groups"
        if account == "wxid_first":
            def switch_account():
                acquired = obj._lock.acquire(blocking=False)
                lock_free_during_request.append(acquired)
                if acquired:
                    obj._lock.release()
                current[0] = "wxid_second"
                obj.list(True, include_portraits=False)

            worker = threading.Thread(target=switch_account)
            worker.start()
            worker.join(timeout=5)
            return {
                "items": [{"group_id": "stale@chatroom", "name": "Stale", "member_count": 3}]
            }
        return {
            "items": [{"group_id": "fresh@chatroom", "name": "Fresh", "member_count": 5}]
        }

    monkeypatch.setattr(obj, "_request", request)

    result = obj.list(True, include_portraits=False)
    latest = obj.list(include_portraits=False)

    assert lock_free_during_request == [True]
    assert "stale@chatroom" not in [item["group_id"] for item in result["items"]]
    assert [item["group_id"] for item in latest["items"]] == ["fresh@chatroom"]
    assert obj._account == "wxid_second"


def test_hook_not_ready_without_identity_keeps_cached_directory(tmp_path, monkeypatch):
    obj, _, _ = service(tmp_path, monkeypatch)
    original = obj.list()
    obj._qrcodes["test@chatroom"] = (float("inf"), {"image_data_url": "cached"})
    with monkeypatch.context() as patch:
        patch.setattr(directory, "probe_bridge_health", lambda **_kw: SimpleNamespace(
            status_available=True, hook_ready=False, wechat_logged_in=False, wechat_identity="",
        ))
        with pytest.raises(directory.GroupDirectoryUnavailable):
            obj.list()
        with pytest.raises(directory.GroupDirectoryUnavailable):
            obj.members("test@chatroom")
    assert obj._account == "test-account"
    assert obj._snapshot["items"] == original["items"]
    assert obj._qrcodes
    assert obj.list()["items"] == original["items"]
