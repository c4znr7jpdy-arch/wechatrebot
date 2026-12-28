"""Model card movement through shipped preview assets, without a robot."""
import pytest
from playwright.sync_api import expect

from test_manager_startup import browser, manager_url  # noqa: F401
from test_model_layout_webui import mock_model_cards


def open_models(page, url):
    mock_model_cards(page)
    page.add_init_script("""(() => {
      window.gridAnimations = [];
      const animate = Element.prototype.animate;
      Element.prototype.animate = function(...args) {
        const animation = animate.apply(this, args);
        if (this.hasAttribute('data-motion-key')) {
          if (!window.observeLiveMotion) animation.pause();
          window.gridAnimations.push(animation);
        }
        return animation;
      };
    })();""")
    page.goto(url)
    expect(page.locator("#versionText")).not_to_have_text("v0.0.0")
    page.locator('.nav-item[data-page="settings"]').click()
    expect(page.locator(".provider-service")).to_have_count(7)
    settle_frames(page)
    assert page.evaluate("window.gridAnimations.length") == 0


def settle_frames(page):
    page.evaluate("() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))")


def finish_motion(page):
    page.evaluate("""() => {
      window.gridAnimations.forEach(animation => {
        if (animation.playState !== 'idle') animation.finish();
      });
      window.gridAnimations = [];
    }""")
    settle_frames(page)
    assert page.locator("[data-motion-key]").evaluate_all(
        "nodes => nodes.every(node => getComputedStyle(node).translate === 'none')"
    )


@pytest.mark.parametrize("skin", ["default", "soft"])
def test_model_reflow_moves_smoothly_and_repeated_resize_keeps_one_animation(browser, manager_url, skin):
    page = browser.new_page(viewport={"width": 1504, "height": 861})
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    try:
        open_models(page, manager_url + f"&style={skin}")
        page.set_viewport_size({"width": 1380, "height": 861})
        page.wait_for_function("() => window.gridAnimations.length > 0")
        sample = page.evaluate("""() => {
          const animation = window.gridAnimations.find(a => a.playState !== 'idle');
          animation.currentTime = animation.effect.getTiming().duration / 3;
          return {id: animation.id, translate: getComputedStyle(animation.effect.target).translate};
        }""")
        assert sample["id"] == "manager-grid-move"
        assert sample["translate"] not in {"none", "0px", "0px 0px"}
        # Repeated resize replaces each in-flight movement, rather than stacking it.
        for width in (1600, 1080, 1504):
            page.set_viewport_size({"width": width, "height": 861})
            settle_frames(page)
            assert page.locator("[data-motion-key]").evaluate_all("""nodes => nodes.every(node =>
              node.getAnimations().filter(a => a.id === 'manager-grid-move').length <= 1)
            """)
        finish_motion(page)
        geometry = page.locator(".provider-service-cards").evaluate("""grid => {
          const cards = [...grid.children].map(card => card.getBoundingClientRect());
          return cards.filter(card => Math.abs(card.top - cards[0].top) < 1).length;
        }""")
        assert geometry == 3
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        assert not errors, errors
    finally:
        page.close()


def update_in_place(page, button, *, added=None, capture=None):
    """Observe the write and the later list read, including the intervening paints."""
    button.scroll_into_view_if_needed()
    page.evaluate("""() => Promise.all([
      ...document.getAnimations().filter(a => a.id === 'manager-tab-enter').map(a => a.finished),
      ...[...document.querySelectorAll('.provider-logo img')].map(img => img.decode())
    ])""")
    if capture:
        page.screenshot(path=f"{capture}-before.jpg", type="jpeg", quality=80)
    page.evaluate("""() => {
      const api = window.pywebview.api, read = api.get_providers;
      const list = document.querySelector('#providerServiceList');
      const cards = [...list.querySelectorAll('.provider-service')];
      const images = [...list.querySelectorAll('.provider-logo img')];
      const scroll = document.querySelector('.content-scroll'), top = scroll.scrollTop;
      const visible = list.offsetHeight > 0;
      window.observeLiveMotion = true;
      const positions = cards.map(card => card.getBoundingClientRect());
      const failures = new Set();
      let cls = 0;
      const shifts = new PerformanceObserver(entries => {
        for (const entry of entries.getEntries()) if (!entry.hadRecentInput) cls += entry.value;
      });
      shifts.observe({type: 'layout-shift'});
      const reload = () => failures.add('logo reloaded');
      images.forEach(img => img.addEventListener('load', reload));
      const observer = new MutationObserver(records => {
        for (const record of records) for (const node of record.removedNodes) {
          if (cards.some(card => node.contains(card))) failures.add('existing card detached');
          if (images.some(img => node.contains(img))) failures.add('existing logo detached');
        }
      });
      observer.observe(list, {subtree: true, childList: true});
      let frame;
      function sample() {
        if (scroll.scrollTop !== top) failures.add('scroll position changed');
        if (visible && !list.offsetHeight) failures.add('list collapsed');
        const current = list.querySelectorAll('.provider-service');
        cards.forEach((card, i) => {
          if (current[i] !== card) failures.add('order or identity changed: ' + card.dataset.providerCard);
          const {x, y} = card.getBoundingClientRect();
          if (Math.abs(x - positions[i].x) >= 1 || Math.abs(y - positions[i].y) >= 1)
            failures.add('card moved: ' + card.dataset.providerCard);
        });
        if (images.some(img => !list.contains(img) || !img.complete)) failures.add('logo lost');
        if (!list.querySelector('footer button:enabled')) failures.add('all card actions disabled');
        frame = requestAnimationFrame(sample);
      }
      sample();
      document.addEventListener('click', () => window.updateStart = performance.now(), {once:true, capture:true});
      let signalRead;
      window.readDone = new Promise(resolve => { signalRead = resolve; });
      api.get_providers = async () => {
        const result = await read.call(api);
        await new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)));
        signalRead();
        return result;
      };
      window.finishUpdate = added => {
        api.get_providers = read;
        window.observeLiveMotion = false;
        observer.disconnect();
        shifts.disconnect();
        if (cls > 0.01) failures.add('unexpected layout shift: ' + cls);
        cancelAnimationFrame(frame);
        images.forEach(img => img.removeEventListener('load', reload));
        const grid = list.querySelector('.provider-service-cards');
        if (grid.querySelectorAll('.provider-service').length !== cards.length + Number(!!added))
          failures.add('unexpected card count');
        if (added && (!grid.lastElementChild.matches('[data-provider-create]') ||
            grid.lastElementChild.previousElementSibling.dataset.providerCard !== added))
          failures.add('new card not immediately before add button: ' + added);
        const moves = window.gridAnimations.map(a => a.effect.target.dataset.motionKey);
        if (moves.length && !(added && moves.length === 1 && moves[0] === 'provider-add'))
          failures.add('unexpected grid motion: ' + moves);
        return [...failures];
      };
    }""")
    button.click()
    if capture:
        # A busy CI host can miss the target. Record actual capture start times.
        for delay in (50, 120, 350):
            elapsed = page.evaluate("""ms => new Promise(resolve => setTimeout(
              () => resolve(Math.round(performance.now() - window.updateStart)),
              Math.max(0, window.updateStart + ms - performance.now())))""", delay)
            page.screenshot(path=f"{capture}-{elapsed}ms.jpg", type="jpeg", quality=80)
    page.evaluate("""() => new Promise((resolve, reject) => {
      const timer = setTimeout(() => reject(new Error('no provider readback')), 5000);
      window.readDone.then(() => { clearTimeout(timer); resolve(); });
    })""")
    settle_frames(page)
    failures = page.evaluate("added => window.finishUpdate(added)", added)
    assert not failures, failures
    finish_motion(page)


def test_model_updates_keep_existing_cards_and_logos(browser, manager_url, tmp_path):
    page = browser.new_page(viewport={"width": 1504, "height": 861})
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    try:
        open_models(page, manager_url + "&style=codex-black")
        expect(page.locator("html")).to_have_attribute("data-skin", "codex-black")
        expect(page.locator(".provider-logo img")).to_have_count(1)
        for kind, expected_source in (("chat", "deepseek"), ("embedding", "siliconflow")):
            page.locator("[data-provider-create]").click()
            page.locator(f'#providerKindTabs [data-provider-kind-tab="{kind}"]').click()
            model = f"motion-{kind}"
            page.locator("#providerModelInput").fill(model)
            page.locator("#providerApiKey").fill("preview-only")
            update_in_place(page, page.locator("#saveProvider"), added=f"{expected_source}/{model}",
                            capture=tmp_path / "save" if kind == "chat" else None)
            expect(page.locator("#providerEditorStatus")).to_have_text("已保存")
            page.locator("#closeProviderEditor").click()
            expect(page.locator("#providerOverview")).to_be_visible()

        page.locator("#addFreeModel").click()
        page.locator("#modalInput").select_option("demo-chat-pro")
        update_in_place(page, page.locator("#modalConfirm"), added="free/demo-chat-pro",
                        capture=tmp_path / "free")
        expect(page.locator("#modalBackdrop")).to_be_hidden()
        expect(page.locator(".provider-service.active")).to_have_attribute("data-provider-card", "custom/0")

        # Exercise both halves of the grid, including the branded card and a scrolled row.
        for i, target in enumerate((3, 1, 6, 0, 5, 3, 1, 6)):
            button = page.locator(f'footer [data-provider-default="custom/{target}"]')
            update_in_place(page, button, capture=tmp_path / "switch" if i == 0 else None)
            expect(page.locator(".provider-service.active")).to_have_attribute("data-provider-card", f"custom/{target}")
        for target in ("custom/2", "siliconflow/motion-embedding"):
            update_in_place(page, page.locator(f'footer [data-provider-embedding-default="{target}"]'))
            expect(page.locator(".provider-service.active")).to_have_count(2)
            for active in ("custom/6", target):
                expect(page.locator(f'.provider-service.active[data-provider-card="{active}"]')).to_be_visible()
        assert not errors, errors
    finally:
        page.close()


def test_in_place_model_switch_delete_and_hidden_page_motion(browser, manager_url):
    page = browser.new_page(viewport={"width": 1504, "height": 861})
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    try:
        open_models(page, manager_url)
        update_in_place(page, page.locator('.provider-service footer [data-provider-default="custom/3"]'))
        expect(page.locator(".provider-service.active")).to_have_attribute("data-motion-key", "provider:custom/3")

        page.locator('.provider-service footer [data-provider-delete="custom/1"]').click()
        page.locator("#modalConfirm").click()
        expect(page.locator(".provider-service")).to_have_count(6)
        page.wait_for_function("() => window.gridAnimations.length > 0")
        assert page.evaluate("window.gridAnimations.some(a => a.effect.target.dataset.motionKey === 'provider-add')")
        # Leaving during a paused move cancels it and does not replay on return.
        page.locator('.nav-item[data-page="home"]').click()
        settle_frames(page)
        assert page.evaluate("window.gridAnimations.every(a => a.playState === 'idle')")
        page.evaluate("window.gridAnimations = []")
        page.locator('.nav-item[data-page="settings"]').click()
        settle_frames(page)
        assert page.evaluate("window.gridAnimations.length") == 0
        page.locator('.provider-service footer [data-provider-edit]').first.click()
        page.set_viewport_size({"width": 1380, "height": 861})
        page.locator("#closeProviderEditor").click()
        settle_frames(page)
        assert page.evaluate("window.gridAnimations.length") == 0
        assert not errors, errors
    finally:
        page.close()


def test_model_motion_obeys_reduced_motion_and_cancels_an_existing_move(browser, manager_url):
    page = browser.new_page(viewport={"width": 1504, "height": 861}, reduced_motion="reduce")
    try:
        open_models(page, manager_url + "&style=soft")
        page.set_viewport_size({"width": 1380, "height": 861})
        page.locator('.provider-service footer [data-provider-default="custom/3"]').click()
        expect(page.locator(".provider-service.active")).to_have_attribute("data-motion-key", "provider:custom/3")
        settle_frames(page)
        assert page.evaluate("window.gridAnimations.length") == 0
        page.emulate_media(reduced_motion="no-preference")
        page.set_viewport_size({"width": 1504, "height": 861})
        page.wait_for_function("() => window.gridAnimations.length > 0")
        page.emulate_media(reduced_motion="reduce")
        settle_frames(page)
        assert page.evaluate("window.gridAnimations.every(a => a.playState === 'idle')")
        assert page.locator("[data-motion-key]").evaluate_all(
            "nodes => nodes.every(node => getComputedStyle(node).translate === 'none')"
        )
    finally:
        page.close()
