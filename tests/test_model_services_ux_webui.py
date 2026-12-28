"""WebUI regressions for model-type-first UX, SiliconFlow embedding, and Sub2 free image."""
from __future__ import annotations

import pytest
from playwright.sync_api import expect

from test_manager_startup import browser, manager_url  # noqa: F401


@pytest.mark.parametrize("theme,width", [("light", 1380), ("dark", 760)])
def test_embedding_siliconflow_guidance_and_portal_link(browser, manager_url, tmp_path, theme, width):
    page = browser.new_page(viewport={"width": width, "height": 920})
    errors, failures = [], []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.on("console", lambda msg: errors.append(msg.text) if msg.type == "error" else None)
    page.on("response", lambda resp: failures.append(resp.url) if resp.status >= 400 else None)
    try:
        page.add_init_script(f"localStorage.setItem('wechatrebot-theme', '{theme}')")
        page.goto(manager_url)
        expect(page.locator("#versionText")).not_to_have_text("v0.0.0")
        if page.locator("#onboardingRecommended").is_visible():
            page.locator("#onboardingRecommended").click()
        page.locator('.nav-item[data-page="settings"]').click()

        page.evaluate("""() => {
          const api = window.pywebview.api, openPortal = api.open_provider_portal;
          window.portalCalls = [];
          api.open_provider_portal = async presetId => {
            window.portalCalls.push(presetId);
            return openPortal(presetId);
          };
        }""")

        # Open directly into embedding creation via overview quick-add button.
        page.locator('#providerKindBar [data-provider-create-kind="embedding"]').click()
        expect(page.locator("#providerEditorPage")).to_be_visible()
        expect(page.locator("#providerEditorTitle")).to_have_text("新建向量模型")
        expect(page.locator("#providerServiceKind")).to_have_value("embedding")
        expect(page.locator('#providerKindTabs [data-provider-kind-tab="embedding"]')).to_have_attribute("aria-pressed", "true")
        expect(page.locator("#providerPreset")).to_have_value("siliconflow")
        expect(page.locator('#providerForm [name="api_base"]')).to_have_value("https://api.siliconflow.cn/v1")
        expect(page.locator("#providerModelInput")).to_have_value("BAAI/bge-m3")
        expect(page.locator("#providerThinkingRow")).to_be_hidden()

        # Guidance explains free embedding model required for Long-Term Memory and links official console.
        guidance = page.locator("#providerKindGuidance")
        expect(guidance).to_be_visible()
        expect(guidance).to_contain_text("免费向量模型")
        expect(guidance).to_contain_text("长期记忆")
        expect(guidance).to_contain_text("https://cloud.siliconflow.cn/account/ak")
        page.locator("#openProviderPortal").click()
        assert page.evaluate("window.portalCalls") == ["siliconflow"]

        page.locator("#providerApiKey").fill("sk-preview-siliconflow")
        page.locator("#saveProvider").click()
        expect(page.locator("#providerEditorStatus")).to_have_text("已保存")
        page.screenshot(path=str(tmp_path / f"embedding-siliconflow-{theme}.png"), animations="disabled")

        page.locator("#closeProviderEditor").click()
        expect(page.locator("#providerOverview")).to_be_visible()
        expect(page.locator(".provider-service").filter(has_text="BAAI/bge-m3")).to_be_visible()
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        assert not errors, errors
        assert not failures, failures
    finally:
        page.close()


@pytest.mark.parametrize("eligible", [True, False])
def test_image_sub2_free_locks_apikey_and_other_providers_remain_editable(
    browser, manager_url, tmp_path, eligible
):
    page = browser.new_page(viewport={"width": 1380, "height": 920})
    errors, failures = [], []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.on("console", lambda msg: errors.append(msg.text) if msg.type == "error" else None)
    page.on("response", lambda resp: failures.append(resp.url) if resp.status >= 400 else None)
    try:
        page.goto(manager_url)
        expect(page.locator("#versionText")).not_to_have_text("v0.0.0")
        if page.locator("#onboardingRecommended").is_visible():
            page.locator("#onboardingRecommended").click()
        page.locator('.nav-item[data-page="settings"]').click()

        page.evaluate("""eligible => {
          const api = window.pywebview.api, origFree = api.get_free_models, origAdd = api.add_free_model;
          window.freeImageAdds = [];
          api.get_free_models = async () => {
            const res = await origFree();
            res.data.image_quota.eligible = eligible;
            if (!eligible) res.data.image_quota.remaining = 0;
            return res;
          };
          api.add_free_model = async (model, kind) => {
            window.freeImageAdds.push([model, kind]);
            return origAdd.call(api, model, kind);
          };
        }""", eligible)

        # Open directly into image model creation.
        page.locator('#providerKindBar [data-provider-create-kind="image"]').click()
        expect(page.locator("#providerEditorPage")).to_be_visible()
        expect(page.locator("#providerEditorTitle")).to_have_text("新建图片模型")
        expect(page.locator("#providerServiceKind")).to_have_value("image")
        expect(page.locator("#providerPreset")).to_have_value("sub2_free_image")

        # API Key input MUST be empty, disabled (greyed out), and reveal button hidden.
        api_key = page.locator("#providerApiKey")
        expect(api_key).to_be_disabled()
        expect(api_key).to_have_value("")
        expect(page.locator("#revealProviderKey")).to_be_hidden()
        expect(page.locator('#providerForm [name="api_base"]')).to_be_disabled()
        expect(page.locator("#discoverProviderModels")).to_be_hidden()
        expect(page.locator("#providerThinkingRow")).to_be_hidden()
        expect(page.locator("#providerModelInput")).to_have_value("gpt-image-2.6")
        expect(page.locator("#saveProvider")).to_have_text("保存免费图片模型")
        page.screenshot(path=str(tmp_path / f"image-sub2-free-eligible-{eligible}.png"), animations="disabled")

        if eligible:
            expect(page.locator("#saveProvider")).to_be_enabled()
            expect(page.locator("#providerKindGuidance")).to_contain_text("28/30")
            page.locator("#saveProvider").click()
            expect(page.locator("#providerOverview")).to_be_visible()
            assert page.evaluate("window.freeImageAdds") == [["gpt-image-2.6", "image"]]
            card = page.locator(".provider-service").filter(has_text="gpt-image-2.6")
            expect(card).to_be_visible()
            expect(card.locator(".provider-kind-tag")).to_have_text("免费生图")
        else:
            expect(page.locator("#saveProvider")).to_be_disabled()
            expect(page.locator("#providerKindGuidance")).to_contain_text("正式订阅")
            # Switching to another image provider unlocks all fields for normal manual entry.
            page.locator("#providerPreset").select_option("qwen")
            expect(api_key).to_be_enabled()
            expect(page.locator("#revealProviderKey")).to_be_visible()
            expect(page.locator('#providerForm [name="api_base"]')).to_be_enabled()
            expect(page.locator('#providerForm [name="api_base"]')).to_have_value("https://dashscope.aliyuncs.com/compatible-mode/v1")
            expect(page.locator("#providerModelInput")).to_have_value("wanx2.1-t2i-turbo")
            expect(page.locator("#saveProvider")).to_be_enabled()
            expect(page.locator("#saveProvider")).to_have_text("保存图片模型")
            api_key.fill("sk-my-own-image-key")
            page.locator("#saveProvider").click()
            expect(page.locator("#providerEditorStatus")).to_have_text("已保存")
            page.locator("#closeProviderEditor").click()
            expect(page.locator(".provider-service").filter(has_text="wanx2.1-t2i-turbo")).to_be_visible()

        assert not errors, errors
        assert not failures, failures
    finally:
        page.close()


def test_mismatch_switch_filter_tabs_discovery_order_and_image_feature_shortcut(
    browser, manager_url
):
    page = browser.new_page(viewport={"width": 1380, "height": 920})
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    try:
        page.goto(manager_url)
        expect(page.locator("#versionText")).not_to_have_text("v0.0.0")
        if page.locator("#onboardingRecommended").is_visible():
            page.locator("#onboardingRecommended").click()

        # 1. Jumping from Feature Center -> 图片生成 -> 管理图片模型 opens 新建图片模型 directly when none exist.
        page.locator('.nav-item[data-page="features"]').click()
        page.locator('.feature-item[data-feature-id="feature-image"]').click()
        page.locator("#manageImageModels").click()
        expect(page.locator("#providerEditorPage")).to_be_visible()
        expect(page.locator("#providerEditorTitle")).to_have_text("新建图片模型")
        expect(page.locator("#providerPreset")).to_have_value("sub2_free_image")
        page.locator("#closeProviderEditor").click()
        expect(page.locator("#providerOverview")).to_be_visible()

        # 2. Smart mismatch reminder switches type in one click while keeping endpoint, model, and API key.
        page.locator('#providerKindFilter [data-provider-filter="all"]').click()
        page.locator("[data-provider-create]").click()
        page.locator("#providerPreset").select_option("custom")
        page.locator('#providerForm [name="api_base"]').fill("https://relay.example/v1")
        page.locator("#providerModelInput").fill("text-embedding-3-small")
        page.locator("#providerApiKey").fill("sk-keep-me")
        mismatch = page.locator("#providerKindMismatch")
        expect(mismatch).to_be_visible()
        expect(mismatch).to_contain_text("向量模型")
        mismatch.locator('[data-provider-switch-kind="embedding"]').click()
        expect(page.locator("#providerServiceKind")).to_have_value("embedding")
        expect(page.locator('#providerForm [name="api_base"]')).to_have_value("https://relay.example/v1")
        expect(page.locator("#providerModelInput")).to_have_value("text-embedding-3-small")
        expect(page.locator("#providerApiKey")).to_have_value("sk-keep-me")
        expect(mismatch).to_be_hidden()

        # 3. Model discovery prioritizes models matching the selected type.
        page.evaluate("""() => {
          window.pywebview.api.discover_provider_models = async () => ({
            ok: true,
            data: {items: ['gpt-4o', 'claude-4', 'BAAI/bge-m3', 'text-embedding-3-large']},
          });
        }""")
        page.locator("#discoverProviderModels").click()
        options = page.locator('#providerModelOptions [role="option"]')
        expect(options).to_have_count(4)
        expect(options.nth(0)).to_have_text("BAAI/bge-m3")
        expect(options.nth(1)).to_have_text("text-embedding-3-large")

        page.locator("#saveProvider").click()
        expect(page.locator("#providerEditorStatus")).to_have_text("已保存")
        page.locator("#closeProviderEditor").click()

        # 4. Filter tabs filter visible cards cleanly.
        page.locator('#providerKindFilter [data-provider-filter="embedding"]').click()
        expect(page.locator(".provider-service:visible")).to_have_count(1)
        page.locator('#providerKindFilter [data-provider-filter="image"]').click()
        expect(page.locator(".provider-service:visible")).to_have_count(0)
        page.locator('#providerKindFilter [data-provider-filter="all"]').click()
        expect(page.locator(".provider-service:visible")).to_have_count(1)
        assert not errors, errors
    finally:
        page.close()
