"""Backend and bridge tests for real chat sending from the manager UI."""
from __future__ import annotations

import asyncio
import importlib.util
from pathlib import Path
import shutil
import subprocess
import sys
from types import SimpleNamespace

from aiohttp.test_utils import TestClient, TestServer
import pytest

from wechatrebot_manager import app_shell, group_directory
from wechatrebot_manager.error_catalog import load_error_catalog
from wechatrebot_manager.licensing import runtime_guard as rg_mod
from wechatrebot_manager.licensing.protocol import LicenseError


REPO = Path(__file__).resolve().parents[1]


def _load_patched_bridge(tmp_path: Path):
    """Apply all hook-bridge patches into a temp copy and import callback_server + history_store."""
    stage = tmp_path / "bridge_stage"
    stage.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=stage, check=True)
    dst = stage / "hook_41827_astrbot_bridge"
    shutil.copytree(REPO / "vendor" / "hook_41827_astrbot_bridge", dst)
    for patch in sorted((REPO / "patches").glob("hook-bridge-*.patch")):
        subprocess.run(["git", "apply", str(patch)], cwd=stage, check=True)

    pkg_root = dst / "src"
    sys.path.insert(0, str(pkg_root))
    try:
        for mod in list(sys.modules):
            if mod == "hook_bridge" or mod.startswith("hook_bridge."):
                sys.modules.pop(mod, None)
        import hook_bridge.callback_server as callback_server
        import hook_bridge.history_store as history_store
        import hook_bridge.models as models
        return callback_server, history_store, models
    finally:
        sys.path.remove(str(pkg_root))


class _FakeHook:
    def __init__(self, models_mod):
        self.calls = []
        self._models = models_mod
        self.fail_text_error = ""

    async def send_text(self, wxid: str, text: str):
        self.calls.append(("text", wxid, text))
        if self.fail_text_error:
            return self._models.SendResult(ok=False, error=self.fail_text_error)
        return self._models.SendResult(ok=True, message_id="msg_text_1", create_time=1798500001)

    async def send_at_text(self, room_id: str, text: str, wxids):
        self.calls.append(("at_text", room_id, text, list(wxids)))
        return self._models.SendResult(ok=True, message_id="msg_at_1", create_time=1798500002)

    async def send_image(self, wxid: str, path: Path):
        self.calls.append(("image", wxid, str(path)))
        return self._models.SendResult(ok=True, message_id="msg_img_1", create_time=1798500003)

    async def send_file(self, wxid: str, path: Path):
        self.calls.append(("file", wxid, str(path)))
        return self._models.SendResult(ok=True, message_id="msg_file_1", create_time=1798500004)


def test_manager_send_api_exposed_and_validates_payload(tmp_path: Path):
    assert "send_chat_message" in app_shell.PUBLIC_API_METHODS
    assert "pick_chat_attachment" in app_shell.PUBLIC_API_METHODS

    api = app_shell.ApplicationApi.__new__(app_shell.ApplicationApi)
    api._install_root = tmp_path
    api._catalog = load_error_catalog()
    api._lifecycle = SimpleNamespace(
        fresh_runtime_snapshot=lambda: SimpleNamespace(
            account_status_available=True,
            wechat_logged_in=True,
            wechat_identity="wxid_bot",
            account_session="sess-1",
        ),
        events=SimpleNamespace(emit=lambda *a, **k: None),
    )
    api._license_client = lambda: SimpleNamespace(snapshot=lambda _acct: {"enabled": False})
    api._history = SimpleNamespace(sync=lambda: 1)
    sent_calls = []
    api._groups = SimpleNamespace(
        send_message=lambda acct, conv, payload: (
            sent_calls.append((acct, conv, payload))
            or {"account_id": acct, "target_id": conv, "kind": payload["kind"], "sent": True}
        )
    )

    # Empty text rejected
    empty = api.send_chat_message("51632940287@chatroom", {"kind": "text", "text": "   "}, "wxid_bot")
    assert empty["ok"] is False

    # Valid group @ text succeeds and triggers history sync
    res = api.send_chat_message(
        "51632940287@chatroom",
        {"kind": "text", "text": "@张三 晚上好", "at_list": ["wxid_zhangsan"]},
        "wxid_bot",
    )
    assert res["ok"] is True
    assert res["data"]["sent"] is True
    assert sent_calls[0][0] == "wxid_bot"
    assert sent_calls[0][1] == "51632940287@chatroom"
    assert sent_calls[0][2]["at_list"] == ["wxid_zhangsan"]

    # Account change rejected safely
    changed = api.send_chat_message("51632940287@chatroom", {"kind": "text", "text": "hi"}, "wxid_other")
    assert changed["ok"] is True and changed["data"]["account_changed"] is True

    # Paused license returns non-retryable license denial
    def paused_send(*_args):
        raise LicenseError("automation_paused", "请在运行中心启动机器人后重试。")

    api._groups = SimpleNamespace(send_message=paused_send)
    api._catalog = {}
    api._license_failed = lambda exc, record=True: {
        "ok": False,
        "error": {"code": f"LIC-{exc.code}", "message": str(exc), "recorded": record},
    }
    denied = api.send_chat_message("51632940287@chatroom", {"kind": "text", "text": "hi"}, "wxid_bot")
    assert denied["ok"] is False
    assert denied["error"]["code"] == "LIC-automation_paused"
    assert denied["error"]["retryable"] is False


def test_bridge_manager_send_route_auth_send_and_history_recording(tmp_path: Path, monkeypatch):
    cb, hs, models = _load_patched_bridge(tmp_path)
    token = "a" * 48
    hook = _FakeHook(models)
    store = hs.MessageHistoryStore(tmp_path / "message-history.db")
    guard_state = {"paused": False}

    class _FakeLicenseClient:
        def snapshot(self, account_id: str = ""):
            if guard_state["paused"]:
                return {
                    "enabled": True,
                    "can_run": False,
                    "authorized": True,
                    "state": "paused",
                    "account": account_id or "wxid_bot",
                    "run_id": "",
                    "message": "自动化已暂停，请在运行中心启动后重试。",
                }
            return {
                "enabled": True,
                "can_run": True,
                "authorized": True,
                "state": "active",
                "account": account_id or "wxid_bot",
                "run_id": "run-test-1",
                "message": "",
            }

    monkeypatch.setattr(rg_mod, "load_channel", lambda _root: SimpleNamespace(enabled=True))
    real_guard = rg_mod.RuntimeGuard(
        root=tmp_path,
        client=_FakeLicenseClient(),
        account_source=lambda: "wxid_bot",
    )
    monkeypatch.setattr(cb, "runtime_guard", lambda: real_guard)

    img = tmp_path / "sample.png"
    img.write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * 32)
    doc = tmp_path / "notes.txt"
    doc.write_text("hello", encoding="utf-8")

    async def scenario():
        app = cb.create_callback_app(
            asyncio.Queue(),
            1024 * 1024,
            status_provider=lambda: {"wechat_identity": "wxid_bot"},
            manager_hook=hook,
            manager_query_token=token,
            manager_history=store,
        )
        headers = {"X-WeChatReBot-Token": token, "X-WeChatReBot-Account": "wxid_bot"}
        async with TestClient(TestServer(app)) as client:
            # Cross-origin rejected
            r0 = await client.post("/api/manager/send", json={"target_id": "wxid_friend", "kind": "text", "text": "hi"}, headers={**headers, "Origin": "https://evil.example"})
            assert r0.status == 403

            # Bad token rejected
            r1 = await client.post("/api/manager/send", json={"target_id": "wxid_friend", "kind": "text", "text": "hi"}, headers={"X-WeChatReBot-Token": "bad", "X-WeChatReBot-Account": "wxid_bot"})
            assert r1.status == 401

            # Group @ text send + history recording
            r2 = await client.post(
                "/api/manager/send",
                json={"target_id": "51632940287@chatroom", "kind": "text", "text": "@张三 你好", "at_list": ["wxid_zhangsan"], "sender_name": "小妹"},
                headers=headers,
            )
            assert r2.status == 200
            body2 = await r2.json()
            assert body2["ok"] is True and body2["data"]["sent"] is True
            assert hook.calls[-1] == ("at_text", "51632940287@chatroom", "@张三 你好", ["wxid_zhangsan"])

            # Image send
            r3 = await client.post(
                "/api/manager/send",
                json={"target_id": "wxid_friend", "kind": "image", "file_path": str(img), "sender_name": "小妹"},
                headers=headers,
            )
            assert r3.status == 200
            assert hook.calls[-1][0] == "image"

            # File send
            r4 = await client.post(
                "/api/manager/send",
                json={"target_id": "wxid_friend", "kind": "file", "file_path": str(doc), "sender_name": "小妹"},
                headers=headers,
            )
            assert r4.status == 200
            assert hook.calls[-1][0] == "file"

            # Hook SendResult(ok=False, error=...) surfaces error detail with 502
            hook.fail_text_error = "微信客户端暂未在线"
            r4b = await client.post(
                "/api/manager/send",
                json={"target_id": "wxid_friend", "kind": "text", "text": "offline test"},
                headers=headers,
            )
            assert r4b.status == 502
            body4b = await r4b.json()
            assert body4b["ok"] is False
            assert "微信客户端暂未在线" in body4b["error"]
            hook.fail_text_error = ""

            # Paused license rejected with 403 LIC-automation_paused
            guard_state["paused"] = True
            r5 = await client.post(
                "/api/manager/send",
                json={"target_id": "wxid_friend", "kind": "text", "text": "blocked"},
                headers=headers,
            )
            assert r5.status == 403
            body5 = await r5.json()
            assert body5["error"]["code"] == "LIC-automation_paused"
            assert body5["error"]["retryable"] is False

    asyncio.run(scenario())

    # Verify all 3 successful outbound sends were recorded into bridge history store
    with store._connect() as conn:
        rows = conn.execute("SELECT account_id, session_id, role, content FROM messages ORDER BY id").fetchall()
    assert len(rows) == 3
    assert rows[0] == ("wxid_bot", "hook_bridge:GroupMessage:51632940287@chatroom", "assistant", "@张三 你好")
    assert rows[1] == ("wxid_bot", "hook_bridge:FriendMessage:wxid_friend", "assistant", "[图片]")
    assert rows[2] == ("wxid_bot", "hook_bridge:FriendMessage:wxid_friend", "assistant", "[文件]")
