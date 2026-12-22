"""Exercise the patched dashboard inside both of the real manager frames."""
from urllib.parse import parse_qs, urlsplit

import pytest
from playwright.sync_api import expect

import test_account_workspaces_webui as workspace
from test_account_workspaces_webui import workspace_page  # noqa: F401
from test_livingmemory_patch import patched_plugin  # noqa: F401
from test_manager_startup import browser, manager_url  # noqa: F401
from wechatrebot_manager.plugin_center import _public_plugin_id


MODULE = "astrbot_plugin_livingmemory"
G1 = "wechat:GroupMessage:301@chatroom"
G2 = "wechat:GroupMessage:302@chatroom"
FRIEND = "wechat:FriendMessage:wxid_lin"
EMPTY = "wechat:GroupMessage:303@chatroom"


def launch_picker(workspace_page, monkeypatch, patched_plugin, skin, theme, width):
    dashboard = (patched_plugin / "pages/dashboard").resolve()
    feature_id = _public_plugin_id(MODULE)
    monkeypatch.setitem(workspace.MODULES, MODULE, ("长期记忆", ""))
    monkeypatch.setitem(workspace.IDS, MODULE, feature_id)
    original = workspace.detail

    def detail(module):
        item = original(module)
        if module == MODULE:
            item.update(pages=["dashboard"], account_scoped=False)
        return item

    monkeypatch.setattr(workspace, "detail", detail)
    # The real manager forwards zh-CN in its page context, independently of
    # Chromium's host locale. The shared voice-page SDK only implements requests.
    monkeypatch.setattr(
        workspace, "_PAGE_SDK",
        workspace._PAGE_SDK + """
        const context = {locale: 'zh-CN'};
        Object.assign(window.AstrBotPluginPage, {
          getContext: () => context, ready: async () => context, onContext: fn => fn(context)
        });""",
    )
    page, frame, modes = workspace_page(skin, theme, width)

    def asset(route):
        name = urlsplit(route.request.url).path.split(f"/__account/{MODULE}/")[1]
        source = (dashboard / name).resolve()
        if not source.is_relative_to(dashboard) or not source.is_file():
            return route.abort()
        if name == "index.html":
            html = source.read_text("utf-8").replace(
                "</body>", '<script src="/api/plugin/page/bridge-sdk.js"></script></body>'
            )
            return route.fulfill(body=html, content_type="text/html; charset=utf-8")
        return route.fulfill(path=str(source), content_type="text/css" if name.endswith(".css") else "text/javascript")

    def api(route):
        url = urlsplit(route.request.url)
        key = url.path.split("/extension/page/")[-1]
        params = {k: v[0] for k, v in parse_qs(url.query).items()}
        if route.request.method == "POST":
            params = route.request.post_data_json
        modes["actions"].append((key, params))
        counts = {G1: 21, G2: 3, FRIEND: 6}
        if key == "stats":
            data = dict(total_memories=30, graph_nodes=48, graph_edges=62, sessions=counts)
        elif key == "graph/sessions":
            if modes["error"]:
                return route.fulfill(status=503, json={"message": "unavailable"})
            groups = [dict(id=G1, name="星空摄影群"), dict(id=G2, name="周末徒步群"),
                      dict(id=EMPTY, name="读书会")]
            friends = [dict(id=FRIEND, name="小林同学", nickname="Star Walker")]
            data = dict(available=True, items=groups if params["kind"] == "group" else friends)
        elif key in ("graph/overview", "graph/query"):
            scope = params.get("session_id")
            total = counts.get(scope, 0)
            data = dict(enabled=True, mode="overview", filters={"session_id": scope},
                        summary=dict(session_memories=total, graph_node_count=total*2, graph_edge_count=total*3),
                        snapshot=dict(nodes=[dict(id=1, label="小林", type="person")] if scope != EMPTY else [],
                                      edges=[], entries=[], memories=[]))
        else:
            raise AssertionError(key)
        return route.fulfill(json={"status": "ok", "data": data})

    page.route(f"**/__account/{MODULE}/**", asset)
    page.route(f"**/control/plugins/{feature_id}/extension/**", api)
    workspace.choose(page, MODULE)
    expect(frame.locator("#gs-total")).to_have_text("30")
    return page, frame, modes


@pytest.mark.parametrize("skin", ["default", "soft", "sea-salt", "apricot", "codex-black"])
@pytest.mark.parametrize("theme", ["light", "dark"])
def test_graph_scopes_in_manager(workspace_page, monkeypatch, patched_plugin, skin, theme):
    page, frame, modes = launch_picker(workspace_page, monkeypatch, patched_plugin, skin, theme, 1080)
    root = frame.locator("html")
    expect(root).to_have_attribute("data-skin", skin)
    expect(root).to_have_attribute("data-theme", theme)
    button = frame.locator("#graph-session-filter")
    box = frame.locator("#graph-session-search")
    rows = frame.locator("#graph-session-options [role=option]")
    button.click()
    expect(rows).to_have_count(3)
    focus_rings = frame.locator(".scope-search").evaluate("""wrapper => {
      const input = wrapper.querySelector("#graph-session-search");
      const wrapCss = getComputedStyle(wrapper), inputCss = getComputedStyle(input);
      return {
        focused: document.activeElement === input,
        wrapOutlineStyle: wrapCss.outlineStyle,
        wrapOutlineWidth: parseFloat(wrapCss.outlineWidth) || 0,
        inputOutlineStyle: inputCss.outlineStyle,
        inputOutlineWidth: parseFloat(inputCss.outlineWidth) || 0,
        inputBorderWidth: parseFloat(inputCss.borderTopWidth) || 0,
        inputBackground: inputCss.backgroundColor,
      };
    }""")
    assert focus_rings["focused"], focus_rings
    assert focus_rings["wrapOutlineStyle"] != "none" and focus_rings["wrapOutlineWidth"] >= 2, (skin, theme, focus_rings)
    assert focus_rings["inputOutlineStyle"] == "none" and focus_rings["inputOutlineWidth"] == 0, (skin, theme, focus_rings)
    assert focus_rings["inputBorderWidth"] == 0 and focus_rings["inputBackground"] == "rgba(0, 0, 0, 0)", (skin, theme, focus_rings)
    menu = frame.locator("#graph-session-menu")
    assert menu.evaluate("""node => {
      const r = node.getBoundingClientRect(), win = node.ownerDocument.defaultView;
      const control = node.querySelector("#graph-session-all"), b = control.getBoundingClientRect();
      const visible = node.ownerDocument.elementFromPoint(b.x + b.width/2, b.y + b.height/2);
      return control.contains(visible) && r.left >= 0 && r.right <= win.innerWidth + 1 && r.bottom <= win.innerHeight + 1;
    }""")
    assert menu.evaluate("n => getComputedStyle(n).getPropertyValue('--blue-700').trim()") == page.locator(
        "html").evaluate("n => getComputedStyle(n).getPropertyValue('--blue-700').trim()")
    box.fill("星群")
    expect(rows).to_have_count(1)
    expect(rows).to_contain_text(["星空摄影群"])
    box.press("Enter")
    expect(button).to_contain_text("星空摄影群")
    expect(frame.locator("#graph-stat-pills .stat-pill-value")).to_have_text(["21", "42", "63", "1"])
    button.click()
    frame.locator('[data-kind="private"]').click()
    box.fill("star W")
    expect(rows).to_have_count(1)
    expect(rows).to_contain_text(["小林同学"])
    rows.first.click()
    expect(frame.locator("#gs-total")).to_have_text("6")
    assert modes["actions"][-1] == ("graph/overview", {"session_id": FRIEND})
    button.click()
    frame.locator("#graph-session-all").click()
    expect(frame.locator("#graph-stat-pills .stat-pill-value")).to_have_text(["30", "48", "62", "3"])
    if skin == "codex-black":
        page.locator("#featureSearch").focus()
        manager_search = page.locator("#featureSearchBox").evaluate("""wrapper => {
          const input = wrapper.querySelector("#featureSearch");
          const wrapCss = getComputedStyle(wrapper), inputCss = getComputedStyle(input);
          return {
            wrapOutlineStyle: wrapCss.outlineStyle,
            wrapOutlineWidth: parseFloat(wrapCss.outlineWidth) || 0,
            inputOutlineStyle: inputCss.outlineStyle,
            inputOutlineWidth: parseFloat(inputCss.outlineWidth) || 0,
            inputBackground: inputCss.backgroundColor,
          };
        }""")
        assert manager_search["wrapOutlineStyle"] != "none" and manager_search["wrapOutlineWidth"] >= 2, (theme, manager_search)
        assert manager_search["inputOutlineStyle"] == "none" and manager_search["inputOutlineWidth"] == 0, (theme, manager_search)
        assert manager_search["inputBackground"] == "rgba(0, 0, 0, 0)", (theme, manager_search)
    assert not modes["errors"]
    page.close()


def test_graph_scoped_requests_and_directory_fallback(workspace_page, monkeypatch, patched_plugin):
    page, frame, modes = launch_picker(workspace_page, monkeypatch, patched_plugin, "default", "light", 1500)
    button = frame.locator("#graph-session-filter")
    search = frame.locator("#graph-session-search")
    rows = frame.locator("#graph-session-options [role=option]")
    button.click()
    rows.filter(has_text="读书会").click()
    expect(frame.locator("#graph-stat-pills .stat-pill-value")).to_have_text(["0"]*4)
    expect(frame.locator("#graph-canvas-state")).to_contain_text("没有生成记忆")
    modes["error"] = True
    button.click()
    expect(frame.locator(".scope-status")).to_contain_text("仅显示本地会话")
    search.fill("301")
    expect(rows).to_have_count(1)
    search.press("Enter")
    expect(frame.locator("#gs-total")).to_have_text("21")
    modes["error"] = False
    frame.locator("#graph-overview-btn").click()
    expect(frame.locator("#graph-overview-btn")).to_contain_text("受限概览")
    assert modes["actions"][-1] == ("graph/overview", {"full_graph": "true", "session_id": G1})
    for field, key, value in [("query-input", "query", "上次见面"), ("memory-id", "memory_id", 37)]:
        item = frame.locator("#graph-" + field)
        item.fill(str(value))
        item.press("Enter")
        expect(frame.locator("#graph-search-btn")).to_be_enabled()
        endpoint, params = modes["actions"][-1]
        assert endpoint == "graph/query" and params[key] == value and params["session_id"] == G1
    button.click()
    search.fill("不存在的群")
    expect(frame.locator(".scope-status")).to_contain_text("没有匹配的群聊")
    search.press("Escape")
    expect(frame.locator("#graph-session-menu")).to_be_hidden()
    expect(frame.locator("#gs-total")).to_have_text("21")
    assert not modes["errors"]
    page.close()


def test_latest_chat_wins_and_search_includes_rows_outside_first_page(
    workspace_page, monkeypatch, patched_plugin,
):
    page, frame, modes = launch_picker(workspace_page, monkeypatch, patched_plugin, "soft", "dark", 1400)
    root = frame.locator("html")
    root.evaluate("""() => {
      const bridge = window.AstrBotPluginPage;
      const original = bridge.apiGet;
      bridge.apiGet = async (key, params) => {
        if (key === "page/graph/sessions" && params.kind === "group") {
          const response = await original(key, params);
          for (let index = 0; index < 240; index++)
            response.items.push({id:'wechat:GroupMessage:extra' + index + '@chatroom', name:'群聊' + index});
          return response;
        }
        if (key === "page/graph/overview" && params.session_id?.endsWith(":301@chatroom")) {
          const result = await original(key, params);
          await new Promise(resolve => {window.finishSlowRequest = resolve});
          return result;
        }
        return original(key, params);
      };
    }""")
    button = frame.locator("#graph-session-filter")
    search = frame.locator("#graph-session-search")
    options = frame.locator("#graph-session-options [role=option]")
    button.click()
    search.fill("群聊239")
    expect(options).to_have_count(1)
    expect(options.first).to_contain_text("群聊239")
    search.fill("摄影")
    search.press("Enter")
    expect(button).to_contain_text("星空摄影群")
    button.click()
    frame.locator('[data-kind="private"]').click()
    options.filter(has_text="林同学").click()
    expect(frame.locator("#gs-total")).to_have_text("6")
    root.evaluate("""async () => {
      window.finishSlowRequest();
      await new Promise(resolve => requestAnimationFrame(resolve));
    }""")
    expect(frame.locator("#gs-total")).to_have_text("6")
    expect(button).to_contain_text("小林同学")
    assert not modes["errors"]
    page.close()
