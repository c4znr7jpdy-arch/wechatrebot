"""Focused settings/chat UI regressions; preview data only, no robot."""
from pathlib import Path
import re

import pytest
from playwright.sync_api import expect

from test_manager_startup import browser, manager_url  # noqa: F401


def _open_feature_draft_page(browser, manager_url):
    page = browser.new_page(viewport={"width": 1380, "height": 860})
    page.add_init_script("""(() => {
      Object.defineProperty(window, 'createFeatureController', {configurable:true, set(create) {
        Object.defineProperty(window, 'createFeatureController', {value:helpers => {
          window.featureDraftState=helpers.state;
          return create(helpers);
        }});
      }});
    })();""")
    page.goto(manager_url)
    expect(page.locator("#stateTitle")).to_have_text("机器人可用")
    if page.locator("#onboardingRecommended").is_visible():
        page.locator("#onboardingRecommended").click()
    page.locator('.nav-item[data-page="features"]').click()
    page.locator('.feature-item[data-feature-id="feature-group-analysis"]').click()
    expect(page.locator("#config-basic--analysis_days")).to_have_value("1")
    return page


@pytest.mark.parametrize("trigger", ["reload", "focus"])
@pytest.mark.parametrize("result", ["network", "license", "success"])
def test_feature_refresh_keeps_edits_started_during_read(browser, manager_url, tmp_path, trigger, result):
    page = _open_feature_draft_page(browser, manager_url)
    try:
        page.evaluate("""async () => {
          const api=window.pywebview.api, read=api.get_feature;
          window.pendingFeatureResponse=await read('feature-group-analysis');
          window.featureReadCalls=0;
          api.get_feature=id => {
            if (id !== 'feature-group-analysis') return read(id);
            window.featureReadCalls++;
            return new Promise(resolve => { window.finishFeatureRead=resolve; });
          };
        }""")
        if trigger == "reload":
            page.locator("#refreshFeature").click()
        else:
            page.evaluate("window.dispatchEvent(new Event('focus'))")
        page.wait_for_function("window.featureReadCalls === 1")
        field = page.locator("#config-basic--analysis_days")
        expect(field).to_be_enabled()
        field.fill("7")
        page.evaluate("""result => {
          const response=result === 'success' ? window.pendingFeatureResponse : {ok:false,error:{
            code:result === 'license' ? 'LIC-subscription_expired' : '19000',
            title:'设置读取失败',message:'模拟读取失败，请稍后重试',recorded:true}};
          if (result === 'success') {
            response.data.revision='newer-unedited-revision';
            response.data.config.basic.analysis_days=3;
            response.data.advanced_config.basic.analysis_days=3;
          }
          window.finishFeatureRead(response);
        }""", result)
        if result == "success":
            page.wait_for_function("window.featureDraftState.featureDetails['feature-group-analysis'].revision === 'newer-unedited-revision'")
        else:
            expect(page.locator("#featureNote")).to_contain_text("未保存的修改已保留")
        expect(field).to_have_value("7")
        expect(field).to_be_enabled()
        expect(page.locator("#saveFeature")).to_be_enabled()
        assert page.evaluate("""() => ({dirty:featureDraftState.featureDirty,
          revision:featureDraftState.featureDetail.revision,
          baseline:featureDraftState.featureBaseline.basic.analysis_days})""") == {
            "dirty": True, "revision": "preview", "baseline": 1,
        }
        page.locator('.nav-item[data-page="home"]').click()
        expect(page.locator("#modalTitle")).to_have_text("离开前丢弃修改？")
        page.locator("#modalCancel").click()
        field.scroll_into_view_if_needed()
        page.screenshot(path=str(tmp_path / f"feature-{trigger}-{result}-draft.png"))
        assert page.url == manager_url and page.title().startswith("功能中心")
    finally:
        page.close()


def test_feature_readiness_refresh_cancel_keeps_save_context_and_new_revision(browser, manager_url, tmp_path):
    page = _open_feature_draft_page(browser, manager_url)
    try:
        page.evaluate("""() => {
          const api=window.pywebview.api, save=api.save_feature, read=api.get_feature;
          window.originalFeatureDetail=featureDraftState.featureDetail;
          window.featureSaveCalls=[];
          api.save_feature=(...args) => {window.featureSaveCalls.push(args); return save(...args);};
          api.get_feature=async id => {
            const result=await read(id);
            if (id === 'feature-group-analysis' && window.featureSaveCalls.length) {
              result.data.revision=`saved-revision-${window.featureSaveCalls.length}`;
            }
            return result;
          };
        }""")
        field = page.locator("#config-basic--analysis_days")
        field.fill("7")
        page.locator("#refreshFeatures").click()
        expect(page.locator("#modalTitle")).to_have_text("离开前丢弃修改？")
        page.locator("#modalCancel").click()
        expect(page.locator("#modalBackdrop")).to_be_hidden()
        assert page.evaluate("""() => featureDraftState.selectedFeature === 'feature-group-analysis'
          && featureDraftState.featureDetail === window.originalFeatureDetail
          && featureDraftState.featureDetail.revision === 'preview' && featureDraftState.featureDirty""")
        expect(field).to_have_value("7")
        page.locator("#saveFeature").click()
        page.wait_for_function("featureDraftState.featureDetail.revision === 'saved-revision-1' && !featureDraftState.featureSaving")
        expect(field).to_have_value("7")
        assert not page.evaluate("featureDraftState.featureDirty")
        field.fill("14")
        page.locator("#saveFeature").click()
        page.wait_for_function("featureDraftState.featureDetail.revision === 'saved-revision-2' && !featureDraftState.featureSaving")
        writes = page.evaluate("window.featureSaveCalls")
        assert len(writes) == 2
        assert [(call[0], call[1]["basic"]["analysis_days"], call[2], call[3]["basic"]["analysis_days"]) for call in writes] == [
            ("feature-group-analysis", 7, "preview", 1),
            ("feature-group-analysis", 14, "saved-revision-1", 7),
        ]
        expect(field).to_have_value("14")
        field.scroll_into_view_if_needed()
        page.screenshot(path=str(tmp_path / "feature-refresh-cancel-saved.png"))
    finally:
        page.close()


@pytest.mark.parametrize("outcome", ["success", "network", "license"])
def test_feature_readiness_refresh_is_blocked_during_save(browser, manager_url, tmp_path, outcome):
    page = _open_feature_draft_page(browser, manager_url)
    try:
        page.evaluate("""() => {
          const api=window.pywebview.api, save=api.save_feature, read=api.get_feature, list=api.get_features;
          window.featureSaveCalls=[]; window.featureListReads=0;
          api.get_features=(...args) => {window.featureListReads++; return list(...args);};
          api.get_feature=async id => {
            const result=await read(id);
            if (id === 'feature-group-analysis') result.data.revision='saved-revision';
            return result;
          };
          api.save_feature=(...args) => {
            window.featureSaveCalls.push(args);
            return new Promise(resolve => {window.finishFeatureSave=async outcome => resolve(outcome === 'success'
              ? await save(...args) : {ok:false,error:{code:outcome === 'license' ? 'LIC-subscription_expired' : '19000',
                title:'设置保存失败',message:'模拟保存失败，请稍后重试',recorded:true}});});
          };
        }""")
        field = page.locator("#config-basic--analysis_days")
        field.fill("7")
        page.locator("#saveFeature").click()
        page.wait_for_function("window.featureSaveCalls.length === 1")
        expect(field).to_be_disabled()
        page.locator("#refreshFeatures").click()
        assert page.evaluate("""() => featureDraftState.selectedFeature === 'feature-group-analysis'
          && featureDraftState.featureDetail.revision === 'preview' && window.featureListReads === 0""")
        expect(page.locator("#modalBackdrop")).to_be_hidden()
        page.evaluate("outcome => window.finishFeatureSave(outcome)", outcome)
        page.wait_for_function("!featureDraftState.featureSaving")
        expect(field).to_have_value("7")
        expect(field).to_be_enabled()
        expect(page.locator("#saveFeature")).to_be_enabled()
        assert page.evaluate("featureDraftState.featureDirty") is (outcome != "success")
        if outcome == "success":
            assert page.evaluate("featureDraftState.featureDetail.revision") == "saved-revision"
        else:
            expect(page.locator("#featureNote")).to_contain_text("模拟保存失败")
        field.scroll_into_view_if_needed()
        page.screenshot(path=str(tmp_path / f"feature-save-{outcome}-refresh-blocked.png"))
    finally:
        page.close()


@pytest.mark.parametrize("code,save_failure", [("11007", False), ("19000", True)])
def test_expected_account_state_does_not_claim_log_write_failure(browser, manager_url, code, save_failure):
    page = browser.new_page()
    try:
        page.goto(manager_url)
        expect(page.locator("#versionText")).not_to_have_text("v0.0.0")
        if page.locator("#onboardingRecommended").is_visible():
            page.locator("#onboardingRecommended").click()
        page.locator('.nav-item[data-page="history"]').click()
        expect(page.locator("#messageList .message").first).to_be_visible()
        page.evaluate("""code => {
          window.pywebview.api.get_conversations = async () => ({ok:false,
            error:{code, title:'测试读取状态', message:'请稍后刷新', recorded:false}});
        }""", code)
        page.locator("#refreshHistory").click()
        expect(page.locator("#toastRegion")).to_contain_text("测试读取状态")
        warning = page.get_by_text("错误记录未能保存，请截图联系技术支持。", exact=True)
        expect(warning).to_have_count(1 if save_failure else 0)
    finally:
        page.close()


@pytest.mark.parametrize("width,height", [(1440, 1024), (1080, 680)])
def test_flat_settings_and_aligned_chat_details(browser, manager_url, width, height):
    page = browser.new_page(viewport={"width": width, "height": height})
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    try:
        page.goto(manager_url)
        expect(page.locator("#versionText")).not_to_have_text("v0.0.0")
        if page.locator("#onboardingRecommended").is_visible():
            page.locator("#onboardingRecommended").click()
        page.locator('.nav-item[data-page="settings"]').click()
        page.locator('[data-settings-tab="core"]').click()
        expect(page.locator("#coreForm")).to_be_visible()
        expect(page.locator("#coreDetail")).to_have_attribute("open", "")
        summary_layout = page.locator("#coreDetail > summary").evaluate("""node => {
          const heading = node.querySelector('.core-detail-heading');
          const title = node.querySelector('h2');
          return {
            summaryDisplay: getComputedStyle(node).display,
            headingDisplay: getComputedStyle(heading).display,
            titleTop: title.getBoundingClientRect().top,
            summaryTop: node.getBoundingClientRect().top,
          };
        }""")
        assert summary_layout["summaryDisplay"] == "flex"
        assert summary_layout["headingDisplay"] == "flex"
        assert abs(summary_layout["titleTop"] - summary_layout["summaryTop"]) <= 2
        page.locator("#coreDetail > summary").click()
        expect(page.locator("#coreDetail")).not_to_have_attribute("open", "")
        expect(page.locator("#coreForm")).not_to_be_visible()
        page.locator("#coreDetail > summary").click()
        expect(page.locator("#coreDetail")).to_have_attribute("open", "")
        expect(page.locator("#coreForm")).to_be_visible()
        paths = page.locator("#coreForm .config-input").evaluate_all(
            "els => els.map(e => e.dataset.path)")
        assert len(paths) == len(set(paths)), "Fields must not appear in multiple sections"
        expect(page.locator("#memoryForm, #emotionForm, [data-core-tab]")).to_have_count(0)
        page.locator('#coreForm [name="robot_name"]').fill("未保存名称")
        page.locator('[data-settings-tab="system"]').click()
        expect(page.locator("#modalBackdrop")).to_be_visible()
        page.locator("#modalCancel").click()
        expect(page.locator('#coreForm [name="robot_name"]')).to_have_value("未保存名称")
        page.locator('[data-settings-tab="search"]').click()
        page.locator("#modalConfirm").click()
        expect(page.locator("#webSearchForm")).to_be_visible()
        page.locator('#webSearchForm [name="enabled"]').check(force=True)
        page.locator("#webSearchKey").fill("preview-draft")
        page.locator('[data-settings-tab="model"]').click()
        page.locator('[data-settings-tab="search"]').click()
        expect(page.locator("#webSearchKey")).to_have_value("preview-draft")
        page.locator('.nav-item[data-page="groups"]').click()
        page.locator("#groupRows tr").first.click()
        expect(page.locator("#groupRows .group-list-count").first).to_have_text("128 人")
        expect(page.locator("#groupChatProfile select")).to_be_enabled()
        controls = page.locator('#groupChatProfile .chat-profile-controls, #groupPolicyForm .policy-segmented').evaluate_all(
            "els => els.map(e => ({x:e.getBoundingClientRect().x, right:e.getBoundingClientRect().right}))")
        assert abs(controls[0]["right"] - controls[1]["right"]) <= 2
        if width > 1100:
            inspector = page.locator("#groupInspector")
            before = inspector.bounding_box()["width"]
            handle = inspector.locator(".panel-resize-handle")
            handle.press("ArrowLeft")
            expect(inspector).to_have_class(re.compile("has-panel-size"))
            assert inspector.bounding_box()["width"] < before
            assert page.locator("#groupRows").bounding_box()["width"] >= 250
            handle.press("Home")
            assert abs(inspector.bounding_box()["width"] - before) <= 1
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        page.locator("#groupChatProfile select").select_option("__manage_templates__")
        expect(page.locator("#coreTemplates")).to_have_attribute("open", "")
        expect(page.locator("#coreWorkspace")).to_be_visible()
        assert not errors
    finally:
        page.close()


@pytest.mark.parametrize("scenario", ["apply", "cancel", "account", "stale", "conflict", "readback", "private", "ambiguous", "missing", "offline"])
def test_chat_profile_selection_preserves_scope_and_confirms_readback(browser, scenario):
    page = browser.new_page()
    try:
        page.set_content('<div id="profile"></div>')
        page.add_script_tag(path=str(Path(__file__).parents[1] / "src/wechatrebot_manager/app_webui/chat-profiles.js"))
        result = page.evaluate("""async scenario => {
          const node = document.querySelector('#profile');
          const state = {groupAccount:'account', contactAccount:'account', selectedGroup:'group', selectedContact:'person'};
          const kind = scenario === 'private' || scenario === 'missing' || scenario === 'ambiguous' ? 'private' : 'group';
          const key = kind === 'private' ? 'wechat:FriendMessage:person' : 'group';
          const profiles = {templates:[{id:'custom', name:'安静方案'}], bindings:{}};
          const writes = []; let confirmation; let gets = 0;
          const controller = window.createChatProfiles({state, escapeHtml:s=>String(s), openCoreTemplates:()=>{},
            confirmAction: value => {confirmation=value;},
            api: async (_, method, endpoint, payload) => {
              if (scenario === 'offline') throw new Error('offline');
              if (endpoint === 'profiles') {
                gets++;
                if (scenario === 'stale') state.selectedGroup='elsewhere';
                if (scenario === 'conflict' && gets === 2) profiles.bindings[key]='changed';
                return structuredClone(profiles);
              }
              if (endpoint === 'chats') return scenario === 'missing' ? [] :
                scenario === 'ambiguous' ? [{chat_id:key},{chat_id:'other:FriendMessage:person'}] : [{chat_id:key}];
              if (endpoint === 'chat_status') return [];
              writes.push(payload);
              if (scenario !== 'readback') profiles.bindings[payload.chat_id]=payload.template_id;
              return {};
            }});
          await controller.mount(node, kind === 'private' ? 'person' : 'group', kind, 'account');
          const select=node.querySelector('select');
          if (!select || select.disabled) return {writes, disabled:select?.disabled, text:node.textContent};
          select.value='custom'; select.dispatchEvent(new Event('change'));
          const before=select.value;
          if (scenario === 'account') state.groupAccount='other';
          let error='';
          if (scenario !== 'cancel') {try {await confirmation.onConfirm();} catch(e) {error=e.message;}}
          return {writes, before, after:select.value, error, text:node.textContent};
        }""", scenario)
        if scenario in {"apply", "private", "readback"}:
            assert len(result["writes"]) == 1
            expected = "wechat:FriendMessage:person" if scenario == "private" else "group"
            assert result["writes"][0] == {"chat_id": expected, "template_id": "custom"}
            if scenario == "readback":
                assert not result["error"] and result["after"] == ""
                assert "当前方案与所选方案不同" in result["text"]
            else:
                assert result["before"] == "" and result["after"] == "custom"
                assert "回读确认" in result["text"]
        else:
            assert result["writes"] == []
            if scenario == "missing":
                assert result["disabled"]
            if scenario in {"account", "conflict"}:
                assert result["error"]
    finally:
        page.close()


def test_group_switch_reuses_rules_and_keeps_drafts(browser, manager_url, tmp_path):
    page = browser.new_page()
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.on("console", lambda message: errors.append(message.text) if message.type == "error" else None)
    page.add_init_script("""(() => {
      const timeout = window.setTimeout;
      window.setTimeout = (callback, ...args) => callback.name === 'pollSelectedGroupPolicy'
        ? 0 : timeout(callback, ...args);
    })();""")
    try:
        page.goto(manager_url)
        expect(page.locator("#versionText")).not_to_have_text("v0.0.0")
        page.evaluate("""() => {
          window.policyReads = 0; window.forcedGroupReads = 0;
          window.completedForcedGroupReads = 0;
          const api = window.pywebview.api;
          const policy = api.get_group_policy;
          api.get_group_policy = (...args) => { window.policyReads++; return policy(...args); };
          const groups = api.get_groups;
          api.get_groups = async (...args) => {
            if (args[0]) window.forcedGroupReads++;
            const result = await groups(...args);
            if (args[0]) window.completedForcedGroupReads++;
            return result;
          };
        }""")
        page.locator('.nav-item[data-page="groups"]').click()
        rows = page.locator('#groupRows .group-row')
        rows.nth(0).click()
        mode = page.locator('#groupPolicyForm [name="reply_mode"]')
        expect(page.locator('#groupPolicyForm .policy-segmented')).to_be_visible()
        page.locator('#groupPolicyForm [data-reply-mode="off"]').click()
        rows.nth(1).click()
        expect(page.locator('#groupPolicyForm .policy-segmented')).to_be_visible()
        rows.nth(0).click()
        expect(mode).to_have_value('off')
        page.evaluate("window.retainedGroupPolicyForm = document.querySelector('#groupPolicyForm')")
        page.locator('[data-chat-management-tab="private"]').click()
        page.locator('[data-chat-management-tab="groups"]').click()
        expect(page.locator('#groupManagementPanel')).to_be_visible()
        assert page.evaluate("window.completedForcedGroupReads") == 1
        assert page.evaluate("window.retainedGroupPolicyForm === document.querySelector('#groupPolicyForm')")
        page.locator('.nav-item[data-page="settings"]').click()
        page.locator('.nav-item[data-page="groups"]').click()
        expect(page.locator('#groupManagementPanel')).to_be_visible()
        assert page.evaluate("window.completedForcedGroupReads") == 1
        expect(mode).to_have_value('off')
        assert page.evaluate("window.retainedGroupPolicyForm === document.querySelector('#groupPolicyForm')")
        assert page.evaluate('window.policyReads') == 2
        # Loaded tab returns retain both the directory and each group's rules.
        assert page.evaluate('window.forcedGroupReads') == 1
        page.locator('#refreshGroupPolicy').click()
        expect(page.locator('#modalBackdrop')).to_be_visible()
        page.locator('#modalCancel').click()
        expect(mode).to_have_value('off')
        page.locator('#refreshGroupPolicy').click()
        page.locator('#modalConfirm').click()
        expect(mode).not_to_have_value('off')
        assert page.evaluate('window.policyReads') == 3
        page.locator('#groupPolicyForm [data-reply-mode="off"]').click()
        page.locator('button[form="groupPolicyForm"]').click()
        page.locator('#modalConfirm').click()
        expect(page.locator('#groupPolicyNote')).not_to_contain_text('未保存')
        expect(mode).to_have_value('off')
        assert page.evaluate('window.policyReads') == 3  # Save already returns the verified policy.
        page.screenshot(path=str(tmp_path / "retained-group-rules-saved.png"), animations="disabled")
        assert page.url == manager_url and page.title().startswith("群聊&私聊配置")
        assert not errors, errors
    finally:
        page.close()


def test_template_editor_inheritance_and_switch_guard(browser, manager_url):
    page = browser.new_page(viewport={"width": 1440, "height": 1024})
    try:
        page.goto(manager_url)
        expect(page.locator("#versionText")).not_to_have_text("v0.0.0")
        page.locator('.nav-item[data-page="settings"]').click()
        page.locator('[data-settings-tab="core"]').click()
        expect(page.locator('#activeCoreTemplate')).to_be_visible()
        page.locator('.template-create > summary').click()
        expect(page.locator('#coreTemplateSource')).to_have_value('empty')
        page.locator('#newCoreTemplate').click()
        expect(page.locator('#modalInput')).to_have_value('默认模板')
        page.locator('#modalConfirm').click()
        expect(page.locator('#coreDetail h2')).to_have_text('默认模板')
        control = page.locator('#core-config-personality--ai_self_identity')
        expect(control).to_be_disabled()
        row = page.locator('.form-field').filter(has=control)
        row.locator('.core-override input').check()
        control.fill('只在此模板中使用的身份')
        page.locator('#activeCoreTemplate').select_option('')
        page.locator('#modalCancel').click()
        expect(control).to_have_value('只在此模板中使用的身份')
        page.locator('#saveCore').click()
        expect(page.locator('#coreNote')).to_contain_text('模板已保存')
        page.locator('#refreshCore').click()
        expect(control).to_have_value('只在此模板中使用的身份')
        expect(row.locator('.core-override input')).to_be_checked()
        row.locator('.core-override input').uncheck()
        page.locator('#saveCore').click()
        expect(control).to_be_disabled()
        expect(control).not_to_have_value('只在此模板中使用的身份')
        assert page.locator('#coreForm label label').count() == 0
        assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
    finally:
        page.close()


def test_group_policy_old_account_response_is_discarded(browser, manager_url):
    page = browser.new_page()
    try:
        page.goto(manager_url)
        expect(page.locator("#versionText")).not_to_have_text("v0.0.0")
        page.evaluate("""() => {
          const api = window.pywebview.api;
          const groups = api.get_groups, policy = api.get_group_policy;
          window.changedAccount = false; window.policyReads = 0;
          api.get_groups = async (...args) => {
            const result = await groups(...args);
            return {...result, data:{...result.data, account_id:window.changedAccount ? 'second-account' : 'first-account'}};
          };
          api.get_group_policy = async (...args) => {
            window.policyReads++;
            const result = await policy(...args);
            const value = {...result, data:{...result.data, policy:{...result.data.policy, reply_mode:args[0] === 'first-account' ? 'off' : 'natural'}}};
            if(args[0] === 'first-account') return new Promise(resolve => { window.finishOldPolicy = () => resolve(value); });
            return value;
          };
        }""")
        page.locator('.nav-item[data-page="groups"]').click()
        page.locator('#groupRows .group-row').first.click()
        expect(page.locator('#groupInspector')).to_contain_text('正在读取规则')
        page.locator('#groupRows .group-row').first.click()
        assert page.evaluate('window.policyReads') == 1
        page.evaluate('window.changedAccount = true')
        page.locator('#refreshGroups').click()
        expect(page.locator('#groupInspector')).to_contain_text('选择一个群聊')
        page.locator('#groupRows .group-row').first.click()
        mode = page.locator('#groupPolicyForm [name="reply_mode"]')
        expect(mode).to_have_value('natural')
        page.evaluate('window.finishOldPolicy()')
        expect(mode).to_have_value('natural')
        assert page.evaluate('window.policyReads') == 2
    finally:
        page.close()


def test_chat_profile_cache_is_shared_and_invalidated(browser):
    page = browser.new_page()
    try:
        page.set_content('<div id="profile"></div>')
        page.add_script_tag(path=str(Path(__file__).parents[1] / 'src/wechatrebot_manager/app_webui/chat-profiles.js'))
        result = page.evaluate("""async () => {
          let reads = 0;
          const node = document.querySelector('#profile');
          const state = {groupAccount:'a', selectedGroup:'one'};
          const controller = window.createChatProfiles({state, escapeHtml:String, confirmAction:()=>{}, openCoreTemplates:()=>{},
            api: async (_, method, endpoint) => {
              if(endpoint === 'profiles') { reads++; return {templates:[], bindings:{}}; }
              return [];
            }});
          await controller.mount(node, 'one', 'group', 'a');
          state.selectedGroup = 'two';
          await controller.mount(node, 'two', 'group', 'a');
          const reused = reads;
          state.groupAccount = 'b';
          await controller.mount(node, 'two', 'group', 'b');
          const isolated = reads;
          window.dispatchEvent(new Event('chat-profiles-changed'));
          await controller.mount(node, 'two', 'group', 'b');
          const invalidated = reads;
          controller.invalidate();
          await controller.mount(node, 'two', 'group', 'b');
          return {reused, isolated, invalidated, refreshed:reads};
        }""")
        assert result == {"reused": 1, "isolated": 2, "invalidated": 3, "refreshed": 4}
    finally:
        page.close()

@pytest.mark.parametrize("width", [1440, 600])
def test_settings_navigation_capsules_spacing_and_history_images(browser, manager_url, tmp_path, width):
    import base64
    import io
    from PIL import Image

    previews = []
    for size, color in [((320, 240), "#6489bf"), ((120, 320), "#649c82")]:
        output = io.BytesIO()
        Image.new("RGB", size, color).save(output, format="WEBP")
        previews.append("data:image/webp;base64," + base64.b64encode(output.getvalue()).decode())
    page = browser.new_page(viewport={"width": width, "height": 1000})
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.on("console", lambda message: errors.append(message.text) if message.type == "error" else None)
    try:
        page.goto(manager_url)
        expect(page.locator("#versionText")).not_to_have_text("v0.0.0")
        if page.locator("#onboardingRecommended").is_visible():
            page.locator("#onboardingRecommended").click()
        assert page.locator('.main-nav [data-page]').evaluate_all("els => els.map(e => e.dataset.page)") == [
            "history", "groups", "moments", "home", "features", "schedules", "activity", "subscription", "settings",
        ]
        page.locator('.sidebar-meta [data-page="help"]').click()
        expect(page.locator("#page-help")).to_be_visible()
        page.locator('.nav-item[data-page="groups"]').click()
        page.locator("#groupRows tr").first.click()
        expect(page.locator("#groupRows .group-list-count").first).to_have_text("128 人")
        expect(page.locator("#groupScheduledEnabled")).to_be_attached()
        sched_details = page.locator('#groupPolicyForm details:has(#groupScheduledEnabled)')
        expect(sched_details).to_have_attribute("open", "")
        page.get_by_text("定时推送与免打扰", exact=True).click()
        expect(sched_details).not_to_have_attribute("open", "")
        assert page.locator("#refreshGroupPolicy").evaluate("e => parseFloat(getComputedStyle(e).borderRadius)") >= 6
        page.get_by_text("定时推送与免打扰", exact=True).click()
        expect(sched_details).to_have_attribute("open", "")
        page.screenshot(path=str(tmp_path / f"groups-{width}.png"))
        page.locator("#themeToggle").click()
        expect(page.locator("#themeToggle")).to_be_enabled()
        page.screenshot(animations="disabled", path=str(tmp_path / f"groups-dark-{width}.png"))
        page.locator("#themeToggle").click()
        expect(page.locator("#themeToggle")).to_be_enabled()
        page.locator('.nav-item[data-page="settings"]').click()
        expect(page.locator("#pageTitle")).to_have_text("机器人总设置")
        page.locator('[data-settings-tab="search"]').click()
        page.locator('#webSearchForm [name="enabled"]').check(force=True)
        expect(page.locator("#webSearchProviderSummary")).to_be_visible()
        assert page.locator("#webSearchProviderSummary").evaluate("e => parseFloat(getComputedStyle(e).marginBottom)") >= 20
        page.screenshot(path=str(tmp_path / f"search-{width}.png"))
        page.locator('[data-settings-tab="core"]').click()
        expect(page.locator("#coreForm")).to_be_visible()
        page.screenshot(path=str(tmp_path / f"core-{width}.png"))
        page.evaluate("""previews => {
          const api = window.pywebview.api, read = api.get_messages;
          api.get_messages = async (...args) => {
            const result = await read(...args), messages = result.data.items || result.data;
            messages[0].message_kind = ''; messages[0].content = '[表情]'; messages[0].media_previews = [previews[0]];
            messages[1].content = '[图片]'; messages[1].media_previews = [previews[1], 'https://invalid.test/private.gif'];
            messages[2].content = '图片说明'; messages[2].media_previews = [previews[0]];
            return result;
          };
        }""", previews)
        page.locator('.nav-item[data-page="history"]').click()
        images = page.locator(".message-media img")
        expect(images).to_have_count(3)
        for image in images.all():
            image.scroll_into_view_if_needed()
            expect(image).to_be_visible()
        page.wait_for_function("[...document.querySelectorAll('.message-media img')].every(image => image.complete && image.naturalWidth)")
        expect(images.first).to_have_attribute("alt", "表情首帧")
        messages = page.locator("#messageList .message")
        expect(messages.nth(0).locator(".message-bubble")).to_have_count(0)
        expect(messages.nth(1).locator(".message-bubble")).to_have_count(0)
        expect(messages.nth(2).locator(".message-media + .message-bubble")).to_have_text("图片说明")
        assert not page.locator('img[src*="invalid.test"]').count()
        for theme in ["light", "dark"]:
            if theme == "dark":
                page.locator("#themeToggle").click()
            dimensions = images.evaluate_all("""images => images.map(image => {
              const box = image.getBoundingClientRect(), style = getComputedStyle(image);
              return {width: box.width, height: box.height, ratio: image.naturalWidth / image.naturalHeight,
                bubble: Boolean(image.closest('.message-bubble')), border: style.borderWidth,
                background: style.backgroundColor};
            })""")
            for image in dimensions:
                assert image["width"] / image["height"] == pytest.approx(image["ratio"], abs=0.01)
                assert 0 < image["width"] <= 200 and 0 < image["height"] <= 160
                assert not image["bubble"] and image["border"] == "0px"
                assert image["background"] == "rgba(0, 0, 0, 0)"
            images.first.scroll_into_view_if_needed()
            page.screenshot(animations="disabled", path=str(tmp_path / f"history-{theme}-{width}.png"))
            trigger = images.first.locator("..")
            trigger.click()
            dialog = page.locator(".report-preview-dialog")
            expect(dialog).to_be_visible()
            expect(dialog.locator("h2")).to_have_text("表情首帧")
            expect(dialog.locator("h2")).not_to_be_visible()
            expect(dialog.locator("img")).to_be_visible()
            expect(dialog.locator("img")).to_have_attribute("src", previews[0])
            expect(dialog.locator("button:visible")).to_have_count(3)
            for surface in [dialog, dialog.locator(".report-preview-header"), dialog.locator(".report-preview-viewport")]:
                assert surface.evaluate("e => getComputedStyle(e).backgroundColor") == "rgba(0, 0, 0, 0)"
            backdrop = dialog.evaluate("e => getComputedStyle(e, '::backdrop').backgroundColor")
            assert 0 < float(backdrop.rsplit(",", 1)[1].rstrip(")")) < 1, backdrop
            close = dialog.get_by_role("button", name="关闭预览")
            expect(close).to_have_text("")
            expect(close.locator("svg")).to_be_visible()
            fitted_zoom = dialog.locator("output").text_content()
            fitted_width = dialog.locator("img").bounding_box()["width"]
            assert fitted_width > 320
            viewport = dialog.locator(".report-preview-viewport")
            geometry = dialog.evaluate("""dialog => {
              const image = dialog.querySelector('img').getBoundingClientRect();
              const viewport = dialog.querySelector('.report-preview-viewport').getBoundingClientRect();
              const tools = dialog.querySelector('.report-preview-tools').getBoundingClientRect();
              const controls = [...dialog.querySelectorAll('.report-preview-tools button')].map(e => e.getBoundingClientRect());
              return {dx:image.x + image.width / 2 - viewport.x - viewport.width / 2,
                dy:image.y + image.height / 2 - viewport.y - viewport.height / 2,
                toolsBelow:tools.y >= viewport.bottom,
                controlsCenter:(controls[0].x + controls[1].right) / 2 - tools.x - tools.width / 2};
            }""")
            assert abs(geometry["dx"]) <= 1 and abs(geometry["dy"]) <= 1
            assert geometry["toolsBelow"] and abs(geometry["controlsCenter"]) <= 1
            assert abs(close.bounding_box()["height"] - dialog.locator(".report-preview-tools").bounding_box()["height"]) <= 1
            dialog.locator('[data-action="in"]').click()
            assert dialog.locator("img").bounding_box()["width"] == pytest.approx(fitted_width * 1.25, abs=1)
            dialog.locator('[data-action="out"]').click()
            expect(dialog.locator("output")).to_have_text(fitted_zoom)
            viewport.hover()
            before_scroll = page.evaluate("scrollY")
            page.mouse.wheel(0, -100)
            expect(dialog.locator("output")).not_to_have_text(fitted_zoom)
            assert dialog.locator("img").bounding_box()["width"] == pytest.approx(fitted_width * 1.25, abs=1)
            page.mouse.wheel(0, 100)
            expect(dialog.locator("output")).to_have_text(fitted_zoom)
            assert page.evaluate("scrollY") == before_scroll
            page.screenshot(animations="disabled", path=str(tmp_path / f"message-preview-{theme}-{width}.png"))
            page.keyboard.press("Escape")
            expect(dialog).not_to_be_visible()
            expect(trigger).to_be_focused()
            expect(dialog.locator("img")).not_to_have_attribute("src", previews[0])
            trigger.click()
            expect(dialog.locator("output")).to_have_text(fitted_zoom)
            close.click()
            expect(dialog).not_to_be_visible()
            expect(trigger).to_be_focused()
        images.first.dispatch_event("error")
        expect(page.get_by_text("表情首帧暂不可用", exact=True)).to_be_visible()
        assert page.url == manager_url and page.title().startswith("消息中心")
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        # Help loads the existing hidden feature iframe without src; Chromium
        # reports this pre-existing CSP warning. No external frame is loaded.
        unexpected = [error for error in errors if not (
            error.startswith(("Refused to frame '' because it violates", "Framing '' violates"))
            and '"frame-src \'self\'"' in error
        )]
        assert not unexpected, unexpected
        print(f"UI evidence: {tmp_path}; existing blank-frame CSP warnings: {len(errors)}")
    finally:
        page.close()


def test_schedule_list_renders_before_slow_context_and_keeps_draft_on_account_change(browser, manager_url, tmp_path):
    page = browser.new_page(viewport={"width": 1440, "height": 1000})
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    try:
        page.goto(manager_url)
        expect(page.locator("#versionText")).not_to_have_text("v0.0.0")
        if page.locator("#onboardingRecommended").is_visible():
            page.locator("#onboardingRecommended").click()
        page.evaluate("""() => {
          const api = window.pywebview.api, read = api.get_scheduled_task_context, status = api.get_status;
          window.scheduleGate = new Promise(resolve => { window.releaseScheduleContext = resolve; });
          api.get_scheduled_task_context = async lightweight => {
            const result = await read();
            result.data.items = [{id:'preview-reminder', account_id:result.data.account_id,
              name:'本机提醒任务', action:'text', arguments:{text:'提醒'}, targets:[],
              schedule:{kind:'daily', time:'08:00'}, enabled:false, draft:true, status:'draft'}];
            if (lightweight) {
              result.data = {...result.data, loading:true, groups:[], contacts:[], runtime_ready:false};
              return result;
            }
            window.fullContextPending = true;
            await window.scheduleGate;
            return result;
          };
          api.get_status = async () => {
            const result = await status();
            if (window.changedAccount) result.data.runtime.wechat_identity = 'wxid_changed';
            return result;
          };
        }""")
        page.locator('.nav-item[data-page="schedules"]').click()
        page.wait_for_function("window.fullContextPending === true")
        expect(page.locator("#scheduledTaskRows [data-task-action=edit]").first).to_be_visible()
        expect(page.locator("#scheduledTaskRows [data-task-action=edit]").first).to_be_disabled()
        page.screenshot(path=str(tmp_path / "schedules-initial.png"))
        page.locator("#newScheduledTask").click()
        expect(page.locator("#scheduledTaskEditor")).to_be_hidden()
        page.evaluate("window.releaseScheduleContext()")
        expect(page.locator("#scheduledTaskEditor")).to_be_visible()
        page.locator("#scheduledName").fill("保留我的未保存草稿")
        page.evaluate("window.changedAccount = true")
        expect(page.locator("#scheduledSaveDraft")).to_be_disabled()
        expect(page.locator("#scheduledName")).to_have_value("保留我的未保存草稿")
        expect(page.locator("#scheduledTaskRows [data-task-action]")).to_have_count(0)
        page.screenshot(path=str(tmp_path / "schedules-account-change.png"))
        assert page.url == manager_url and page.title().startswith("定时任务")
        assert not errors, errors
    finally:
        page.close()


def _open_core_draft_page(browser, manager_url):
    page = browser.new_page(viewport={"width": 1380, "height": 860})
    page.add_init_script("""(() => {
      Object.defineProperty(window, 'createRobotCoreSettings', {configurable:true, set(create) {
        Object.defineProperty(window, 'createRobotCoreSettings', {value:helpers => {
          window.coreDraftController=create(helpers);
          return window.coreDraftController;
        }});
      }});
    })();""")
    page.goto(manager_url)
    expect(page.locator("#stateTitle")).to_have_text("机器人可用")
    if page.locator("#onboardingRecommended").is_visible():
        page.locator("#onboardingRecommended").click()
    page.locator('.nav-item[data-page="settings"]').click()
    page.locator('[data-settings-tab="core"]').click()
    expect(page.locator('#coreForm [name="robot_name"]')).to_have_value("小妹")
    page.wait_for_function("!window.coreDraftController.busy")
    return page


@pytest.mark.parametrize("phase", ["detail", "profiles"])
@pytest.mark.parametrize("outcome", ["success", "failure"])
def test_core_reload_preserves_edits_during_pending_reads(browser, manager_url, tmp_path, phase, outcome):
    page = _open_core_draft_page(browser, manager_url)
    try:
        page.evaluate("""phase => {
          const api=window.pywebview.api, read=api.get_robot_core, request=api.request_robot_core;
          window.originalCoreForm=document.querySelector('#coreForm');
          window.coreSaveCalls=[];
          api.save_robot_core=(...args) => {window.coreSaveCalls.push(args); return {ok:false,error:{
            code:'15001',title:'配置冲突',message:'配置已变化，请重新读取后确认',recorded:true}};};
          api.get_robot_core=async () => {
            const result=await read();
            result.data.revision='newer-server-revision';
            result.data.identity.robot_name='服务器中的其他名称';
            if (phase !== 'detail') return result;
            return new Promise(resolve => {window.finishCoreRead=outcome => resolve(outcome === 'success' ? result
              : {ok:false,error:{code:'15001',title:'读取失败',message:'模拟核心读取失败',recorded:true}});});
          };
          api.request_robot_core=async (...args) => {
            const result=await request(...args);
            if (phase !== 'profiles' || args[1] !== 'profiles') return result;
            return new Promise(resolve => {window.finishCoreRead=outcome => resolve(outcome === 'success' ? result
              : {ok:false,error:{code:'15001',title:'读取失败',message:'模拟模板读取失败',recorded:true}});});
          };
        }""", phase)
        page.locator("#refreshCore").click()
        page.wait_for_function("typeof window.finishCoreRead === 'function'")
        name = page.locator('#coreForm [name="robot_name"]')
        identity = page.locator("#core-config-personality--ai_self_identity")
        expect(name).to_be_enabled()
        expect(page.locator("#saveCore")).to_be_disabled()
        name.fill("读取期间输入的新名称")
        identity.fill("读取期间输入的新身份")
        page.evaluate("outcome => window.finishCoreRead(outcome)", outcome)
        page.wait_for_function("!window.coreDraftController.busy")
        expect(name).to_have_value("读取期间输入的新名称")
        expect(identity).to_have_value("读取期间输入的新身份")
        expect(page.locator("#coreNote")).to_contain_text("未保存的修改已保留")
        expect(page.locator("#saveCore")).to_be_enabled()
        assert page.evaluate("window.originalCoreForm === document.querySelector('#coreForm') && window.coreDraftController.dirty")
        page.locator("#saveCore").click()
        expect(page.locator("#coreNote")).to_contain_text("配置已变化")
        writes = page.evaluate("window.coreSaveCalls")
        assert len(writes) == 1
        assert writes[0][1] == "1", "A late read must not replace the draft's original revision"
        assert writes[0][0]["personality"]["ai_self_identity"] == "读取期间输入的新身份"
        assert writes[0][2]["robot_name"] == "读取期间输入的新名称"
        expect(name).to_have_value("读取期间输入的新名称")
        assert page.evaluate("window.coreDraftController.dirty")
        name.scroll_into_view_if_needed()
        page.screenshot(path=str(tmp_path / f"core-read-{phase}-{outcome}-draft.png"))
        assert page.url == manager_url and page.title().startswith("机器人总设置")
    finally:
        page.close()


def test_core_pending_reload_blocks_duplicate_read_save_and_navigation(browser, manager_url):
    page = _open_core_draft_page(browser, manager_url)
    try:
        page.evaluate("""() => {
          const api=window.pywebview.api, read=api.get_robot_core;
          window.coreReadCount=0; window.coreSaveCount=0;
          api.get_robot_core=async () => {
            window.coreReadCount++;
            const result=await read();
            return new Promise(resolve => {window.finishCoreRead=() => resolve(result);});
          };
          api.save_robot_core=() => {window.coreSaveCount++; return {ok:true,data:{}};};
        }""")
        page.locator("#refreshCore").click()
        page.wait_for_function("typeof window.finishCoreRead === 'function'")
        expect(page.locator("#refreshCore")).to_be_disabled()
        expect(page.locator("#activeCoreTemplate")).to_be_disabled()
        expect(page.locator("#newCoreTemplate")).to_be_disabled()
        expect(page.locator("#saveCore")).to_be_disabled()
        page.locator("#refreshCore").dispatch_event("click")
        page.evaluate("window.coreDraftController.load(true)")
        page.locator("#coreForm").dispatch_event("submit")
        page.locator('[data-settings-tab="model"]').click()
        page.locator('.nav-item[data-page="home"]').click()
        expect(page.locator('#page-settings')).to_have_attribute("data-settings-section", "core")
        expect(page.locator('#page-settings')).to_have_class(re.compile("active"))
        expect(page.locator("#modalBackdrop")).to_be_hidden()
        assert page.evaluate("({reads:window.coreReadCount,saves:window.coreSaveCount})") == {"reads": 1, "saves": 0}
        name = page.locator('#coreForm [name="robot_name"]')
        name.fill("读取结束前的草稿")
        page.evaluate("window.finishCoreRead()")
        page.wait_for_function("!window.coreDraftController.busy")
        expect(name).to_have_value("读取结束前的草稿")
        page.locator('.nav-item[data-page="home"]').click()
        expect(page.locator("#modalTitle")).to_have_text("离开前丢弃核心配置修改？")
        page.locator("#modalCancel").click()
        expect(name).to_have_value("读取结束前的草稿")
        page.locator('.nav-item[data-page="home"]').click()
        page.locator("#modalConfirm").click()
        expect(page.locator('#page-home')).to_have_class(re.compile("active"))
        assert page.evaluate("({reads:window.coreReadCount,saves:window.coreSaveCount})") == {"reads": 1, "saves": 0}
    finally:
        page.close()


@pytest.mark.parametrize("failure", ["network", "license", "partial"])
def test_core_save_failure_keeps_draft_and_can_retry(browser, manager_url, tmp_path, failure):
    page = _open_core_draft_page(browser, manager_url)
    try:
        page.evaluate("""failure => {
          const api=window.pywebview.api, save=api.save_robot_core;
          window.coreSaveCalls=[];
          api.save_robot_core=(...args) => {
            window.coreSaveCalls.push(structuredClone(args));
            if (window.coreSaveCalls.length > 1) return save(...args);
            return {ok:false,error:{code:failure === 'license' ? 'LIC-subscription_expired' : '15001',
              saved_revision:failure === 'partial' ? 'partial-revision' : undefined,
              title:'保存未完成',message:'模拟保存失败，请重试',recorded:true}};
          };
        }""", failure)
        name = page.locator('#coreForm [name="robot_name"]')
        name.fill("失败后重试的机器人名称")
        page.locator("#saveCore").click()
        expect(page.locator("#coreNote")).to_contain_text("模拟保存失败")
        expect(name).to_have_value("失败后重试的机器人名称")
        expect(page.locator("#saveCore")).to_be_enabled()
        assert page.evaluate("window.coreDraftController.dirty")
        page.locator("#saveCore").click()
        expect(page.locator("#coreNote")).to_contain_text("已更新")
        page.wait_for_function("!window.coreDraftController.busy")
        expect(name).to_have_value("失败后重试的机器人名称")
        assert not page.evaluate("window.coreDraftController.dirty")
        writes = page.evaluate("window.coreSaveCalls")
        assert len(writes) == 2 and writes[0][1] == "1"
        assert writes[1] == [writes[0][0], "partial-revision" if failure == "partial" else "1", writes[0][2]]
        name.fill("使用新版本号的第二次修改")
        page.locator("#saveCore").click()
        page.wait_for_function("window.coreSaveCalls.length === 3 && !window.coreDraftController.busy")
        assert page.evaluate("window.coreSaveCalls[2][1]") == "2"
        name.scroll_into_view_if_needed()
        page.screenshot(path=str(tmp_path / f"core-save-{failure}-retry.png"))
    finally:
        page.close()


def test_core_clean_reload_failure_keeps_form_and_can_retry(browser, manager_url):
    page = _open_core_draft_page(browser, manager_url)
    try:
        page.evaluate("""() => {
          const api=window.pywebview.api, read=api.get_robot_core;
          window.originalCoreForm=document.querySelector('#coreForm'); window.coreReads=0;
          api.get_robot_core=() => ++window.coreReads === 1 ? {ok:false,error:{code:'15001',
            message:'模拟读取失败，请重试',recorded:true}} : read();
        }""")
        page.locator("#refreshCore").click()
        expect(page.locator("#coreNote")).to_contain_text("读取失败")
        expect(page.locator('#coreForm [name="robot_name"]')).to_have_value("小妹")
        assert page.evaluate("window.originalCoreForm === document.querySelector('#coreForm') && !window.coreDraftController.dirty")
        expect(page.locator("#refreshCore")).to_be_enabled()
        page.locator("#refreshCore").click()
        page.wait_for_function("window.coreReads === 2 && !window.coreDraftController.busy")
        expect(page.locator("#coreNote")).not_to_contain_text("读取失败")
        expect(page.locator('#coreForm [name="robot_name"]')).to_have_value("小妹")
    finally:
        page.close()


def test_core_template_reload_keeps_description_overrides_and_conflict_revision(browser, manager_url, tmp_path):
    page = _open_core_draft_page(browser, manager_url)
    try:
        page.locator('.template-create > summary').click()
        page.locator('#newCoreTemplate').click()
        page.locator('#modalConfirm').click()
        expect(page.locator('#coreDetail h2')).to_have_text('默认模板')
        page.wait_for_function("!window.coreDraftController.busy")
        page.evaluate("""async () => {
          const api=window.pywebview.api, request=api.request_robot_core;
          const original=await request('GET','profiles');
          window.originalTemplate=original.data.templates[0]; window.templateWrites=[];
          api.request_robot_core=async (...args) => {
            if (args[1] === 'profiles/update') {
              window.templateWrites.push(args[2]);
              return {ok:false,error:{code:'15001',message:'模板已在其他窗口修改，请重新读取',recorded:true}};
            }
            const result=await request(...args);
            if (args[1] !== 'profiles') return result;
            result.data.templates[0].updated_at=999;
            result.data.templates[0].description='来自其他窗口的说明';
            result.data.templates[0].config={personality:{ai_self_identity:'来自其他窗口的身份'}};
            return new Promise(resolve => {window.finishTemplateRead=() => resolve(result);});
          };
        }""")
        page.locator('#refreshCore').click()
        page.wait_for_function("typeof window.finishTemplateRead === 'function'")
        page.locator('#coreForm [name="template_description"]').fill('读取期间输入的说明')
        control = page.locator('#core-config-personality--ai_self_identity')
        row = page.locator('.form-field').filter(has=control)
        row.locator('.core-override input').check()
        control.fill('读取期间输入的模板身份')
        page.locator('#activeCoreTemplate').dispatch_event('change')
        page.evaluate('window.finishTemplateRead()')
        page.wait_for_function("!window.coreDraftController.busy")
        expect(page.locator('#coreDetail h2')).to_have_text('默认模板')
        expect(page.locator('#coreForm [name="template_description"]')).to_have_value('读取期间输入的说明')
        expect(control).to_have_value('读取期间输入的模板身份')
        expect(row.locator('.core-override input')).to_be_checked()
        page.locator('#saveCore').click()
        expect(page.locator('#coreNote')).to_contain_text('其他窗口修改')
        writes = page.evaluate('window.templateWrites')
        assert len(writes) == 1
        assert writes[0]['updated_at'] == page.evaluate('window.originalTemplate.updated_at')
        assert writes[0]['updated_at'] != 999
        assert writes[0]['description'] == '读取期间输入的说明'
        assert writes[0]['config']['personality']['ai_self_identity'] == '读取期间输入的模板身份'
        expect(control).to_have_value('读取期间输入的模板身份')
        assert page.evaluate('window.coreDraftController.dirty')
        control.scroll_into_view_if_needed()
        page.screenshot(path=str(tmp_path / 'core-template-read-draft.png'))
    finally:
        page.close()


def test_core_reset_during_reload_remains_a_saveable_draft(browser, manager_url):
    page = _open_core_draft_page(browser, manager_url)
    try:
        page.evaluate("""() => {
          const api=window.pywebview.api, read=api.get_robot_core;
          api.get_robot_core=async () => {
            const result=await read();
            result.data.identity.robot_name='新的远端名称';
            return new Promise(resolve => {window.finishCoreRead=() => resolve(result);});
          };
        }""")
        page.locator('#refreshCore').click()
        page.wait_for_function("typeof window.finishCoreRead === 'function'")
        page.locator('#coreForm [name="robot_name"]').fill('读取中的名称草稿')
        page.locator('#coreForm .core-reset').first.click()
        expect(page.locator('#saveCore')).to_be_disabled()
        page.evaluate('window.finishCoreRead()')
        page.wait_for_function("!window.coreDraftController.busy")
        expect(page.locator('#coreForm [name="robot_name"]')).to_have_value('读取中的名称草稿')
        expect(page.locator('#saveCore')).to_be_enabled()
        assert page.evaluate('window.coreDraftController.dirty')
    finally:
        page.close()
