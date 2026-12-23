"""Local-only Sub2API and real manager/activation HTTP contract checks."""
from __future__ import annotations

import asyncio
import secrets
from types import SimpleNamespace

from aiohttp import web
from aiohttp.test_utils import TestServer
import httpx
from openai import APIError, AsyncOpenAI
import pytest
import pytest_asyncio

from services.activation_service import free_models
from services.activation_service.app import create_app
from services.activation_service.store import LicenseStore
from wechatrebot_manager.licensing import runtime_guard as runtime
from wechatrebot_manager.licensing.client import http_transport
from wechatrebot_manager.licensing.protocol import (
    FREE_MODEL_BASE, FREE_MODEL_CHAT, FREE_MODEL_MARKER, LicenseError, canonical,
)
from wechatrebot_manager.customer_config import load_provider_services
from test_license_client import setup
from test_license_api import make_api

ACCOUNT = "wxid_synthetic_free"


@pytest_asyncio.fixture
async def relay(setup, tmp_path, monkeypatch):
    client, service, clock, _ = setup
    store = LicenseStore(tmp_path / "server/activation.db")
    case = SimpleNamespace(client=client, store=store, clock=clock, requests=[], status=200,
                           key=secrets.token_hex(16), models=["demo-a", "demo-b"])
    config = tmp_path / "free-models.json"
    case.config = config
    config.write_bytes(canonical({"api_key": case.key, "models": "group"}))

    async def sub2(request):
        assert request.headers.get("Authorization") == "Bearer " + case.key
        assert "X-Private" not in request.headers
        body = await request.json() if request.method == "POST" else {}
        case.requests.append((request.path, body))
        if case.status != 200:
            return web.json_response({"error": {"message": case.key}}, status=case.status)
        if request.method == "GET":
            return web.json_response({"data": [{"id": item} for item in case.models]})
        if body.get("stream") and getattr(case, "interrupted", False):
            return web.Response(body=b'data: {"error":{"message":"' + case.key.encode() + b'"}}\n\n',
                                content_type="text/event-stream")
        if body.get("stream"):
            return web.Response(body=b'data: {"choices":[{"delta":{"content":"hi"}}]}\n\ndata: [DONE]\n\n',
                                content_type="text/event-stream")
        return web.json_response({"choices": [{"message": {"content": "hi"}}]})

    upstream = web.Application()
    upstream.router.add_get("/v1/models", sub2)
    upstream.router.add_post("/v1/chat/completions", sub2)
    application = create_app(store, service.key, "test", clock=lambda: clock.server, models_path=config)
    async with TestServer(upstream) as sub2_server, TestServer(application) as server:
        monkeypatch.setattr(free_models, "SUB2_API", str(sub2_server.make_url("/v1")))
        client.transport = lambda url, body: http_transport(str(server.make_url("/v1/" + body["action"])), body)
        case.url = str(server.make_url(FREE_MODEL_BASE + FREE_MODEL_CHAT))
        case.api, _, _ = make_api(client, account=ACCOUNT)
        case.lease = await asyncio.to_thread(client.claim_trial, ACCOUNT)
        case.catalog = await asyncio.to_thread(client.free_models)
        case.endpoint = case.catalog["api_base"] + FREE_MODEL_CHAT
        case.run = client.authorize_run(ACCOUNT)
        guard = runtime.RuntimeGuard(client.root, client=client, account_source=lambda: ACCOUNT)
        monkeypatch.setattr(runtime, "_guard", guard)
        yield case


def payload(model="demo-a", stream=False):
    return {"model": model, "messages": [{"role": "user", "content": "demo"}], "stream": stream}


def relay_client(relay):
    async def local_server(request):
        assert relay.key not in str(request.headers)
        async with httpx.AsyncClient(trust_env=False) as caller:
            return await caller.post(relay.url, content=request.content, headers=request.headers)

    client = httpx.AsyncClient(transport=httpx.MockTransport(local_server), trust_env=False)
    return runtime.configure_free_model_transport(client, FREE_MODEL_MARKER)


@pytest.mark.asyncio
async def test_openai_chat_completions_and_sse_through_relay(relay):
    async with AsyncOpenAI(api_key=FREE_MODEL_MARKER, base_url=relay.catalog["api_base"],
                           http_client=relay_client(relay), max_retries=0) as sdk:
        result = await sdk.chat.completions.create(**payload())
        assert result.choices[0].message.content == "hi"
        stream = await sdk.chat.completions.create(**payload(stream=True))
        assert [chunk.choices[0].delta.content async for chunk in stream] == ["hi"]
        relay.interrupted = True
        stream = await sdk.chat.completions.create(**payload(stream=True))
        with pytest.raises(APIError) as caught:
            await anext(stream.__aiter__())
        assert relay.key not in str(caught.value)
        assert relay.store.admin_metrics(now=relay.clock.server)["faults"] == {"model": 1}


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_chat_transport_uses_device_proof_and_server_key_only(relay, stream):
    assert relay.catalog["items"] == relay.models
    assert relay.key not in str(relay.catalog)

    async with relay_client(relay) as client:
        result = await client.post(relay.endpoint, json={**payload(stream=stream), "user": "private"},
                                   headers={"X-Private": "local", "Authorization": "Bearer " + FREE_MODEL_MARKER})
        assert result.status_code == 200, result.text
        assert "hi" in result.text and relay.key not in result.text
        assert ("[DONE]" in result.text) == stream
        assert relay.requests == [("/v1/models", {}), ("/v1/chat/completions", payload(stream=stream))]
        with pytest.raises(LicenseError):
            await client.post("https://example.invalid/v1/chat/completions", json=payload())
    async with httpx.AsyncClient(trust_env=False) as personal:
        assert runtime.configure_free_model_transport(personal, "other") is personal
        assert not personal.event_hooks["request"]


@pytest.mark.asyncio
async def test_free_catalog_install_is_idempotent_and_preserves_personal_models(relay, monkeypatch):
    from wechatrebot_manager import model_api

    monkeypatch.setattr(model_api.EngineApiClient, "probe_plugins", lambda self: None)
    result = await asyncio.to_thread(relay.api.save_provider, {
        "model": "demo-a", "api_base": "https://example.invalid/v1", "api_key": "my-own", "service_kind": "chat",
    })
    assert result["ok"], result
    for model in relay.models:
        added = await asyncio.to_thread(relay.api.add_free_model, model)
        assert added["ok"] and not added["data"]["is_default"], added
    assert not (await asyncio.to_thread(relay.api.add_free_model, "demo-a"))["ok"]
    assert not (await asyncio.to_thread(relay.api.add_free_model, "not-listed"))["ok"]
    rows = load_provider_services(relay.client.root)
    assert [item.api_key for item in rows if item.is_default] == ["my-own"]
    assert sum(item.api_key == FREE_MODEL_MARKER for item in rows) == 2
    public = relay.api.get_providers()["data"]
    assert sum(bool(item.get("is_free")) for item in public) == 2
    assert relay.key not in str(public) and "my-own" not in str(public)
    relay.api._lifecycle.maintenance_stopped = lambda: True
    for free in (True, False):
        choice = next(item for item in rows if (item.api_key == FREE_MODEL_MARKER) == free)
        result = await asyncio.to_thread(relay.api.set_default_provider, choice.provider_id)
        assert result["ok"], result
        saved = load_provider_services(relay.client.root)
        assert [item.api_key for item in saved if item.is_default] == [choice.api_key]
        assert len(saved) == len(rows)


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["revoked", "expired", "wrong_model", "changed", "replay", "busy", "disabled"])
async def test_relay_checks_entitlement_and_scope_for_every_message(relay, failure):
    raw = canonical(payload("unlisted" if failure == "wrong_model" else "demo-b"))
    proof = relay.client.free_chat_authorization(relay.endpoint, raw, relay.run["run_id"])
    if failure == "revoked":
        relay.store.revoke(now=relay.clock.server, license_id=relay.lease["license_id"])
    elif failure == "expired":
        relay.clock.advance(86400)
    elif failure == "changed":
        raw = canonical(payload())
    elif failure == "busy":
        relay.status = 429
    elif failure == "disabled":
        relay.config.unlink()
    async with httpx.AsyncClient(trust_env=False) as caller:
        async def send():
            return await caller.post(relay.url, content=raw, headers={"Authorization": proof, "Content-Type": "application/json"})
        if failure == "replay":
            assert (await send()).status_code == 200
        result = await send()
    assert result.status_code == ({"busy": 429, "disabled": 503}.get(failure, 403))
    assert relay.key not in result.text
    assert len(relay.requests) == (2 if failure in {"busy", "replay"} else 1)


@pytest.mark.asyncio
async def test_catalog_explicit_scope_disable_and_paid_upgrade(relay):
    case = relay
    case.config.write_bytes(canonical({"api_key": case.key, "models": ["demo-b"]}))
    code = case.store.issue_code(reference="monthly", now=case.clock.server, mode="duration", plan="month")
    preview = await asyncio.to_thread(case.client.preview, code["code"])
    renewed = await asyncio.to_thread(case.client.redeem, code["code"], preview["preview_id"])
    assert renewed["plan"] == "month"
    assert (await asyncio.to_thread(case.client.free_models))["items"] == ["demo-b"]
    case.config.unlink()
    with pytest.raises(LicenseError) as caught:
        await asyncio.to_thread(case.client.free_models)
    assert caught.value.code == "models_disabled"
    assert case.client.snapshot(ACCOUNT)["can_run"]


@pytest.mark.asyncio
async def test_catalog_group_refresh_retries_and_key_change_invalidates_cache(relay):
    relay.key = secrets.token_hex(16)
    relay.config.write_bytes(canonical({"api_key": relay.key, "models": "group"}))
    relay.status = 502
    with pytest.raises(LicenseError) as caught:
        await asyncio.to_thread(relay.client.free_models)
    assert caught.value.code == "models_unavailable"
    assert relay.key not in str(caught.value)
    relay.status = 200
    relay.models = ["new/chat", "new/chat", "", "invalid id"]
    assert (await asyncio.to_thread(relay.client.free_models))["items"] == ["new/chat"]
    relay.config.write_bytes(canonical({"api_key": relay.key, "models": []}))
    assert (await asyncio.to_thread(relay.client.free_models))["items"] == []
    assert relay.client.snapshot(ACCOUNT)["can_run"]


@pytest.mark.asyncio
@pytest.mark.parametrize("limit", ["MAX_ACTIVE_REQUESTS", "MAX_OWNER_REQUESTS", "MAX_BUFFERED_BYTES"])
async def test_concurrent_limit_is_released_without_using_license_refresh_capacity(relay, monkeypatch, limit):
    async with relay_client(relay) as client:
        with monkeypatch.context() as patch:
            patch.setattr(free_models, limit, 0)
            assert (await client.post(relay.endpoint, json=payload())).status_code == 429
            assert (await asyncio.to_thread(relay.client.refresh))["authorized"]
        assert (await client.post(relay.endpoint, json=payload())).status_code == 200
    assert relay.store.admin_metrics(now=relay.clock.server)["faults"] == {"rate_limit": 1}


@pytest.mark.asyncio
async def test_chat_payload_limit_does_not_replace_smaller_licensing_limit(relay):
    async with relay_client(relay) as client:
        accepted = payload()
        accepted["messages"][0]["content"] = "a" * (16 * 1024 + 1)
        assert (await client.post(relay.endpoint, json=accepted)).status_code == 200
        accepted["messages"][0]["content"] = "a" * free_models.MAX_CHAT_BYTES
        assert (await client.post(relay.endpoint, json=accepted)).status_code == 413
    assert len(relay.requests) == 2


@pytest.mark.asyncio
async def test_free_image_model_paid_only_quota_generations_edits_and_failure_refund(setup, tmp_path, monkeypatch):
    import json
    from wechatrebot_manager import model_api
    from wechatrebot_manager.licensing.protocol import FREE_MODEL_IMAGE_EDIT, FREE_MODEL_IMAGE_GEN

    client, service, clock, _ = setup
    store = LicenseStore(tmp_path / "server/activation.db")
    chat_key = secrets.token_hex(16)
    image_key = secrets.token_hex(16)
    config = tmp_path / "free-models.json"
    config.write_bytes(canonical({
        "api_key": chat_key,
        "models": ["demo-chat"],
        "image": {
            "api_key": image_key,
            "models": ["gpt-image-2.6"],
            "monthly_limit": 2,
            "allow_trial": False,
        },
    }))

    upstream_calls: list[tuple[str, str, str]] = []
    upstream_state = {"status": 200}

    async def sub2_image(request):
        assert request.headers.get("Authorization") == "Bearer " + image_key
        assert "X-Private" not in request.headers
        ct = request.content_type
        if ct == "multipart/form-data":
            reader = await request.multipart()
            seen_file = False
            model_val = ""
            async for field in reader:
                if field.name in {"image", "image[]"}:
                    content = await field.read()
                    assert content == b"\x89PNG\r\n\x1a\nfake"
                    seen_file = True
                elif field.name == "model":
                    model_val = (await field.read()).decode("utf-8")
            assert seen_file
            upstream_calls.append((request.path, ct, model_val))
        else:
            body = await request.json()
            assert body["n"] == 1
            upstream_calls.append((request.path, ct, body["model"]))
        if upstream_state["status"] != 200:
            return web.json_response({"error": {"message": image_key}}, status=upstream_state["status"])
        return web.json_response({"data": [{"b64_json": "iVBORw0KGgo="}]})

    upstream = web.Application()
    upstream.router.add_post("/v1/images/generations", sub2_image)
    upstream.router.add_post("/v1/images/edits", sub2_image)
    application = create_app(store, service.key, "test", clock=lambda: clock.server, models_path=config)

    async with TestServer(upstream) as sub2_server, TestServer(application) as server:
        monkeypatch.setattr(free_models, "SUB2_API", str(sub2_server.make_url("/v1")))
        monkeypatch.setattr(model_api.EngineApiClient, "is_available", lambda self: False)
        client.transport = lambda url, body: http_transport(str(server.make_url("/v1/" + body["action"])), body)
        api_obj, _, _ = make_api(client, account=ACCOUNT)

        # Create jiang_image plugin dir so auto-bind can be tested.
        plugin_dir = client.root / "app" / "astrbot" / "data" / "plugins" / "jiang_image"
        plugin_dir.mkdir(parents=True, exist_ok=True)
        jiang_cfg_path = client.root / "app" / "astrbot" / "data" / "config" / "jiang_image_config.json"

        # 1. Trial user: sees image model as paid-only, cannot add or call.
        await asyncio.to_thread(client.claim_trial, ACCOUNT)
        trial_run = client.authorize_run(ACCOUNT)
        guard = runtime.RuntimeGuard(client.root, client=client, account_source=lambda: ACCOUNT)
        monkeypatch.setattr(runtime, "_guard", guard)

        trial_cat = await asyncio.to_thread(client.free_models)
        assert trial_cat["items"] == ["demo-chat"]
        assert trial_cat["image_items"] == ["gpt-image-2.6"]
        assert trial_cat["image_quota"]["eligible"] is False
        assert trial_cat["image_quota"]["paid_only"] is True
        assert trial_cat["image_quota"]["limit"] == 2
        assert trial_cat["image_quota"]["remaining"] == 0

        trial_add = await asyncio.to_thread(api_obj.add_free_model, "gpt-image-2.6", "image")
        assert not trial_add["ok"] and trial_add["error"]["code"] == "LIC-paid_plan_required"

        gen_url = str(server.make_url(FREE_MODEL_BASE + FREE_MODEL_IMAGE_GEN))
        edit_url = str(server.make_url(FREE_MODEL_BASE + FREE_MODEL_IMAGE_EDIT))
        gen_endpoint = trial_cat["api_base"] + FREE_MODEL_IMAGE_GEN
        edit_endpoint = trial_cat["api_base"] + FREE_MODEL_IMAGE_EDIT

        async def route_to_server(request):
            assert image_key not in str(request.headers)
            assert chat_key not in str(request.headers)
            target = gen_url if request.url.path.endswith(FREE_MODEL_IMAGE_GEN) else edit_url
            async with httpx.AsyncClient(trust_env=False) as caller:
                return await caller.post(target, content=request.content, headers=request.headers)

        async with runtime.configure_free_model_transport(
            httpx.AsyncClient(transport=httpx.MockTransport(route_to_server), trust_env=False),
            FREE_MODEL_MARKER,
        ) as http_cli:
            trial_resp = await http_cli.post(
                gen_endpoint,
                json={"model": "gpt-image-2.6", "prompt": "orange cat", "n": 1},
                headers={"Authorization": "Bearer " + FREE_MODEL_MARKER},
            )
            assert trial_resp.status_code == 403
            assert upstream_calls == []

            # 2. Upgrade to paid monthly plan.
            code = store.issue_code(reference="paid-img-month", now=clock.server, mode="duration", plan="month")
            pv = await asyncio.to_thread(client.preview, code["code"])
            await asyncio.to_thread(client.redeem, code["code"], pv["preview_id"])
            paid_run = client.authorize_run(ACCOUNT)
            assert paid_run["can_run"]

            paid_cat = await asyncio.to_thread(client.free_models)
            assert paid_cat["image_quota"]["eligible"] is True
            assert paid_cat["image_quota"]["used"] == 0
            assert paid_cat["image_quota"]["remaining"] == 2

            added = await asyncio.to_thread(api_obj.add_free_model, "gpt-image-2.6", "image")
            assert added["ok"] and added["data"]["service_kind"] == "image"
            assert added["data"]["image_bound"] is True
            jiang_cfg = json.loads(jiang_cfg_path.read_text(encoding="utf-8"))
            assert jiang_cfg["primary_model"] == "gpt-image-2.6"
            assert jiang_cfg["primary_api_key"] == FREE_MODEL_MARKER
            assert jiang_cfg["primary_base_url"] == paid_cat["api_base"]
            # Duplicate free image add is rejected.
            dup = await asyncio.to_thread(api_obj.add_free_model, "gpt-image-2.6", "image")
            assert not dup["ok"] and dup["error"]["code"] == "LIC-model_exists"

            # 3. Text-to-image succeeds and deducts 1 quota.
            r1 = await http_cli.post(
                gen_endpoint,
                json={"model": "gpt-image-2.6", "prompt": "orange cat", "n": 1},
                headers={"Authorization": "Bearer " + FREE_MODEL_MARKER, "X-Private": "drop"},
            )
            assert r1.status_code == 200
            assert r1.headers["X-WeChatReBot-Image-Used"] == "1"
            assert r1.headers["X-WeChatReBot-Image-Remaining"] == "1"

            # 4. n=2 is rejected without consuming quota.
            bad_n = await http_cli.post(
                gen_endpoint,
                json={"model": "gpt-image-2.6", "prompt": "two cats", "n": 2},
                headers={"Authorization": "Bearer " + FREE_MODEL_MARKER},
            )
            assert bad_n.status_code == 400
            assert (await asyncio.to_thread(client.free_models))["image_quota"]["used"] == 1

            # 5. Upstream 502 refunds quota and never leaks upstream key.
            upstream_state["status"] = 502
            failed = await http_cli.post(
                gen_endpoint,
                json={"model": "gpt-image-2.6", "prompt": "retry cat", "n": 1},
                headers={"Authorization": "Bearer " + FREE_MODEL_MARKER},
            )
            assert failed.status_code == 502
            assert image_key not in failed.text
            assert (await asyncio.to_thread(client.free_models))["image_quota"]["used"] == 1
            upstream_state["status"] = 200

            # 6. Image-to-image (multipart /images/edits) succeeds and deducts 2nd quota.
            r2 = await http_cli.post(
                edit_endpoint,
                data={"model": "gpt-image-2.6", "prompt": "beach background", "n": "1"},
                files={"image": ("cat.png", b"\x89PNG\r\n\x1a\nfake", "image/png")},
                headers={"Authorization": "Bearer " + FREE_MODEL_MARKER},
            )
            assert r2.status_code == 200
            assert r2.headers["X-WeChatReBot-Image-Used"] == "2"
            assert r2.headers["X-WeChatReBot-Image-Remaining"] == "0"

            # 7. 3rd call in the same month is rejected with HTTP 429 quota exhausted.
            r3 = await http_cli.post(
                gen_endpoint,
                json={"model": "gpt-image-2.6", "prompt": "third cat", "n": 1},
                headers={"Authorization": "Bearer " + FREE_MODEL_MARKER},
            )
            assert r3.status_code == 429
            assert "已用完" in r3.json()["error"]["message"]
            assert len(upstream_calls) == 3  # r1 + failed 502 + r2; r3 did not call upstream

            # 8. Next calendar month resets quota cleanly (renew license so still valid).
            renew = store.issue_code(reference="paid-img-month-2", now=clock.server, mode="duration", plan="month")
            pv2 = await asyncio.to_thread(client.preview, renew["code"])
            await asyncio.to_thread(client.redeem, renew["code"], pv2["preview_id"])
            clock.advance(32 * 86400)
            await asyncio.to_thread(client.refresh)
            client.authorize_run(ACCOUNT)
            next_cat = await asyncio.to_thread(client.free_models)
            assert next_cat["image_quota"]["used"] == 0 and next_cat["image_quota"]["remaining"] == 2
            r4 = await http_cli.post(
                gen_endpoint,
                json={"model": "gpt-image-2.6", "prompt": "next month cat", "n": 1},
                headers={"Authorization": "Bearer " + FREE_MODEL_MARKER},
            )
            assert r4.status_code == 200
            assert r4.headers["X-WeChatReBot-Image-Used"] == "1"
