"""Verify that the first graph payload is drawn with either bridge startup order."""
from urllib.parse import urlsplit

import pytest
from playwright.sync_api import expect

from test_livingmemory_patch import patched_plugin  # noqa: F401
from test_manager_startup import browser  # noqa: F401


@pytest.mark.parametrize("bridge", ["immediate", "after-load"])
def test_first_graph_renders_without_manual_refresh(browser, patched_plugin, bridge):
    dashboard = (patched_plugin / "pages/dashboard").resolve()
    page = browser.new_page(viewport={"width": 1100, "height": 740})
    errors = []
    page.on("pageerror", lambda e: errors.append(str(e)))

    def asset(route):
        url = urlsplit(route.request.url)
        source = (dashboard / url.path.lstrip("/")).resolve()
        if url.hostname != "graph.test" or not source.is_relative_to(dashboard) or not source.is_file():
            return route.abort()
        mime = {".js": "text/javascript", ".html": "text/html; charset=utf-8", ".css": "text/css"}
        return route.fulfill(path=str(source), content_type=mime.get(source.suffix))

    try:
        page.route("**/*", asset)
        page.add_init_script("""(() => {
          const ctx = {locale:"zh-CN", isDark:false};
          window.overviews = [];
          window.AstrBotPluginPage = {
            ready: async () => {
              if (location.hash === "#after-load" && document.readyState !== "complete")
                await new Promise(resolve => window.addEventListener("load", resolve, {once:true}));
              return ctx;
            },
            getContext: () => ctx,
            apiGet: async (key, params) => {
              if (key === "page/stats")
                return {total_memories:1, graph_nodes:2, graph_edges:1, sessions:{test:1}};
              if (key !== "page/graph/overview") throw Error(key);
              window.overviews.push(params);
              return {enabled:true, mode:"overview", snapshot:{
                nodes:[{id:1,type:"person",label:"小林"},{id:2,type:"topic",label:"天文馆"}],
                edges:[{id:1,source:1,target:2,memory_id:1,relation_type:"mentioned_in"}]
              }};
            }
          };
        })()""")
        page.goto(f"https://graph.test/index.html#{bridge}")
        expect(page.locator("#gs-nodes")).to_have_text("2")
        expect(page.locator("#gs-edges")).to_have_text("1")
        page.wait_for_function("""() => {
            const graph = window.Graph2D.getDiagnostics();
            return graph.renderedNodes === 2 && graph.renderedEdges === 1;
        }""", timeout=7500)
        expect(page.locator("#graph-canvas-state")).to_be_hidden()
        assert page.evaluate("window.overviews") == [{}]
        page.locator("#graph-overview-btn").click()
        page.wait_for_function("window.overviews.length === 2")
        assert page.evaluate("window.overviews[1]") == {"full_graph": "true"}
        assert not errors
    finally:
        page.close()
