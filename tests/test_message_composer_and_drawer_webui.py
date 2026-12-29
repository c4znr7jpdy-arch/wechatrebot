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
