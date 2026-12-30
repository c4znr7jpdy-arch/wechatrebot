"""Playwright checks for WeChat 4.0 message composer, header button order, and interactive policy drawer."""
from playwright.sync_api import expect

from test_manager_startup import browser, manager_url  # noqa: F401


def _open_history(page, manager_url):
    page.goto(manager_url)
    expect(page.locator("#stateTitle")).to_have_text("机器人可用")
    if page.locator("#onboardingRecommended").is_visible():
        page.locator("#onboardingRecommended").click()
    page.locator('.nav-item[data-page="history"]').click()
    expect(page.locator("#messageList .message-bubble").first).to_be_visible()


def test_wechat_message_center_header_order_composer_send_and_no_autorefresh_line(browser, manager_url):
    page = browser.new_page(viewport={"width": 1440, "height": 900})
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.on("console", lambda message: errors.append(message.text) if message.type == "error" else None)
    try:
        _open_history(page, manager_url)
        # Drawer starts collapsed by default on message center.
        expect(page.locator(".history-layout")).to_have_class("history-layout panel inspector-collapsed")
        expect(page.locator("#toggleHistoryInspector")).to_have_attribute("aria-expanded", "false")
        expect(page.locator("#conversationInspector")).to_be_hidden()

        # No "自动刷新中 · 1.5s" line in composer toolbar.
        expect(page.locator("#historyComposer")).not_to_contain_text("自动刷新中")

        # Export button sits immediately to the left of the ellipsis (...) drawer button.
        boxes = page.evaluate("""() => {
          const date = document.querySelector('#historyDateRange').getBoundingClientRect();
          const exp = document.querySelector('#exportHistory').getBoundingClientRect();
          const more = document.querySelector('#toggleHistoryInspector').getBoundingClientRect();
          return {dateRight: date.right, expLeft: exp.left, expRight: exp.right, moreLeft: more.left};
        }""")
        assert boxes["dateRight"] <= boxes["expLeft"] + 1
        assert boxes["expRight"] <= boxes["moreLeft"] + 1

        # Emoji picker inserts into composer; Enter sends real message via send_chat_message.
        page.evaluate("""() => {
          window.sentPayloads = [];
          const orig = window.pywebview.api.send_chat_message;
          window.pywebview.api.send_chat_message = async (...args) => {
            window.sentPayloads.push(args);
            return orig(...args);
          };
        }""")
        page.locator("#composerEmojiBtn").click()
        expect(page.locator("#composerEmojiPopover")).to_be_visible()
        page.locator("#composerEmojiPopover .emoji-cell").first.click()
        expect(page.locator("#composerEmojiPopover")).to_be_hidden()

        # @ mention picker works for group chats and records at_list.
        page.locator("#composerAtBtn").click()
        expect(page.locator("#composerAtPopover")).to_be_visible()
        page.locator('#composerAtPopover .at-popover-item[data-at-id="wxid_demo_01"]').click()
        expect(page.locator("#composerAtPopover")).to_be_hidden()

        composer = page.locator("#historyComposerInput")
        composer.type("你好测试发送")
        composer.press("Enter")
        expect(page.locator("#messageList")).to_contain_text("你好测试发送")
        expect(composer).to_have_value("")

        calls = page.evaluate("window.sentPayloads")
        assert len(calls) == 1
        assert calls[0][0] == "51632940287@chatroom"
        assert calls[0][1]["kind"] == "text"
        assert "你好测试发送" in calls[0][1]["text"]
        assert calls[0][1]["at_list"] == ["wxid_demo_01"]
        assert not errors, errors
    finally:
        page.close()


def test_ellipsis_drawer_controls_persona_policy_and_feature_chip_highlighting(browser, manager_url):
    page = browser.new_page(viewport={"width": 1440, "height": 900})
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.on("console", lambda message: errors.append(message.text) if message.type == "error" else None)
    try:
        _open_history(page, manager_url)
        page.evaluate("""() => {
          window.savedGroupPolicies = [];
          const orig = window.pywebview.api.save_group_policy;
          window.pywebview.api.save_group_policy = async (...args) => {
            window.savedGroupPolicies.push(args);
            return orig(...args);
          };
        }""")
        page.locator("#toggleHistoryInspector").click()
        expect(page.locator("#toggleHistoryInspector")).to_have_attribute("aria-expanded", "true")
        expect(page.locator("#conversationInspector")).to_be_visible()
        expect(page.locator("#drawerChatProfile select")).to_be_visible()
        expect(page.locator("#drawerPolicyForm")).to_be_visible()

        # Clicking an unselected feature chip highlights it; clicking again unhighlights it.
        chip = page.locator('.drawer-feature-chip[data-feature-id="feature-repeater"]')
        expect(chip).to_have_attribute("aria-pressed", "false")
        expect(chip).not_to_have_class("drawer-feature-chip selected")
        chip.click()
        expect(chip).to_have_attribute("aria-pressed", "true")
        expect(chip).to_have_class("drawer-feature-chip selected")

        # Change reply mode and save policy right from the drawer.
        page.locator('#drawerPolicyForm select[name="reply_mode"]').select_option("natural")
        page.locator("#drawerSavePolicy").click()
        expect(page.locator("#conversationHeaderInfo")).to_contain_text("自然参与")

        saved = page.evaluate("window.savedGroupPolicies")
        assert len(saved) == 1
        assert saved[0][1] == "51632940287@chatroom"
        assert saved[0][2]["reply_mode"] == "natural"
        assert "feature-repeater" in saved[0][2]["allowed_features"]

        # Close button collapses the drawer cleanly.
        page.locator("#closeHistoryInspector").click()
        expect(page.locator("#conversationInspector")).to_be_hidden()
        expect(page.locator("#toggleHistoryInspector")).to_have_attribute("aria-expanded", "false")
        assert not errors, errors
    finally:
        page.close()


def test_drawer_member_search_and_context_menus_sender_card_timeline_and_no_wxid(browser, manager_url):
    page = browser.new_page(viewport={"width": 1440, "height": 900})
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.on("console", lambda message: errors.append(message.text) if message.type == "error" else None)
    try:
        _open_history(page, manager_url)

        # 1. No wxid shown under message sender names in chat stream.
        assert page.locator("#messageList .message-author-id").count() == 0

        # 2. Smart relative WeChat timestamps: today HH:mm (no "今天"), yesterday, day before, same year, prior year.
        page.evaluate("""() => {
          const now = new Date();
          const makeTs = (daysAgo, hour, minute, yearDelta = 0) => {
            const d = new Date(now.getFullYear() + yearDelta, now.getMonth(), now.getDate() - daysAgo, hour, minute, 0);
            return Math.floor(d.getTime() / 1000);
          };
          const api = window.pywebview.api;
          api.get_messages = async () => ({ok: true, data: {account_id: 'wxid_demo_account', has_more: false, items: [
            {id: 1, timestamp: makeTs(0, 9, 5, -1), content: '跨年消息', role: 'user', sender_id: 'wxid_zhangsan', sender_name: '张三'},
            {id: 2, timestamp: makeTs(10, 11, 20), content: '今年更早消息', role: 'user', sender_id: 'wxid_zhangsan', sender_name: '张三'},
            {id: 3, timestamp: makeTs(2, 14, 15), content: '前天消息', role: 'user', sender_id: 'wxid_lisi', sender_name: '李四'},
            {id: 4, timestamp: makeTs(1, 16, 30), content: '昨天消息', role: 'user', sender_id: 'wxid_lisi', sender_name: '李四'},
            {id: 5, timestamp: makeTs(0, 8, 45), content: '今天消息', role: 'user', sender_id: 'wxid_zhangsan', sender_name: '张三'},
          ]}});
          api.get_contact_network_profile = async (acct, uid) => ({
            ok: true,
            data: {account_id: acct, item: {user_id: uid, nickname: '张三', wechat_id: 'zhangsan_88', region: '', signature: '', remark: ''}},
          });
        }""")
        page.locator("#refreshHistory").click()
        expect(page.locator("#messageList .message-bubble")).to_have_count(5)
        metas = page.locator("#messageList .message-meta time").all_text_contents()
        assert any("年" in text and "09:05" in text for text in metas), metas
        assert any("前天 14:15" == text for text in metas), metas
        assert any("昨天 16:30" == text for text in metas), metas
        assert any("08:45" == text for text in metas), metas
        assert not any("今天" in text for text in metas), metas
        assert page.locator("#messageList .message-time-divider").count() >= 4

        # 3. Left-click message sender opens floating WeChat profile card omitting missing fields.
        page.locator("#messageList .message-avatar-button").last.click()
        card = page.locator("#senderProfileCard")
        expect(card).to_be_visible()
        expect(card).to_contain_text("张三")
        expect(card).to_contain_text("zhangsan_88")
        expect(card).not_to_contain_text("地区")
        expect(card).not_to_contain_text("备注")
        expect(card).not_to_contain_text("个性签名")
        page.keyboard.press("Escape")
        expect(card).to_be_hidden()

        # 4. Right-click message sender opens context menu with @ mention into composer.
        page.locator("#messageList .message-avatar-button").last.click(button="right")
        menu = page.locator("#historyContextMenu")
        expect(menu).to_be_visible()
        menu.get_by_role("menuitem", name="@ 张三").click()
        expect(menu).to_be_hidden()
        expect(page.locator("#historyComposerInput")).to_have_value("@张三 ")

        # 5. Open drawer and search group members by nickname and wxid.
        page.locator("#toggleHistoryInspector").click()
        expect(page.locator("#drawerMemberSearch")).to_be_visible()
        expect(page.locator("#drawerMemberGridBody .drawer-member-tile").first).to_be_visible()
        initial_tiles = page.locator("#drawerMemberGridBody .drawer-member-tile").count()
        assert initial_tiles >= 2
        page.locator("#drawerMemberSearch").fill("wxid_demo_01")
        expect(page.locator("#drawerMemberGridBody .drawer-member-tile")).to_have_count(1)
        page.locator("#clearDrawerMemberSearch").click()
        expect(page.locator("#drawerMemberSearch")).to_have_value("")
        assert page.locator("#drawerMemberGridBody .drawer-member-tile").count() == initial_tiles

        # 6. Right-click group in conversation list -> jump directly to group config page.
        page.locator('#conversationList .conversation-item[data-conversation="51632940287@chatroom"]').click(button="right")
        expect(menu).to_be_visible()
        menu.get_by_role("menuitem", name="前往群聊配置").click()
        expect(page.locator("#page-groups")).to_be_visible()
        expect(page.locator("#groupPolicyForm")).to_be_visible()
        assert not errors, errors
    finally:
        page.close()


def test_wechat_contacts_full_bleed_features_run_center_hidden_version_and_three_tier_surfaces(browser, manager_url):
    page = browser.new_page(viewport={"width": 1440, "height": 900})
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.on("console", lambda message: errors.append(message.text) if message.type == "error" else None)
    try:
        page.goto(manager_url)
        expect(page.locator("#stateTitle")).to_have_text("机器人可用")
        if page.locator("#onboardingRecommended").is_visible():
            page.locator("#onboardingRecommended").click()

        # Hidden version badge in sidebar (visually 1x1 clipped while DOM text stays intact).
        expect(page.locator("#versionText")).not_to_have_text("v0.0.0")
        ver_box = page.locator("#versionStatus").bounding_box()
        assert ver_box["width"] <= 2 and ver_box["height"] <= 2, ver_box

        # Three-tier surface differentiation: rail != list != canvas.
        surfaces = page.evaluate("""() => {
          const css = getComputedStyle(document.documentElement);
          return [
            css.getPropertyValue('--sidebar-surface').trim().toLowerCase(),
            css.getPropertyValue('--list-surface').trim().toLowerCase(),
            css.getPropertyValue('--message-canvas').trim().toLowerCase(),
          ];
        }""")
        assert len(set(surfaces)) == 3, surfaces

        # Run Center has left full-bleed directory + right dashboard.
        expect(page.locator("#homeDirectory")).to_be_visible()
        expect(page.locator("#homeWorkspace")).to_be_visible()
        home_geom = page.evaluate("""() => {
          const dir = document.querySelector('#homeDirectory').getBoundingClientRect();
          const ws = document.querySelector('#homeWorkspace').getBoundingClientRect();
          return {gap: Math.abs(ws.left - dir.right), dirW: dir.width, wsW: ws.width};
        }""")
        assert home_geom["gap"] <= 1 and home_geom["dirW"] >= 200 and home_geom["wsW"] >= 800, home_geom

        # WeChat 4.0 Contacts page: left collapsible group/private directory + right full-bleed config inspector.
        page.locator('.nav-item[data-page="groups"]').click()
        expect(page.locator("#groupTabCount")).not_to_have_text("")
        page.locator("#groupRows .group-row").first.click()
        contacts_geom = page.evaluate("""() => {
          const scroll = document.querySelector('.content-scroll').getBoundingClientRect();
          const list = document.querySelector('#groupManagementPanel .group-table-panel').getBoundingClientRect();
          const insp = document.querySelector('#groupInspector').getBoundingClientRect();
          return {
            splitGap: Math.abs(insp.left - list.right),
            listBottomGap: Math.abs(scroll.bottom - list.bottom),
            inspBottomGap: Math.abs(scroll.bottom - insp.bottom),
          };
        }""")
        assert contacts_geom["splitGap"] <= 1, contacts_geom
        assert contacts_geom["listBottomGap"] <= 1, contacts_geom
        assert contacts_geom["inspBottomGap"] <= 1, contacts_geom
        page.locator("#privateManagementTab").click()
        expect(page.locator("#contactTabCount")).not_to_have_text("")

        # Feature Center: full-bleed 0-gap split in both default and soft skins.
        page.evaluate("""() => {
          window.pywebview.api.get_feature_page = async () => ({
            ok: true,
            data: {url: 'about:blank', origin: window.location.origin},
          });
        }""")
        for skin in ("default", "soft"):
            if skin == "soft":
                page.evaluate("() => { document.documentElement.dataset.skin = 'soft'; }")
            page.locator('.nav-item[data-page="features"]').click()
            expect(page.locator("#featureList .feature-item").first).to_be_visible()
            feat_geom = page.evaluate("""() => {
              const scroll = document.querySelector('.content-scroll').getBoundingClientRect();
              const cat = document.querySelector('#page-features .feature-catalog').getBoundingClientRect();
              const det = document.querySelector('#featureDetail').getBoundingClientRect();
              return {
                splitGap: Math.abs(det.left - cat.right),
                topGap: Math.abs(cat.top - scroll.top),
                bottomGap: Math.abs(scroll.bottom - cat.bottom),
              };
            }""")
            assert feat_geom["splitGap"] <= 1 and feat_geom["topGap"] <= 1 and feat_geom["bottomGap"] <= 1, (skin, feat_geom)

        assert not errors, errors
    finally:
        page.close()


def test_v1059_polish_empty_pane_contacts_1080_features_cards_calendar_backdrop_drawer_focus_and_home_order(
    browser, manager_url,
):
    import re
    from test_skin_webui import contrast_ratio, wait_for_finite_animations

    page = browser.new_page(viewport={"width": 1080, "height": 990})
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.on("console", lambda message: errors.append(message.text) if message.type == "error" else None)
    try:
        page.goto(manager_url + "&style=soft")
        expect(page.locator("#stateTitle")).to_have_text("机器人可用")
        if page.locator("#onboardingRecommended").is_visible():
            page.locator("#onboardingRecommended").click()

        # 1. Soft dark start/stop button contrast >= 4.5 (fixes invisible Start label).
        if page.locator("html").get_attribute("data-theme") != "dark":
            page.locator("#themeToggle").click()
        expect(page.locator("html")).to_have_attribute("data-theme", "dark")
        page.locator("#primaryAction").click()
        expect(page.locator("#primaryAction")).to_have_attribute("data-action", "start")
        wait_for_finite_animations(page)
        start_colors = page.locator("#primaryAction").evaluate("""el => {
          const css = getComputedStyle(el);
          return [css.color, css.backgroundColor];
        }""")
        assert contrast_ratio(*start_colors) >= 4.5, start_colors
        page.locator("#primaryAction").click()
        expect(page.locator("#primaryAction")).to_have_attribute("data-action", "stop")

        # 2. Run Center v1.0.63 unified card dashboard:
        # hero+stages -> models capability matrix -> health/license split -> quick entries (no blank crater).
        page.locator("#homeSetupAlerts").evaluate("el => { el.hidden = true; }")
        home_order = page.evaluate("""() => {
          const hero = document.querySelector('#homeSectionStatus').getBoundingClientRect();
          const stages = document.querySelector('#homeSectionEnv').getBoundingClientRect();
          const models = document.querySelector('#homeSectionModels').getBoundingClientRect();
          const split = document.querySelector('.home-split-grid').getBoundingClientRect();
          const lower = document.querySelector('.home-lower-section').getBoundingClientRect();
          return {
            stagesInsideHero: stages.top >= hero.top && stages.bottom <= hero.bottom + 2 && stages.height >= 70,
            capCount: document.querySelectorAll('#homeSectionModels .home-cap-tile').length,
            heroToModels: Math.round(models.top - hero.bottom),
            modelsToSplit: Math.round(split.top - models.bottom),
            splitToLower: Math.round(lower.top - split.bottom),
            lowerVisible: lower.height >= 60,
          };
        }""")
        assert (
            home_order["stagesInsideHero"]
            and home_order["capCount"] == 4
            and 0 <= home_order["heroToModels"] <= 28
            and 0 <= home_order["modelsToSplit"] <= 28
            and 0 <= home_order["splitToLower"] <= 28
            and home_order["lowerVisible"]
        ), home_order

        # 3. Contacts at 1080px keeps full-height 272px left rail (no 300px truncation or full-width top bar).
        page.locator('.nav-item[data-page="groups"]').click()
        expect(page.locator("#groupRows .group-row").first).to_be_visible()
        contacts_1080 = page.evaluate("""() => {
          const bar = document.querySelector('#page-groups .contacts-accordion-bar').getBoundingClientRect();
          const panel = document.querySelector('#groupManagementPanel .group-table-panel').getBoundingClientRect();
          const scroll = document.querySelector('.content-scroll').getBoundingClientRect();
          const insp = document.querySelector('#groupInspector').getBoundingClientRect();
          return {
            barW: bar.width,
            bottomGap: Math.abs(scroll.bottom - panel.bottom),
            splitGap: Math.abs(insp.left - panel.right),
          };
        }""")
        assert contacts_1080["barW"] <= 280 and contacts_1080["bottomGap"] <= 1 and contacts_1080["splitGap"] <= 1, contacts_1080
        expect(page.locator("#groupInspector .wechat-empty-canvas svg")).to_be_visible()

        # Switch to codex-black to check Schedules topbar buttons, Feature cards, and Drawer search focus.
        page.locator('.nav-item[data-page="settings"]').click()
        page.locator('[data-settings-tab="skin"]').click()
        page.locator('[data-skin-option][value="codex-black"]').check()
        expect(page.locator("#skinStatus")).to_contain_text("已应用")

        # 4. Scheduled tasks topbar buttons fit comfortably inside topbar without vertical clipping.
        page.locator('.nav-item[data-page="schedules"]').click()
        top_geom = page.evaluate("""() => {
          const bar = document.querySelector('.topbar').getBoundingClientRect();
          const ref = document.querySelector('#refreshSchedules').getBoundingClientRect();
          const add = document.querySelector('#newScheduledTask').getBoundingClientRect();
          return {
            refTop: ref.top - bar.top, refBottom: bar.bottom - ref.bottom,
            addTop: add.top - bar.top, addBottom: bar.bottom - add.bottom,
          };
        }""")
        assert top_geom["refTop"] >= 3 and top_geom["refBottom"] >= 3, top_geom
        assert top_geom["addTop"] >= 3 and top_geom["addBottom"] >= 3, top_geom

        # 5. Feature Center cards are visually separated and subtitle small is sr-only clipped.
        page.evaluate("""() => {
          window.pywebview.api.get_feature_page = async () => ({
            ok: true, data: {url: 'about:blank', origin: window.location.origin},
          });
        }""")
        page.locator('.nav-item[data-page="features"]').click()
        expect(page.locator("#featureList .feature-item").first).to_be_visible()
        feat_cards = page.evaluate("""() => {
          const items = [...document.querySelectorAll('#featureList .feature-item')];
          const r0 = items[0].getBoundingClientRect(), r1 = items[1].getBoundingClientRect();
          const sm = items[0].querySelector('small').getBoundingClientRect();
          return {gap: r1.top - r0.bottom, border: getComputedStyle(items[0]).borderTopWidth, smW: sm.width};
        }""")
        assert feat_cards["gap"] >= 5 and feat_cards["border"] == "1px" and feat_cards["smW"] <= 2, feat_cards

        # 6. Message Center: drawer member search single focus ring, calendar backdrop close, empty WeChat canvas.
        page.locator('.nav-item[data-page="history"]').click()
        expect(page.locator("#messageList .message-bubble").first).to_be_visible()
        page.locator("#toggleHistoryInspector").click()
        expect(page.locator("#drawerMemberSearch")).to_be_visible()
        page.locator("#drawerMemberSearch").focus()
        focus_css = page.locator("#drawerMemberSearch").evaluate(
            "el => ({outline: getComputedStyle(el).outlineStyle, border: getComputedStyle(el).borderTopWidth})"
        )
        assert focus_css["outline"] == "none" and focus_css["border"] == "0px", focus_css
        page.locator("#closeHistoryInspector").click()
        expect(page.locator("#conversationInspector")).to_be_hidden()

        page.locator("#historyDateRange").click()
        expect(page.locator("#historyDateDialog")).to_be_visible()
        page.mouse.click(12, 12)
        expect(page.locator("#historyDateDialog")).to_be_hidden()

        page.locator("#historySearch").fill("不存在的会话XYZ999")
        expect(page.locator("#page-history .message-pane")).to_have_class(re.compile("is-empty"))
        expect(page.locator("#conversationHeader")).to_be_hidden()
        expect(page.locator("#historyComposer")).to_be_hidden()
        expect(page.locator("#messageList .wechat-empty-canvas svg")).to_be_visible()

        assert not errors, errors
    finally:
        page.close()


def test_v1060_message_avatar_alignment_with_and_without_time_divider(browser, manager_url):
    page = browser.new_page(viewport={"width": 1080, "height": 990})
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.on("console", lambda message: errors.append(message.text) if message.type == "error" else None)
    try:
        page.goto(manager_url + "&style=soft")
        expect(page.locator("#stateTitle")).to_have_text("机器人可用")
        if page.locator("#onboardingRecommended").is_visible():
            page.locator("#onboardingRecommended").click()

        page.locator('.nav-item[data-page="history"]').click()
        expect(page.locator("#messageList .message-bubble").first).to_be_visible()

        page.evaluate("""() => {
          const list = document.getElementById('messageList');
          const img = 'data:image/svg+xml;utf8,' + encodeURIComponent(
            '<svg xmlns="http://www.w3.org/2000/svg" width="110" height="160"><rect width="110" height="160" fill="#2c84d8"/></svg>'
          );
          const hotlist = '抖音热榜 2026/12/29 08:00\\n#词条一\\n#词条二\\n#词条三';
          const longText = '这是一条用于校验换行与时间分割线对齐的超长机器人消息内容，确保无论长短都紧贴右侧头像。'.repeat(2);
          list.innerHTML = `
            <article class="message has-time-divider">
              <div class="message-time-divider" aria-hidden="true"><span>07:55</span></div>
              <button class="message-avatar-button" type="button" data-sender-key="u1"><span class="message-avatar">张</span></button>
              <div class="message-content">
                <div class="message-meta"><span class="message-author"><button type="button" class="message-author-name message-author-trigger" data-sender-key="u1">张三</button></span><time>07:55</time></div>
                <div class="message-bubble">带时间分割线的成员消息</div>
              </div>
            </article>
            <article class="message">
              <button class="message-avatar-button" type="button" data-sender-key="u2"><span class="message-avatar">李</span></button>
              <div class="message-content">
                <div class="message-meta"><span class="message-author"><button type="button" class="message-author-name message-author-trigger" data-sender-key="u2">李四</button></span><time>07:56</time></div>
                <div class="message-bubble">不带时间分割线的成员消息</div>
              </div>
            </article>
            <article class="message assistant has-time-divider">
              <div class="message-time-divider" aria-hidden="true"><span>08:00</span></div>
              <span class="message-avatar">妹</span>
              <div class="message-content">
                <div class="message-meta"><span class="message-author"><span class="message-author-name">小妹</span></span><time>08:00</time></div>
                <div class="message-bubble">${hotlist}</div>
              </div>
            </article>
            <article class="message assistant">
              <span class="message-avatar">妹</span>
              <div class="message-content">
                <div class="message-meta"><span class="message-author"><span class="message-author-name">小妹</span></span><time>08:00</time></div>
                <div class="message-media"><button class="message-image-preview" type="button"><img src="${img}" alt="天气"></button></div>
              </div>
            </article>
            <article class="message assistant has-time-divider">
              <div class="message-time-divider" aria-hidden="true"><span>08:15</span></div>
              <span class="message-avatar">妹</span>
              <div class="message-content">
                <div class="message-meta"><span class="message-author"><span class="message-author-name">小妹</span></span><time>08:15</time></div>
                <div class="message-bubble">${longText}</div>
              </div>
            </article>
          `;
        }""")

        for skin, theme in (("soft", "light"), ("codex-black", "dark"), ("default", "light")):
            page.evaluate(
                "([skin, theme]) => { document.documentElement.dataset.skin = skin; document.documentElement.dataset.theme = theme; }",
                [skin, theme],
            )
            rows = page.evaluate("""() => Array.from(document.querySelectorAll('#messageList .message')).map(row => {
              const assistant = row.classList.contains('assistant');
              const ar = row.querySelector('.message-avatar').getBoundingClientRect();
              const cr = row.querySelector('.message-content').getBoundingClientRect();
              const br = row.querySelector('.message-bubble, .message-media').getBoundingClientRect();
              const mr = row.querySelector('.message-meta').getBoundingClientRect();
              return {
                assistant,
                hasDivider: row.classList.contains('has-time-divider'),
                gap: assistant ? ar.left - br.right : br.left - ar.right,
                metaGap: assistant ? ar.left - mr.right : mr.left - ar.right,
                topDiff: Math.abs(cr.top - ar.top),
                edge: assistant ? br.right : br.left,
              };
            })""")
            assert len(rows) == 5, rows
            for row in rows:
                assert 8.5 <= row["gap"] <= 11.5, (skin, theme, row)
                assert 8.5 <= row["metaGap"] <= 11.5, (skin, theme, row)
                assert row["topDiff"] <= 1.5, (skin, theme, row)
            assistant_edges = [r["edge"] for r in rows if r["assistant"]]
            user_edges = [r["edge"] for r in rows if not r["assistant"]]
            assert max(assistant_edges) - min(assistant_edges) <= 1.0, (skin, assistant_edges)
            assert max(user_edges) - min(user_edges) <= 1.0, (skin, user_edges)

        # Contacts search bar sits pinned at the top of the left rail above 群聊/联系人 tabs.
        page.locator('.nav-item[data-page="groups"]').click()
        expect(page.locator("#groupRows .group-row").first).to_be_visible()
        expect(page.locator("#groupSearchBox")).to_be_visible()
        expect(page.locator("#contactSearchBox")).to_be_hidden()
        g_geom = page.evaluate("""() => {
          const search = document.querySelector('#groupSearchBox').getBoundingClientRect();
          const ref = document.querySelector('#refreshGroups').getBoundingClientRect();
          const tabs = document.querySelector('#page-groups .management-tabs').getBoundingClientRect();
          return {searchTop: search.top, searchBottom: search.bottom, refTop: ref.top, tabsTop: tabs.top};
        }""")
        assert g_geom["searchBottom"] < g_geom["tabsTop"], g_geom
        assert abs(g_geom["searchTop"] - g_geom["refTop"]) <= 1.5, g_geom

        page.locator("#privateManagementTab").click()
        expect(page.locator("#contactSearchBox")).to_be_visible()
        expect(page.locator("#groupSearchBox")).to_be_hidden()
        c_geom = page.evaluate("""() => {
          const search = document.querySelector('#contactSearchBox').getBoundingClientRect();
          const ref = document.querySelector('#refreshContacts').getBoundingClientRect();
          const tabs = document.querySelector('#page-groups .management-tabs').getBoundingClientRect();
          return {searchTop: search.top, searchBottom: search.bottom, refTop: ref.top, tabsTop: tabs.top};
        }""")
        assert c_geom["searchBottom"] < c_geom["tabsTop"], c_geom
        assert abs(c_geom["searchTop"] - c_geom["refTop"]) <= 1.5, c_geom

        assert not errors, errors
    finally:
        page.close()
