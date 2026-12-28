"""Backend contract tests for model provider presets and portal URL allowlist."""
from __future__ import annotations

from wechatrebot_manager import app_shell
from wechatrebot_manager.provider import (
    MODEL_PROVIDER_PRESETS,
    PROVIDER_PORTAL_URLS,
    SILICONFLOW_PORTAL_URL,
)
from test_app_shell import _api


def test_siliconflow_embedding_preset_and_portal_metadata() -> None:
    sf = next(item for item in MODEL_PROVIDER_PRESETS if item["id"] == "siliconflow")
    assert sf["api_base"] == "https://api.siliconflow.cn/v1"
    assert sf["model"] == "BAAI/bge-m3"
    assert sf["service_kind"] == "embedding"
    assert "embedding" in sf["supported_kinds"]
    assert sf["default_models"]["embedding"] == "BAAI/bge-m3"
    assert sf["portal_url"] == SILICONFLOW_PORTAL_URL
    assert PROVIDER_PORTAL_URLS["siliconflow"] == SILICONFLOW_PORTAL_URL


def test_open_provider_portal_only_opens_allowlisted_official_urls(tmp_path, monkeypatch) -> None:
    opened: list[str] = []
    monkeypatch.setattr(app_shell.webbrowser, "open", lambda url: opened.append(url) or True)
    api = _api(tmp_path)

    assert "open_provider_portal" in app_shell.PUBLIC_API_METHODS
    ok_resp = api.open_provider_portal("siliconflow")
    assert ok_resp["ok"] is True
    assert ok_resp["data"] == {"opened": True, "url": SILICONFLOW_PORTAL_URL}
    assert opened == [SILICONFLOW_PORTAL_URL]

    for bad in ("", "unknown", "https://evil.example/ak", "../siliconflow"):
        bad_resp = api.open_provider_portal(bad)
        assert bad_resp["ok"] is False
    assert opened == [SILICONFLOW_PORTAL_URL]
