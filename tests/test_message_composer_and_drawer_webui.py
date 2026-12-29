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
