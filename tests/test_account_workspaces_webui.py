"""Exercise account-specific pages through both manager frames, without a robot."""
from pathlib import Path
import re
from urllib.parse import urlsplit

import pytest
from playwright.sync_api import expect
from test_manager_startup import browser, manager_url  # noqa: F401
from test_native_voice_settings_webui import _PAGE_SDK
from wechatrebot_manager.plugin_center import _public_plugin_id


ROOT = Path(__file__).resolve().parents[1]
MODULES = {
    "astrbot_plugin_parser": ("链接解析", "多平台解析"),
    "astrbot_plugin_twitter": ("推特推送", "推特订阅"),
    "jiang_bili": ("B 站 UP 主订阅", "B 站 UP 主订阅"),
    "jiang_knowledge_base": ("本地知识库", ""),
    "jiang_instant_memo": ("速记备忘", ""),
}
IDS = {module: _public_plugin_id(module) for module in MODULES}


def detail(module):
    name, tab = MODULES[module]
    pages = [] if module.endswith("_parser") else ["manage"]
    return dict(id=IDS[module], display_name=name, link_tab=tab, audience="群聊常用",
                pages=pages, enabled=True, engine_online=True, schema={}, config={},
                configurable=False, configuration="page" if pages else "schema",
                account_scoped=bool(pages), document_upload=module == "jiang_knowledge_base", revision="test")


@pytest.fixture
def workspace_page(browser, manager_url):
    def launch(skin, theme, width):
        page = browser.new_page(viewport={"width": width, "height": 680})
        page.set_default_timeout(6500)
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        details = [detail(m) for m in MODULES]
        modes = {"token": "login-A", "error": False, "actions": [], "errors": errors}

        def serve(route):
            path = urlsplit(route.request.url).path
            if path == "/control/catalog":
                return route.fulfill(json={"ok": True, "data": {"plugins": details, "engine_online": True}})
            module = next(m for m in MODULES if path.split("/")[3] == IDS[m])
            if path.endswith("/entry"):
                data = {"content_path": f"/__account/{module}/index.html"}
            elif "/extension/" in path:
                if modes["error"]:
                    return route.fulfill(status=503, json={"message": "模拟连接中断"})
                body = route.request.post_data_json or {}
                modes["actions"].append(body)
                result = dict(token=modes["token"], rows=[], options={"minutes": 10, "quiet": "delay"},
                              history=[], errors=[], name="样例", preview=["一条动态"], contacts={"group": "工作群"},
                              jobs=[], models=[], rules={"enabled": True}, tasks=[], notes=[])
                if module == "jiang_bili" and modes.get("demo"):
                    result.update(rows=modes["demo"], contacts=(
                        {"a@chatroom": "天文兴趣群", "b@chatroom": "城市摄影群"}
                        if body.get("groups") else {"alice": "小林"}))
                if module == "astrbot_plugin_twitter":
                    target = dict(umo="wechat:FriendMessage:alice", platform_id="wechat", session_type="FriendMessage",
                                  session_id="alice", session_name="收件人", available=True, subscriptions=[])
                    result = dict(login_token=modes["token"], legacy_pending=True, provider=dict(name="managed", ready=True, route="官方免代理通道（仅月付/年付）"),
                                  polling=dict(interval_minutes=10), totals={}, groups=[], group_sources=[],
                                  settings=dict(data_provider="managed", delivery_mode="card",
                                                fxtwitter_api_base="https://fx.example.org",
                                                proxy="http://127.0.0.1:7892",
                                                nitter_url="https://mirror.example.org"), other_sessions=[target])
                    result["provider"].update(modes.get("twitter_status", {}))
                    if modes.get("old_nitter"):
                        if body.get("data_provider") == "managed":
                            modes["old_nitter"] = False
                        else:
                            result["settings"]["data_provider"] = "nitter"
                            result["provider"] = dict(name="nitter", ready=False, route="直连", error="Nitter 不可用")
                return route.fulfill(json={"status": "ok", "data": result})
            else:
                data = detail(module)
            route.fulfill(json={"ok": True, "data": data})

        def asset(route):
            _, _, module, name = urlsplit(route.request.url).path.split("/")
            twitter = module == "astrbot_plugin_twitter"
            source = ROOT / "runtime" / module / ("pages/subscriptions" if twitter else "pages/manage") / name
            if twitter and name == "index.html":
                html = source.read_text("utf8").replace("</body>", '<script src="/api/plugin/page/bridge-sdk.js"></script></body>')
                return route.fulfill(body=html, content_type="text/html; charset=utf-8")
            kind = {".html":"text/html; charset=utf-8", ".css":"text/css"}.get(source.suffix,"text/javascript")
            route.fulfill(path=str(source), content_type=kind)

        page.route("**/control/**", serve)
        page.route("**/__account/**", asset)
        page.route("**/api/plugin/page/bridge-sdk.js*", lambda r: r.fulfill(content_type="text/javascript", body=_PAGE_SDK))
        page.add_init_script(f"localStorage.setItem('wechatrebot-theme', '{theme}')")
        page.goto(manager_url + "&style=" + skin)
        expect(page.locator("#stateTitle")).to_have_text("机器人可用")
        if page.locator("#onboardingRecommended").is_visible():
            page.locator("#onboardingRecommended").click()
        page.evaluate("""details => {
          const api = window.pywebview.api;
          api.get_features = async () => ({ok:true, data:{plugins:details, engine_online:true}});
          api.get_feature = async id => ({ok:true, data:details.find(d => d.id === id)});
          api.get_feature_page = async id => ({ok:true, data:{origin:location.origin,
            url:location.origin + '/plugin-center?feature=' + encodeURIComponent(id) + '&embedded=1'}});
        }""", details)
        page.locator('.nav-item[data-page="features"]').click()
        return page, page.frame_locator("#featurePageFrame").frame_locator("#plugin-frame"), modes

    yield launch
    for context in list(browser.contexts):
        context.close()


def choose(page, module):
    page.locator(f'.feature-item[data-feature-id="{IDS[module]}"]').click()


def bili(page):
    choose(page, "astrbot_plugin_parser")
    expect(page.locator(".link-tabs button")).to_have_text([v[1] for v in MODULES.values() if v[1]])
    for key in ("astrbot_plugin_twitter", "jiang_bili"):
        expect(page.locator(f'.feature-item[data-feature-id="{IDS[key]}"]')).to_have_count(0)
    page.locator(f'[data-link-id="{IDS["jiang_bili"]}"]').click()


@pytest.mark.parametrize("skin", ["default", "soft", "sea-salt", "apricot"])
@pytest.mark.parametrize("theme", ["light", "dark"])
@pytest.mark.parametrize("width", [1080, 900])
def test_nested_pages_and_theme(workspace_page, skin, theme, width, tmp_path):
    page, frame, modes = workspace_page(skin, theme, width)
    bili(page)
    for key, selector, title in [("jiang_bili", "#rows", "还没有订阅"),
                                 ("jiang_knowledge_base", "#summary", "选择向量模型"),
                                 ("jiang_instant_memo", "#agenda", "暂无提醒")]:
        if key != "jiang_bili":
            choose(page, key)
        expect(frame.locator(selector)).to_contain_text(title)
        root = frame.locator("html")
        expect(root).to_have_attribute("data-skin", skin)
        expect(root).to_have_attribute("data-theme", theme)
        palette = "(node) => getComputedStyle(node).getPropertyValue('--blue-700').trim()"
        assert root.evaluate(palette) == page.locator("html").evaluate(palette) != ""
        assert root.evaluate("el => el.scrollWidth <= el.clientWidth + 1 && el.clientHeight > 100")
        assert page.locator("#featureDetail").evaluate("el => el.scrollWidth <= el.clientWidth + 1")
        if width == 900:
            page.locator("#featurePageFrame").evaluate("el => el.scrollIntoView({block:'center'})")
            page.screenshot(path=str(tmp_path / f"{key}-{skin}-{theme}.png"))
    assert modes["errors"] == []


def test_page_guard_retry_and_account_switch(workspace_page):
    page, frame, modes = workspace_page("soft", "light", 1080)
    bili(page)
    expect(frame.locator("#target option")).to_have_count(2)
    frame.locator("#uid").fill("12345")
    frame.locator("#test").click()
    expect(frame.locator("#preview")).to_have_text("样例 · 一条动态")
    assert modes["actions"][-1] == {"token": "login-A", "action": "test", "uid": "12345"}
    page.locator(".link-tabs button").first.click()
    expect(page.locator("#modalTitle")).to_have_text("离开前丢弃修改？")
    page.locator("#modalCancel").click()
    expect(frame.locator("#uid")).to_have_value("12345")
    modes["error"] = True
    frame.locator("#refresh").click()
    expect(frame.locator("#status")).to_contain_text("模拟连接中断")
    modes.update(error=False, token="login-B")
    frame.locator("#refresh").click()
    expect(frame.locator("main")).to_contain_text("登录状态已变化")
    expect(frame.locator("#uid")).to_have_count(0)
    choose(page, "jiang_knowledge_base")
    expect(frame.locator("#create")).to_be_disabled()
    frame.locator("#models").click()
    expect(page.locator('.nav-item[data-page="settings"]')).to_have_class(re.compile("active"))
    assert not modes["errors"]


def test_logout_removes_previous_account_frame_and_drafts(workspace_page):
    page, frame, modes = workspace_page("apricot", "dark", 1080)
    bili(page)
    expect(frame.locator("#target option")).to_have_count(2)
    frame.locator("#uid").fill("8291")
    page.evaluate("""async () => {
      const api = window.pywebview.api, response = await api.get_status();
      const info = response.data;
      info.runtime.wechat_logged_in = false;
      info.runtime.wechat_identity = '';
      info.history_account = '';
      info.runtime.account_session = 'next-login';
      api.get_status = async () => response;
    }""")
    expect(page.locator("#featurePageFrame")).to_have_count(0, timeout=10000)
    expect(page.locator("#featureDetail")).to_contain_text("登录状态已变化")
    choose(page, "jiang_instant_memo")
    expect(page.locator("#featurePageStatus")).to_contain_text("请登录已授权的微信账号")
    expect(page.locator("#featurePageFrame")).not_to_have_attribute("src", re.compile(".+"))
    assert not modes["errors"]


def test_twitter_friend_add_pins_login_and_protects_drafts(workspace_page):
    page, frame, modes = workspace_page("sea-salt", "light", 1080)
    choose(page, "astrbot_plugin_parser")
    page.locator(f'[data-link-id="{IDS["astrbot_plugin_twitter"]}"]').click()
    frame.locator("[data-view]").last.click()
    field = frame.locator('#add-form [name="username"]')
    field.fill("news")
    page.locator(".link-tabs button").first.click()
    expect(page.locator("#modalTitle")).to_have_text("离开前丢弃修改？")
    page.locator("#modalCancel").click()
    expect(field).to_have_value("news")
    frame.locator('#add-form [name="confirm_legacy"]').check()
    page.once("dialog", lambda dialog: dialog.accept())
    frame.locator('#add-form [type="submit"]').click()
    expect(field).to_have_value("")
    posts = [item for item in modes["actions"] if item.get("username")]
    assert len(posts) == 1 and posts[0]["umo"] == "wechat:FriendMessage:alice"
    assert posts[0]["login_token"] == "login-A" and posts[0]["confirm_legacy"] is True
    assert not modes["errors"]


@pytest.mark.parametrize("theme,width", [("light", 1260), ("dark", 900)])
def test_bili_sessions_people_and_authors(workspace_page, tmp_path, theme, width):
    page, frame, modes = workspace_page("default", theme, width)
    row = dict(uid="12345", name="星空观察室", scope="video", paused=False, ai=True)
    members = [dict(sender="u1", display="小雨", source="chat"), dict(sender="u2", display="大白", source="ai")]
    modes["demo"] = [
        dict(row, target="a@chatroom", requesters=members),
        dict(row, target="b@chatroom", paused=True, requesters=[dict(source="legacy")]),
        dict(row, target="alice", uid="87654", name="小城漫步", requesters=[dict(source="panel")]),
    ]
    bili(page)
    rows = frame.locator("#rows")
    expect(rows).to_contain_text("天文兴趣群")
    expect(rows).to_contain_text("小雨、大白")
    expect(rows).to_contain_text("历史订阅")
    expect(rows).to_contain_text("小林")
    expect(frame.locator("#groups-count")).to_have_text("2")
    expect(frame.locator("#friends-count")).to_have_text("1")
    expect(frame.locator("#authors-count")).to_have_text("2")
    expect(frame.locator("#active-count")).to_have_text("2 / 3")
    assert frame.locator("html").evaluate("el => el.scrollWidth <= el.clientWidth + 1")
    page.set_viewport_size({"width": max(1550, width), "height": 1800})
    frame.locator("main").screenshot(path=str(tmp_path / f"bili-{theme}.png"))
    page.set_viewport_size({"width": width, "height": 680})
    frame.locator('[data-view="friend"]').click()
    expect(rows.locator(".row")).to_have_count(1)
    expect(rows).not_to_contain_text("小雨")
    frame.locator('[data-view="author"]').click()
    expect(rows.locator(".bucket")).to_have_count(2)
    expect(rows.locator(".bucket").first).to_contain_text("2 个会话")
    frame.locator('[data-view="group"]').click()
    frame.locator("#search").fill("大白")
    expect(rows.locator(".row")).to_have_count(1)
    expect(rows).not_to_contain_text("城市摄影群")
    rows.get_by_role("button", name="暂停").click()
    expect(frame.locator("#status")).to_be_hidden()
    assert modes["actions"][-1] == dict(action="pause", token="login-A", uid="12345", target="a@chatroom")
    assert not modes["errors"]


@pytest.mark.parametrize("theme,width", [("dark", 1260), ("light", 900)])
def test_managed_omits_inactive_network_fields(workspace_page, tmp_path, theme, width):
    page, frame, modes = workspace_page("default", theme, width)
    choose(page, "astrbot_plugin_parser")
    page.locator(f'[data-link-id="{IDS["astrbot_plugin_twitter"]}"]').click()
    form = frame.locator("#network-form")
    source = form.locator('[name="data_provider"]')
    expect(source).to_be_enabled()
    expect(frame.locator("#metric-groups")).not_to_have_text("-")
    expect(source).to_have_value("managed")
    expect(form).to_contain_text("无需填写地址")
    expect(form.locator("small.required").first).to_be_visible()
    for field in ["proxy", "nitter_url", "fxtwitter_api_base", "pre_download_media",
                  "translate_target_lang", "translate_provider_id", "translate_timeout_seconds", "screenshot_theme"]:
        expect(form.locator(f'[name="{field}"]')).to_be_hidden()
        expect(form.locator(f'[name="{field}"]')).to_be_disabled()
    assert frame.locator("html").evaluate("el => el.scrollWidth <= el.clientWidth + 1")
    page.set_viewport_size({"width": max(1480, width), "height": 1180})
    frame.locator("section.network-panel").screenshot(path=str(tmp_path / f"twitter-{theme}.png"))
    page.set_viewport_size({"width": width, "height": 680})
    source.select_option("nitter")
    expect(form.locator('[name="nitter_url"]')).to_have_value("https://mirror.example.org")
    expect(form.locator('[name="fxtwitter_api_base"]')).to_be_hidden()
    form.locator('[name="nitter_url"]').fill("invalid")
    source.select_option("fxtwitter")
    expect(form.locator('[name="nitter_url"]')).to_be_hidden()
    expect(form.locator('[name="fxtwitter_api_base"]')).to_have_value("https://fx.example.org")
    form.locator('[name="fxtwitter_api_base"]').fill("")
    form.get_by_text("保存并检查").click()
    expect(frame.locator("#network-error")).to_contain_text("FxTwitter")
    form.locator("#proxy-reveal").click()
    source.select_option("managed")
    expect(form.locator('[name="proxy"]')).to_have_attribute("type", "password")
    form.locator('[name="translate_enabled"]').check()
    form.locator('[name="translate_target_lang"]').fill("")
    form.get_by_text("保存并检查").click()
    expect(frame.locator("#network-error")).to_contain_text("目标语言")
    form.locator('[name="translate_enabled"]').uncheck()
    form.locator('[name="delivery_mode"]').select_option("screenshot")
    expect(form.locator('[name="screenshot_theme"]')).to_be_visible()
    form.locator('[name="delivery_mode"]').select_option("card")
    form.get_by_text("保存并检查").click()
    expect(source).to_be_enabled()
    assert [a for a in modes["actions"] if "data_provider" in a] == [
        dict(login_token="login-A", data_provider="managed", delivery_mode="card", translate_enabled=False)]
    assert not modes["errors"]


def test_twitter_empty_managed_channel_retries_without_overwriting_draft(workspace_page):
    page, frame, modes = workspace_page("default", "dark", 1260)
    modes["twitter_status"] = dict(ready=False)
    choose(page, "astrbot_plugin_parser")
    page.locator(f'[data-link-id="{IDS["astrbot_plugin_twitter"]}"]').click()
    runtime, status = frame.locator("#runtime-status"), frame.locator("#network-status")
    expect(frame.locator("#metric-active")).to_have_text("0")
    expect(runtime).to_contain_text("尚未检查")
    expect(runtime).not_to_have_class(re.compile("is-error"))
    expect(status).to_have_attribute("data-state", "idle")

    modes["twitter_status"].update(checking=True)
    frame.locator("#network-reload").click()
    expect(runtime).to_contain_text("检查中")
    expect(status).to_have_attribute("data-state", "checking")
    reason = "官方免代理推特通道仅对月付/年付正式订阅开放"
    modes["twitter_status"].update(checking=False, error=reason)
    expect(status).to_have_text(reason, timeout=8000)
    expect(runtime).to_have_class(re.compile("is-error"))

    delivery = frame.locator('#network-form [name="delivery_mode"]')
    delivery.select_option("screenshot")
    modes["twitter_status"] = dict(ready=True)
    with page.expect_request("**/extension/settings/network") as retry:
        frame.locator("#refresh-button").click()
    assert retry.value.method == "GET"
    expect(status).to_have_text("官方免代理通道 已连接")
    expect(runtime).to_have_class(re.compile("is-ready"))
    expect(delivery).to_have_value("screenshot")
    assert not any("data_provider" in action for action in modes["actions"])
    assert not modes["errors"]


def test_switching_from_failed_nitter_distinguishes_selected_and_active_provider(workspace_page):
    page, frame, modes = workspace_page("default", "light", 960)
    modes["old_nitter"] = True
    choose(page, "astrbot_plugin_parser")
    page.locator(f'[data-link-id="{IDS["astrbot_plugin_twitter"]}"]').click()
    source = frame.locator('[name="data_provider"]')
    status, route = frame.locator("#network-status"), frame.locator("#network-route")
    expect(source).to_have_value("nitter")
    expect(status).to_contain_text("Nitter 不可用")
    source.select_option("managed")
    expect(status).to_contain_text("已选择官方免代理通道")
    expect(status).to_contain_text("保存并检查")
    expect(route).to_contain_text("当前仍使用 Nitter")
    expect(frame.locator("#runtime-status")).to_contain_text("当前 Nitter")
    source.select_option("nitter")
    expect(status).to_contain_text("Nitter 不可用")
    source.select_option("managed")
    frame.locator("#network-form").get_by_text("保存并检查").click()
    expect(status).to_contain_text("官方免代理通道 已连接")
    expect(route).not_to_contain_text("Nitter")
    expect(frame.locator("#runtime-status")).not_to_contain_text("Nitter")
    assert not modes["old_nitter"] and not modes["errors"]
