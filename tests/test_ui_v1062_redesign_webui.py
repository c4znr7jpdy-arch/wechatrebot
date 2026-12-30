"""Regression tests for v1.0.62 unified card UI across Contacts, Schedules, and Subscription."""
import re

from playwright.sync_api import expect

from test_manager_startup import browser, manager_url  # noqa: F401


def _contrast_ratio(fg: str, bg: str) -> float:
    def _lum(val: str) -> float:
        cs = [int(c) / 255 for c in re.findall(r"\d+", val)[:3]]
        lin = [c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4 for c in cs]
        return sum(c * w for c, w in zip(lin, [0.2126, 0.7152, 0.0722]))

    a, b = sorted([_lum(fg), _lum(bg)], reverse=True)
    return (a + 0.05) / (b + 0.05)


def test_v1062_contacts_scalable_features_segmented_mode_and_discard(browser, manager_url):
    page = browser.new_page(viewport={"width": 1080, "height": 990})
    errors = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    page.on("console", lambda m: errors.append(m.text) if m.type == "error" else None)
    try:
        page.goto(manager_url)
        expect(page.locator("#stateTitle")).to_have_text("机器人可用")
        if page.locator("#onboardingRecommended").is_visible():
            page.locator("#onboardingRecommended").click()

        page.locator('.nav-item[data-page="groups"]').click()
        page.locator("#groupRows .group-row").first.click()
        form = page.locator("#groupPolicyForm")
        expect(form).to_be_visible()

        # Feature & schedule cards start open by default with live counters and no horizontal overflow.
        expect(form.locator('details:has([name="allowed_features"])')).to_have_attribute("open", "")
        expect(form.locator('details:has([name="daily_limit"])')).to_have_attribute("open", "")
        expect(form.locator("[data-feature-counter]")).to_contain_text("已开启")
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")

        # Filtering and searching features must hide non-matching chips WITHOUT unchecking hidden inputs.
        before_checked = form.locator('input[name="allowed_features"]:checked').count()
        assert before_checked > 0
        form.locator('[data-feature-filter="disabled"]').click()
        assert form.locator('input[name="allowed_features"]:checked').count() == before_checked
        form.locator('[data-feature-filter="all"]').click()
        first_label = form.locator(".policy-feature-chip .feature-chip-label").first.inner_text().strip()
        form.locator("[data-feature-search]").fill(first_label)
        assert form.locator(".policy-feature-chip:not([hidden])").count() >= 1
        assert form.locator('input[name="allowed_features"]:checked').count() == before_checked
        form.locator("[data-feature-search-clear]").click()

        # Expand / collapse feature matrix works cleanly without toggling parent <details>.
        expand_btn = form.locator("[data-feature-expand]")
        expand_btn.click()
        expect(expand_btn).to_have_attribute("aria-expanded", "true")
        expect(form.locator('details:has([name="allowed_features"])')).to_have_attribute("open", "")
        expand_btn.click()
        expect(expand_btn).to_have_attribute("aria-expanded", "false")

        # 3-way Segmented Control syncs with reply_mode select and Discard resets draft cleanly.
        orig_mode = form.locator('select[name="reply_mode"]').input_value()
        next_mode = "natural" if orig_mode != "natural" else "off"
        form.locator(f'[data-reply-mode="{next_mode}"]').click()
        expect(form.locator('select[name="reply_mode"]')).to_have_value(next_mode)
        expect(page.locator("#discardGroupDraft")).to_be_visible()
        page.locator("#discardGroupDraft").click()
        expect(form.locator('select[name="reply_mode"]')).to_have_value(orig_mode)
        expect(page.locator("#discardGroupDraft")).to_be_hidden()

        # Private contact inspector uses the same open 3-card layout.
        page.locator("#privateManagementTab").click()
        page.locator("#contactRows .contact-row").first.click()
        pform = page.locator("#privatePolicyForm")
        expect(pform).to_be_visible()
        expect(pform.locator('details:has([name="allowed_features"])')).to_have_attribute("open", "")
        expect(pform.locator('details:has([name="daily_limit"])')).to_have_attribute("open", "")
        assert not errors, errors
    finally:
        page.close()


def test_v1062_schedules_and_subscription_card_layouts_and_contrast(browser, manager_url):
    page = browser.new_page(viewport={"width": 1080, "height": 990})
    errors = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    page.on("console", lambda m: errors.append(m.text) if m.type == "error" else None)
    try:
        page.goto(manager_url)
        expect(page.locator("#stateTitle")).to_have_text("机器人可用")
        if page.locator("#onboardingRecommended").is_visible():
            page.locator("#onboardingRecommended").click()

        # 1. Schedules: KPI stat cards act as clickable status filters, editor search label sits above search box.
        page.locator('.nav-item[data-page="schedules"]').click()
        expect(page.locator("#scheduleHeading")).to_be_visible()
        page.locator(".schedule-stat-pills article").nth(1).click()
        expect(page.locator("#scheduledStatusFilter")).to_have_value("enabled")
        page.locator(".schedule-stat-pills article").nth(0).click()
        expect(page.locator("#scheduledStatusFilter")).to_have_value("all")
        page.locator("#newScheduledTask").click()
        expect(page.locator("#scheduledTaskEditor")).to_be_visible()
        geom = page.evaluate("""() => {
          const lbl = document.querySelector('label[for="scheduledTargetSearch"]').getBoundingClientRect();
          const box = document.querySelector('#scheduledTargetSearchBox').getBoundingClientRect();
          return {lblBottom: lbl.bottom, boxTop: box.top};
        }""")
        assert geom["lblBottom"] <= geom["boxTop"] + 2, geom
        page.locator("#scheduledBack").click()

        # 2. Subscription: activation cards render side-by-side at 1080px without horizontal overflow.
        page.locator('.nav-item[data-page="subscription"]').click()
        page.evaluate("() => { const d = document.querySelector('#licenseOptions'); if (d) d.open = true; }")
        act = page.evaluate("""() => {
          const a = document.querySelector('#licenseContactPanel').getBoundingClientRect();
          const b = document.querySelector('.subscription-redeem').getBoundingClientRect();
          return {aTop: a.top, bTop: b.top, aRight: a.right, bLeft: b.left};
        }""")
        assert abs(act["aTop"] - act["bTop"]) <= 4 and act["bLeft"] > act["aRight"], act
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")

        # 3. Verify WCAG AA >= 4.5 contrast on key upgraded controls in codex-black dark & soft light.
        for skin, theme in (("codex-black", "dark"), ("soft", "light")):
            page.locator('.nav-item[data-page="settings"]').click()
            page.locator('[data-settings-tab="skin"]').click()
            page.locator(f'[data-skin-option][value="{skin}"]').check()
            expect(page.locator("#skinStatus")).to_contain_text("已应用")
            if page.locator("html").get_attribute("data-theme") != theme:
                page.locator("#themeToggle").click()
            expect(page.locator("html")).to_have_attribute("data-theme", theme)

            page.locator('.nav-item[data-page="groups"]').click()
            page.locator("#groupRows .group-row").first.click()
            for selector in ('button[form="groupPolicyForm"]', "#groupPolicyForm .policy-count-pill"):
                info = page.locator(selector).first.evaluate("""el => {
                  const bgOf = node => {
                    let cur = node;
                    while (cur) {
                      const bg = getComputedStyle(cur).backgroundColor;
                      if (bg && bg !== 'rgba(0, 0, 0, 0)' && bg !== 'transparent') return bg;
                      cur = cur.parentElement;
                    }
                    return 'rgb(0, 0, 0)';
                  };
                  const css = getComputedStyle(el);
                  return {fg: css.color, bg: bgOf(el)};
                }""")
                assert _contrast_ratio(info["fg"], info["bg"]) >= 4.5, (skin, theme, selector, info)

        assert not errors, errors
    finally:
        page.close()
