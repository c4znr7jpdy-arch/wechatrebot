"""WebUI verification: repeater config lives in Feature Center, not Robot Core settings."""
from playwright.sync_api import expect

from test_manager_startup import browser, manager_url  # noqa: F401
from test_settings_webui import _open_core_draft_page


def test_repeater_settings_only_in_feature_center_and_absent_from_core_settings(
    browser, manager_url, tmp_path
):
    page = _open_core_draft_page(browser, manager_url)
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    try:
        # 1. Robot Core Settings ("机器人总设置 → 机器人配置 → 高级设置") must not expose repeat controls.
        advanced = page.locator("#coreForm details.core-advanced").filter(has_text="高级设置")
        advanced.locator("> summary").click()
        leave_section = advanced.locator('[data-config-section="leave_reply"]')
        expect(leave_section).to_be_visible()
        expect(leave_section).not_to_contain_text("复读")
        expect(leave_section).to_contain_text("多人热聊时回复一次")

        # 2. Feature Center ("功能中心 → 复读功能") exposes the standalone repeater plugin controls.
        page.locator('.nav-item[data-page="features"]').click()
        page.locator('.feature-item[data-feature-id="feature-repeater"]').click()
        threshold = page.locator("#config-repeat_threshold")
        cooldown = page.locator("#config-cooldown_seconds")
        window = page.locator("#config-window_seconds")
        distinct = page.locator("#config-require_distinct_users")
        expect(threshold).to_have_value("2")
        expect(cooldown).to_have_value("120")
        expect(window).to_have_value("120")
        expect(distinct).to_be_checked()

        threshold.fill("3")
        page.locator("#saveFeature").click()
        expect(page.locator("#featureNote")).to_contain_text("已保存")
        expect(threshold).to_have_value("3")
        assert not errors, errors
    finally:
        page.close()
