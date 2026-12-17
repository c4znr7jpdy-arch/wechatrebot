"""Use only the manager's static preview. Reading timings must never send a message."""
from playwright.sync_api import expect

from test_manager_startup import browser, manager_url  # noqa: F401


def test_chat_history_is_read_only_and_separate_from_test_send(browser, manager_url, tmp_path):
    page = browser.new_page(viewport={"width": 1140, "height": 780})
    errors = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    try:
        page.goto(manager_url)
        expect(page.locator("#versionText")).not_to_have_text("v0.0.0")
        if page.locator("#onboardingRecommended").is_visible():
            page.locator("#onboardingRecommended").click()
        page.evaluate("""() => {
          window.sends = 0;
          window.pywebview.api.test_scheduled_task = () => { window.sends++; throw Error("unexpected send"); };
        }""")
        page.locator('.nav-item[data-page="activity"]').click()
        page.locator("#replyTimingPanel > summary").click()
        chart = page.locator("#replyTimingList")
        expect(chart).to_contain_text("群聊 @ 回复")
        expect(chart).to_contain_text("1.60 秒")
        expect(chart).to_contain_text("6.30 秒")
        expect(chart).to_contain_text("1.50 秒")
        expect(chart).to_contain_text("250 毫秒")
        expect(chart.locator(".gantt-row")).to_have_count(9)
        bars = chart.locator(".gantt-bar")
        assert bars.nth(5).bounding_box()["width"] > 100
        assert bars.nth(5).bounding_box()["x"] == bars.nth(6).bounding_box()["x"]
        assert bars.nth(5).bounding_box()["x"] > bars.nth(4).bounding_box()["x"]
        assert bars.nth(5).bounding_box()["width"] > bars.nth(6).bounding_box()["width"]
        assert chart.evaluate("(node) => node.scrollWidth <= node.clientWidth + 1")
        chart.screenshot(path=tmp_path / "timing.png")
        page.select_option("#replyTimingChoice", "1")
        expect(chart).to_contain_text("记录不完整")
        expect(chart).to_contain_text("耗时未知")
        expect(chart.locator(".gantt-track")).to_be_hidden()
        page.evaluate("() => { window.pywebview.api.get_response_traces = () => ({ok:true, data:[]}); }")
        page.locator("#refreshReplyTimings").click()
        expect(chart).to_contain_text("暂无回复记录")
        expect(page.locator("#replyTimingChoice")).to_be_hidden()
        expect(page.locator("#responseTraceList")).to_have_text("")
        assert page.evaluate("window.sends") == 0
        assert not errors
    finally:
        page.close()
