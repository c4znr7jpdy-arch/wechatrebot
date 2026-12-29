"""Model editor behavior through the delivered asset routes, without a robot."""
import re
from pathlib import Path

import pytest
from playwright.sync_api import expect

from test_manager_startup import browser, manager_url  # noqa: F401


def _mock_embedding_deletion(page):
    """Keep the delivered UI while isolating model mutations from an installation."""
    preview_source = (Path(__file__).resolve().parents[1] / "src/wechatrebot_manager/app_webui/preview.js").read_text(encoding="utf-8")
    def preview_route(route):
        # Use the shipped asset without a second request to the temporary server.
        route.fulfill(status=200, content_type="application/javascript", body=preview_source + """
        const originalPreview = window.createPreviewApi;
        window.createPreviewApi = (helpers) => {
          const controller = originalPreview(helpers), originalApi = controller.previewApi;
          controller.previewApi = () => {
            const api = originalApi(), bootstrap = api.bootstrap;
            let providers = [
              {id: 'custom/qwen', name: 'qwen3-embedding-8b', model: 'qwen3-embedding-8b',
                service_kind: 'embedding', configured: true, references: ['长期记忆']},
              {id: 'custom/gemini', name: 'gemini-embedding-2-preview', model: 'gemini-embedding-2-preview',
                service_kind: 'embedding', configured: true, references: []},
              {id: 'custom/chat', name: 'chat-model', model: 'chat-model',
                service_kind: 'chat', configured: true, is_default: true, references: []}
            ];
            window.deleteCalls = [];
            window.failDeletion = true;
            api.bootstrap = async () => {
              const result = await bootstrap();
              result.data.providers = structuredClone(providers);
              result.data.experience.onboarding_complete = true;
              return result;
            };
            api.get_providers = () => ({ok: true, data: structuredClone(providers)});
            api.delete_provider = (id, replacement) => {
              window.deleteCalls.push([id, replacement]);
              if (window.failDeletion) return {ok: false, error: {message: '模拟删除失败，请重试'}};
              providers = providers.filter(item => item.id !== id);
              return {ok: true, data: {id}};
            };
            return api;
          };
          return controller;
        };
        """)
    page.route("**/preview.js*", preview_route)


@pytest.mark.parametrize("theme,width,height,entry", [
    ("light", 1440, 1024, "footer"),
    ("dark", 1080, 680, "menu"),
    ("light", 760, 800, "editor"),
])
def test_embedding_delete_identifies_target_and_keeps_replacement(browser, manager_url, tmp_path, theme, width, height, entry):
    page = browser.new_page(viewport={"width": width, "height": height})
    errors, failures = [], []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.on("console", lambda message: errors.append(message.text) if message.type == "error" else None)
    page.on("response", lambda response: failures.append(response.url) if response.status >= 400 else None)
    _mock_embedding_deletion(page)
    try:
        page.add_init_script(f"localStorage.setItem('wechatrebot-theme', '{theme}')")
        page.goto(manager_url)
        expect(page).to_have_title(re.compile("机器人管理$"))
        expect(page.locator("#versionText")).not_to_have_text("v0.0.0")
        page.locator('.nav-item[data-page="settings"]').click()
        target = page.locator(".provider-service").filter(has_text="qwen3-embedding-8b")
        if entry == "menu":
            target.locator("summary").click()
            target.locator('[role="menuitem"][data-provider-delete]').click()
        elif entry == "editor":
            target.locator("footer [data-provider-edit]").click()
            page.locator("#deleteProvider").click()
        else:
            target.locator("footer [data-provider-delete]").click()
        expect(page.get_by_role("dialog")).to_be_visible()
        expect(page.locator("#modalSubjectLabel")).to_have_text("将删除的模型")
        expect(page.locator("#modalSubjectValue")).to_have_text("qwen3-embedding-8b")
        expect(page.locator("#modalField label")).to_contain_text("删除后，长期记忆改用")
        expect(page.locator("#modalInput option")).to_have_text(["gemini-embedding-2-preview"])
        expect(page.locator("#modalIcon")).to_have_count(0)
        expect(page.locator("#modalConfirm")).to_have_text("切换并删除")
        # All controls, including the replacement select, participate in focus trapping.
        page.locator("#modalConfirm").focus()
        page.keyboard.press("Tab")
        expect(page.locator("#modalInput")).to_be_focused()
        page.keyboard.press("Shift+Tab")
        expect(page.locator("#modalConfirm")).to_be_focused()
        bounds = page.get_by_role("dialog").bounding_box()
        assert bounds and 0 <= bounds["x"] and bounds["x"] + bounds["width"] <= width
        page.screenshot(path=str(tmp_path / f"model-delete-{theme}-{entry}.png"))
        page.locator("#modalConfirm").click()
        expect(page.locator("#modalError")).to_have_text("模拟删除失败，请重试")
        expect(page.locator("#modalSubjectValue")).to_have_text("qwen3-embedding-8b")
        expect(page.locator("#modalCancel")).to_be_enabled()
        expect(page.locator("#modalConfirm")).to_be_enabled()
        page.evaluate("window.failDeletion = false")
        page.locator("#modalConfirm").click()
        expect(page.get_by_role("dialog")).to_be_hidden()
        expect(target).to_have_count(0)
        replacement = page.locator(".provider-service").filter(has_text="gemini-embedding-2-preview")
        expect(replacement).to_be_visible()
        assert page.evaluate("window.deleteCalls") == [["custom/qwen", "custom/gemini"]] * 2
        # A later unreferenced deletion must show its own target and no stale replacement.
        replacement.locator("footer [data-provider-delete]").click()
        expect(page.locator("#modalSubjectValue")).to_have_text("gemini-embedding-2-preview")
        expect(page.locator("#modalInput")).to_have_count(0)
        expect(page.locator("#modalConfirm")).to_have_text("确认删除")
        page.locator("#modalCancel").click()
        expect(replacement).to_be_visible()
        replacement.locator("footer [data-provider-edit]").click()
        page.locator("#providerApiKey").fill("preview-only")
        page.locator("#closeProviderEditor").click()
        expect(page.get_by_role("dialog")).to_be_visible()
        expect(page.locator("#modalSubject")).to_be_hidden()
        page.locator("#modalCancel").click()
        assert page.url == manager_url
        assert not errors, errors
        assert not failures, failures
    finally:
        page.close()


@pytest.mark.parametrize("skin,theme,width", [
    (skin, theme, 760 if theme == "dark" else 1380)
    for skin in ("default", "soft", "sea-salt", "apricot")
    for theme in ("light", "dark")
])
def test_provider_and_purpose_are_independent(browser, manager_url, tmp_path, skin, theme, width):
    page = browser.new_page(viewport={"width": width, "height": 920})
    errors, failures = [], []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.on("console", lambda message: errors.append(message.text) if message.type == "error" else None)
    page.on("response", lambda response: failures.append(response.url) if response.status >= 400 else None)
    try:
        page.add_init_script(f"localStorage.setItem('wechatrebot-theme', '{theme}')")
        page.goto(manager_url + f"&style={skin}")
        expect(page).to_have_title(re.compile("机器人管理$"))
        expect(page.locator("#versionText")).not_to_have_text("v0.0.0")
        expect(page.locator("html")).to_have_attribute("data-theme", theme)
        assert page.locator("html").get_attribute("data-skin") == (None if skin == "default" else skin)
        if page.locator("#onboardingRecommended").is_visible():
            page.locator("#onboardingRecommended").click()
        page.locator('.nav-item[data-page="settings"]').click()
        page.locator("[data-provider-create]").click()
        expect(page.locator('#providerPreset option[value$="_custom"]')).to_have_count(0)
        page.locator("#providerPreset").select_option("qwen")
        endpoint = page.locator('#providerForm [name="api_base"]')
        original_url = endpoint.input_value()
        page.locator("#providerModelInput").fill("text-embedding-v4")
        page.locator("#providerApiKey").fill("preview-only-qwen")
        for kind in ("embedding", "image", "voice", "chat", "embedding"):
            page.locator(f'#providerKindTabs [data-provider-kind-tab="{kind}"]').click()
            expect(page.locator("#providerServiceKind")).to_have_value(kind)
            expect(page.locator(f'#providerKindTabs [data-provider-kind-tab="{kind}"]')).to_have_attribute("aria-pressed", "true")
            expect(page.locator("#providerPreset")).to_have_value("qwen")
            expect(page.locator("#providerPresetIcon")).to_have_attribute("data-preset", "qwen")
            expect(endpoint).to_have_value(original_url)
            expect(page.locator("#providerModelInput")).to_have_value("text-embedding-v4")
            expect(page.locator("#providerApiKey")).to_have_value("preview-only-qwen")
            if kind == "chat":
                expect(page.locator("#providerThinkingRow")).to_be_visible()
            else:
                expect(page.locator("#providerThinkingRow")).to_be_hidden()
        for preset in ("hunyuan", "qwen"):
            page.locator("#providerPreset").select_option(preset)
            expect(page.locator("#providerServiceKind")).to_have_value("embedding")
            expect(page.locator("#providerPresetIcon")).to_have_attribute("data-preset", preset)
            expect(page.locator("#providerApiKey")).to_have_value("preview-only-qwen")
        page.locator("#providerModelInput").fill("text-embedding-v4")
        page.evaluate("""() => {
          const api = window.pywebview.api, save = api.save_provider;
          api.save_provider = async values => {
            window.independentProviderValues = structuredClone(values);
            const result = await save(values);
            window.independentProviderId = result.data.id;
            return result;
          };
        }""")
        page.locator("#saveProvider").click()
        expect(page.locator("#saveProvider")).to_be_enabled()
        expect(page.locator("#providerEditorPage")).to_be_visible()
        expect(page.locator("#providerOverview")).to_be_hidden()
        expect(page.locator("#providerEditorStatus")).to_have_text("已保存")
        expect(page.locator("#providerModelInput")).to_have_value("text-embedding-v4")
        expect(page.locator("#saveProvider")).to_have_text("保存向量模型")
        page.screenshot(path=str(tmp_path / f"qwen-vector-saved-{skin}-{theme}.png"), animations="disabled")
        page.locator("#closeProviderEditor").click()
        expect(page.locator("#providerOverview")).to_be_visible()
        values = page.evaluate("window.independentProviderValues")
        assert values["preset"] == "qwen" and values["service_kind"] == "embedding"
        assert values["modalities"] == "embedding"
        saved_id = page.evaluate("window.independentProviderId")
        card = page.locator(".provider-service").filter(has=page.locator(f'footer [data-provider-edit="{saved_id}"]'))
        expect(card.locator(".provider-logo img")).to_have_attribute("src", "assets/provider-qwen.png")
        page.screenshot(path=str(tmp_path / f"qwen-vector-card-{skin}-{theme}.png"), animations="disabled")
        card.locator('footer [data-provider-edit]').click()
        expect(page.locator("#providerPreset")).to_have_value("qwen")
        expect(page.locator("#providerServiceKind")).to_have_value("embedding")
        expect(page.locator("#providerPresetIcon img")).to_have_attribute("src", "assets/provider-qwen.png")
        expect(page.locator("#providerApiKey")).to_have_value("")
        expect(page.locator("#providerEditorStatus")).to_have_text("已保存")
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        page.screenshot(path=str(tmp_path / f"qwen-vector-editor-{skin}-{theme}.png"), animations="disabled")
        # Relay addresses keep the generic identity, even with a branded model name.
        page.locator("#providerPreset").select_option("custom")
        expect(page.locator("#providerServiceKind")).to_have_value("embedding")
        endpoint.fill("https://relay.example/v1")
        page.locator("#providerModelInput").fill("qwen3-embedding-8b")
        expect(page.locator("#providerPresetIcon svg")).to_be_visible()
        page.locator("#saveProvider").click()
        expect(page.locator("#saveProvider")).to_be_enabled()
        expect(page.locator("#providerEditorPage")).to_be_visible()
        expect(page.locator("#providerEditorStatus")).to_have_text("已保存")
        page.locator("#closeProviderEditor").click()
        expect(page.locator("#providerOverview")).to_be_visible()
        saved_id = page.evaluate("window.independentProviderId")
        relay = page.locator(".provider-service").filter(has=page.locator(f'footer [data-provider-edit="{saved_id}"]'))
        expect(relay.locator(".provider-logo svg")).to_be_visible()
        expect(relay.locator(".provider-logo img")).to_have_count(0)
        relay.locator('footer [data-provider-edit]').click()
        expect(page.locator("#providerPreset")).to_have_value("custom")
        expect(page.locator("#providerServiceKind")).to_have_value("embedding")
        assert not failures, failures
        assert not errors, errors
    finally:
        page.close()


@pytest.mark.parametrize("newer_url", [None, "https://new-draft.example/v1"])
def test_provider_accepts_normalized_url_without_overwriting_newer_draft(browser, manager_url, tmp_path, newer_url):
    page = browser.new_page(viewport={"width": 1380, "height": 920})
    try:
        page.goto(manager_url)
        expect(page.locator("#versionText")).not_to_have_text("v0.0.0")
        if page.locator("#onboardingRecommended").is_visible():
            page.locator("#onboardingRecommended").click()
        page.locator('.nav-item[data-page="settings"]').click()
        page.locator("[data-provider-create]").click()
        page.locator("#providerPreset").select_option("custom")
        endpoint = page.locator('#providerForm [name="api_base"]')
        endpoint.fill("https://relay.example/v1/v1/")
        page.locator("#providerModelInput").fill("saved-model")
        page.locator("#providerApiKey").fill("preview-only-normalized")
        page.evaluate("""() => {
          const api = window.pywebview.api, save = api.save_provider;
          api.save_provider = async values => {
            window.submittedProviderUrl = values.api_base;
            const result = await save({...values, api_base:'https://relay.example/v1'});
            window.normalizedProviderId = result.data.id;
            return new Promise(resolve => { window.finishNormalizedSave = () => resolve(result); });
          };
        }""")
        page.locator("#saveProvider").click()
        expect(page.locator("#saveProvider")).to_be_disabled()
        if newer_url:
            endpoint.fill(newer_url)
        page.evaluate("window.finishNormalizedSave()")
        expect(page.locator("#saveProvider")).to_be_enabled()
        expect(page.locator("#providerEditorPage")).to_be_visible()
        expect(page.locator("#providerOverview")).to_be_hidden()
        if newer_url:
            expect(endpoint).to_have_value(newer_url)
            expect(page.locator("#providerEditorStatus")).to_have_text("有未保存修改")
            # Returning to the canonical saved URL must be a clean form.
            endpoint.fill("https://relay.example/v1")
            expect(page.locator("#providerEditorStatus")).to_have_text("已保存")
        expect(endpoint).to_have_value("https://relay.example/v1")
        page.locator("#closeProviderEditor").click()
        expect(page.locator("#providerOverview")).to_be_visible()
        saved_id = page.evaluate("window.normalizedProviderId")
        page.locator(f'footer [data-provider-edit="{saved_id}"]').click()
        expect(endpoint).to_have_value("https://relay.example/v1")
        expect(page.locator("#providerEditorStatus")).to_have_text("已保存")
        page.screenshot(path=str(tmp_path / f"normalized-model-url-{bool(newer_url)}.png"), animations="disabled")
    finally:
        page.close()


@pytest.mark.parametrize("first_chat,width", [(True, 430), (False, 1380)])
def test_provider_saved_identity_survives_list_failure(browser, manager_url, tmp_path, first_chat, width):
    page = browser.new_page(viewport={"width": width, "height": 920})
    try:
        page.goto(manager_url)
        expect(page.locator("#versionText")).not_to_have_text("v0.0.0")
        if page.locator("#onboardingRecommended").is_visible():
            page.locator("#onboardingRecommended").click()
        page.locator('.nav-item[data-page="settings"]').click()
        if not first_chat:
            page.locator("[data-provider-create]").click()
            page.locator("#providerApiKey").fill("preview-only-existing")
            page.locator("#saveProvider").click()
            expect(page.locator("#saveProvider")).to_be_enabled()
            expect(page.locator("#providerEditorPage")).to_be_visible()
            page.locator("#closeProviderEditor").click()
            expect(page.locator("#providerOverview")).to_be_visible()
        page.locator("[data-provider-create]").click()
        page.locator("#providerModelInput").fill("saved-model")
        page.locator("#providerApiKey").fill("preview-only-submitted")
        page.locator("#revealProviderKey").click()
        page.evaluate("""() => {
          const api = window.pywebview.api, save = api.save_provider, read = api.get_providers;
          window.providerSaveCalls = [];
          window.providerReadCalls = 0;
          window.failProviderRead = true;
          api.save_provider = async values => {
            window.providerSaveCalls.push(structuredClone(values));
            const result = await save(values);
            window.lastSavedProvider = result.data;
            return result;
          };
          api.get_providers = async () => {
            window.providerReadCalls += 1;
            return window.failProviderRead
              ? {ok: false, error: {message: '模拟列表读取失败'}} : await read();
          };
        }""")
        page.locator("#saveProvider").click()
        expect(page.locator("#saveProvider")).to_be_enabled()
        expect(page.locator("#providerEditorPage")).to_be_visible()
        expect(page.locator("#providerOverview")).to_be_hidden()
        expect(page.locator("#providerReadbackMessage")).to_contain_text("模型已保存")
        expect(page.locator("#reloadProviderServices")).to_be_enabled()
        expect(page.locator("#toastRegion .toast.error").last).to_contain_text("模型已保存")
        page.screenshot(path=str(tmp_path / f"model-saved-list-failed-{width}.png"), animations="disabled")
        saved_id = page.evaluate("window.lastSavedProvider.id")
        saved = page.locator(".provider-service").filter(has=page.locator(f'footer [data-provider-edit="{saved_id}"]'))
        expect(saved).to_have_count(1)
        expect(page.locator(".provider-service")).to_have_count(1 if first_chat else 2)
        expect(page.locator('#providerForm [name="provider_id"]')).to_have_value(saved_id)
        expect(page.locator("#providerApiKey")).to_have_value("")
        expect(page.locator("#providerApiKey")).to_have_attribute("type", "password")
        expect(page.locator("#revealProviderKey")).to_have_attribute("aria-pressed", "false")
        expect(page.locator("#providerEditorStatus")).to_have_text("已保存")
        page.locator("#reloadProviderServices").click()
        expect(page.locator("#reloadProviderServices")).to_be_enabled()
        assert page.evaluate("window.providerSaveCalls.length") == 1
        assert page.evaluate("window.providerReadCalls") == 2
        page.evaluate("window.failProviderRead = false")
        page.locator("#reloadProviderServices").click()
        expect(page.locator("#providerReadbackFeedback")).to_be_hidden()
        assert page.evaluate("window.providerSaveCalls.length") == 1
        page.locator("#providerModelInput").fill("retry-model")
        page.locator("#saveProvider").click()
        expect(page.locator("#saveProvider")).to_be_enabled()
        expect(page.locator("#providerEditorPage")).to_be_visible()
        expect(page.locator("#providerOverview")).to_be_hidden()
        expect(page.locator("#providerEditorStatus")).to_have_text("已保存")
        updated_id = page.evaluate("window.lastSavedProvider.id")
        assert updated_id == saved_id
        expect(page.locator('#providerForm [name="provider_id"]')).to_have_value(updated_id)
        expect(page.locator("#providerModelInput")).to_have_value("retry-model")
        expect(saved).to_have_count(1)
        expect(saved).to_contain_text("retry-model")
        expect(page.locator(f'footer [data-provider-edit="{updated_id}"]')).to_have_count(1)
        expect(page.locator(".provider-service")).to_have_count(1 if first_chat else 2)
        assert page.evaluate("window.providerSaveCalls[1].provider_id") == saved_id
        assert page.evaluate("window.lastSavedProvider.is_default") is first_chat
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        page.screenshot(path=str(tmp_path / f"model-readback-recovered-{width}.png"), animations="disabled")
    finally:
        page.close()


def test_provider_save_and_list_retry_keep_newer_draft(browser, manager_url, tmp_path):
    page = browser.new_page(viewport={"width": 760, "height": 920})
    try:
        page.goto(manager_url)
        expect(page.locator("#versionText")).not_to_have_text("v0.0.0")
        if page.locator("#onboardingRecommended").is_visible():
            page.locator("#onboardingRecommended").click()
        page.locator('.nav-item[data-page="settings"]').click()
        page.locator("[data-provider-create]").click()
        original_model = page.locator("#providerModelInput").input_value()
        page.locator("#providerApiKey").fill("preview-only-submitted")
        page.evaluate("""() => {
          const api = window.pywebview.api, save = api.save_provider, read = api.get_providers;
          window.providerSaveCalls = [];
          api.save_provider = async values => {
            window.providerSaveCalls.push(structuredClone(values));
            const result = await save(values);
            window.savedProviderId = result.data.id;
            return new Promise(resolve => { window.finishProviderSave = () => resolve(result); });
          };
          api.get_providers = async () => {
            const result = await read();
            return new Promise(resolve => { window.finishProviderRead = failed => resolve(failed
              ? {ok: false, error: {message: '模拟列表读取失败'}} : result); });
          };
        }""")
        page.locator("#saveProvider").click()
        expect(page.locator("#saveProvider")).to_be_disabled()
        page.locator("#providerModelInput").fill("draft-during-save")
        page.locator("#providerApiKey").fill("preview-only-newer")
        page.evaluate("window.finishProviderSave()")
        expect(page.locator('#providerForm [name="provider_id"]')).to_have_value(page.evaluate("window.savedProviderId"))
        expect(page.locator("#providerEditorTitle")).not_to_have_text("新建模型服务")
        expect(page.locator("#providerApiKey")).to_have_value("preview-only-newer")
        page.locator("#providerModelInput").fill("draft-during-read")
        page.evaluate("window.finishProviderRead(true)")
        expect(page.locator("#saveProvider")).to_be_enabled()
        expect(page.locator("#providerEditorStatus")).to_have_text("有未保存修改")
        expect(page.locator("#providerNote")).to_contain_text("之后的修改仍未保存")
        expect(page.locator("#providerReadbackMessage")).to_contain_text("模型已保存")
        page.locator("#reloadProviderServices").click()
        expect(page.locator("#reloadProviderServices")).to_be_disabled()
        page.locator("#providerModelInput").fill("draft-during-retry")
        page.locator("#providerApiKey").fill("preview-only-latest")
        page.evaluate("window.finishProviderRead(false)")
        expect(page.locator("#providerReadbackFeedback")).to_be_hidden()
        expect(page.locator("#providerModelInput")).to_have_value("draft-during-retry")
        expect(page.locator("#providerApiKey")).to_have_value("preview-only-latest")
        expect(page.locator("#providerEditorStatus")).to_have_text("有未保存修改")
        assert page.evaluate("window.providerSaveCalls.length") == 1
        page.screenshot(path=str(tmp_path / "model-readback-kept-draft.png"), animations="disabled")
        # The clean baseline belongs to the submitted values, not a later draft.
        page.locator("#providerModelInput").fill(original_model)
        page.locator("#providerApiKey").fill("")
        expect(page.locator("#providerEditorStatus")).to_have_text("已保存")
    finally:
        page.close()


@pytest.mark.parametrize("old_read_fails", [False, True])
def test_provider_retry_read_cannot_replace_a_later_save(browser, manager_url, old_read_fails):
    page = browser.new_page(viewport={"width": 1380, "height": 920})
    try:
        page.goto(manager_url)
        expect(page.locator("#versionText")).not_to_have_text("v0.0.0")
        if page.locator("#onboardingRecommended").is_visible():
            page.locator("#onboardingRecommended").click()
        page.locator('.nav-item[data-page="settings"]').click()
        page.locator("[data-provider-create]").click()
        page.locator("#providerApiKey").fill("preview-only-submitted")
        page.evaluate("""() => {
          const api = window.pywebview.api, save = api.save_provider, read = api.get_providers;
          window.providerSaveCalls = [];
          window.providerReadCalls = 0;
          api.save_provider = async values => {
            window.providerSaveCalls.push(structuredClone(values));
            const result = await save(values);
            window.savedProviderId = result.data.id;
            return result;
          };
          api.get_providers = async () => {
            const result = await read();
            window.providerReadCalls += 1;
            if (window.providerReadCalls === 1) return {ok:false,error:{message:'模拟列表读取失败'}};
            if (window.providerReadCalls === 2) return new Promise(resolve => {
              window.finishOldProviderRead = failed => resolve(failed
                ? {ok:false,error:{message:'不应显示的旧读取错误'}} : result);
            });
            return result;
          };
        }""")
        page.locator("#saveProvider").click()
        expect(page.locator("#saveProvider")).to_be_enabled()
        expect(page.locator("#providerEditorPage")).to_be_visible()
        page.locator("#reloadProviderServices").click()
        expect(page.locator("#reloadProviderServices")).to_be_disabled()
        page.locator("#providerModelInput").fill("latest-saved-model")
        page.locator("#saveProvider").click()
        expect(page.locator("#saveProvider")).to_be_enabled()
        expect(page.locator("#providerEditorPage")).to_be_visible()
        expect(page.locator("#providerEditorStatus")).to_have_text("已保存")
        latest_id = page.evaluate("window.savedProviderId")
        expect(page.locator('.provider-service.active footer [data-provider-edit]')).to_have_attribute("data-provider-edit", latest_id)
        expect(page.locator("#providerReadbackFeedback")).to_be_hidden()
        page.evaluate("failed => window.finishOldProviderRead(failed)", old_read_fails)
        # A browser task turn lets the old promise and its finally block settle.
        page.evaluate("() => new Promise(resolve => requestAnimationFrame(resolve))")
        expect(page.locator('.provider-service.active footer [data-provider-edit]')).to_have_attribute("data-provider-edit", latest_id)
        expect(page.locator("#providerReadbackFeedback")).to_be_hidden()
        expect(page.get_by_text("不应显示的旧读取错误", exact=False)).to_have_count(0)
        assert page.evaluate("window.providerSaveCalls.length") == 2
    finally:
        page.close()


@pytest.mark.parametrize("action", ["default", "delete"])
@pytest.mark.parametrize("old_read_fails", [False, True])
def test_provider_retry_read_cannot_replace_a_later_action(browser, manager_url, action, old_read_fails):
    page = browser.new_page(viewport={"width": 1380, "height": 920})
    try:
        page.goto(manager_url)
        expect(page.locator("#versionText")).not_to_have_text("v0.0.0")
        if page.locator("#onboardingRecommended").is_visible():
            page.locator("#onboardingRecommended").click()
        page.locator('.nav-item[data-page="settings"]').click()
        page.locator("[data-provider-create]").click()
        page.locator("#providerApiKey").fill("preview-only-first")
        page.locator("#saveProvider").click()
        expect(page.locator("#saveProvider")).to_be_enabled()
        expect(page.locator("#providerEditorPage")).to_be_visible()
        page.locator("#closeProviderEditor").click()
        expect(page.locator("#providerOverview")).to_be_visible()
        page.locator("[data-provider-create]").click()
        page.locator("#providerModelInput").fill("alternate-model")
        page.locator("#providerApiKey").fill("preview-only-alternate")
        page.evaluate("""() => {
          const api = window.pywebview.api, read = api.get_providers;
          window.providerReadCalls = 0;
          api.get_providers = async () => {
            const result = await read();
            window.providerReadCalls += 1;
            if (window.providerReadCalls === 1) return {ok:false,error:{message:'模拟列表读取失败'}};
            if (window.providerReadCalls === 2) return new Promise(resolve => {
              window.finishOldProviderRead = failed => resolve(failed
                ? {ok:false,error:{message:'不应显示的旧读取错误'}} : result);
            });
            return result;
          };
        }""")
        page.locator("#saveProvider").click()
        expect(page.locator("#saveProvider")).to_be_enabled()
        expect(page.locator("#providerEditorPage")).to_be_visible()
        page.locator("#closeProviderEditor").click()
        expect(page.locator("#providerOverview")).to_be_visible()
        page.locator("#reloadProviderServices").click()
        expect(page.locator("#reloadProviderServices")).to_be_disabled()
        alternate_id = "deepseek/alternate-model"
        if action == "default":
            page.locator(f'footer [data-provider-default="{alternate_id}"]').click()
            expect(page.locator('.provider-service.active footer [data-provider-edit]')).to_have_attribute("data-provider-edit", alternate_id)
        else:
            page.locator(f'footer [data-provider-delete="{alternate_id}"]').click()
            page.locator("#modalConfirm").click()
            expect(page.locator("#modalBackdrop")).to_be_hidden()
            expect(page.locator(f'footer [data-provider-edit="{alternate_id}"]')).to_have_count(0)
        page.evaluate("failed => window.finishOldProviderRead(failed)", old_read_fails)
        page.evaluate("() => new Promise(resolve => requestAnimationFrame(resolve))")
        if action == "default":
            expect(page.locator('.provider-service.active footer [data-provider-edit]')).to_have_attribute("data-provider-edit", alternate_id)
        else:
            expect(page.locator(f'footer [data-provider-edit="{alternate_id}"]')).to_have_count(0)
        expect(page.locator("#providerReadbackFeedback")).to_be_hidden()
        expect(page.locator("#reloadProviderServices")).to_be_enabled()
        expect(page.get_by_text("不应显示的旧读取错误", exact=False)).to_have_count(0)
    finally:
        page.close()


@pytest.mark.parametrize("theme,width,height", [("light", 1440, 1024), ("dark", 1080, 680)])
def test_provider_icons_default_save_and_editor_navigation(browser, manager_url, tmp_path, theme, width, height):
    page = browser.new_page(viewport={"width": width, "height": height})
    errors, failures = [], []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.on("console", lambda message: errors.append(message.text) if message.type == "error" else None)
    page.on("response", lambda response: failures.append(response.url) if response.status >= 400 else None)
    try:
        page.add_init_script(f"localStorage.setItem('wechatrebot-theme', '{theme}')")
        page.goto(manager_url)
        expect(page).to_have_title(re.compile("机器人管理$"))
        expect(page.locator("#versionText")).not_to_have_text("v0.0.0")
        if page.locator("#onboardingRecommended").is_visible():
            page.locator("#onboardingRecommended").click()
        page.locator('.nav-item[data-page="settings"]').click()
        expect(page.locator("#settingsTabs small")).to_have_count(0)
        page.locator("[data-provider-create]").click()
        expect(page.locator("#saveProvider")).to_have_text("保存并设为回复模型")
        expect(page.locator("#providerSaveIntentTitle, .provider-form-note")).to_have_count(0)
        for preset in ["glm", "xiaomi_mimo", "qwen", "volcengine", "hunyuan", "gemini_proxy", "deepseek"]:
            page.locator("#providerPreset").select_option(preset)
            expect(page.locator("#providerPresetIcon")).to_have_attribute("data-preset", preset)
            expect(page.locator("#providerPresetIcon img")).to_be_visible()
            # Visibility plus the response-failure guard below proves the
            # bundled asset loaded without CSP-unsafe wait_for_function eval.
            expect(page.locator("#providerPresetIcon img")).to_have_attribute("src", re.compile(r"assets/provider-"))
        page.locator('[name="api_base"]').fill("https://api.deepseek.com.relay.example/v1")
        expect(page.locator("#providerPresetIcon")).to_have_attribute("data-preset", "custom")
        expect(page.locator("#providerPresetIcon svg")).to_be_visible()
        page.locator("#providerPreset").select_option("deepseek")
        page.locator("#closeProviderEditor").hover()
        colors = page.locator("#closeProviderEditor").evaluate("""el => {
          const style = getComputedStyle(el);
          return {color: style.color, background: style.backgroundColor};
        }""")
        assert colors["color"] == ("rgb(110, 231, 172)" if theme == "dark" else "rgb(9, 104, 65)")
        assert colors["background"] != "rgba(0, 0, 0, 0)"
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        page.screenshot(path=str(tmp_path / f"model-editor-{theme}.png"))
        page.locator("#providerApiKey").fill("preview-only")
        page.locator("#closeProviderEditor").click()
        expect(page.locator("#modalBackdrop")).to_be_visible()
        page.locator("#modalCancel").click()
        expect(page.locator("#providerEditorPage")).to_be_visible()
        page.locator("#saveProvider").click()
        expect(page.locator("#saveProvider")).to_be_enabled()
        expect(page.locator("#providerEditorPage")).to_be_visible()
        expect(page.locator("#providerEditorStatus")).to_have_text("已保存")
        page.locator("#closeProviderEditor").click()
        expect(page.locator("#providerOverview")).to_be_visible()
        expect(page.locator('.provider-service.active .provider-logo img')).to_have_attribute("src", "assets/provider-deepseek.ico")
        page.locator("[data-provider-create]").click()
        expect(page.locator("#saveProvider")).to_have_text("保存模型服务")
        page.locator("#providerPreset").select_option("custom")
        page.locator('[name="api_base"]').fill("https://relay.example/v1")
        page.locator("#providerModelInput").fill("deepseek-flash")
        page.locator("#providerApiKey").fill("preview-only")
        page.locator("#saveProvider").click()
        expect(page.locator("#saveProvider")).to_be_enabled()
        expect(page.locator("#providerEditorPage")).to_be_visible()
        page.locator("#closeProviderEditor").click()
        relay = page.locator('.provider-service[data-provider-card="custom/deepseek-flash"]')
        expect(relay.locator(".provider-logo svg")).to_be_visible()
        expect(relay.locator(".provider-logo img")).to_have_count(0)
        relay.locator(".provider-service-actions [data-provider-edit]").click()
        expect(page.locator("#providerPreset")).to_have_value("custom")
        expect(page.locator("#providerPresetIcon")).to_have_attribute("data-preset", "custom")
        assert not failures, failures
        assert not errors, errors
    finally:
        page.close()


@pytest.mark.parametrize("theme,width,height", [("light", 1440, 1000), ("dark", 760, 850)])
def test_model_test_shows_real_answer_failure_and_ignores_stale_result(browser, manager_url, tmp_path, theme, width, height):
    page = browser.new_page(viewport={"width": width, "height": height})
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.on("console", lambda message: errors.append(message.text) if message.type == "error" else None)
    try:
        page.add_init_script(f"localStorage.setItem('wechatrebot-theme', '{theme}')")
        page.goto(manager_url)
        expect(page.locator("#versionText")).not_to_have_text("v0.0.0")
        if page.locator("#onboardingRecommended").is_visible():
            page.locator("#onboardingRecommended").click()
        page.locator('.nav-item[data-page="settings"]').click()
        page.locator("[data-provider-create]").click()
        page.locator("#providerApiKey").fill("preview-only")
        page.locator("#saveProvider").click()
        expect(page.locator("#saveProvider")).to_be_enabled()
        expect(page.locator("#providerEditorPage")).to_be_visible()
        expect(page.locator("#providerEditorStatus")).to_have_text("已保存")
        expect(page.locator("#testProvider")).to_have_text("测试模型")
        original_model = page.locator("#providerModelInput").input_value()
        page.evaluate("""() => {
          window.modelTestCalls = [];
          window.pywebview.api.test_provider = id => {
            window.modelTestCalls.push(id);
            return new Promise(resolve => { window.finishModelTest = resolve; });
          };
        }""")
        page.locator("#providerModelInput").fill("unsaved-model")
        page.locator("#testProvider").click()
        expect(page.locator("#providerNote")).to_have_text("请先保存修改，再测试当前模型。")
        assert page.evaluate("window.modelTestCalls.length") == 0
        page.locator("#providerModelInput").fill(original_model)
        page.locator("#testProvider").click()
        expect(page.locator("#providerTestTitle")).to_have_text("正在请求模型…")
        expect(page.locator("#testProvider")).to_be_disabled()
        page.evaluate("""() => window.finishModelTest({ok: true, data: {
          id: window.modelTestCalls[0], model: 'saved-model', test_kind: 'chat',
          status: 'available', response_text: 'PONG <script>literal</script>', elapsed_ms: 1250
        }})""")
        expect(page.locator("#providerTestTitle")).to_have_text("本次模型测试成功")
        expect(page.locator("#providerTestMeta")).to_have_text("saved-model · 1.3 秒")
        expect(page.locator("#providerTestOutput")).to_have_text("PONG <script>literal</script>")
        expect(page.locator("#providerTestOutput script")).to_have_count(0)
        page.screenshot(path=str(tmp_path / f"model-test-success-{theme}.png"))
        page.locator("#testProvider").click()
        page.evaluate("""() => window.finishModelTest({ok:false, error:{
          title:'模型响应超时', message:'未收到完整回答', detail:'模型 saved-model：请求超时',
          code:'16007', recorded:true
        }})""")
        expect(page.locator("#providerTestTitle")).to_have_text("模型响应超时")
        expect(page.locator("#providerTestOutput")).to_have_text("模型 saved-model：请求超时")
        expect(page.locator("#providerTestMeta")).to_contain_text("16007")
        page.screenshot(path=str(tmp_path / f"model-test-timeout-{theme}.png"))
        page.locator("#testProvider").click()
        page.locator("#closeProviderEditor").click()
        page.locator('.provider-service footer [data-provider-edit]').first.click()
        expect(page.locator("#providerTestResult")).to_be_hidden()
        page.evaluate("""() => window.finishModelTest({ok:true, data:{
          id:window.modelTestCalls[0], model:'old', status:'available', test_kind:'chat',
          response_text:'stale response', elapsed_ms:12
        }})""")
        expect(page.locator("#testProvider")).to_be_enabled()
        expect(page.locator("#providerTestResult")).to_be_hidden()
        page.locator("#testProvider").click()
        page.locator('.nav-item[data-page="home"]').click()
        page.evaluate("""() => window.finishModelTest({ok:false, error:{
          title:'不应弹出的旧测试错误', message:'stale navigation failure', code:'16007', recorded:true
        }})""")
        page.locator('.nav-item[data-page="settings"]').click()
        expect(page.locator("#testProvider")).to_be_enabled()
        expect(page.locator("#providerTestResult")).to_be_hidden()
        expect(page.get_by_text("不应弹出的旧测试错误", exact=False)).to_have_count(0)
        page.locator("#testProvider").click()
        page.locator('[data-settings-tab="skin"]').click()
        page.locator('[data-settings-tab="model"]').click()
        page.evaluate("""() => window.finishModelTest({ok:true, data:{
          id:window.modelTestCalls[0], model:'old', status:'available', test_kind:'chat',
          response_text:'stale section response', elapsed_ms:12
        }})""")
        expect(page.locator("#testProvider")).to_be_enabled()
        expect(page.locator("#providerTestResult")).to_be_hidden()
        assert page.url == manager_url and page.title().startswith("机器人总设置")
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        assert not errors, errors
    finally:
        page.close()


@pytest.mark.parametrize("skin", ["default", "soft"])
@pytest.mark.parametrize("theme", ["light", "dark"])
def test_editing_model_name_updates_card_in_place_and_avoids_page_jump(browser, manager_url, tmp_path, skin, theme):
    page = browser.new_page(viewport={"width": 1380, "height": 860}, reduced_motion="reduce")
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.on("console", lambda message: errors.append(message.text) if message.type == "error" else None)
    try:
        page.add_init_script(f"localStorage.setItem('wechatrebot-theme', '{theme}')")
        page.goto(f"{manager_url}&style={skin}")
        expect(page.locator("#versionText")).not_to_have_text("v0.0.0")
        if page.locator("#onboardingRecommended").is_visible():
            page.locator("#onboardingRecommended").click()
        page.locator('.nav-item[data-page="settings"]').click()
        page.locator("[data-provider-create]").click()
        page.locator("#providerApiKey").fill("preview-only-initial")
        page.locator("#saveProvider").click()
        expect(page.locator("#saveProvider")).to_be_enabled()
        page.locator("#closeProviderEditor").click()
        expect(page.locator("#providerOverview")).to_be_visible()
        expect(page.locator(".provider-service")).to_have_count(1)
        page.screenshot(path=str(tmp_path / f"overview-{skin}-{theme}.png"), animations="disabled")

        page.locator(".provider-service footer [data-provider-edit]").first.click()
        expect(page.locator("#providerEditorPage")).to_be_visible()
        page.locator("#providerModelInput").fill("edited-in-place")
        page.evaluate("""() => {
          const api = window.pywebview.api, save = api.save_provider;
          window.savePositions = [];
          const measure = label => {
            const box = sel => {
              const r = document.querySelector(sel).getBoundingClientRect();
              return {top: r.top, left: r.left, width: r.width};
            };
            window.savePositions.push({
              label,
              scrollTop: document.querySelector('.content-scroll').scrollTop,
              readbackVisible: !document.querySelector('#providerReadbackFeedback').hidden,
              form: box('#providerForm'),
              model: box('#providerModelInput'),
              save: box('#saveProvider'),
            });
          };
          window.measureSave = measure;
          api.save_provider = async values => {
            const result = await save(values);
            return new Promise(resolve => { window.finishSave = () => resolve(result); });
          };
        }""")
        page.evaluate("window.measureSave('before')")
        page.locator("#saveProvider").click()
        expect(page.locator("#saveProvider")).to_be_disabled()
        page.evaluate("window.measureSave('saving')")
        page.evaluate("window.finishSave()")
        expect(page.locator("#saveProvider")).to_be_enabled()
        expect(page.locator("#providerEditorStatus")).to_have_text("已保存")
        page.evaluate("window.measureSave('after')")

        snapshots = page.evaluate("window.savePositions")
        base = snapshots[0]
        for snap in snapshots:
            assert snap["readbackVisible"] is False, snap
            assert abs(snap["scrollTop"] - base["scrollTop"]) <= 1.0, (base, snap)
            for key in ("form", "model", "save"):
                assert abs(snap[key]["top"] - base[key]["top"]) <= 1.0, (key, base, snap)
                assert abs(snap[key]["left"] - base[key]["left"]) <= 1.0, (key, base, snap)
        page.screenshot(path=str(tmp_path / f"editor-{skin}-{theme}.png"), animations="disabled")

        page.locator("#closeProviderEditor").click()
        expect(page.locator("#providerOverview")).to_be_visible()
        expect(page.locator(".provider-service")).to_have_count(1)
        expect(page.locator(".provider-service-copy strong")).to_have_text("edited-in-place")
        assert not errors, errors
    finally:
        page.close()
