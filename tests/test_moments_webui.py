"""Preview-only check of the automation form and its visible text alignment."""
from playwright.sync_api import expect

from test_manager_startup import browser, manager_url  # noqa: F401


def test_moments_automation_shows_only_main_model_and_aligned_actions(browser, manager_url):
    page = browser.new_page(viewport={"width": 1338, "height": 901})
    try:
        page.goto(manager_url)
        expect(page.locator("#versionText")).not_to_have_text("v0.0.0")
        if page.locator("#onboardingRecommended").is_visible():
            page.locator("#onboardingRecommended").click()
        page.evaluate("""() => {
          window.savedMoments = null;
          window.pywebview.api.moments_action = async (action, args) => {
            const data = {account_id: args.account_id};
            if (action === 'feed') data.feeds = [];
            else if (action === 'status') Object.assign(data, {
              default_model: {id: 'selected', name: '当前默认模型'},
              settings: {auto_like: false, auto_comment: false},
              models: [{id: 'unused', name: '不应展示'}]
            });
            else if (action === 'save_settings') window.savedMoments = args;
            else throw new Error('unexpected moment action ' + action);
            return {ok: true, data};
          };
        }""")
        page.locator('.nav-item[data-page="moments"]').click()
        page.locator('#page-moments [data-mom="automation"]').click()
        form = page.locator("#momSettings")
        expect(form).to_contain_text("当前默认模型")
        expect(form).not_to_contain_text("备用模型")
        expect(form.locator('select, [name="fallback_model_id"]')).to_have_count(0)
        expect(form.get_by_role("button", name="管理模型")).to_be_visible()
        # Text ranges include button padding, unlike the button bounding box.
        offset = form.evaluate("""el => {
          const textLeft = node => {
            const range = document.createRange();
            range.selectNodeContents(node);
            return range.getBoundingClientRect().left;
          };
          return textLeft(el.querySelector('[data-mom="models"]')) -
                 textLeft(el.querySelector('.mom-row > span'));
        }""")
        assert abs(offset) <= 1, offset
        form.locator('button[type="submit"]').click()
        page.wait_for_function("window.savedMoments !== null")
        saved = page.evaluate("window.savedMoments")
        assert set(saved) == {"account_id", "auto_like", "auto_comment"}
    finally:
        page.close()
