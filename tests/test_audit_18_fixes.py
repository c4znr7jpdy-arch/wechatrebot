"""Regression tests covering all 18 source-verified bugs fixed from the audit."""
from __future__ import annotations

import asyncio
import ctypes
from datetime import datetime, timezone
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import sqlite3
import sys
import threading
from types import SimpleNamespace
from unittest.mock import AsyncMock
import urllib.error
import zipfile

from aiohttp.test_utils import TestClient, TestServer
import pytest

from wechatrebot_manager import ab_layers, ab_update, backup, diagnostics, launcher, uninstaller, updates, wechat_path
from wechatrebot_manager.chat_history import ChatHistoryService
from wechatrebot_manager.contact_directory import ContactDirectoryService
from wechatrebot_manager.group_directory import GroupDirectoryUnavailable
from wechatrebot_manager.licensing.runtime_guard import RuntimeGuard, guard_bridge_action, guard_provider_class
from wechatrebot_manager.runtime_status import BridgeHealth
from wechatrebot_manager.schedules import ScheduleService
from wechatrebot_manager.task_store import TaskStore

from test_license_client import activate, setup as license_setup  # noqa: F401
from test_office_integration import office_bridge  # noqa: F401

ROOT = Path(__file__).resolve().parents[1]


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest().upper()


# ---------------------------------------------------------------------------
# Bug #1: A/B layer extraction must never overwrite existing / hardlinked files
# ---------------------------------------------------------------------------


def test_bug01_ab_layer_extract_refuses_overwrite_and_preserves_active_slot(tmp_path: Path) -> None:
    from wechatrebot_manager.payload import PayloadError

    active_root = tmp_path / "versions" / "1.0.34"
    staging_root = tmp_path / "versions" / ".staging-1.0.35"
    active_file = active_root / "app" / "shared.txt"
    active_file.parent.mkdir(parents=True)
    active_file.write_bytes(b"active-slot-original-bytes")

    staged_file = staging_root / "app" / "shared.txt"
    staged_file.parent.mkdir(parents=True)
    os.link(active_file, staged_file)

    layer_zip = tmp_path / "code.zip"
    payload = b"NEW-OVERWRITING-PAYLOAD"
    entries = [{"path": "app/shared.txt", "sha256": _sha256(payload), "size": len(payload)}]
    layer_id = ab_layers.layer_content_id(entries)
    manifest = {"schema_version": 1, "layer": "code", "id": layer_id, "files": entries}
    with zipfile.ZipFile(layer_zip, "w") as zf:
        zf.writestr(ab_layers.LAYER_MANIFEST_FILE, json.dumps(manifest))
        zf.writestr("app/shared.txt", payload)

    with pytest.raises(PayloadError, match="已存在"):
        ab_layers.extract_verified_layer(
            layer_zip, staging_root, expected_layer="code", expected_id=layer_id,
        )

    # Hardlinked active slot file must remain completely untouched.
    assert active_file.read_bytes() == b"active-slot-original-bytes"


# ---------------------------------------------------------------------------
# Bug #2: SQLite WAL snapshot on backup + stale WAL/SHM cleanup on restore
# ---------------------------------------------------------------------------


def test_bug02_backup_snapshots_wal_sqlite_and_restore_cleans_stale_wal(tmp_path: Path) -> None:
    install = tmp_path / "install"
    (install / "config").mkdir(parents=True)
    (install / "data").mkdir(parents=True)
    (install / ".wechatrebot-install.json").write_text(
        json.dumps({"schema_version": 1, "state": "ready", "version": "1.0.35"}), encoding="utf-8"
    )
    db_path = install / "data" / "memory.db"
    conn = sqlite3.connect(db_path)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA wal_autocheckpoint=0")
    conn.execute("CREATE TABLE items (id INTEGER PRIMARY KEY, val TEXT)")
    conn.execute("INSERT INTO items VALUES (1, 'before_backup')")
    conn.commit()

    # Keep connection open so 'before_backup' lives in -wal during backup!
    archive = tmp_path / "customer.zip"
    backup.create_customer_backup(install, archive)

    with zipfile.ZipFile(archive) as zf:
        names = set(zf.namelist())
        assert "data/memory.db" in names
        assert "data/memory.db-wal" not in names
        assert "data/memory.db-shm" not in names

    # Mutate live DB in WAL mode so new rows live in -wal, then close before restore.
    conn.execute("INSERT INTO items VALUES (2, 'after_backup')")
    conn.commit()
    conn.close()
    # Explicitly leave stale WAL/SHM sidecars next to DB to verify restore cleans them.
    wal_path = install / "data" / "memory.db-wal"
    shm_path = install / "data" / "memory.db-shm"
    wal_path.write_bytes(b"corrupt-stale-wal-frames")
    shm_path.write_bytes(b"corrupt-stale-shm")

    backup.restore_customer_backup(install, archive)

    assert not wal_path.exists()
    assert not shm_path.exists()
    verify = sqlite3.connect(db_path)
    try:
        rows = verify.execute("SELECT id, val FROM items ORDER BY id").fetchall()
    finally:
        verify.close()
    assert rows == [(1, "before_backup")]


# ---------------------------------------------------------------------------
# Bug #3: Async runtime guards offload off event loop & remove duplicate calls
# ---------------------------------------------------------------------------


def test_bug03_provider_and_bridge_guards_offload_and_deduplicate(tmp_path: Path, monkeypatch) -> None:
    import wechatrebot_manager.licensing.runtime_guard as rg_module

    config = tmp_path / "config" / "licensing.json"
    config.parent.mkdir(parents=True)
    config.write_text(json.dumps({"schema_version": 1, "enabled": False}), encoding="utf-8")

    call_threads: list[int] = []
    main_tid = threading.get_ident()

    class CountingGuard(RuntimeGuard):
        def status(self, expected_account: str = "") -> dict:
            call_threads.append(threading.get_ident())
            return {"enabled": True, "can_run": True, "state": "running", "run_id": "a" * 32, "account": "wxid_a"}

    guard = CountingGuard(tmp_path, account_source=lambda: "wxid_a")
    monkeypatch.setattr(rg_module, "_guard", guard)

    class StreamProvider:
        async def text_chat_stream(self):
            yield "chunk1"
            yield "chunk2"

    guard_provider_class(StreamProvider)

    class BridgeActions:
        @guard_bridge_action
        async def handle(self, request):
            return {"ok": True}

    async def exercise():
        chunks = [c async for c in StreamProvider().text_chat_stream()]
        assert chunks == ["chunk1", "chunk2"]
        stream_calls = len(call_threads)
        # 2 chunks + final StopAsyncIteration: 1 require_core + 2 pre-chunk checks = 3
        # (down from 6 synchronous blocking calls previously).
        assert stream_calls == 3

        before_action = len(call_threads)
        await BridgeActions().handle({"action": "send_group_msg", "params": {}})
        # Write action performs 1 require() call instead of status() + require().
        assert len(call_threads) - before_action == 1

    asyncio.run(exercise())
    assert call_threads and all(tid != main_tid for tid in call_threads)


# ---------------------------------------------------------------------------
# Bug #4: ContactDirectoryService preserves GroupDirectoryUnavailable & clears cache
# ---------------------------------------------------------------------------


def test_bug04_contact_directory_preserves_unavailable_and_clears_cache(tmp_path: Path, monkeypatch) -> None:
    bridge_cfg = tmp_path / "app" / "bridge" / "config.json"
    bridge_cfg.parent.mkdir(parents=True)
    bridge_cfg.write_text(
        json.dumps({"callback_host": "127.0.0.1", "callback_port": 5000, "manager_query_token": "t" * 32}),
        encoding="utf-8",
    )
    service = ContactDirectoryService(tmp_path)
    health_state = {
        "value": BridgeHealth(
            service_ready=True, status_available=True, hook_ready=True,
            wechat_logged_in=True, wechat_identity="wxid_alice",
        )
    }
    import wechatrebot_manager.group_directory as gd_module

    monkeypatch.setattr(gd_module, "probe_bridge_health", lambda port=5000: health_state["value"])
    monkeypatch.setattr(
        gd_module.GroupDirectoryService,
        "_request",
        lambda self, port, token, account, path, **kw: {
            "account_id": account,
            "items": [{"user_id": "wxid_friend1", "nickname": "Friend 1"}],
            "total": 1,
        },
    )

    first = service.list(refresh=True)
    assert first["stale"] is False
    assert [item["user_id"] for item in first["items"]] == ["wxid_friend1"]

    # Transient unavailable must raise GroupDirectoryUnavailable, never return cached contacts.
    health_state["value"] = BridgeHealth(
        service_ready=True, status_available=False, hook_ready=False,
        wechat_logged_in=False, wechat_identity="",
    )
    with pytest.raises(GroupDirectoryUnavailable):
        service.list(refresh=False)

    # Account clearing must also reset subclass contact state.
    service._clear_current_account("wxid_alice", state_locked=False)
    assert service._contact_account == ""
    assert service._directory_snapshot is None
    assert service._contacts == {}


# ---------------------------------------------------------------------------
# Bug #5: Cross-shell rollback works after forwarded launch + Popen rollback
# ---------------------------------------------------------------------------


def test_bug05_shell_entry_cross_shell_rollback_and_apply_popen_rollback(tmp_path: Path, monkeypatch) -> None:
    spec = importlib.util.spec_from_file_location("shell_entry_bug05", ROOT / "scripts" / "shell_entry.py")
    assert spec and spec.loader
    shell_entry = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(shell_entry)

    install = tmp_path / "install"
    old_exe = install / "shells" / "shell-old" / "WeChatReBotShell.exe"
    new_exe = install / "shells" / "shell-new" / "WeChatReBotShell.exe"
    for exe in (old_exe, new_exe):
        exe.parent.mkdir(parents=True)
        exe.write_bytes(b"MZ")
    (install / "versions" / "1.0.34" / "manager" / "src" / "wechatrebot_manager").mkdir(parents=True)
    (install / "versions" / "1.0.35" / "manager" / "src" / "wechatrebot_manager").mkdir(parents=True)
    (install / "current.json").write_text(
        json.dumps({
            "schema_version": 1,
            "active": "1.0.35",
            "previous": "1.0.34",
            "shell_id": "shell-new",
            "previous_shell_id": "shell-old",
            "pending_update_id": "a" * 32,
            "pending_attempts": 1,
        }),
        encoding="utf-8",
    )

    spawned: list[tuple[Path, bool]] = []
    monkeypatch.setenv("WECHATREBOT_INSTALL_ROOT", str(install))
    monkeypatch.setenv("WECHATREBOT_SHELL_FORWARDED", "1")
    monkeypatch.delenv("WECHATREBOT_SHELL_ROLLBACK_FORWARDED", raising=False)
    monkeypatch.setattr(shell_entry.sys, "executable", str(new_exe))
    monkeypatch.setattr(shell_entry, "_is_normal_gui_launch", lambda argv, exe: True)
    monkeypatch.setattr(
        shell_entry,
        "_spawn_executable",
        lambda exe, argv, root, rollback=False: spawned.append((exe, rollback)),
    )
    import wechatrebot_manager.cli as cli_module

    monkeypatch.setattr(cli_module, "main", lambda *_a, **_kw: pytest.fail("should have spawned restored shell"))

    rc = shell_entry.main([])
    assert rc == 0
    assert spawned == [(old_exe, True)]
    updated_slot = json.loads((install / "current.json").read_text(encoding="utf-8"))
    assert updated_slot["active"] == "1.0.34"
    assert updated_slot["shell_id"] == "shell-old"

    # Also verify apply_ab_update rolls back current.json when subprocess.Popen fails.
    staged = install / "versions" / "1.0.36"
    (staged / "manager" / "src").mkdir(parents=True)
    (staged / "version-manifest.json").write_text(json.dumps({"schema_version": 1}), encoding="utf-8")
    (install / "current.json").write_text(
        json.dumps({"schema_version": 1, "active": "1.0.34", "shell_id": "shell-old"}), encoding="utf-8"
    )
    prepared = ab_update.PreparedABUpdate(
        release=SimpleNamespace(version="1.0.36", build=36, ab_release=None),
        slot_name="1.0.36",
        shell_id="shell-old",
        version_root=staged,
        shell_executable=old_exe,
        working_root=tmp_path / "work",
    )

    def fail_popen(*args, **kwargs):
        raise OSError("antivirus blocked spawn")

    monkeypatch.setattr(ab_update.subprocess, "Popen", fail_popen)
    with pytest.raises(OSError, match="antivirus blocked spawn"):
        ab_update.apply_ab_update(prepared, install)
    rolled = json.loads((install / "current.json").read_text(encoding="utf-8"))
    assert rolled["active"] == "1.0.34"


# ---------------------------------------------------------------------------
# Bug #6: rollback_stable skips placeholder ab_layered size mismatch
# ---------------------------------------------------------------------------


def test_bug06_rollback_stable_skips_ab_layered_placeholder(tmp_path: Path, monkeypatch) -> None:
    spec = importlib.util.spec_from_file_location("publish_gh_bug06", ROOT / "scripts" / "publish_github_release.py")
    assert spec and spec.loader
    pub = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(pub)

    manifest_file = tmp_path / "stable-1.0.35.json"
    manifest_file.write_text(json.dumps({"version": "1.0.35"}), encoding="utf-8")

    monkeypatch.setattr(pub, "download_asset", lambda *a, **kw: manifest_file)
    monkeypatch.setattr(pub, "_verify_signed_manifest", lambda *a, **kw: None)
    placeholder = SimpleNamespace(
        package_kind="ab_layered",
        package_url="https://example.invalid/code.zip",
        package_size=150_000_000,
        package_sha256="A" * 64,
    )
    monkeypatch.setattr(pub, "manifest_package_releases", lambda *a, **kw: (placeholder,))
    verified_public: list[str] = []
    verified_ab: list[bool] = []
    monkeypatch.setattr(pub, "verify_public_asset", lambda url, **kw: verified_public.append(url))
    monkeypatch.setattr(pub, "_verify_ab_release_assets", lambda *a, remote=False, **kw: verified_ab.append(remote))
    monkeypatch.setattr(pub, "upload_assets", lambda *a, **kw: None)
    monkeypatch.setattr(pub, "verify_stable_manifest", lambda *a, **kw: None)

    channel = SimpleNamespace(request_timeout_seconds=10)
    pub.rollback_stable("owner/repo", "1.0.35", channel=channel, work_root=tmp_path)
    assert verified_public == []
    assert verified_ab == [True]


# ---------------------------------------------------------------------------
# Bug #7: Thin-shell uninstall stages manager/src in %TEMP% and clears env
# ---------------------------------------------------------------------------


def test_bug07_thin_shell_uninstall_stages_manager_src_and_clears_env(tmp_path: Path, monkeypatch) -> None:
    install = tmp_path / "install"
    shell_dir = install / "shells" / "shell-abc"
    (shell_dir / "_internal").mkdir(parents=True)
    shell_exe = shell_dir / "WeChatReBotShell.exe"
    shell_exe.write_bytes(b"MZ")
    active_src = install / "versions" / "1.0.35" / "manager" / "src" / "wechatrebot_manager"
    active_src.mkdir(parents=True)
    (active_src / "__init__.py").write_text('__version__ = "1.0.35"\n', encoding="utf-8")
    (install / "current.json").write_text(
        json.dumps({"schema_version": 1, "active": "1.0.35", "shell_id": "shell-abc"}), encoding="utf-8"
    )
    (install / ".wechatrebot-install.json").write_text(
        json.dumps({"schema_version": 1, "state": "ready", "version": "1.0.35"}), encoding="utf-8"
    )

    plan = uninstaller.create_uninstall_plan(
        install,
        executable=shell_exe,
        temp_root=tmp_path / "temp",
    )
    working_dir = plan.plan_path.parent
    staged_src = working_dir / "versions" / "uninstall" / "manager" / "src" / "wechatrebot_manager" / "__init__.py"
    staged_current = working_dir / "current.json"
    assert staged_src.is_file()
    assert json.loads(staged_current.read_text(encoding="utf-8"))["active"] == "uninstall"

    captured_env: dict[str, str] = {}

    def fake_popen(cmd, **kwargs):
        captured_env.update(kwargs.get("env") or {})
        return SimpleNamespace(pid=4242)

    monkeypatch.setenv("WECHATREBOT_INSTALL_ROOT", str(install))
    monkeypatch.setenv("WECHATREBOT_VERSION_ROOT", str(install / "versions" / "1.0.35"))
    monkeypatch.setattr(uninstaller.subprocess, "Popen", fake_popen)
    uninstaller.launch_uninstall_helper(plan)
    assert "WECHATREBOT_INSTALL_ROOT" not in captured_env
    assert "WECHATREBOT_VERSION_ROOT" not in captured_env


# ---------------------------------------------------------------------------
# Bug #8: Forward NTP sync does not expire lease & slow wall clock allows events
# ---------------------------------------------------------------------------


def test_bug08_ntp_forward_jump_and_slow_wall_clock_allow_event(license_setup) -> None:
    client, _, clock, _ = license_setup
    # PC wall clock starts 200s behind server UTC (within signed request window).
    clock.wall = clock.server - 200
    activate(client)
    client.bind("wxid_customer")
    grant = client.authorize_run("wxid_customer")
    assert grant["can_run"] is True

    # Event using slow local wall clock right after Start is allowed;
    # event from before Start is still rejected.
    guard = RuntimeGuard(client.root, client=client, account_source=lambda: "wxid_customer")
    assert guard.allow_event({"post_type": "message", "self_id": "wxid_customer", "time": clock.wall}) is True
    assert guard.allow_event({"post_type": "message", "self_id": "wxid_customer", "time": clock.wall - 1}) is False

    # Windows NTP corrects PC clock forward by +3800s while only 10s actually passed.
    clock.wall = clock.server + 3610
    clock.mono += 10
    clock.server += 10
    snap = client.snapshot("wxid_customer")
    assert snap["state"] == "running" and snap["can_run"] is True
    assert snap["remaining_seconds"] >= 3580


# ---------------------------------------------------------------------------
# Bug #9: Diagnostics redacts AstrBot "key" & non-sk tokens + Unicode casefold
# ---------------------------------------------------------------------------


def test_bug09_diagnostics_redacts_provider_keys_and_unicode_casefold() -> None:
    sample = {
        "provider": [
            {"id": "glm", "key": ["glm-raw-secret-123", "other-secret"]},
            {"id": "gemini", "note": "AIzaSyAbCdEfGhIjKlMnOpQrStUvWxYz12345"},
            {"id": "search", "note": "tvly-abc1234567890"},
            {"id": "auth", "header": "Bearer eyJhbGciOiJIUzI1NiJ9.abcdef"},
        ]
    }
    redacted = diagnostics.redact_sensitive(sample)
    assert "glm-raw-secret-123" not in json.dumps(redacted)
    assert redacted["provider"][0]["key"] == "***REDACTED***"
    assert "AIza" not in redacted["provider"][1]["note"]
    assert "tvly-" not in redacted["provider"][2]["note"]
    assert "eyJhbGci" not in redacted["provider"][3]["header"]

    # Turkish dotted I expands under casefold(); replacement containing source must not loop.
    replaced = diagnostics._replace_case_insensitive("İ/Users/Alice/app", "/users/alice", "/users/alice_redacted")
    assert replaced == "İ/users/alice_redacted/app"


# ---------------------------------------------------------------------------
# Bug #10: Legacy definition_version=0 can be disabled & claim_due preserves running
# ---------------------------------------------------------------------------


def test_bug10_legacy_task_disable_and_claim_due_preserves_running(tmp_path: Path) -> None:
    store = TaskStore(tmp_path / "tasks.db")
    now = datetime(2026, 9, 14, 0, 0, tzinfo=timezone.utc)
    saved = store.save(
        {
            "account_id": "wxid_owner",
            "name": "Morning",
            "action": "text",
            "arguments": {"text": "hi"},
            "targets": [{"type": "private", "id": "wxid_friend"}],
            "schedule": {"kind": "daily", "time": "08:00", "timezone": "Asia/Shanghai"},
            "enabled": True,
            "draft": False,
        },
        now=now,
    )
    # Strip definition_version to simulate pre-metadata legacy row.
    with sqlite3.connect(store.path) as conn:
        row = conn.execute("SELECT payload FROM scheduled_tasks WHERE id=?", (saved["id"],)).fetchone()
        legacy = json.loads(row[0])
        legacy.pop("definition_version", None)
        conn.execute("UPDATE scheduled_tasks SET payload=? WHERE id=?", (json.dumps(legacy), saved["id"]))

    paused = store.set_enabled("wxid_owner", saved["id"], False, saved["revision"])
    assert paused["enabled"] is False
    assert paused["definition_version"] == 0
    with pytest.raises(ValueError, match="命令定义版本"):
        store.set_enabled("wxid_owner", saved["id"], True, paused["revision"])

    # Verify claim_due keeps status='running' when an earlier run is still active.
    active = store.save(
        {
            "account_id": "wxid_owner",
            "name": "Daily",
            "action": "text",
            "arguments": {"text": "ping"},
            "targets": [{"type": "private", "id": "wxid_friend"}],
            "schedule": {"kind": "daily", "time": "08:00", "timezone": "Asia/Shanghai"},
            "enabled": True,
            "draft": False,
        },
        now=now,
    )
    # 08:00 Asia/Shanghai == 00:00 UTC
    first_due = datetime(2026, 9, 15, 0, 0, tzinfo=timezone.utc)
    claimed = store.claim_due(first_due, "wxid_owner")
    assert len(claimed) == 1
    second_due = datetime(2026, 9, 16, 0, 0, tzinfo=timezone.utc)
    skipped = store.claim_due(second_due, "wxid_owner")
    assert skipped == []
    assert store.get("wxid_owner", active["id"])["status"] == "running"


# ---------------------------------------------------------------------------
# Bug #11: /send_raw_xml auth + send_voice forwards policy metadata
# ---------------------------------------------------------------------------


def test_bug11_send_raw_xml_auth_and_send_voice_policy_forwarding(office_bridge) -> None:
    import importlib

    pkg = office_bridge.app.__package__
    callback_server = importlib.import_module(f"{pkg}.callback_server")
    onebot_client = importlib.import_module(f"{pkg}.onebot_client")

    async def exercise_http():
        router = SimpleNamespace(handle=AsyncMock(return_value={"status": "ok"}))
        app = callback_server.create_callback_app(
            asyncio.Queue(),
            1024 * 1024,
            action_router=router,
            manager_query_token="secret-token-value-12345678901234",
        )
        async with TestClient(TestServer(app)) as client:
            body = {"to_wxid": "wxid_friend", "content": "<msg/>"}
            r_origin = await client.post(
                "/send_raw_xml",
                json=body,
                headers={"Origin": "https://evil.example", "X-WeChatReBot-Token": "secret-token-value-12345678901234"},
            )
            assert r_origin.status == 403

            r_unauth = await client.post("/send_raw_xml", json=body)
            assert r_unauth.status == 401

            r_ok = await client.post(
                "/send_raw_xml",
                json=body,
                headers={"X-WeChatReBot-Token": "secret-token-value-12345678901234"},
            )
            assert r_ok.status == 200
            router.handle.assert_awaited_once()

    asyncio.run(exercise_http())

    # Verify send_voice forwards _wechatrebot_delivery and _wechatrebot_wake.
    router = object.__new__(onebot_client.OneBotActionRouter)
    router.state = SimpleNamespace(bot_wxid="wxid_bot")
    captured: list[tuple[str, dict]] = []

    async def fake_send_message(action, params, echo):
        captured.append((action, dict(params)))
        return {"status": "ok", "retcode": 0, "data": {}}

    router._send_message = fake_send_message
    asyncio.run(
        router._handle_current_account(
            {
                "action": "send_voice",
                "params": {
                    "group_id": "12345@chatroom",
                    "file": "hello.mp3",
                    "_wechatrebot_delivery": "reply",
                    "_wechatrebot_wake": True,
                },
            }
        )
    )
    assert len(captured) == 1
    assert captured[0][1]["group_id"] == "12345@chatroom"
    assert captured[0][1]["_wechatrebot_delivery"] == "reply"
    assert captured[0][1]["_wechatrebot_wake"] is True


# ---------------------------------------------------------------------------
# Bug #12: Emoji skips empty native download, voice XML fallback, retry_read=False
# ---------------------------------------------------------------------------


def test_bug12_emoji_skip_voice_xml_fallback_and_retry_read_false(office_bridge, tmp_path: Path) -> None:
    app = object.__new__(office_bridge.app.BridgeApplication)
    app.state = office_bridge.app.BridgeState(600, 256)
    app._active_native_downloads = 0
    app._native_download_generation = 0
    app.settings = SimpleNamespace(media_root=tmp_path, media_max_bytes=1024 * 1024, request_timeout_seconds=0.1)

    download_img = AsyncMock()
    download_voice = AsyncMock()
    app.hook = SimpleNamespace(download_image=download_img, download_voice=download_voice)

    # Emoji XML without buffer skips /api/download_img completely.
    emoji_event = office_bridge.models.NormalizedEvent(
        kind="message",
        message_type=47,
        message_id="9001",
        sender_id="sender",
        conversation_id="room@chatroom",
        raw={"data": {"totalLen": 0, "content": '<msg><emoji md5="deadbeef" /></msg>'}},
    )
    res_emoji = asyncio.run(app._prepare_inbound_media(emoji_event))
    assert res_emoji.media_path is None
    download_img.assert_not_awaited()

    # Voice message without top-level length falls back to <voicemsg length="..."> XML.
    captured_voice_payload: list[dict] = []

    async def fake_voice_dl(payload):
        captured_voice_payload.append(dict(payload))
        Path(payload["path"]).write_bytes(b"v" * 2048)

    app.hook = SimpleNamespace(download_image=download_img, download_voice=fake_voice_dl)
    voice_event = office_bridge.models.NormalizedEvent(
        kind="message",
        message_type=34,
        message_id="9002",
        sender_id="sender",
        conversation_id="room@chatroom",
        raw={"data": {"content": '<msg><voicemsg length="2048" voicelength="3500" /></msg>'}},
    )
    res_voice = asyncio.run(app._prepare_inbound_media(voice_event))
    assert res_voice.media_path is not None
    assert captured_voice_payload[0]["length"] == "2048"

    # HookClient download_image and download_voice must pass retry_read=False.
    import importlib

    hook_client = importlib.import_module(f"{office_bridge.app.__package__}.hook_client")
    hook = hook_client.HookClient("http://127.0.0.1:19088", SimpleNamespace())
    hook._post = AsyncMock(return_value={})
    asyncio.run(hook.download_image({"path": "a.jpg"}))
    assert hook._post.await_args.kwargs["retry_read"] is False
    asyncio.run(hook.download_voice({"path": "a.silk"}))
    assert hook._post.await_args.kwargs["retry_read"] is False


# ---------------------------------------------------------------------------
# Bug #13: WebUI scoping, plugin_webui dead secret branch / race / notice, filter reset
# ---------------------------------------------------------------------------


def test_bug13_webui_frontend_fixes() -> None:
    features_js = (ROOT / "src/wechatrebot_manager/app_webui/features.js").read_text(encoding="utf-8")
    assert '$$(".secret-reveal", featureForm || detailRoot)' in features_js
    assert '$$(".group-field-button", featureForm || detailRoot)' in features_js
    assert '$$(".config-input[data-type=\'bool\']", featureForm || detailRoot)' in features_js
    assert '$$(".config-tabs button", detailRoot)' in features_js

    plugin_js = (ROOT / "src/wechatrebot_manager/plugin_webui/app.js").read_text(encoding="utf-8")
    assert "selectLoad: 0" in plugin_js
    assert "const loadId = ++state.selectLoad;" in plugin_js
    assert "if (loadId !== state.selectLoad || state.currentId !== moduleName) return;" in plugin_js
    assert "} else if (isSecret(key, schema)) {" not in plugin_js
    assert 'reveal.className = "secret-toggle";' in plugin_js

    plugin_html = (ROOT / "src/wechatrebot_manager/plugin_webui/index.html").read_text(encoding="utf-8")
    assert plugin_html.index('id="notice"') < plugin_html.index('id="detail-view"')

    scheduled_js = (ROOT / "src/wechatrebot_manager/app_webui/scheduled-tasks.js").read_text(encoding="utf-8")
    inv_start = scheduled_js.index("function invalidateScheduledContext")
    inv_end = scheduled_js.index("async function loadScheduledData", inv_start)
    assert "state.scheduledChatFilter = null;" in scheduled_js[inv_start:inv_end]


# ---------------------------------------------------------------------------
# Bug #14: ScheduleService._connect closes SQLite handle on exit
# ---------------------------------------------------------------------------


def test_bug14_schedules_connect_closes_sqlite_connection(tmp_path: Path) -> None:
    db = tmp_path / "app" / "astrbot" / "data" / "data_v4.db"
    db.parent.mkdir(parents=True)
    init = sqlite3.connect(db)
    init.execute("CREATE TABLE cron_jobs (job_id TEXT PRIMARY KEY)")
    init.commit()
    init.close()

    svc = ScheduleService(tmp_path)
    with svc._connect() as conn:
        assert conn.execute("SELECT 1").fetchone()[0] == 1
    with pytest.raises(sqlite3.ProgrammingError):
        conn.execute("SELECT 1")
    # On Windows, an unclosed SQLite handle would raise PermissionError here.
    db.unlink()
    assert not db.exists()


# ---------------------------------------------------------------------------
# Bug #15: chat_history SQLite URI encoding + immediate cache invalidation
# ---------------------------------------------------------------------------


def test_bug15_chat_history_uri_special_chars_and_cache_invalidation(tmp_path: Path, monkeypatch) -> None:
    install = tmp_path / "bot#1%20dir"
    bridge_db = install / "app" / "bridge" / "var" / "message-history.db"
    bridge_db.parent.mkdir(parents=True)
    src = sqlite3.connect(bridge_db)
    src.execute(
        """
        CREATE TABLE messages (
            id INTEGER PRIMARY KEY, account_id TEXT, session_id TEXT, role TEXT,
            content TEXT, sender_id TEXT, sender_name TEXT, group_id TEXT,
            timestamp REAL, metadata TEXT
        )
        """
    )
    src.execute(
        "INSERT INTO messages VALUES (1, 'wxid_me', 'wxid_peer', 'user', 'hello', 'wxid_peer', 'Peer', '', 1700000000.0, '{}')"
    )
    src.commit()
    src.close()

    service = ChatHistoryService(install)
    assert service.sync(strict=True) == 1

    # Freeze file stat revision to simulate same-tick NTFS timestamp granularity.
    monkeypatch.setattr(service._query_cache, "_revision", lambda: (service._query_cache._generation, ("frozen",)))
    before = service.conversations(account_id="wxid_me")
    assert len(before["items"]) == 1

    deleted = service.delete_conversation("wxid_peer", account_id="wxid_me")
    assert deleted == 1
    after = service.conversations(account_id="wxid_me")
    assert after["items"] == []


# ---------------------------------------------------------------------------
# Bug #16: ProcessSupervisor.stop_names cleans up descendants on Windows fallback
# ---------------------------------------------------------------------------


def test_bug16_stop_names_cleans_up_descendants_on_windows_fallback(monkeypatch) -> None:
    if os.name != "nt":
        pytest.skip("Windows-specific CTRL_BREAK_EVENT fallback")

    terminated_trees: list[int] = []

    class FakeProcess:
        pid = 98765

        def __init__(self) -> None:
            self.stopped = False

        def poll(self):
            return 0 if self.stopped else None

        def send_signal(self, _sig):
            raise OSError(6, "invalid handle")

        def terminate(self):
            self.stopped = True

        def wait(self, timeout=None):
            return 0

    monkeypatch.setattr(uninstaller, "_terminate_process_descendants", lambda pid, **kw: terminated_trees.append(pid))
    monkeypatch.setattr(launcher, "process_identity", lambda pid: None)
    spec = launcher.ServiceSpec(
        name="bridge",
        argv=("python",),
        cwd=Path("."),
        log_file=Path("bridge.log"),
        ready_host="127.0.0.1",
        ready_port=5000,
        ready_timeout_seconds=5.0,
        environment={},
    )
    supervisor = launcher.ProcessSupervisor([spec])
    supervisor.running = [launcher.RunningService(spec=spec, process=FakeProcess(), log_handle=io.StringIO())]
    supervisor.stop_names(("bridge",), timeout_seconds=1)
    assert terminated_trees == [98765]


# ---------------------------------------------------------------------------
# Bug #17: read_file_version configures ctypes prototypes & guards null/short ptr
# ---------------------------------------------------------------------------


def test_bug17_read_file_version_ctypes_prototypes_and_null_guard(tmp_path: Path, monkeypatch) -> None:
    if os.name != "nt":
        pytest.skip("Windows-only version.dll API")

    fake_exe = tmp_path / "WeChat.exe"
    fake_exe.write_bytes(b"MZ")

    class FakeFn:
        def __init__(self, impl):
            self.impl = impl
            self.argtypes = None
            self.restype = None

        def __call__(self, *args):
            return self.impl(*args)

    class FakeVersionDll:
        def __init__(self):
            self.GetFileVersionInfoSizeW = FakeFn(lambda path, handle: 64)
            self.GetFileVersionInfoW = FakeFn(lambda path, handle, size, buf: 1)
            # Succeeds, but leaves value ptr NULL / length=0.
            self.VerQueryValueW = FakeFn(lambda buf, sub, ptr_ref, len_ref: 1)

    dll = FakeVersionDll()
    monkeypatch.setattr(ctypes, "WinDLL", lambda name, **kw: dll)
    assert wechat_path.read_file_version(fake_exe) is None
    assert dll.GetFileVersionInfoSizeW.argtypes is not None
    assert dll.GetFileVersionInfoW.argtypes is not None
    assert dll.VerQueryValueW.argtypes is not None


# ---------------------------------------------------------------------------
# Bug #18: check_for_update retries SSL EOF + cleanup removes superseded pending
# ---------------------------------------------------------------------------


def test_bug18_update_check_retries_ssl_eof_and_cleans_superseded_pending(tmp_path: Path, monkeypatch) -> None:
    attempts = 0
    manifest_bytes = json.dumps({"schema_version": 1, "version": "1.0.35"}).encode("utf-8")

    class FakeResponse:
        def __init__(self):
            self._buf = io.BytesIO(manifest_bytes)

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def geturl(self):
            return "https://updates.example.test/stable.json"

        def read(self, n=-1):
            return self._buf.read(n)

    def flaky_urlopen(req, timeout=10):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise OSError("[SSL: UNEXPECTED_EOF_WHILE_READING]")
        return FakeResponse()

    monkeypatch.setattr(updates.urllib.request, "urlopen", flaky_urlopen)
    monkeypatch.setattr(updates.time, "sleep", lambda _s: None)
    monkeypatch.setattr(updates, "parse_update_manifest", lambda *a, **kw: None)
    channel = updates.UpdateChannel(
        manifest_url="https://updates.example.test/stable.json",
        channel="stable",
        key_id="k",
        public_key=b"\x00" * 32,
    )
    monkeypatch.setattr(updates, "_safe_https_url", lambda url: url)
    assert updates.check_for_update(channel, current_version="1.0.35") is None
    assert attempts == 2

    # HTTP 404 must fail immediately without retrying.
    attempts = 0

    def fail_404(req, timeout=10):
        nonlocal attempts
        attempts += 1
        raise urllib.error.HTTPError(req.full_url, 404, "Not Found", {}, None)

    monkeypatch.setattr(updates.urllib.request, "urlopen", fail_404)
    with pytest.raises(updates.UpdateError):
        updates.check_for_update(channel, current_version="1.0.35")
    assert attempts == 1

    # Superseded .pending-1.0.34-* (even with cache receipt!) is removed immediately,
    # while newer .pending-1.0.36-* is preserved.
    old_pending = tmp_path / "updates" / ".pending-1.0.34-aaaa"
    new_pending = tmp_path / "updates" / ".pending-1.0.36-bbbb"
    old_pending.mkdir(parents=True)
    new_pending.mkdir(parents=True)
    (old_pending / "prepared-update.json").write_text('{"version":"1.0.34"}', encoding="utf-8")
    (new_pending / "partial.zip").write_bytes(b"downloading")

    removed = updates.cleanup_stale_update_workdirs(tmp_path, current_version="1.0.35")
    assert removed == 1
    assert not old_pending.exists()
    assert new_pending.exists()
