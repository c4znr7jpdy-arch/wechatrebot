"""Exercise provider choice without calling a real model, bridge or account."""
from types import SimpleNamespace

import pytest

from wechatrebot_manager import social_api


def test_moments_model_fallback_is_automatic_and_not_in_public_settings(monkeypatch, tmp_path):
    app = social_api.SocialMixin()
    app._install_root = tmp_path
    app._social_init()
    monkeypatch.setattr(app, "_mom_guard", lambda *args: "run")

    def provider(name, kind="chat", configured=True):
        return SimpleNamespace(provider_id=name, display_name=name, model=name, is_default=name == "main",
                               service_kind=kind, configured=configured, modalities=("text",))

    services = [provider("missing", configured=False), provider("image", "image"),
                provider("second"), provider("main"), provider("third")]
    monkeypatch.setattr(social_api, "load_provider_services", lambda root: services)
    status = app._mom_status("sample")
    assert status["default_model"]["id"] == "main"
    assert status["models"] == [{"id": name, "name": name} for name in ("second", "main", "third")]
    assert status["settings"] == {"auto_like": False, "auto_comment": False, "model_id": ""}
    assert "fallback_model_id" not in status

    calls = []
    fail = set()

    def complete(account, model, content, run_id):
        calls.append(model.provider_id)
        if model.provider_id in fail:
            raise TimeoutError("offline test")
        return "回复"

    monkeypatch.setattr(app, "_mom_completion", complete)
    post = {"type": 2, "_media": [], "text": "测试"}

    def generate():
        return app._mom_generate("sample", post, status["settings"], "run")

    assert generate() == "回复"
    assert calls == ["main"]
    calls.clear()
    assert app._mom_generate("sample", post, status["settings"], "run", model_id="third") == "回复"
    assert calls == ["third"]
    calls.clear()
    fail.add("main")
    assert generate() == "回复"
    assert calls == ["main", "second"]
    calls.clear()
    fail.add("second")
    with pytest.raises(social_api.SocialError):
        generate()
    assert calls == ["main", "second"]
