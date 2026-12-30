"""Unit and staged integration tests for WeChat 4.2.2.13 (vxapi.dll) dual-version support."""
from __future__ import annotations

import asyncio
import base64
import ctypes
import hashlib
import importlib
import importlib.util
import json
from pathlib import Path
import shutil
import struct
import subprocess
import sys
from types import SimpleNamespace

from PIL import Image
import pytest

from wechatrebot_manager import environment, launcher, runtime_config, runtime_status, wechat_path
from wechatrebot_manager.launcher import ProcessIdentity, build_service_specs, capture_update_wechat_process
from wechatrebot_manager.wechat_path import (
    HOOK_BACKEND_LEGACY_41827,
    HOOK_BACKEND_VXAPI_42213,
    SUPPORTED_WECHAT_VERSIONS,
    WechatExecutable,
    hook_backend_for_version,
    validate_wechat_executable,
)


ROOT = Path(__file__).parents[1]


def _stage_patched_bridge(tmp_path: Path) -> Path:
    """Materialize vendor bridge + commercial modules + all bridge patches."""
    bridge_root = tmp_path / "bridge"
    shutil.copytree(ROOT / "vendor" / "hook_41827_astrbot_bridge", bridge_root)
    for shared_name in ("task_store.py", "customer_logs.py"):
        shutil.copy2(
            ROOT / "src" / "wechatrebot_manager" / shared_name,
            bridge_root / "src" / "hook_bridge" / shared_name,
        )
    for module in (ROOT / "runtime" / "hook_bridge_vxapi").glob("*.py"):
        shutil.copy2(module, bridge_root / "src" / "hook_bridge" / module.name)
    subprocess.run(["git", "init", "-q"], cwd=bridge_root, check=True)
    for patch in sorted((ROOT / "patches").glob("hook-bridge-*.patch")):
        subprocess.run(
            ["git", "apply", "--ignore-space-change", "-p2", str(patch)],
            cwd=bridge_root,
            check=True,
        )
    return bridge_root


@pytest.fixture(scope="module")
def staged_bridge_modules(tmp_path_factory: pytest.TempPathFactory):
    stage = _stage_patched_bridge(tmp_path_factory.mktemp("vxapi-bridge"))
    src_path = str(stage / "src")
    previous = {k: v for k, v in sys.modules.items() if k == "hook_bridge" or k.startswith("hook_bridge.")}
    for key in list(previous):
        sys.modules.pop(key, None)
    sys.path.insert(0, src_path)
    try:
        mods = SimpleNamespace(
            root=stage,
            app=importlib.import_module("hook_bridge.app"),
            config=importlib.import_module("hook_bridge.config"),
            models=importlib.import_module("hook_bridge.models"),
            onebot_client=importlib.import_module("hook_bridge.onebot_client"),
            state=importlib.import_module("hook_bridge.state"),
            vxapi_runtime=importlib.import_module("hook_bridge.vxapi_runtime"),
            vxapi_launcher=importlib.import_module("hook_bridge.vxapi_launcher"),
            vxapi_media=importlib.import_module("hook_bridge.vxapi_media"),
            vxapi_events=importlib.import_module("hook_bridge.vxapi_events"),
            vxapi_client=importlib.import_module("hook_bridge.vxapi_client"),
        )
        yield mods
    finally:
        if src_path in sys.path:
            sys.path.remove(src_path)
        for key in list(sys.modules):
            if key == "hook_bridge" or key.startswith("hook_bridge."):
                sys.modules.pop(key, None)
        sys.modules.update(previous)


def _wechat_pe(path: Path, machine: int = 0x8664) -> None:
    payload = bytearray(256)
    payload[:2] = b"MZ"
    struct.pack_into("<I", payload, 0x3C, 0x80)
    payload[0x80:0x84] = b"PE\x00\x00"
    struct.pack_into("<H", payload, 0x84, machine)
    path.write_bytes(payload)


def _sample_png_bytes() -> bytes:
    from io import BytesIO

    buf = BytesIO()
    Image.new("RGBA", (24, 24), (20, 120, 220, 180)).save(buf, format="PNG")
    return buf.getvalue()


# ---------------------------------------------------------------------------
# 1. Manager dual-version detection, config, launcher integrity & update stop
# ---------------------------------------------------------------------------


def test_wechat_path_supports_both_42213_and_41827(tmp_path: Path, monkeypatch) -> None:
    assert "4.2.2.13" in SUPPORTED_WECHAT_VERSIONS
    assert "4.1.8.27" in SUPPORTED_WECHAT_VERSIONS
    assert hook_backend_for_version("4.2.2.13") == HOOK_BACKEND_VXAPI_42213
    assert hook_backend_for_version("4.1.8.27") == HOOK_BACKEND_LEGACY_41827
    assert hook_backend_for_version(None) == HOOK_BACKEND_LEGACY_41827

    exe = tmp_path / "Weixin.exe"
    _wechat_pe(exe, 0x8664)
    monkeypatch.setattr(wechat_path, "read_file_version", lambda _p: "4.2.2.13")
    res = validate_wechat_executable(exe)
    assert res.supported and res.version == "4.2.2.13"


def test_environment_prefers_42213_when_multiple_supported_versions_exist(tmp_path: Path) -> None:
    p_old = tmp_path / "a_old" / "Weixin.exe"
    p_new = tmp_path / "z_new" / "Weixin.exe"
    discovered = (
        WechatExecutable(p_old, "4.1.8.27", "auto", ()),
        WechatExecutable(p_new, "4.2.2.13", "auto", ()),
    )
    env = environment.inspect_wechat_environment(
        tmp_path,
        discoverer=lambda: discovered,
        process_probe=lambda: (),
    )
    assert env.ready is True
    assert env.version == "4.2.2.13"
    assert Path(env.path) == p_new


def test_runtime_config_writes_vxapi_backend_for_42213_and_legacy_for_41827(tmp_path: Path) -> None:
    wechat = tmp_path / "Weixin.exe"
    wechat.write_bytes(b"placeholder")

    install_new = tmp_path / "install-42213"
    runtime_config.write_runtime_configs(install_new, wechat, wechat_version="4.2.2.13")
    bridge_new = json.loads((install_new / "app/bridge/config.json").read_text("utf-8"))
    assert bridge_new["hook_backend"] == "vxapi_42213"
    assert bridge_new["hook_dll_path"] == "vendor/hook/vxapi.dll"

    install_old = tmp_path / "install-41827"
    runtime_config.write_runtime_configs(install_old, wechat, wechat_version="4.1.8.27")
    bridge_old = json.loads((install_old / "app/bridge/config.json").read_text("utf-8"))
    assert bridge_old["hook_backend"] == "legacy_41827"
    assert bridge_old["hook_dll_path"] == "vendor/hook/libGLESv1-c2c-video-v2.dll"


def test_launcher_integrity_verifies_vxapi_dll_and_requires_it_for_42213(tmp_path: Path) -> None:
    (tmp_path / "runtime/python").mkdir(parents=True)
    (tmp_path / "runtime/python/python.exe").write_bytes(b"py")
    (tmp_path / "runtime/ffmpeg/bin").mkdir(parents=True)
    (tmp_path / "runtime/ffmpeg/bin/ffmpeg.exe").write_bytes(b"ff")
    (tmp_path / "runtime/ffmpeg/bin/ffprobe.exe").write_bytes(b"fp")
    (tmp_path / "app/astrbot/data").mkdir(parents=True)
    (tmp_path / "app/astrbot/.astrbot").touch()
    (tmp_path / "app/astrbot/data/cmd_config.json").write_text("{}")
    pkg = tmp_path / "app/bridge/src/hook_bridge"
    pkg.mkdir(parents=True)
    (pkg / "__init__.py").write_text("")
    (pkg / "__main__.py").write_text("")
    (tmp_path / "app/bridge/config.json").write_text(
        json.dumps({"hook_backend": "vxapi_42213", "hook_dll_path": "vendor/hook/vxapi.dll"})
    )
    hook = tmp_path / "app/bridge/vendor/hook"
    hook.mkdir(parents=True)
    (hook / "x64 inject.exe").write_bytes(b"inj")
    (hook / "libGLESv1-c2c-video-v2.dll").write_bytes(b"old")
    (hook / "vxapi.dll").write_bytes(b"new-vxapi")
    legal = tmp_path / "legal"
    legal.mkdir()

    # Missing vxapi entry in manifest must fail when hook_backend is vxapi_42213.
    (legal / "hook-binaries.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "files": [
                    {"path": "hook/x64 inject.exe", "sha256": hashlib.sha256(b"inj").hexdigest().upper()},
                    {"path": "hook/libGLESv1-c2c-video-v2.dll", "sha256": hashlib.sha256(b"old").hexdigest().upper()},
                ],
            }
        )
    )
    with pytest.raises(ValueError, match="vxapi.dll"):
        build_service_specs(tmp_path)

    # Adding vxapi entry validates all 3 binaries.
    (legal / "hook-binaries.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "files": [
                    {"path": "hook/x64 inject.exe", "sha256": hashlib.sha256(b"inj").hexdigest().upper()},
                    {"path": "hook/libGLESv1-c2c-video-v2.dll", "sha256": hashlib.sha256(b"old").hexdigest().upper()},
                    {"path": "hook/vxapi.dll", "sha256": hashlib.sha256(b"new-vxapi").hexdigest().upper()},
                ],
            }
        )
    )
    _, bridge = build_service_specs(tmp_path)
    assert (hook / "vxapi.dll") in bridge.required_files
    assert (hook / "vxapi.dll", hashlib.sha256(b"new-vxapi").hexdigest().upper()) in bridge.required_hashes


def test_capture_update_wechat_process_reads_verified_vxapi_record(tmp_path: Path, monkeypatch) -> None:
    from wechatrebot_manager import uninstaller, windows_file_holders

    var_dir = tmp_path / "app/bridge/var"
    var_dir.mkdir(parents=True)
    record_path = var_dir / "attached-wechat.json"
    record_path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "backend": "vxapi_42213",
                "pid": 27980,
                "creation_time": 987654321,
                "executable": str(tmp_path / "Weixin.exe"),
            }
        ),
        encoding="utf-8",
    )
    identity = ProcessIdentity(str(tmp_path / "Weixin.exe"), 987654321)
    monkeypatch.setattr(uninstaller, "_iter_windows_process_ids", lambda **_: (27980,))
    monkeypatch.setattr(uninstaller, "_process_module_paths", lambda pid, **_: ())
    monkeypatch.setattr(launcher, "process_identity", lambda pid: identity if pid == 27980 else None)
    monkeypatch.setattr(windows_file_holders, "file_holders", lambda files: ())

    captured = capture_update_wechat_process(tmp_path, required=True)
    assert captured == (27980, identity)

    # Mismatched creation_time (PID reused) must NOT be captured.
    reused = ProcessIdentity(str(tmp_path / "Weixin.exe"), 111111111)
    monkeypatch.setattr(launcher, "process_identity", lambda pid: reused if pid == 27980 else None)
    assert capture_update_wechat_process(tmp_path, required=False) is None


def test_sync_signed_hook_metadata_supports_four_roles(tmp_path: Path) -> None:
    script = ROOT / "scripts" / "sync_signed_hook_metadata.py"
    spec = importlib.util.spec_from_file_location("sync_signed_hook_metadata_test", script)
    assert spec and spec.loader
    syncer = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(syncer)

    release = tmp_path / "release"
    release.mkdir()
    mgr = tmp_path / "mgr.json"
    mgr.write_text(json.dumps({"manager_version": "1.0.64", "signed": False}))
    files = [
        {"role": "injector", "path": "hook/x64 inject.exe", "sha256": "0" * 64},
        {"role": "hook-library-c2c-video-patched", "path": "hook/libGLESv1.dll", "sha256": "0" * 64},
        {"role": "hook-library-vxapi-42213", "path": "hook/vxapi.dll", "sha256": "0" * 64},
    ]
    (release / "hook-binaries.json").write_text(json.dumps({"files": files}))
    (release / "source-manifest.json").write_text(
        json.dumps({"entries": [{"source": f["path"], "sha256": "0" * 64} for f in files]})
    )
    hashes = {
        "manager": "A" * 64,
        "injector": "B" * 64,
        "hook-library": "C" * 64,
        "hook-library-vxapi": "D" * 64,
    }
    (release / "signing-evidence.json").write_text(
        json.dumps(
            {
                "release_version": "1.0.64",
                "status": "valid",
                "all_signatures_valid": True,
                "files": [
                    {
                        "role": role,
                        "size": 100 + i,
                        "sha256": digest,
                        "authenticode_status": "Valid",
                        "signer_thumbprint": "E" * 40,
                        "timestamp_thumbprint": "F" * 40,
                    }
                    for i, (role, digest) in enumerate(hashes.items())
                ],
            }
        )
    )
    assert syncer.main(["--root", str(tmp_path), "--manager-build-manifest", str(mgr)]) == 0
    updated = json.loads((release / "hook-binaries.json").read_text("utf-8"))
    by_role = {item["role"]: item["sha256"] for item in updated["files"]}
    assert by_role["hook-library-vxapi-42213"] == hashes["hook-library-vxapi"]


def test_probe_bridge_health_parses_vxapi_fields(monkeypatch) -> None:
    payload = json.dumps(
        {
            "service_ready": True,
            "status_available": True,
            "hook_ready": True,
            "hook_backend": "vxapi_42213",
            "wechat_logged_in": True,
            "wechat_identity": "wxid_bot",
            "upstream_connected": True,
            "heartbeat_fresh": True,
            "wechat_pid": 27980,
            "wechat_creation_time": 123456789,
        }
    ).encode("utf-8")

    class _Resp:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self, _n=-1):
            return payload

    monkeypatch.setattr(runtime_status, "urlopen", lambda req, timeout=2.0: _Resp())
    health = runtime_status.probe_bridge_health()
    assert health.connected is True
    assert health.hook_backend == "vxapi_42213"
    assert health.wechat_pid == 27980
    assert health.wechat_creation_time == 123456789


# ---------------------------------------------------------------------------
# 2. vxapi_runtime: ctypes lifecycle, trace correlation & push events
# ---------------------------------------------------------------------------


class _FakeVxDll:
    """In-memory mock of vxapi.dll C exports for deterministic runtime tests."""

    def __init__(self) -> None:
        self.initialized = False
        self.attached_pids: list[int] = []
        self.sent_commands: list[tuple[int, dict]] = []
        self.unloaded_all = False
        self._on_data_fn = None
        self._on_leave_fn = None
        self.command_responder = None

    def VX_Init(self, on_enter, on_leave, on_data) -> int:
        if not on_data or not on_enter:
            return 2
        if self.initialized:
            return 4
        self.initialized = True
        cb_type = ctypes.CFUNCTYPE(None, ctypes.c_size_t, ctypes.c_void_p, ctypes.c_size_t, ctypes.c_size_t)
        self._on_data_fn = cb_type(on_data.value)
        self._on_leave_fn = cb_type(on_leave.value)
        return 0

    def VX_AttachByPid(self, pid: int) -> int:
        if not self.initialized:
            return 3
        self.attached_pids.append(int(pid))
        self.emit_data(1, {"type": 1001, "data": {"pid": int(pid)}})
        return 0

    def VX_SendCommand(self, client_id: int, raw_json: bytes) -> int:
        if client_id != 1:
            return 1
        req = json.loads(raw_json.decode("utf-8"))
        self.sent_commands.append((client_id, req))
        if callable(self.command_responder):
            resp = self.command_responder(req)
            if resp is not None:
                self.emit_data(client_id, resp)
        return 0

    def VX_UnloadAll(self) -> int:
        self.unloaded_all = True
        return 0

    def emit_data(self, client_id: int, payload: dict) -> None:
        assert self._on_data_fn is not None
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        buf = ctypes.create_string_buffer(raw)
        self._on_data_fn(client_id, ctypes.addressof(buf), len(raw), 0)

    def emit_leave(self, client_id: int) -> None:
        assert self._on_leave_fn is not None
        self._on_leave_fn(client_id, 0, 0, 0)


@pytest.mark.asyncio
async def test_vxapi_runtime_init_attach_trace_and_push_events(
    staged_bridge_modules, tmp_path: Path
) -> None:
    fake = _FakeVxDll()
    received_events: list[tuple[int, dict]] = []
    left_clients: list[int] = []

    def respond(req: dict):
        return {
            "type": req["type"],
            "trace": req["trace"],
            "ok": True,
            "ret": 0,
            "msg": "提交成功",
            "data": {"echo": req["data"]},
        }

    fake.command_responder = respond
    rt = staged_bridge_modules.vxapi_runtime.VxApiRuntime(
        tmp_path / "vxapi.dll",
        on_event=lambda cid, ev: received_events.append((cid, ev)),
        on_leave=lambda cid: left_clients.append(cid),
        dll_loader=lambda _p: fake,
    )

    cid = await rt.attach_pid(27980, timeout_seconds=5.0)
    assert cid == 1
    assert rt.is_ready is True
    assert fake.attached_pids == [27980]

    resp = await rt.send_command(10103, {"k": "v"})
    assert resp["ok"] is True and resp["ret"] == 0
    assert resp["data"]["echo"] == {"k": "v"}

    fake.emit_data(1, {"type": 2001, "data": {"msg": "hi", "wx_type": 1}})
    await asyncio.sleep(0.05)
    assert any(ev["type"] == 2001 for _, ev in received_events)

    fake.emit_leave(1)
    await asyncio.sleep(0.05)
    assert left_clients == [1]
    assert rt.is_ready is False

    rt.close()
    assert fake.unloaded_all is True


# ---------------------------------------------------------------------------
# 3. vxapi_launcher: forced multi-instance & personal WeChat isolation
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_vxapi_launcher_forces_new_instance_and_never_hijacks_existing(
    staged_bridge_modules, tmp_path: Path
) -> None:
    mod = staged_bridge_modules.vxapi_launcher
    wechat_exe = tmp_path / "Weixin.exe"
    wechat_exe.write_bytes(b"exe")

    existing = {100: mod.ProcessSnapshot(100, str(wechat_exe), 1000)}
    polls = [
        existing,
        {**existing, 200: mod.ProcessSnapshot(200, str(wechat_exe), 2000)},
    ]
    poll_idx = {"i": 0}
    released: list[tuple[int, ...]] = []

    def snap():
        idx = min(poll_idx["i"], len(polls) - 1)
        poll_idx["i"] += 1
        return polls[idx]

    launched = await mod.launch_dedicated_wechat(
        wechat_exe,
        timeout_seconds=2.0,
        poll_interval_seconds=0.01,
        snapshot_fn=snap,
        release_mutex_fn=lambda pids: released.append(tuple(pids)) or mod.MutexReleaseReport(closed_count=1, scanned_pids=tuple(pids)),
        window_probe_fn=lambda pids: {p: 0xABCD for p in pids if p == 200},
        spawn_fn=lambda _p: SimpleNamespace(pid=200),
    )
    assert released == [(100,)]
    assert launched.pid == 200
    assert launched.creation_time == 2000

    # Strict isolation: when mutex release hits ACCESS_DENIED and no new PID spawns,
    # launcher MUST fail instead of attaching to existing personal WeChat PID 100.
    with pytest.raises(mod.VxApiLaunchError, match="拒绝附着现有微信"):
        await mod.launch_dedicated_wechat(
            wechat_exe,
            timeout_seconds=0.1,
            poll_interval_seconds=0.02,
            snapshot_fn=lambda: existing,
            release_mutex_fn=lambda pids: mod.MutexReleaseReport(
                closed_count=0, access_denied_pids=(100,), scanned_pids=tuple(pids)
            ),
            window_probe_fn=lambda pids: {p: 0x1234 for p in pids},
            spawn_fn=lambda _p: SimpleNamespace(pid=999),
        )


# ---------------------------------------------------------------------------
# 4. vxapi_events: normalization of 1003/1004/2001/3001/3005/3006
# ---------------------------------------------------------------------------


def test_vxapi_events_normalization(staged_bridge_modules) -> None:
    norm = staged_bridge_modules.vxapi_events.normalize_vxapi_event

    # 1003 login
    ev = norm({"type": 1003, "data": {"wxid": "wxid_bot", "nickname": "小妹", "avatar": "http://a/1"}})[0]
    assert ev.kind == "login" and ev.account_id == "wxid_bot" and ev.sender_name == "小妹"

    # 1004 logout
    ev = norm({"type": 1004, "data": {"wxid": "wxid_bot"}}, current_bot_wxid="wxid_bot")[0]
    assert ev.kind == "logout" and ev.account_id == "wxid_bot"

    # 2001 group text with @
    ev = norm(
        {
            "type": 2001,
            "data": {
                "from_wxid": "wxid_alice",
                "to_wxid": "wxid_bot",
                "room_wxid": "123@chatroom",
                "wx_type": 1,
                "msg": "@小妹 你好",
                "raw_msg": "",
                "at_user_list": ["wxid_bot"],
                "create_time": 1700000000,
                "msg_id": "11",
                "new_msg_id": "99999",
                "self_sent": False,
            },
        },
        current_bot_wxid="wxid_bot",
    )[0]
    assert ev.kind == "message"
    assert ev.conversation_id == "123@chatroom"
    assert ev.sender_id == "wxid_alice"
    assert ev.mentions == ("wxid_bot",)
    assert ev.message_id == "99999"

    # 2001 self_sent ignored
    ev = norm(
        {
            "type": 2001,
            "data": {
                "from_wxid": "wxid_bot",
                "to_wxid": "wxid_alice",
                "room_wxid": "",
                "wx_type": 1,
                "msg": "echo",
                "raw_msg": "",
                "at_user_list": [],
                "self_sent": True,
            },
        },
        current_bot_wxid="wxid_bot",
    )[0]
    assert ev.kind == "ignored"

    # 2001 pat targeting bot -> [拍一拍]
    ev = norm(
        {
            "type": 2001,
            "data": {
                "from_wxid": "123@chatroom",
                "to_wxid": "wxid_bot",
                "room_wxid": "123@chatroom",
                "wx_type": 10002,
                "msg": "",
                "raw_msg": "<sysmsg type='pat'><pat><fromusername>wxid_bob</fromusername><pattedusername>wxid_bot</pattedusername></pat></sysmsg>",
                "new_msg_id": "777",
                "self_sent": False,
            },
        },
        current_bot_wxid="wxid_bot",
    )[0]
    assert ev.kind == "message" and ev.content == "[拍一拍]" and ev.sender_id == "wxid_bob" and ev.mentions == ("wxid_bot",)

    # 2001 revoke -> history even when self_sent=True
    ev = norm(
        {
            "type": 2001,
            "data": {
                "from_wxid": "wxid_bot",
                "to_wxid": "wxid_alice",
                "room_wxid": "",
                "wx_type": 10002,
                "msg": "",
                "raw_msg": "<sysmsg type='revokemsg'><revokemsg><newmsgid>888</newmsgid></revokemsg></sysmsg>",
                "new_msg_id": "889",
                "self_sent": True,
            },
        },
        current_bot_wxid="wxid_bot",
    )[0]
    assert ev.kind == "history"

    # 3006 multi-member increase & 3005 multi-member decrease
    joins = norm(
        {
            "type": 3006,
            "data": {
                "room_wxid": "123@chatroom",
                "inviter": "wxid_inv",
                "added": [{"wxid": "wxid_u1", "nickname": "A"}, {"wxid": "wxid_u2", "nickname": "B"}],
                "create_time": 1700000001,
                "msg_id": "555",
            },
        },
        current_bot_wxid="wxid_bot",
    )
    assert len(joins) == 2
    assert all(e.kind == "group_increase" and e.notice_sub_type == "invite" for e in joins)

    leaves = norm(
        {
            "type": 3005,
            "data": {
                "room_wxid": "123@chatroom",
                "removed": [{"wxid": "wxid_u1", "inviter": "wxid_inv"}],
            },
        },
        current_bot_wxid="wxid_bot",
    )
    assert len(leaves) == 1 and leaves[0].kind == "group_decrease" and leaves[0].sender_id == "wxid_u1"


# ---------------------------------------------------------------------------
# 5. vxapi_media: JPEG prep, SILK v3 prep, video check, inbound XML parsers
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_vxapi_media_image_voice_video_and_xml(staged_bridge_modules, tmp_path: Path) -> None:
    media_mod = staged_bridge_modules.vxapi_media
    media_root = tmp_path / "media"

    # Oversized RGBA PNG -> JPEG thumb(<=180), mid(<=1280), original(<=5000x3750)
    big_png = tmp_path / "big.png"
    Image.new("RGBA", (2000, 1000), (10, 200, 50, 128)).save(big_png, format="PNG")
    prep = await media_mod.prepare_image(big_png, media_root)
    try:
        with Image.open(prep.thumb_path) as im:
            assert im.format == "JPEG" and max(im.size) <= 180
        with Image.open(prep.mid_path) as im:
            assert im.format == "JPEG" and max(im.size) <= 1280
        assert prep.original_path is not None
        with Image.open(prep.original_path) as im:
            assert im.format == "JPEG" and im.size == (2000, 1000)
    finally:
        prep.cleanup()
    assert not prep.thumb_path.exists()

    # Valid SILK without 0x02 prefix gets normalized
    silk_src = tmp_path / "in.silk"
    frame = (10).to_bytes(2, "little") + b"\x00" * 10
    silk_src.write_bytes(b"#!SILK_V3" + frame * 50)
    voice = await media_mod.prepare_voice(silk_src, media_root)
    try:
        assert voice.silk_path.read_bytes().startswith(b"\x02#!SILK_V3")
        assert voice.duration_ms == 1000
    finally:
        voice.cleanup()

    # WAV -> ffmpeg PCM -> silk encoder callback
    wav_src = tmp_path / "voice.wav"
    wav_src.write_bytes(b"RIFF" + b"\x00" * 40)
    tool_calls: list[tuple[str, tuple[str, ...]]] = []

    async def fake_tool(exe: str, *args: str) -> str:
        tool_calls.append((exe, args))
        if exe == "ffprobe":
            return json.dumps({"format": {"duration": "3.2"}})
        Path(args[-1]).write_bytes(b"\x00" * 4800)
        return ""

    def fake_silk(pcm: Path, silk: Path) -> None:
        assert pcm.is_file()
        silk.write_bytes(b"\x02#!SILK_V3" + frame * 160)

    voice2 = await media_mod.prepare_voice(
        wav_src, media_root, tool_runner=fake_tool, silk_encoder=fake_silk
    )
    try:
        assert voice2.duration_ms == 3200
        assert any(exe == "ffmpeg" and "24000" in args for exe, args in tool_calls)
    finally:
        voice2.cleanup()

    # Inbound XML CDN extraction
    v = media_mod.extract_voice_cdn('<msg><voicemsg voiceurl="fid_v" aeskey="k1" length="4096" /></msg>')
    assert v == media_mod.InboundCdnDescriptor("fid_v", "k1", 15, 4096, "")
    vid = media_mod.extract_video_cdn('<msg><videomsg cdnvideourl="fid_vid" aeskey="k2" length="90000" /></msg>')
    assert vid == media_mod.InboundCdnDescriptor("fid_vid", "k2", 4, 90000, "")
    f = media_mod.extract_file_cdn('<msg><appmsg><appattach><cdnattachurl>fid_f</cdnattachurl><aeskey>k3</aeskey><totallen>512</totallen><filekey>fk</filekey></appattach></appmsg></msg>')
    assert f == media_mod.InboundCdnDescriptor("fid_f", "k3", 5, 512, "fk")
    em = media_mod.extract_emoji_metadata('<msg><emoji md5="AABB" len="1234" cdnurl="http://e/1" /></msg>')
    assert em is not None and em.md5 == "aabb" and em.size == 1234


# ---------------------------------------------------------------------------
# 6. VxApiHookClient + BridgeApplication + OneBotActionRouter integration
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_vxapi_client_and_bridge_end_to_end(
    staged_bridge_modules, tmp_path: Path, monkeypatch
) -> None:
    fake_dll = _FakeVxDll()
    png_b64 = base64.b64encode(_sample_png_bytes()).decode("ascii")

    def responder(req: dict):
        t = req["type"]
        d = req["data"]
        if t in {10502, 10512, 10522, 10532, 10542, 10561, 10562, 10571}:
            return {"type": t, "trace": req["trace"], "ok": True, "ret": 0, "msg": "提交成功", "data": {"newmsgid": f"msg_{t}"}}
        if t == 10576:
            return {"type": t, "trace": req["trace"], "ok": True, "ret": 0, "msg": "提交成功", "data": {}}
        if t == 10582:
            return {"type": t, "trace": req["trace"], "ok": True, "ret": 0, "msg": "提交成功", "data": {"newmsgid": d.get("newmsgid", "")}}
        if t == 10410:
            return {
                "type": t,
                "trace": req["trace"],
                "ok": True,
                "ret": 0,
                "msg": "提交成功",
                "data": {
                    "file_id": "cdn_fid_1",
                    "aes_key": "0" * 32,
                    "file_md5": "f" * 32,
                    "file_size": 1234,
                    "mid_size": 1000,
                    "file_name": "test.jpg",
                    "thumb_size": 200,
                    "thumb_width": 100,
                    "thumb_height": 100,
                    "voice_length_ms": 2000,
                },
            }
        if t == 10420:
            save_path = Path(d["save_path"])
            save_path.parent.mkdir(parents=True, exist_ok=True)
            save_path.write_bytes(_sample_png_bytes() if d.get("file_type") in {1, 2, 3} else b"downloaded-bytes")
            return {"type": t, "trace": req["trace"], "ok": True, "ret": 0, "msg": "提交成功", "data": {"file_path": str(save_path), "size": save_path.stat().st_size}}
        if t == 10103:
            return {"type": t, "trace": req["trace"], "ok": True, "ret": 0, "msg": "ok", "data": {"wxid": "wxid_bot", "nickname": "小妹", "alias": "xm", "avatar": "http://a"}}
        if t == 10201:
            return {"type": t, "trace": req["trace"], "ok": True, "ret": 0, "msg": "ok", "data": {"friends": [{"wxid": "wxid_u1", "nickname": "Alice"}]}}
        if t == 10301:
            return {"type": t, "trace": req["trace"], "ok": True, "ret": 0, "msg": "ok", "data": {"rooms": [{"room_wxid": "99@chatroom", "nickname": "测试群", "member_count": 3}]}}
        if t == 10310:
            return {"type": t, "trace": req["trace"], "ok": True, "ret": 0, "msg": "ok", "data": {"room_wxid": d["room_wxid"], "nickname": "测试群", "members": [{"wxid": "wxid_u1", "nickname": "Alice", "display_name": "A"}]}}
        if t == 10381:
            return {"type": t, "trace": req["trace"], "ok": True, "ret": 0, "msg": "ok", "data": {"room_wxid": d["room_wxid"], "available": True, "url": "https://weixin.qq.com/g/x", "image_base64": png_b64}}
        if t == 10400:
            return {"type": t, "trace": req["trace"], "ok": True, "ret": 0, "msg": "ok", "data": {"status": 1, "cdn_snapshot": "snap"}}
        return {"type": t, "trace": req["trace"], "ok": True, "ret": 0, "msg": "ok", "data": {}}

    fake_dll.command_responder = responder

    # Bypass license guard for offline unit test.
    dummy_guard = SimpleNamespace(
        require_hook=lambda _p: None,
        status=lambda *_a: {"can_run": True, "run_id": "r1"},
        start_refresh=lambda: None,
        stop_refresh=lambda: None,
        queue_event=lambda e: e,
        delivery_event=lambda e: e,
    )
    monkeypatch.setattr(staged_bridge_modules.vxapi_client, "runtime_guard", lambda: dummy_guard)
    monkeypatch.setattr(staged_bridge_modules.app, "runtime_guard", lambda: dummy_guard)
    monkeypatch.setattr(staged_bridge_modules.onebot_client, "runtime_guard", lambda: dummy_guard)

    rt = staged_bridge_modules.vxapi_runtime.VxApiRuntime(
        tmp_path / "vxapi.dll", dll_loader=lambda _p: fake_dll
    )
    await rt.attach_pid(27980)
    client = staged_bridge_modules.vxapi_client.VxApiHookClient(rt, tmp_path / "media")

    # Core text, @, reply, link card, recall
    r_text = await client.send_text("wxid_u1", "hello")
    assert r_text.ok and r_text.message_id == "msg_10502"

    r_at = await client.send_at_text("99@chatroom", "看看这个", ["wxid_u1", "wxid_u2"])
    assert r_at.ok and r_at.message_id == "msg_10512"
    last_at_req = fake_dll.sent_commands[-1][1]["data"]
    assert last_at_req["content"] == "{$@} {$@} 看看这个" and last_at_req["at_all"] is False

    r_at_all = await client.send_at_text("99@chatroom", "公告", ["notify@all"])
    assert r_at_all.ok
    assert fake_dll.sent_commands[-1][1]["data"]["at_all"] is True

    r_reply = await client.send_reply_text(
        "99@chatroom",
        "收到",
        staged_bridge_modules.models.ReplyTarget(message_id="888", sender_id="wxid_u1", sender_name="Alice", content="原话"),
    )
    assert r_reply.ok and fake_dll.sent_commands[-1][1]["type"] == 10576

    r_card = await client.send_link_card("wxid_u1", "标题", "简介", "https://img/1.jpg", "https://ex/1")
    assert r_card.ok and "<type>5</type>" in fake_dll.sent_commands[-1][1]["data"]["xml"]

    # Image upload + send returns newmsgid immediately -> recall via 10582
    img_file = tmp_path / "pic.png"
    img_file.write_bytes(_sample_png_bytes())
    r_img = await client.send_image("wxid_u1", img_file)
    assert r_img.ok and r_img.message_id == "msg_10522"
    r_rec = await client.recall(r_img.message_id, r_img.create_time or 0, "wxid_u1")
    assert r_rec.ok and fake_dll.sent_commands[-1][1]["type"] == 10582

    # Emotion: uncached degrades to image; cached hits 10562
    r_em1 = await client.send_emotion("wxid_u1", img_file)
    assert r_em1.ok and fake_dll.sent_commands[-1][1]["type"] == 10522
    md5 = hashlib.md5(img_file.read_bytes()).hexdigest()
    client.remember_inbound_emoji(md5, img_file.stat().st_size)
    r_em2 = await client.send_emotion("wxid_u1", img_file)
    assert r_em2.ok and fake_dll.sent_commands[-1][1]["type"] == 10562

    # Directory, profile, QR code
    groups = await client.get_groups_strict()
    assert groups[0]["group_id"] == "99@chatroom"
    qr = await client.get_group_qrcode("99@chatroom")
    assert qr.startswith("data:image/png;base64,")
    profile = await client.get_profile()
    assert profile["userInfo"]["wxid"] == "wxid_bot"
    assert profile["userInfoExt"]["avatar"] == "http://a"

    # Settings.load auto-infers vxapi_42213 and preflight does NOT require x64 inject.exe
    (tmp_path / "vendor/hook").mkdir(parents=True)
    (tmp_path / "vendor/hook/vxapi.dll").write_bytes(b"dll")
    cfg_path = tmp_path / "config.json"
    cfg_path.write_text(json.dumps({"hook_dll_path": "vendor/hook/vxapi.dll"}))
    settings = staged_bridge_modules.config.Settings.load(cfg_path)
    assert settings.hook_backend == "vxapi_42213"
    assert settings.preflight(require_wechat=False) == []

    # BridgeApplication inbound 10420 image + health snapshot without TCP 19088
    state = staged_bridge_modules.state.BridgeState(600, 100)
    state.set_identity("wxid_bot", "小妹")
    app = staged_bridge_modules.app.BridgeApplication(
        settings, launch_injector=False, hook=client, state=state
    )
    app._vxapi_runtime = rt
    app._vxapi_wechat = staged_bridge_modules.vxapi_launcher.LaunchedWechat(
        pid=27980, creation_time=0, executable="Weixin.exe"
    )
    app._hook_ready = True
    health = await app._health_snapshot()
    assert health["hook_ready"] is True
    assert health["hook_backend"] == "vxapi_42213"
    assert health["wechat_pid"] == 27980

    inbound_img = staged_bridge_modules.vxapi_events.normalize_vxapi_event(
        {
            "type": 2001,
            "data": {
                "from_wxid": "wxid_u1",
                "to_wxid": "wxid_bot",
                "room_wxid": "",
                "wx_type": 3,
                "msg": "",
                "raw_msg": '<msg><img aeskey="00112233445566778899aabbccddeeff" cdnmidimgurl="fid_img" /></msg>',
                "new_msg_id": "5001",
                "self_sent": False,
            },
        },
        current_bot_wxid="wxid_bot",
    )[0]
    prepared_ev = await app._prepare_inbound_media(inbound_img)
    assert prepared_ev.media_path is not None and prepared_ev.media_path.is_file()

    rt.close()


def test_inplace_upgrade_same_wechat_path_resyncs_bridge_to_vxapi(tmp_path: Path, monkeypatch) -> None:
    """Upgrading WeChat in-place from 4.1.8.27 -> 4.2.2.13 at the same path must rewrite hook_backend."""
    from wechatrebot_manager.environment import WechatEnvironment, save_wechat_environment, wechat_config_matches_environment
    from wechatrebot_manager.lifecycle import LifecycleController
    from wechatrebot_manager.runtime_status import RuntimeSnapshot

    wechat = tmp_path / "Weixin.exe"
    wechat.write_bytes(b"placeholder")
    install_root = tmp_path / "install"

    # Seed legacy 1.0.63 / 4.1.8.27 state without hook_backend field.
    runtime_config.write_runtime_configs(install_root, wechat, wechat_version="4.1.8.27")
    bridge_cfg_path = install_root / "app" / "bridge" / "config.json"
    legacy_bridge = json.loads(bridge_cfg_path.read_text("utf-8"))
    legacy_bridge.pop("hook_backend", None)
    legacy_bridge["hook_dll_path"] = "vendor/hook/libGLESv1-c2c-video-v2.dll"
    bridge_cfg_path.write_text(json.dumps(legacy_bridge, indent=2), encoding="utf-8")

    # Simulate in-place WeChat upgrade to 4.2.2.13 at the exact same path.
    monkeypatch.setattr(runtime_config, "read_file_version", lambda _p: "4.2.2.13")
    env_42213 = WechatEnvironment(
        ready=True,
        code="10000",
        title="微信环境正常",
        message="已检测到兼容的微信 4.2.2.13。",
        solutions=(),
        path=str(wechat.resolve()),
        version="4.2.2.13",
        source="configured",
    )
    assert wechat_config_matches_environment(install_root, env_42213) is False

    # Even if another settings saver passes stale "4.1.8.27", real disk PE version "4.2.2.13" wins.
    runtime_config.write_runtime_configs(install_root, wechat, wechat_version="4.1.8.27")
    healed_bridge = json.loads(bridge_cfg_path.read_text("utf-8"))
    healed_manager = json.loads((install_root / "config" / "manager.json").read_text("utf-8"))
    assert healed_bridge["hook_backend"] == "vxapi_42213"
    assert healed_bridge["hook_dll_path"] == "vendor/hook/vxapi.dll"
    assert healed_manager["wechat_version"] == "4.2.2.13"
    assert wechat_config_matches_environment(install_root, env_42213) is True

    # Reset back to stale legacy config and verify LifecycleController._start_services re-syncs it.
    bridge_cfg_path.write_text(json.dumps(legacy_bridge, indent=2), encoding="utf-8")
    stale_manager = json.loads((install_root / "config" / "manager.json").read_text("utf-8"))
    stale_manager["wechat_version"] = "4.1.8.27"
    (install_root / "config" / "manager.json").write_text(json.dumps(stale_manager), encoding="utf-8")
    assert wechat_config_matches_environment(install_root, env_42213) is False

    started: list[str] = []

    class FakeSupervisor:
        def __init__(self, _cb):
            self.running = []

        def start(self):
            started.append("all")
            return ()

        def start_missing(self, names):
            started.extend(names)
            return ()

        def stop(self, timeout_seconds=15):
            pass

    controller = LifecycleController(
        install_root,
        environment_checker=lambda _r: env_42213,
        environment_saver=save_wechat_environment,
        snapshotter=lambda: RuntimeSnapshot(False, True, "", hook_ready=True, account_status_available=True),
        preflight=lambda _r: (),
        supervisor_factory=FakeSupervisor,
    )
    controller._start_services(("new-hook-bridge",))
    synced_bridge = json.loads(bridge_cfg_path.read_text("utf-8"))
    synced_manager = json.loads((install_root / "config" / "manager.json").read_text("utf-8"))
    assert synced_bridge["hook_backend"] == "vxapi_42213"
    assert synced_bridge["hook_dll_path"] == "vendor/hook/vxapi.dll"
    assert synced_manager["wechat_version"] == "4.2.2.13"
    assert started == ["new-hook-bridge"]

