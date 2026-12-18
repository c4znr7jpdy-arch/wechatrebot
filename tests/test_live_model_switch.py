"""Run the actual manager and patched config/selection code without a bot or network."""
from __future__ import annotations

import ast
import asyncio
import copy
import json
import logging
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest

from test_app_shell import _api
from test_hot_config_runtime import _patched_runtime_source, _runtime_function
from test_plugin_portability import _patched
from wechatrebot_manager import model_api
from wechatrebot_manager.customer_config import ProviderService
from wechatrebot_manager.plugin_configuration import _json_revision
from wechatrebot_manager.plugin_errors import EngineUnavailableError, PluginCenterError

try:
    from wechatrebot_manager.engine_api import EngineApiClient, EngineRequestTimeout
except ImportError:
    # The older product baseline exposes only the public unavailable error.
    # Keep this regression suite usable across both engine API revisions.
    from wechatrebot_manager.engine_api import EngineApiClient

    class EngineRequestTimeout(EngineUnavailableError):
        pass

MODULE = "astrbot_plugin_angel_heart"
PLUGINS = "/api/v1/plugins"
CONFIG = f"{PLUGINS}/{MODULE}/config"
SYSTEM = "/api/v1/system-config"
LIVE = SYSTEM + "?model_switch=true"
A, B, C = "sample/A", "sample/B", "sample/C"


def _methods(source, cls, keep, scope):
    node = next(n for n in ast.parse(source).body if isinstance(n, ast.ClassDef) and n.name == cls)
    node.decorator_list = []
    node.bases = [ast.Name(id="dict" if cls == "AstrBotConfig" else "object", ctx=ast.Load())]
    node.body = [n for n in node.body if getattr(n, "name", None) in keep]
    assert {n.name for n in node.body} == set(keep)
    mod = ast.fix_missing_locations(ast.Module(body=[node], type_ignores=[]))
    exec(compile(mod, "shipped-switch", "exec"), scope)
    return scope[cls]


@pytest.fixture(scope="module")
def shipped(tmp_path_factory):
    engine = tmp_path_factory.mktemp("engine")
    plugin = tmp_path_factory.mktemp("plugin")
    svc = _patched_runtime_source(engine, Path("astrbot/dashboard/services/config_service.py"))
    cfg = _patched_runtime_source(engine, Path("astrbot/core/config/astrbot_config.py"))
    api = _patched_runtime_source(engine, Path("astrbot/dashboard/api/plugins.py"))
    main = _patched(plugin, MODULE, "main.py", all_patches=True)
    scope = dict(globals(), logger=logging.getLogger("isolated"), star_registry=[],
                 Depends=lambda x: None, require_plugin_scope=None, get_config_file_service=None,
                 _model_dict=lambda obj: obj, ok=lambda data, **kw: data)
    for func in ("_chat_runtime", "_supports_analysis_switch", "validate_config"):
        _runtime_function(svc, func, scope)
    return NS(
        registry=scope["star_registry"],
        config=_methods(cfg, "AstrBotConfig", {"write_snapshot", "save_config", "__setattr__"}, scope),
        files=_methods(svc, "ConfigFileService", {"__init__", "get_plugin_metadata_by_name",
                       "save_plugin_configs", "_apply_analysis_switch", "_verify_hot_config"}, scope),
        display=_methods(svc, "ConfigDisplayService", {"get_plugin_config"}, scope),
        profile=_methods(svc, "ConfigProfileService", {"get_system_config"}, scope),
        put=_runtime_function(api, "update_plugin_config", scope),
        plugin=_methods(main, "AngelHeartPlugin", {"_commercial_analysis_binding"}, scope),
        analyzer=_methods((plugin / "core/llm_analyzer.py").read_text("utf-8-sig"), "LLMAnalyzer",
                          {"analyzer_model_name", "_call_ai_model", "analyze_and_decide"}, scope),
        front=_methods((plugin / "roles/front_desk.py").read_text("utf-8-sig"), "FrontDesk",
                       {"_maybe_private_llm_compress"}, scope),
    )


@pytest.fixture
def case(tmp_path, shipped, monkeypatch):
    monkeypatch.delenv("WECHATREBOT_DISABLE_ANALYSIS_HOT_SWITCH", raising=False)
    (tmp_path / "app/astrbot/data/plugins" / MODULE).mkdir(parents=True)
    providers = {key: NS(text_chat=AsyncMock(return_value=NS(completion_text=key))) for key in (A, B, C)}
    services = tuple(ProviderService(key, "sample", key, "https://example.test/v1",
                                    key[-1], "synthetic", key == A, False) for key in providers)
    monkeypatch.setattr(model_api, "load_provider_services", lambda *args, **kwargs: services)
    path = tmp_path / "analysis.json"
    config = shipped.config(analyzer_model=A, image_caption_provider_id=A, extra={"keep": True})
    object.__setattr__(config, "config_path", str(path))
    object.__setattr__(config, "schema", {"analyzer_model": {"type": "string"}})
    config.save_config()
    system = {"provider_settings": {"default_provider_id": A, "llm_compress_provider_id": A,
                                    "embedding_provider_id": "keep", "agent_runner_type": "local"}}
    ctx = NS(get_provider_by_id=providers.get, get_all_providers=lambda: list(providers.values()),
             get_using_provider=lambda: providers.get(system["provider_settings"]["default_provider_id"]))
    agent = NS(llm_compress_provider_id=A)
    stage = NS(agent_sub_stage=NS(agent_sub_stage=NS(main_agent_cfg=agent)))
    lifecycle = NS(
        plugin_manager=NS(_pm_lock=asyncio.Lock(), reload=AsyncMock(side_effect=AssertionError("reload"))),
        star_context=ctx, provider_manager=NS(provider_insts=list(providers.values()), inst_map=providers),
        astrbot_config_mgr=NS(confs={"default": system}),
        pipeline_scheduler_mapping={"default": NS(stages=[stage])},
    )
    profile = shipped.profile()
    profile.core_lifecycle = lifecycle
    profile.get_system_schema = lambda: {"config": copy.deepcopy(system)}
    service = shipped.files(lifecycle)
    analyzer, front, plugin = shipped.analyzer(), shipped.front(), shipped.plugin()
    cm = type("Live", (), {"analyzer_model": property(lambda _: config.get("analyzer_model", ""))})()
    cm.for_chat = lambda _: NS(alias="demo")
    analyzer.config_manager = front.config_manager = plugin.config_manager = cm
    analyzer._initial_model_name = A
    analyzer.is_ready = True
    analyzer._build_prompt = lambda *args, **kw: "sample"
    analyzer._parse_response = lambda text, *args: text
    analyzer.context = front.astr_context = plugin.context = ctx
    plugin.secretary, plugin.front_desk = NS(llm_analyzer=analyzer), front
    metadata = NS(name=MODULE, module_path=f"data.plugins.{MODULE}.main", i18n={},
                  star_cls=plugin, config=config, activated=True)
    shipped.registry[:] = [metadata]
    c = NS(api=_api(tmp_path), lifecycle=lifecycle, config=config, providers=providers,
           path=path, system=system, service=service, meta=metadata, calls=[], analyzer=analyzer,
           front=front, mode="", plugin=plugin)

    def request(self, method, uri, payload=None):
        c.calls.append((method, uri))
        if uri == PLUGINS:
            return [{"name": MODULE, "root_dir_name": MODULE, "activated": metadata.activated}]
        if (method, uri) == ("GET", LIVE):
            return profile.get_system_config(model_switch=True)
        if (method, uri) == ("PUT", SYSTEM):
            system.update(copy.deepcopy(payload))
            if c.mode != "stale pipeline":
                agent.llm_compress_provider_id = payload["provider_settings"]["llm_compress_provider_id"]
            if c.mode == "lost system receipt":
                raise EngineRequestTimeout()
            return {}
        if (method, uri) == ("GET", CONFIG):
            data = copy.deepcopy({**shipped.display().get_plugin_config(MODULE), "config": dict(config)})
            if c.mode == "stale readback" and ("PUT", CONFIG) in c.calls:
                data["analysis_switch"]["binding"] = A
            return data
        assert (method, uri) == ("PUT", CONFIG)
        if c.mode == "reject":
            raise PluginCenterError("write rejected")
        if c.mode == "timeout":
            raise EngineRequestTimeout()
        try:
            result = asyncio.run(shipped.put(plugin_id=MODULE, payload=payload, service=service))
        except ValueError as exc:
            raise PluginCenterError(str(exc)) from exc
        if c.mode == "lost plugin receipt":
            raise EngineRequestTimeout()
        return result

    monkeypatch.setattr(EngineApiClient, "request", request)
    return c


@pytest.mark.parametrize("mode", ["", "lost system receipt", "lost plugin receipt"])
def test_followed_switch_updates_live_consumers_without_reloading(case, mode):
    c = case
    c.mode = mode
    for target in (B, A):
        c.calls.clear()
        result = c.api.set_default_provider(target)
        assert result["ok"], result
        assert result["data"]["binding_state"] == "applied"
        assert c.calls == [("GET", PLUGINS), ("GET", LIVE), ("PUT", SYSTEM), ("GET", LIVE),
                           ("GET", CONFIG), ("PUT", CONFIG), ("GET", PLUGINS), ("GET", CONFIG)]
        assert c.meta.star_cls is c.plugin
        assert c.config == json.loads(c.path.read_text("utf-8-sig")) == {
            "analyzer_model": target, "image_caption_provider_id": A, "extra": {"keep": True}}
        assert c.system["provider_settings"]["embedding_provider_id"] == "keep"
        c.lifecycle.plugin_manager.reload.assert_not_called()
        for item in c.providers.values():
            item.text_chat.assert_not_called()
        assert c.plugin._commercial_analysis_binding() == target


def test_explicit_binding_and_disabled_plugin(case):
    case.config.save_config({"analyzer_model": C})
    assert case.api.set_default_provider(B)["ok"]
    assert ("PUT", CONFIG) not in case.calls and case.config["analyzer_model"] == C
    case.meta.activated = False
    case.meta.star_cls = None
    case.config.save_config({"analyzer_model": ""})
    result = case.api.set_default_provider(A)
    assert result["data"]["binding_state"] == "pending_enable"
    assert case.config["analyzer_model"] == A and not case.meta.activated
    case.lifecycle.plugin_manager.reload.assert_not_called()


@pytest.mark.parametrize("mode", ["not loaded", "wrong type", "stale pipeline", "stale readback", "timeout"])
def test_unconfirmed_switch_is_never_replayed_or_reported_as_applied(case, mode):
    case.mode = mode
    if mode == "not loaded":
        case.providers.pop(B)
    if mode == "wrong type":
        case.lifecycle.provider_manager.provider_insts.remove(case.providers[B])
    result = case.api.set_default_provider(B)
    assert not result["ok"]
    if mode in {"not loaded", "wrong type"}:
        assert ("PUT", SYSTEM) not in case.calls
    if mode in {"timeout", "stale readback"}:
        assert case.calls.count(("PUT", CONFIG)) == 1
        assert result["error"]["switched_id"] == B
        assert not result["error"]["retry_binding"]
    else:
        assert ("PUT", CONFIG) not in case.calls


@pytest.mark.parametrize("conflict", [False, True])
def test_retry_never_repeats_system_write_or_overwrites_newer_binding(case, conflict):
    case.mode = "reject"
    result = case.api.set_default_provider(B)
    assert not result["ok"] and result["error"]["retry_binding"]
    assert case.system["provider_settings"]["default_provider_id"] == B
    if conflict:
        case.config.save_config({"analyzer_model": C})
    case.mode = ""
    retry = case.api.set_default_provider(B, True)
    assert retry["ok"] is not conflict
    assert case.calls.count(("PUT", SYSTEM)) == 1
    assert case.config["analyzer_model"] == (C if conflict else B)
    assert not case.api.set_default_provider(B, True)["ok"]


@pytest.mark.parametrize("exc", [EngineRequestTimeout(), EngineUnavailableError()])
def test_unknown_engine_state_never_writes_offline(case, monkeypatch, exc):
    def unavailable(*args):
        raise exc
    monkeypatch.setattr(EngineApiClient, "request", unavailable)
    monkeypatch.setattr(model_api, "set_default_provider", lambda *_: pytest.fail("offline write"))
    case.api._lifecycle.maintenance_stopped = lambda: False
    result = case.api.set_default_provider(B)
    assert not result["ok"] and result["error"]["readback_required"]


@pytest.mark.parametrize("failure", ["stale", "extra", "not following", "write", "verification", "locked"])
def test_engine_rejects_conflicts_and_restores_failed_binding(case, failure, monkeypatch):
    c = case
    revision = _json_revision(c.config)
    candidate = dict(c.config, analyzer_model=B)
    intent = {"active": True, "previous": A}
    if failure == "stale":
        revision = "stale"
    if failure == "extra":
        candidate["extra"] = {"keep": False}
    if failure == "not following":
        intent["previous"] = C
    if failure == "write":
        def fail(*args, **kwargs):
            raise OSError("no space")
        monkeypatch.setattr(type(c.config), "write_snapshot", fail)
    if failure == "verification":
        c.front.config_manager = NS(analyzer_model=A)
    if failure == "locked":
        asyncio.run(c.lifecycle.plugin_manager._pm_lock.acquire())
    EngineApiClient(c.path.parent).set_default_provider(B, switch=True)
    with pytest.raises(ValueError):
        asyncio.run(c.service.save_plugin_configs(candidate, MODULE, revision, analysis_switch=intent))
    assert c.config == json.loads(c.path.read_text("utf-8-sig"))
    assert c.config["analyzer_model"] == A and c.config["extra"] == {"keep": True}
    c.lifecycle.plugin_manager.reload.assert_not_called()


def test_inflight_retry_keeps_old_provider_new_analysis_and_private_summary_use_new(case, monkeypatch):
    c = case

    async def exercise():
        started, finish = asyncio.Event(), asyncio.Event()
        seen = []
        async def old_request(**kwargs):
            seen.append(A)
            if not started.is_set():
                started.set()
                await finish.wait()
                raise ValueError("retry")
            return NS(completion_text=A)
        async def summarize(_chat, send):
            seen.append(await send("private"))
        c.front.context = NS(conversation_ledger=NS(
            _should_compress=lambda _: True, maybe_llm_compress_private=summarize))
        c.providers[A].text_chat = old_request
        monkeypatch.setattr(asyncio, "sleep", AsyncMock())
        pending = asyncio.create_task(c.analyzer.analyze_and_decide([], [], "sample"))
        await asyncio.wait_for(started.wait(), 2)
        assert (await asyncio.to_thread(c.api.set_default_provider, B))["ok"]
        assert await c.analyzer.analyze_and_decide([], [], "sample") == B
        await c.front._maybe_private_llm_compress("sample")
        finish.set()
        assert await asyncio.wait_for(pending, 2) == A
        assert seen == [A, B, A]
        assert c.providers[B].text_chat.await_count == 2

    asyncio.run(exercise())


def test_fallback_still_requires_a_new_instance_and_preserves_generic_validation(case, monkeypatch):
    monkeypatch.setenv("WECHATREBOT_DISABLE_ANALYSIS_HOT_SWITCH", "1")

    async def reload(name):
        assert name == MODULE
        case.meta.star_cls = NS()
        return True, None

    case.lifecycle.plugin_manager.reload = AsyncMock(side_effect=reload)
    result = case.api.set_default_provider(B)
    assert result["ok"]
    assert case.meta.star_cls is not case.plugin
    case.lifecycle.plugin_manager.reload.assert_awaited_once_with(MODULE)
    assert case.config["analyzer_model"] == B


def test_binding_recovery_failure_does_not_claim_restore_or_overwrite_an_external_edit(case, monkeypatch):
    c = case
    original = type(c.config).write_snapshot
    def write_then_edit(config, values):
        original(config, {**values, "extra": {"external": True}})
    monkeypatch.setattr(type(c.config), "write_snapshot", write_then_edit)
    EngineApiClient(c.path.parent).set_default_provider(B, switch=True)
    with pytest.raises(ValueError, match="恢复未确认"):
        asyncio.run(c.service.save_plugin_configs(
            dict(c.config, analyzer_model=B), MODULE, _json_revision(c.config),
            analysis_switch={"active": True, "previous": A},
        ))
    assert json.loads(c.path.read_text("utf-8-sig"))["extra"] == {"external": True}
    assert c.config["analyzer_model"] == A
    c.lifecycle.plugin_manager.reload.assert_not_called()


def test_not_installed_does_not_create_plugin_configuration(case):
    path = case.api._install_root / "app/astrbot/data/plugins" / MODULE
    path.rmdir()
    assert case.api.set_default_provider(B)["ok"]
    assert case.calls == [("GET", PLUGINS), ("GET", LIVE), ("PUT", SYSTEM), ("GET", LIVE)]
    assert not path.exists() and not (path.parents[1] / "config" / f"{MODULE}_config.json").exists()


def test_missing_receipt_never_reports_success(case, monkeypatch):
    request = EngineApiClient.request
    def drop_receipt(self, method, uri, payload=None):
        response = request(self, method, uri, payload)
        return {} if (method, uri) == ("PUT", CONFIG) else response
    monkeypatch.setattr(EngineApiClient, "request", drop_receipt)
    result = case.api.set_default_provider(B)
    assert not result["ok"]
    assert result["error"]["switched_id"] == B and not result["error"]["retry_binding"]
    assert case.calls.count(("PUT", CONFIG)) == 1
