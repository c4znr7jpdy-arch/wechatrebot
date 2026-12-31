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
    assert bridge_new["video_send_mode"] == "native"

    install_old = tmp_path / "install-41827"
    runtime_config.write_runtime_configs(install_old, wechat, wechat_version="4.1.8.27")
    bridge_old = json.loads((install_old / "app/bridge/config.json").read_text("utf-8"))
    assert bridge_old["hook_backend"] == "legacy_41827"
    assert bridge_old["hook_dll_path"] == "vendor/hook/libGLESv1-c2c-video-v2.dll"
    assert bridge_old["video_send_mode"] == "file"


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


@pytest.mark.asyncio
async def test_wait_until_wechat_logged_in_defers_until_mutex_and_db_storage(
    staged_bridge_modules,
) -> None:
    mod = staged_bridge_modules.vxapi_launcher
    wechat = mod.LaunchedWechat(pid=21136, creation_time=12345, executable="Weixin.exe")

    mutex_checks = iter([False, True])
    db_checks = iter([False, False, True])
    seen_calls: list[str] = []

    def fake_mutex(pid: int) -> bool:
        seen_calls.append(f"mutex:{pid}")
        return next(mutex_checks, True)

    def fake_db(pid: int) -> bool:
        seen_calls.append(f"db:{pid}")
        return next(db_checks, True)

    await mod.wait_until_wechat_logged_in(
        wechat,
        poll_interval_seconds=0.01,
        settle_after_db_seconds=0.01,
        db_wait_timeout_seconds=1.0,
        alive_fn=lambda pid, ct: pid == 21136 and ct == 12345,
        user_mutex_fn=fake_mutex,
        db_storage_fn=fake_db,
    )
    assert seen_calls == [
        "db:21136",
        "mutex:21136",
        "db:21136",
        "mutex:21136",
        "db:21136",
    ]

    # Independent db_storage readiness must succeed even if user_mutex is never observed.
    db_only = iter([False, True])
    await mod.wait_until_wechat_logged_in(
        wechat,
        poll_interval_seconds=0.01,
        settle_after_db_seconds=0.01,
        db_wait_timeout_seconds=1.0,
        alive_fn=lambda pid, ct: pid == 21136 and ct == 12345,
        user_mutex_fn=lambda _pid: False,
        db_storage_fn=lambda _pid: next(db_only, True),
    )

    # Exiting WeChat before login must fail fast without hanging.
    with pytest.raises(mod.VxApiLaunchError, match="登录完成前已退出"):
        await mod.wait_until_wechat_logged_in(
            wechat,
            poll_interval_seconds=0.01,
            settle_after_db_seconds=0.0,
            alive_fn=lambda _pid, _ct: False,
            user_mutex_fn=lambda _pid: False,
            db_storage_fn=lambda _pid: False,
        )


@pytest.mark.asyncio
async def test_vxapi_deferred_attach_and_cdn_recovery_and_full_onebot_actions(
    staged_bridge_modules, tmp_path: Path, monkeypatch
) -> None:
    fake_dll = _FakeVxDll()
    upload_attempts = {"count": 0}
    download_attempts = {"count": 0}

    def responder(req: dict):
        t = req["type"]
        d = req["data"]
        if t == 10103:
            return {
                "type": t,
                "trace": req["trace"],
                "ok": True,
                "ret": 0,
                "msg": "ok",
                "data": {
                    "wxid": "wxid_bot_post",
                    "nickname": "小妹",
                    "alias": "xm",
                    "avatar": "http://img/avatar.jpg",
                },
            }
        if t == 10400:
            return {
                "type": t,
                "trace": req["trace"],
                "ok": True,
                "ret": 0,
                "msg": "ok",
                "data": {"status": 1, "cdn_snapshot": "snap_ok"},
            }
        if t == 10410:
            upload_attempts["count"] += 1
            if upload_attempts["count"] == 1:
                return {
                    "type": t,
                    "trace": req["trace"],
                    "ok": False,
                    "ret": -2,
                    "msg": "CDN 上传缺少账号凭据（uin/clientversion/clientostype）",
                    "data": {},
                }
            return {
                "type": t,
                "trace": req["trace"],
                "ok": True,
                "ret": 0,
                "msg": "ok",
                "data": {
                    "file_id": "fid_file_1",
                    "aes_key": "a" * 32,
                    "file_md5": "b" * 32,
                    "file_size": 12,
                    "file_name": "bridge-random.mp3",
                },
            }
        if t == 10420:
            download_attempts["count"] += 1
            if download_attempts["count"] == 1:
                return {
                    "type": t,
                    "trace": req["trace"],
                    "ok": False,
                    "ret": -2,
                    "msg": "请先调用 10400 初始化 CDN 会话",
                    "data": {},
                }
            save_path = Path(d["save_path"])
            save_path.parent.mkdir(parents=True, exist_ok=True)
            save_path.write_bytes(b"ok-bytes")
            return {
                "type": t,
                "trace": req["trace"],
                "ok": True,
                "ret": 0,
                "msg": "ok",
                "data": {"file_path": str(save_path), "size": 8},
            }
        if t == 10301:
            return {
                "type": t,
                "trace": req["trace"],
                "ok": True,
                "ret": 0,
                "msg": "ok",
                "data": {
                    "rooms": [
                        {
                            "room_wxid": "88@chatroom",
                            "nickname": "测试群",
                            "member_count": 2,
                            "members": [
                                {
                                    "wxid": "wxid_u1",
                                    "nickname": "Alice",
                                    "display_name": "群名片A",
                                    "avatar": "http://img/a",
                                    "is_admin": True,
                                },
                                {
                                    "wxid": "wxid_bot_post",
                                    "nickname": "小妹",
                                    "display_name": "姜小妹",
                                    "avatar": "http://img/avatar.jpg",
                                    "is_admin": False,
                                },
                            ],
                        }
                    ]
                },
            }
        if t == 10310:
            return {
                "type": t,
                "trace": req["trace"],
                "ok": True,
                "ret": 0,
                "msg": "ok",
                "data": {
                    "room_wxid": d["room_wxid"],
                    "members": [
                        {
                            "wxid": "wxid_u1",
                            "nickname": "Alice",
                            "display_name": "群名片A",
                            "avatar": "http://img/a",
                            "is_admin": True,
                        }
                    ],
                },
            }
        if t in {10542, 10571, 10576, 10581, 10582}:
            return {
                "type": t,
                "trace": req["trace"],
                "ok": True,
                "ret": 0,
                "msg": "提交成功",
                "data": {"newmsgid": f"msg_{t}"},
            }
        return {"type": t, "trace": req["trace"], "ok": True, "ret": 0, "msg": "ok", "data": {}}

    fake_dll.command_responder = responder
    dummy_guard = SimpleNamespace(
        require_hook=lambda _p: None,
        require=lambda *_a: None,
        status=lambda *_a: {"can_run": True, "run_id": "r1"},
        start_refresh=lambda: None,
        stop_refresh=lambda: None,
        queue_event=lambda e: e,
        delivery_event=lambda e: e,
    )
    monkeypatch.setattr(staged_bridge_modules.vxapi_client, "runtime_guard", lambda: dummy_guard)
    monkeypatch.setattr(staged_bridge_modules.app, "runtime_guard", lambda: dummy_guard)
    monkeypatch.setattr(staged_bridge_modules.onebot_client, "runtime_guard", lambda: dummy_guard)

    # Test deferred post-login attach in BridgeApplication._attach_vxapi_after_login
    (tmp_path / "vendor/hook").mkdir(parents=True)
    (tmp_path / "vendor/hook/vxapi.dll").write_bytes(b"dll")
    cfg_path = tmp_path / "config.json"
    cfg_path.write_text(json.dumps({"hook_dll_path": "vendor/hook/vxapi.dll"}))
    settings = staged_bridge_modules.config.Settings.load(cfg_path)

    rt = staged_bridge_modules.vxapi_runtime.VxApiRuntime(
        tmp_path / "vendor/hook/vxapi.dll", dll_loader=lambda _p: fake_dll
    )
    client = staged_bridge_modules.vxapi_client.VxApiHookClient(rt, tmp_path / "media")
    state = staged_bridge_modules.state.BridgeState(600, 100)

    class _FakeOneBot:
        def __init__(self) -> None:
            self.identities: list[tuple[str, str]] = []

        async def set_identity(self, wxid: str, nick: str = "") -> None:
            self.identities.append((wxid, nick))

    app = staged_bridge_modules.app.BridgeApplication(
        settings,
        launch_injector=False,
        hook=client,
        state=state,
        onebot=_FakeOneBot(),
    )
    app._vxapi_runtime = rt
    app._vxapi_wechat = staged_bridge_modules.vxapi_launcher.LaunchedWechat(
        pid=27980, creation_time=0, executable="Weixin.exe"
    )
    app._vxapi_attached = False
    # Alive while waiting for login before attach_pid runs.
    assert app._vxapi_is_alive() is True
    assert fake_dll.attached_pids == []

    login_ready = asyncio.Event()

    async def fake_wait_login(_wechat, **_kw):
        await login_ready.wait()

    monkeypatch.setattr(
        staged_bridge_modules.vxapi_launcher,
        "wait_until_wechat_logged_in",
        fake_wait_login,
    )
    attach_task = asyncio.create_task(app._attach_vxapi_after_login())
    await asyncio.sleep(0.05)
    assert fake_dll.attached_pids == []
    login_ready.set()
    await attach_task
    assert fake_dll.attached_pids == [27980]
    assert app._vxapi_attached is True
    assert state.bot_wxid == "wxid_bot_post"
    assert client._self_wxid == "wxid_bot_post"
    assert any(cmd["type"] == 10400 for _, cmd in fake_dll.sent_commands)

    # Verify batch 10301 polling does NOT invoke per-room 10310.
    sent_before_poll = len(fake_dll.sent_commands)
    await app._poll_group_member_changes_once()
    poll_types = [cmd["type"] for _, cmd in fake_dll.sent_commands[sent_before_poll:]]
    assert poll_types == [10301]
    assert "wxid_u1" in state.group_members["88@chatroom"]

    # Verify 10576 sends integer newmsgid + explicit self_wxid, and 10582 sends self_wxid.
    await client.send_reply_text(
        "88@chatroom",
        "回复测试",
        staged_bridge_modules.models.ReplyTarget(
            message_id="90554916", sender_id="wxid_u1", sender_name="Alice", content="原消息"
        ),
    )
    req_10576 = next(cmd for _, cmd in reversed(fake_dll.sent_commands) if cmd["type"] == 10576)
    assert req_10576["data"]["newmsgid"] == 90554916
    assert req_10576["data"]["self_wxid"] == "wxid_bot_post"

    await client.recall("90554916", 1700000000, "88@chatroom")
    req_10582 = next(cmd for _, cmd in reversed(fake_dll.sent_commands) if cmd["type"] == 10582)
    assert req_10582["data"]["self_wxid"] == "wxid_bot_post"

    # Verify send_link_card emits <appmsg ...> without outer <msg> wrapper.
    await client.send_link_card("88@chatroom", "歌名", "简介", "https://i/1.jpg", "https://u/1")
    req_10571 = next(cmd for _, cmd in reversed(fake_dll.sent_commands) if cmd["type"] == 10571)
    assert req_10571["data"]["xml"].startswith("<appmsg ")

    # Verify 10410 auto-10400-retry + custom file_name preservation via OneBot upload_private_file.
    mp3_path = tmp_path / "M500000random.mp3"
    mp3_path.write_bytes(b"fake-mp3-data")

    class _SimpleMedia:
        async def materialize(self, source: str, suffix: str | None = None) -> Path:
            del suffix
            return Path(source)

    router = staged_bridge_modules.onebot_client.OneBotActionRouter(
        client,
        _SimpleMedia(),
        state,
        policy_path=tmp_path / "policies.json",
    )
    monkeypatch.setattr(staged_bridge_modules.onebot_client, "guard_bridge_action", lambda fn: fn)
    res_priv_file = await router._handle_current_account(
        {
            "action": "upload_private_file",
            "params": {
                "user_id": "wxid_u1",
                "file": str(mp3_path),
                "name": "晴天_周杰伦.mp3",
            },
            "echo": 1,
        }
    )
    assert res_priv_file["status"] == "ok"
    assert upload_attempts["count"] == 2
    req_10542 = next(cmd for _, cmd in reversed(fake_dll.sent_commands) if cmd["type"] == 10542)
    assert req_10542["data"]["file_name"] == "晴天_周杰伦.mp3"
    assert req_10542["data"]["file_ext"] == "mp3"

    # Verify 10420 auto-10400-retry on transient CDN session error.
    dl_dest = tmp_path / "dl.bin"
    dl_resp = await client.download_cdn("fid", "k" * 32, 5, dl_dest)
    assert dl_resp["ok"] is True and dl_dest.is_file()
    assert download_attempts["count"] == 2

    # Verify get_group_member_list exposes display_name -> card and is_admin -> role="admin".
    res_members = await router._handle_current_account(
        {"action": "get_group_member_list", "params": {"group_id": "88@chatroom"}, "echo": 2}
    )
    assert res_members["status"] == "ok"
    assert res_members["data"][0]["card"] == "群名片A"
    assert res_members["data"][0]["role"] == "admin"

    # Verify group_poke / friend_poke -> 10581.
    res_poke = await router._handle_current_account(
        {"action": "friend_poke", "params": {"user_id": "wxid_u1"}, "echo": 3}
    )
    assert res_poke["status"] == "ok"
    req_10581 = next(cmd for _, cmd in reversed(fake_dll.sent_commands) if cmd["type"] == 10581)
    assert req_10581["data"]["wxid"] == "wxid_u1" and req_10581["data"]["room_wxid"] == ""

    rt.close()


def test_vxapi_group_2001_prefix_stripping_for_revoke_quote_and_media(
    staged_bridge_modules,
) -> None:
    norm = staged_bridge_modules.vxapi_events.normalize_vxapi_event
    media_mod = staged_bridge_modules.vxapi_media
    inbound_image = importlib.import_module("hook_bridge.inbound_image")
    inbound_file = importlib.import_module("hook_bridge.inbound_file")

    # 1. Real-device group revoke where from_wxid="@chatroom", room_wxid="", raw_msg="wxid_x:\n<sysmsg...>"
    ev_rev = norm(
        {
            "type": 2001,
            "data": {
                "from_wxid": "18310516375@chatroom",
                "room_wxid": "",
                "to_wxid": "wxid_bot",
                "wx_type": 10002,
                "msg": "",
                "raw_msg": 'wxid_alice:\n<sysmsg type="revokemsg"><revokemsg><newmsgid>820</newmsgid></revokemsg></sysmsg>',
                "new_msg_id": "821",
                "self_sent": False,
            },
        },
        current_bot_wxid="wxid_bot",
    )[0]
    assert ev_rev.kind == "history"
    assert ev_rev.conversation_id == "18310516375@chatroom"
    assert ev_rev.sender_id == "wxid_alice"
    assert ev_rev.content.startswith("<sysmsg ")

    # 2. Group quoted message (<type>57</type>) with sender prefix in raw_msg
    quote_xml = (
        "wxid_alice:\n"
        '<msg><appmsg appid="" sdkver="0"><title>@小妹 解释一下</title><type>57</type>'
        "<refermsg><type>1</type><svrid>555</svrid><fromusr>wxid_bob</fromusr>"
        "<chatusr>wxid_bob</chatusr><displayname>Bob</displayname>"
        "<content>原文内容</content></refermsg></appmsg></msg>"
    )
    ev_quote = norm(
        {
            "type": 2001,
            "data": {
                "from_wxid": "18310516375@chatroom",
                "room_wxid": "",
                "to_wxid": "wxid_bot",
                "wx_type": 49,
                "msg": "",
                "raw_msg": quote_xml,
                "new_msg_id": "822",
                "self_sent": False,
            },
        },
        current_bot_wxid="wxid_bot",
    )[0]
    assert ev_quote.kind == "message"
    assert ev_quote.conversation_id == "18310516375@chatroom"
    assert ev_quote.sender_id == "wxid_alice"
    parsed_quote = inbound_image.parse_quoted_message(ev_quote.raw["data"]["content_xml"])
    assert parsed_quote is not None
    assert parsed_quote.user_text == "@小妹 解释一下"
    assert parsed_quote.content == "原文内容"

    # 3. Group file attachment (<type>6</type>) with sender prefix in raw_msg
    file_xml = (
        "wxid_alice:\n"
        '<msg><appmsg><title>报告.pdf</title><type>6</type>'
        "<appattach><totallen>4096</totallen><fileext>pdf</fileext>"
        "<cdnattachurl>fid_pdf</cdnattachurl><aeskey>0123456789abcdef0123456789abcdef</aeskey>"
        "</appattach></appmsg></msg>"
    )
    ev_file = norm(
        {
            "type": 2001,
            "data": {
                "from_wxid": "wxid_alice",
                "room_wxid": "18310516375@chatroom",
                "to_wxid": "wxid_bot",
                "wx_type": 49,
                "msg": "",
                "raw_msg": file_xml,
                "new_msg_id": "823",
                "self_sent": False,
            },
        },
        current_bot_wxid="wxid_bot",
    )[0]
    attachment = inbound_file.parse_file_attachment(ev_file.raw["data"])
    assert attachment is not None and attachment.name == "报告.pdf" and attachment.size == 4096
    cdn = media_mod.extract_file_cdn(file_xml)
    assert cdn is not None and cdn.file_id == "fid_pdf" and cdn.file_type == 5


@pytest.mark.asyncio
async def test_vxapi_v1067_bugfixes_regression(
    staged_bridge_modules, tmp_path: Path, monkeypatch
) -> None:
    """Regression coverage for all v1.0.67 deep-audit bugfixes."""
    import threading
    from wechatrebot_manager import uninstaller
    from wechatrebot_manager.environment import WechatEnvironment, wechat_config_matches_environment
    from wechatrebot_manager.install_paths import INSTALL_MARKER

    # 1. BridgeState.set_identity preserves bot_avatar across onebot.set_identity(wxid, nickname)
    state = staged_bridge_modules.state.BridgeState(600, 100)
    assert state.set_identity("wxid_bot", "小妹", "https://img/avatar.png") is True
    assert state.bot_avatar == "https://img/avatar.png"
    assert state.set_identity("wxid_bot", "小妹") is False
    assert state.bot_avatar == "https://img/avatar.png"
    assert state.bot_nickname == "小妹"
    assert state.set_identity("wxid_other", "新号") is True
    assert state.bot_avatar == ""
    assert state.set_identity("") is True
    assert state.bot_nickname == "" and state.bot_avatar == ""

    # 2. vxapi_runtime.attach_pid runs VX_AttachByPid off the event loop and binds
    #    client_id eagerly when 1001 fires so immediate 1003 -> 10400 never races.
    attach_thread_ids: list[int] = []
    client_id_during_1003: list[int | None] = []
    fake_dll = _FakeVxDll()
    orig_attach = fake_dll.VX_AttachByPid

    def threaded_attach(pid: int) -> int:
        attach_thread_ids.append(threading.get_ident())
        code = orig_attach(pid)
        fake_dll.emit_data(1, {"type": 1003, "data": {"wxid": "wxid_bot", "nickname": "小妹"}})
        return code

    fake_dll.VX_AttachByPid = threaded_attach  # type: ignore[method-assign]
    rt_holder: dict[str, object] = {}

    def on_ev(_cid: int, payload: dict) -> None:
        if payload.get("type") == 1003:
            client_id_during_1003.append(rt_holder["rt"].client_id)  # type: ignore[attr-defined]

    rt = staged_bridge_modules.vxapi_runtime.VxApiRuntime(
        tmp_path / "vxapi.dll", on_event=on_ev, dll_loader=lambda _p: fake_dll
    )
    rt_holder["rt"] = rt
    main_tid = threading.get_ident()
    cid = await rt.attach_pid(27980, timeout_seconds=5.0)
    await asyncio.sleep(0.05)
    assert cid == 1
    assert attach_thread_ids and attach_thread_ids[0] != main_tid
    assert client_id_during_1003 == [1]

    # 3. _ensure_vxapi_cdn_initialized retries when 10400 returns status=0 and only caches on status=1.
    cdn_calls = {"n": 0}
    cdn_statuses = iter([{"status": 0, "cdn_snapshot": ""}, {"status": 1, "cdn_snapshot": "ok"}])

    class _FakeHookForCdn:
        async def init_cdn(self) -> dict:
            cdn_calls["n"] += 1
            return next(cdn_statuses, {"status": 1})

    app_cdn = staged_bridge_modules.app.BridgeApplication.__new__(staged_bridge_modules.app.BridgeApplication)
    app_cdn.hook = _FakeHookForCdn()
    app_cdn._vxapi_cdn_initialized_account = ""
    await app_cdn._ensure_vxapi_cdn_initialized("wxid_bot", retry_delay_seconds=0.0)
    assert cdn_calls["n"] == 2
    assert app_cdn._vxapi_cdn_initialized_account == "wxid_bot"
    # Cached once status==1
    await app_cdn._ensure_vxapi_cdn_initialized("wxid_bot", retry_delay_seconds=0.0)
    assert cdn_calls["n"] == 2

    # When both attempts return status=0, must NOT cache initialized account.
    app_cdn2 = staged_bridge_modules.app.BridgeApplication.__new__(staged_bridge_modules.app.BridgeApplication)
    app_cdn2.hook = SimpleNamespace(init_cdn=lambda: asyncio.sleep(0, result={"status": 0}))
    app_cdn2._vxapi_cdn_initialized_account = ""
    await app_cdn2._ensure_vxapi_cdn_initialized("wxid_bot", retry_delay_seconds=0.0)
    assert app_cdn2._vxapi_cdn_initialized_account == ""

    # 4. Inbound wx_type=47 emoji downloads via <emoji cdnurl="https://...">
    (tmp_path / "vendor/hook").mkdir(parents=True, exist_ok=True)
    (tmp_path / "vendor/hook/vxapi.dll").write_bytes(b"dll")
    cfg_path = tmp_path / "cfg_emoji.json"
    cfg_path.write_text(json.dumps({"hook_dll_path": "vendor/hook/vxapi.dll"}))
    settings = staged_bridge_modules.config.Settings.load(cfg_path)
    emoji_src = tmp_path / "downloaded_emoji.png"
    emoji_src.write_bytes(_sample_png_bytes())

    class _FakeEmojiMedia:
        def __init__(self) -> None:
            self.urls: list[str] = []

        async def materialize(self, source: str, suffix: str | None = None) -> Path:
            del suffix
            self.urls.append(source)
            return emoji_src

    emoji_media = _FakeEmojiMedia()
    emoji_hook = staged_bridge_modules.vxapi_client.VxApiHookClient(rt, tmp_path / "media")
    emoji_state = staged_bridge_modules.state.BridgeState(600, 100)
    emoji_state.set_identity("wxid_bot", "小妹")
    emoji_app = staged_bridge_modules.app.BridgeApplication(
        settings, launch_injector=False, hook=emoji_hook, media=emoji_media, state=emoji_state
    )
    inbound_emoji = staged_bridge_modules.vxapi_events.normalize_vxapi_event(
        {
            "type": 2001,
            "data": {
                "from_wxid": "wxid_u1",
                "to_wxid": "wxid_bot",
                "room_wxid": "",
                "wx_type": 47,
                "msg": "",
                "raw_msg": '<msg><emoji md5="0123456789abcdef0123456789abcdef" len="512" cdnurl="https://emoji.example/sticker.gif?a=1&b=2" /></msg>',
                "new_msg_id": "6001",
                "self_sent": False,
            },
        },
        current_bot_wxid="wxid_bot",
    )[0]
    prepared_emoji = await emoji_app._prepare_inbound_media(inbound_emoji)
    assert prepared_emoji.media_path is not None and prepared_emoji.media_path.is_file()
    assert emoji_media.urls == ["https://emoji.example/sticker.gif?a=1&b=2"]
    assert emoji_hook._known_emojis.get("0123456789abcdef0123456789abcdef") == 512

    # 5. vxapi_media XML bare '&' fallback & extract_video_cdn raw key pairing
    media_mod = staged_bridge_modules.vxapi_media
    em_amp = media_mod.extract_emoji_metadata(
        '<msg><emoji md5="AABB" len="100" cdnurl="https://e.example/x?k=1&v=2" /></msg>'
    )
    assert em_amp is not None and em_amp.cdn_url == "https://e.example/x?k=1&v=2"
    raw_vid = media_mod.extract_video_cdn(
        '<msg><videomsg cdnrawvideourl="raw_fid" cdnrawvideoaeskey="raw_key" rawlength="8888" aeskey="std_key" /></msg>'
    )
    assert raw_vid == media_mod.InboundCdnDescriptor("raw_fid", "raw_key", 4, 8888, "")

    # 6. vxapi_client edge cases: send_at_text empty wxids / bare at_all, fallback reply <fromusr>, send_file ext
    dummy_guard = SimpleNamespace(require_hook=lambda _p: None)
    monkeypatch.setattr(staged_bridge_modules.vxapi_client, "runtime_guard", lambda: dummy_guard)
    fake_dll.command_responder = lambda req: (
        {"type": req["type"], "trace": req["trace"], "ok": False, "ret": -2, "msg": "rejected", "data": {}}
        if req["type"] == 10576
        else {
            "type": req["type"],
            "trace": req["trace"],
            "ok": True,
            "ret": 0,
            "msg": "ok",
            "data": {
                "newmsgid": f"m_{req['type']}",
                "file_id": "fid",
                "aes_key": "k" * 32,
                "file_md5": "m" * 32,
                "file_size": 5,
                "file_name": "tmp.mp3",
            },
        }
    )
    await emoji_hook.send_at_text("88@chatroom", "plain text", [])
    assert fake_dll.sent_commands[-1][1]["type"] == 10502
    await emoji_hook.send_at_text("88@chatroom", "", ["notify@all"])
    assert fake_dll.sent_commands[-1][1]["type"] == 10512
    assert fake_dll.sent_commands[-1][1]["data"]["content"] == " "
    await emoji_hook.send_reply_text(
        "88@chatroom",
        "fallback",
        staged_bridge_modules.models.ReplyTarget(message_id="123", sender_id="wxid_alice", sender_name="Alice", content="hi"),
    )
    xml_10571 = fake_dll.sent_commands[-1][1]["data"]["xml"]
    assert "<fromusr>88@chatroom</fromusr>" in xml_10571
    assert "<chatusr>wxid_alice</chatusr>" in xml_10571
    mp3_file = tmp_path / "song.mp3"
    mp3_file.write_bytes(b"12345")
    await emoji_hook.send_file("wxid_u1", mp3_file, file_name="晴天")
    req_10542 = next(cmd for _, cmd in reversed(fake_dll.sent_commands) if cmd["type"] == 10542)
    assert req_10542["data"]["file_name"] == "晴天.mp3" and req_10542["data"]["file_ext"] == "mp3"

    # 7. wechat_config_matches_environment flags stale video_send_mode="file" for vxapi_42213
    wechat = tmp_path / "Weixin.exe"
    wechat.write_bytes(b"exe")
    inst = tmp_path / "inst-video-mode"
    runtime_config.write_runtime_configs(inst, wechat, wechat_version="4.2.2.13")
    env_42213 = WechatEnvironment(
        ready=True, code="10000", title="ok", message="ok", solutions=(),
        path=str(wechat.resolve()), version="4.2.2.13", source="configured",
    )
    assert wechat_config_matches_environment(inst, env_42213) is True
    bcfg_path = inst / "app/bridge/config.json"
    bcfg = json.loads(bcfg_path.read_text("utf-8"))
    bcfg["video_send_mode"] = "file"
    bcfg_path.write_text(json.dumps(bcfg), encoding="utf-8")
    assert wechat_config_matches_environment(inst, env_42213) is False

    # 8. uninstaller.stop_installation_processes stops verified vxapi robot WeChat and skips reused PID
    (inst / INSTALL_MARKER).write_text(json.dumps({"schema_version": 1, "state": "ready"}), encoding="utf-8")
    var_dir = inst / "app/bridge/var"
    var_dir.mkdir(parents=True, exist_ok=True)
    (var_dir / "attached-wechat.json").write_text(
        json.dumps({"schema_version": 1, "backend": "vxapi_42213", "pid": 32268, "creation_time": 555666}),
        encoding="utf-8",
    )
    terminated: list[tuple[int, int | None]] = []
    monkeypatch.setattr(uninstaller, "_iter_windows_process_ids", lambda: ())
    monkeypatch.setattr(
        launcher,
        "process_identity",
        lambda pid: ProcessIdentity(r"D:\Weixin\Weixin.exe", 555666) if pid == 32268 else None,
    )
    monkeypatch.setattr(
        uninstaller,
        "_terminate_windows_process",
        lambda pid, expected_creation_time=None: terminated.append((pid, expected_creation_time)) or True,
    )
    assert uninstaller.stop_installation_processes(inst) == 1
    assert terminated == [(32268, 555666)]

    # Mismatched creation_time (PID reused) must NOT be terminated
    terminated.clear()
    monkeypatch.setattr(
        launcher,
        "process_identity",
        lambda pid: ProcessIdentity(r"D:\Weixin\Weixin.exe", 999999) if pid == 32268 else None,
    )
    assert uninstaller.stop_installation_processes(inst) == 0
    assert terminated == []

    rt.close()


@pytest.mark.asyncio
async def test_vxapi_video_transcode_lgpl_encoder_fallback_and_file_degrade(
    staged_bridge_modules, tmp_path: Path, monkeypatch
) -> None:
    """Portrait 720x1280 MP4 transcodes via LGPL h264_mf/libopenh264 and degrades cleanly on error."""
    media_mod = staged_bridge_modules.vxapi_media
    base_media = importlib.import_module("hook_bridge.media")
    assert issubclass(media_mod.VxApiMediaError, base_media.MediaError)

    src_mp4 = tmp_path / "douyin_720x1280.mp4"
    src_mp4.write_bytes(b"\x00\x00\x00 ftypisom" + b"\x00" * 128)
    media_root = tmp_path / "media"

    # 1. Portrait 720x1280 triggers transcode (vxapi.dll enforces width<=1280 && height<=720);
    #    when h264_mf fails at runtime, prepare_video falls back to libopenh264 (never requiring libx264).
    attempted_encoders: list[str] = []

    async def fake_tool(exe: str, *args: str) -> str:
        if exe == "ffprobe":
            return json.dumps(
                {
                    "format": {"duration": "7.13", "format_name": "mov,mp4,m4a,3gp,3g2,mj2"},
                    "streams": [
                        {"codec_type": "audio", "codec_name": "aac"},
                        {
                            "codec_type": "video",
                            "codec_name": "h264",
                            "width": 720,
                            "height": 1280,
                            "avg_frame_rate": "30/1",
                        },
                    ],
                }
            )
        if "-c:v" in args:
            enc = args[args.index("-c:v") + 1]
            attempted_encoders.append(enc)
            if enc == "h264_mf":
                raise media_mod.VxApiMediaError("h264_mf unavailable in headless VM")
            Path(args[-1]).write_bytes(b"transcoded-h264-mp4")
            return ""
        # Cover extraction call
        Path(args[-1]).write_bytes(b"\xff\xd8\xff\xd9")
        return ""

    prepared = await media_mod.prepare_video(src_mp4, media_root, tool_runner=fake_tool)
    try:
        assert attempted_encoders == ["h264_mf", "libopenh264"]
        assert prepared.video_path != src_mp4 and prepared.video_path.is_file()
        assert prepared.cover_path.is_file() and prepared.play_length == 8
    finally:
        prepared.cleanup()

    # 2. send_native_video falls back to send_file(original_path) if prepare_video fails.
    fake_dll = _FakeVxDll()
    fake_dll.command_responder = lambda req: {
        "type": req["type"],
        "trace": req["trace"],
        "ok": True,
        "ret": 0,
        "msg": "ok",
        "data": {
            "newmsgid": f"m_{req['type']}",
            "file_id": "fid_fallback",
            "aes_key": "a" * 32,
            "file_md5": "b" * 32,
            "file_size": src_mp4.stat().st_size,
            "file_name": src_mp4.name,
        },
    }
    dummy_guard = SimpleNamespace(require_hook=lambda _p: None)
    monkeypatch.setattr(staged_bridge_modules.vxapi_client, "runtime_guard", lambda: dummy_guard)
    rt = staged_bridge_modules.vxapi_runtime.VxApiRuntime(
        tmp_path / "vxapi.dll", dll_loader=lambda _p: fake_dll
    )
    await rt.attach_pid(27980)
    client = staged_bridge_modules.vxapi_client.VxApiHookClient(rt, media_root)

    async def boom_prepare(_path: Path, _root: Path):
        raise media_mod.VxApiMediaError("simulated ffmpeg encoder missing")

    monkeypatch.setattr(staged_bridge_modules.vxapi_client, "prepare_video", boom_prepare)
    res = await client.send_native_video("88@chatroom", src_mp4)
    assert res.ok is True
    assert [cmd["type"] for _, cmd in fake_dll.sent_commands] == [10410, 10542]
    assert fake_dll.sent_commands[0][1]["data"]["file_type"] == "file"
    assert fake_dll.sent_commands[0][1]["data"]["file_path"] == str(src_mp4.resolve())
    rt.close()


@pytest.mark.asyncio
async def test_vxapi_10410_transient_retry_original_fallback_card_cover_and_10420_filesize(
    staged_bridge_modules, tmp_path: Path, monkeypatch
) -> None:
    """Verify 10410 WSA retry + mid-only fallback, link-card CDN thumb upload, 10420 file_size, and 3006."""
    from PIL import Image

    media_root = tmp_path / "media"
    media_root.mkdir(parents=True, exist_ok=True)

    # 1. 3006 join event must NOT copy nickname into group_nickname.
    joined = staged_bridge_modules.vxapi_events.normalize_vxapi_event(
        {
            "type": 3006,
            "data": {
                "room_wxid": "88@chatroom",
                "added": [{"wxid": "wxid_new", "nickname": "祈"}],
                "create_time": 1798680737,
                "msg_id": "1360122521",
            },
        },
        current_bot_wxid="wxid_bot",
    )
    assert len(joined) == 1
    assert joined[0].wechat_name == "祈"
    assert joined[0].group_nickname == ""

    # 2. High-res image triggers original_path upload; when all original_path retries hit
    #    WSA 10054, send_image falls back cleanly to thumb_path + mid_path only.
    big_png = tmp_path / "big.png"
    img = Image.new("RGB", (1800, 1400), (42, 128, 210))
    img.save(big_png, format="PNG")
    big_bytes = big_png.read_bytes()

    state_counters = {"orig_attempts": 0, "mid_attempts": 0, "dl_attempts": 0, "dl_file_sizes": []}
    fake_dll = _FakeVxDll()

    def responder(req: dict) -> dict:
        t = req["type"]
        d = req["data"]
        if t == 10400:
            return {"type": 10400, "trace": req["trace"], "ok": True, "ret": 0, "msg": "ok", "data": {"status": 1}}
        if t == 10410:
            if d.get("original_path"):
                state_counters["orig_attempts"] += 1
                return {
                    "type": 10410,
                    "trace": req["trace"],
                    "ok": False,
                    "ret": -2,
                    "msg": "send failed (WSA 10054)",
                    "data": {},
                }
            state_counters["mid_attempts"] += 1
            if state_counters["mid_attempts"] == 1:
                return {
                    "type": 10410,
                    "trace": req["trace"],
                    "ok": False,
                    "ret": -2,
                    "msg": "send failed (WSA 10054)",
                    "data": {},
                }
            return {
                "type": 10410,
                "trace": req["trace"],
                "ok": True,
                "ret": 0,
                "msg": "ok",
                "data": {
                    "file_id": "3057020100_cdn_thumb_handle",
                    "aes_key": "0123456789abcdef0123456789abcdef",
                    "file_md5": "a" * 32,
                    "file_size": 12345,
                    "mid_size": 12345,
                    "thumb_md5": "b" * 32,
                    "thumb_size": 4321,
                    "thumb_width": 180,
                    "thumb_height": 140,
                },
            }
        if t == 10420:
            state_counters["dl_attempts"] += 1
            state_counters["dl_file_sizes"].append(d.get("file_size"))
            if state_counters["dl_attempts"] == 1:
                return {
                    "type": 10420,
                    "trace": req["trace"],
                    "ok": False,
                    "ret": -2,
                    "msg": "InitializeSecurityContextW failed: 0x80090326",
                    "data": {},
                }
            Path(d["save_path"]).write_bytes(_sample_png_bytes())
            return {
                "type": 10420,
                "trace": req["trace"],
                "ok": True,
                "ret": 0,
                "msg": "ok",
                "data": {"file_path": d["save_path"], "size": len(_sample_png_bytes())},
            }
        return {
            "type": t,
            "trace": req["trace"],
            "ok": True,
            "ret": 0,
            "msg": "ok",
            "data": {"newmsgid": f"m_{t}"},
        }

    fake_dll.command_responder = responder
    dummy_guard = SimpleNamespace(require_hook=lambda _p: None)
    monkeypatch.setattr(staged_bridge_modules.vxapi_client, "runtime_guard", lambda: dummy_guard)

    async def _fast_sleep(_delay: float) -> None:
        return None

    monkeypatch.setattr(staged_bridge_modules.vxapi_client.asyncio, "sleep", _fast_sleep)

    rt = staged_bridge_modules.vxapi_runtime.VxApiRuntime(
        tmp_path / "vxapi.dll", dll_loader=lambda _p: fake_dll
    )
    await rt.attach_pid(27980)
    client = staged_bridge_modules.vxapi_client.VxApiHookClient(rt, media_root)

    r_img = await client.send_image("88@chatroom", big_png)
    assert r_img.ok is True and r_img.message_id == "m_10522"
    assert state_counters["orig_attempts"] == 3
    assert state_counters["mid_attempts"] == 2

    # 3. send_link_card uploads external cover via 10410 and injects <appattach> CDN thumb metadata.
    fetched_urls: list[str] = []

    def fake_fetch(url: str) -> bytes | None:
        fetched_urls.append(url)
        if url.startswith("https://hongniuzyimage.com/"):
            return big_bytes
        return staged_bridge_modules.vxapi_client._is_public_thumb_target(url) and b"" or None

    monkeypatch.setattr(
        staged_bridge_modules.vxapi_client, "_fetch_link_card_thumb_bytes", fake_fetch
    )
    r_drama = await client.send_link_card(
        "88@chatroom",
        "最新短剧推荐｜12部",
        "点击查看封面并选择播放",
        "https://hongniuzyimage.com/cover/demo.jpg",
        "https://player.yyslss.online/short-drama/demo",
    )
    assert r_drama.ok is True
    assert fetched_urls == ["https://hongniuzyimage.com/cover/demo.jpg"]
    drama_xml = fake_dll.sent_commands[-1][1]["data"]["xml"]
    assert "<cdnthumburl>3057020100_cdn_thumb_handle</cdnthumburl>" in drama_xml
    assert "<cdnthumbaeskey>0123456789abcdef0123456789abcdef</cdnthumbaeskey>" in drama_xml
    assert "<cdnthumblength>4321</cdnthumblength>" in drama_xml
    assert "<cdnthumbwidth>180</cdnthumbwidth>" in drama_xml
    assert "<cdnthumbheight>140</cdnthumbheight>" in drama_xml
    assert "<encryver>0</encryver>" in drama_xml
    assert "<thumburl>https://hongniuzyimage.com/cover/demo.jpg</thumburl>" in drama_xml

    # 4. Trusted wx.qlogo.cn avatar skips download & 10410 fast-path; loopback IP blocked by SSRF guard.
    assert staged_bridge_modules.vxapi_client._is_public_thumb_target("http://127.0.0.1/a.jpg") is False
    assert staged_bridge_modules.vxapi_client._is_public_thumb_target("http://192.168.1.2/a.jpg") is False
    r_avatar = await client.send_link_card(
        "88@chatroom",
        "👋 有成员离开了群聊",
        "名称: 祈\n时间：2026-12-31 09:26:15",
        "https://wx.qlogo.cn/mmhead/ver_1/demo/0",
        "https://weixin.qq.com",
    )
    assert r_avatar.ok is True
    assert len(fetched_urls) == 1  # wx.qlogo.cn did NOT trigger HTTP download

    # 5. Inbound image XML length/hdlength/cdnthumblength -> file_size passed into 10420 (+ transient retry).
    inbound_image = importlib.import_module("hook_bridge.inbound_image")
    xml_payload = (
        '<msg><img aeskey="6e67677462796b7a706f746f70776d63" encryver="0" '
        'cdnthumbaeskey="6e67677462796b7a706f746f70776d63" '
        'cdnthumburl="thumb_fid" cdnthumblength="3387" '
        'cdnmidimgurl="mid_fid" length="222987" '
        'cdnbigimgurl="big_fid" hdlength="2552184" /></msg>'
    )
    candidates = inbound_image.callback_image_candidates_from_payload({"content_xml": xml_payload})
    by_type = {c.image_type: c for c in candidates}
    assert by_type[2].file_size == 222987
    assert by_type[1].file_size == 2552184
    assert by_type[3].file_size == 3387

    (tmp_path / "vendor/hook").mkdir(parents=True, exist_ok=True)
    (tmp_path / "vendor/hook/vxapi.dll").write_bytes(b"dll")
    cfg_path = tmp_path / "config_dl.json"
    cfg_path.write_text(json.dumps({"hook_dll_path": "vendor/hook/vxapi.dll"}))
    settings = staged_bridge_modules.config.Settings.load(cfg_path)
    state = staged_bridge_modules.state.BridgeState(600, 100)
    state.set_identity("wxid_bot", "小妹")
    app = staged_bridge_modules.app.BridgeApplication(
        settings, launch_injector=False, hook=client, state=state
    )
    dest = media_root / "inbound.jpg"
    ok = await app._download_cdn_candidates(dest, (by_type[2],), "msg-img-1")
    assert ok is True and dest.is_file()
    assert state_counters["dl_attempts"] == 2
    assert state_counters["dl_file_sizes"] == [222987, 222987]

    rt.close()





