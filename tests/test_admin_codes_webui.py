"""Exercise card issuance and tab/search navigation in the rendered admin app."""
import secrets
from urllib.parse import urljoin

from playwright.sync_api import expect

from services.activation_service.store import LicenseStore
from test_activation_service import env, issue, redeem  # noqa: F401
from test_admin_upload_webui import upload_server  # noqa: F401
from test_admin_app import PASSWORD, totp
from test_manager_startup import browser  # noqa: F401


def login(page, server):
    page.goto(server.url + "login")
    page.get_by_label("管理密码", exact=True).fill(PASSWORD)
    page.get_by_label("6 位动态码", exact=True).fill(totp(server.secret, server.clock[0] // 30))
    page.get_by_role("button", name="登录", exact=True).click()


def test_operator_models_metrics_and_reinstall_credit(browser, upload_server, env, tmp_path):
    env.now = upload_server.clock[0]
    env.store = LicenseStore(upload_server.root / "activation.sqlite3")
    license_id = redeem(env, issue(env))["id"]
    page = browser.new_page(ignore_https_errors=True, viewport={"width": 1366, "height": 900})
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    try:
        login(page, upload_server)
        expect(page.get_by_text("有效付费授权", exact=True)).to_be_visible()
        expect(page.get_by_text("¥69.00", exact=True)).to_be_visible()
        page.screenshot(path=tmp_path / "admin-metrics.png", full_page=True)
        page.get_by_role("link", name="免费模型", exact=True).click()
        expect(page.get_by_text("免费聊天模型 · 未开放", exact=True)).to_be_visible()
        key = secrets.token_hex(16)
        page.locator('input[name="key"]').fill(key)
        page.locator('textarea[name="models"]').fill("demo-chat-fast\ndemo-chat-pro")
        page.locator('input[name="confirm"]').check()
        page.get_by_role("button", name="保存免费模型").click()
        expect(page.get_by_text("免费聊天模型 · 已配置", exact=True)).to_be_visible()
        expect(page.locator('input[name="key"]')).to_have_value("")
        assert key not in page.content()
        page.set_viewport_size({"width": 390, "height": 844})
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        page.screenshot(path=tmp_path / "admin-models-narrow.png", full_page=True)
        page.goto(upload_server.url + "licenses/" + license_id)
        page.get_by_text("同机重装与售后补偿", exact=True).click()
        page.locator('select[name="reason"]').select_option("reinstall")
        page.get_by_label("已核实客户、设备和补偿次数").check()
        page.get_by_role("button", name="确认补偿").click()
        expect(page.get_by_text("换电脑剩余 2 次", exact=False).first).to_be_visible()
        page.get_by_text("授权变更记录 · 最近 50 条", exact=True).click()
        expect(page.get_by_text("补偿换电脑次数 +1 次 · 同机重装", exact=True)).to_be_visible()
        page.locator("#change-computer summary").click()
        target = page.locator('input[name="device"]')
        target.evaluate(r"""el => {
          const data = new DataTransfer();
          data.setData('text/plain', '新设备编号 ' + 'b'.repeat(64) + '\r\n本机现有授权 ' + 'c'.repeat(32));
          el.dispatchEvent(new ClipboardEvent('paste', {clipboardData: data, cancelable:true}));
        }""")
        expect(target).to_have_value("b" * 64)
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        assert not errors, errors
    finally:
        page.close()


def test_card_types_copy_search_and_mobile_layout(browser, upload_server):
    page = browser.new_page(ignore_https_errors=True, viewport={"width": 1366, "height": 900})
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.on("console", lambda message: errors.append(message.text) if message.type == "error" else None)
    try:
        login(page, upload_server)
        page.get_by_role("link", name="激活码", exact=True).click()
        assert page.locator('input[name="owner_ref"], input[name="license_id"], input[name="device"]').count() == 0
        page.get_by_role("button", name="生成激活码", exact=True).click()
        expect(page.get_by_label("完整激活码", exact=True)).to_be_visible()
        # Clipboard denial must leave the complete code selected for manual copy.
        page.evaluate("Object.defineProperty(navigator, 'clipboard', {value: {writeText: async () => {throw Error('denied');}}})")
        page.get_by_role("button", name="复制激活码", exact=True).click()
        expect(page.locator("#copy-status")).to_have_text("已选中激活码，请按 Ctrl+C 或长按复制")
        page.get_by_role("link", name="再生成一个", exact=True).click()
        page.get_by_label("微信换绑次数码", exact=True).check()
        expect(page.locator("#duration-fields")).to_be_hidden()
        expect(page.locator('select[name="plan"]')).to_be_disabled()
        page.get_by_role("button", name="+5 次", exact=True).click()
        page.get_by_role("button", name="生成激活码", exact=True).click()
        expect(page.get_by_role("heading", name="微信换绑 +5 次", exact=True)).to_be_visible()
        code = page.get_by_label("完整激活码", exact=True).input_value()
        page.get_by_role("link", name="发码记录", exact=True).click()
        page.get_by_label("查找客户或激活码", exact=True).fill(code)
        page.get_by_role("button", name="查询", exact=True).click()
        expect(page.get_by_text("共 1 条记录 · 第 1 页", exact=True)).to_be_visible()
        assert code not in page.url and page.url.endswith("/codes")
        page.get_by_role("link", name="客户授权", exact=True).click()
        expect(page.get_by_text("没有找到客户授权。未兑换的码请到“发码记录”查询。", exact=True)).to_be_visible()
        page.set_viewport_size({"width": 390, "height": 844})
        page.get_by_role("link", name="发码", exact=True).click()
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        page.get_by_label("微信换绑次数码", exact=True).check()
        expect(page.get_by_label("增加微信换绑次数", exact=True)).to_be_visible()
        assert not errors, errors
    finally:
        page.close()


def test_batch_issuance_copy_export_and_mobile_layout(browser, upload_server):
    page = browser.new_page(ignore_https_errors=True, viewport={"width": 1366, "height": 900})
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.on("console", lambda message: errors.append(message.text) if message.type == "error" else None)
    try:
        login(page, upload_server)
        page.get_by_role("link", name="激活码", exact=True).click()
        page.locator('select[name="plan"]').select_option("year")
        page.get_by_role("button", name="10 个", exact=True).click()
        expect(page.get_by_role("button", name="批量生成 10 个激活码", exact=True)).to_be_visible()
        page.get_by_text("高级设置", exact=True).click()
        page.get_by_role("button", name="365 天", exact=True).click()
        expect(page.locator('input[name="valid_days"]')).to_have_value("365")
        page.get_by_label("客户备注（选填）", exact=True).fill("链动小铺-年卡批次1")
        page.get_by_role("button", name="批量生成 10 个激活码", exact=True).click()
        expect(page.get_by_role("heading", name="批量激活码 · 年卡（共 10 个）", exact=True)).to_be_visible()
        textarea = page.locator("#batch-codes")
        lines = textarea.input_value().splitlines()
        assert len(lines) == 10 and len(set(lines)) == 10
        page.evaluate("Object.defineProperty(navigator, 'clipboard', {value: {writeText: async () => {throw Error('denied');}}})")
        page.get_by_role("button", name="复制全部激活码", exact=True).click()
        expect(page.locator("#copy-status")).to_have_text("已选中全部激活码，请按 Ctrl+C 复制")
        export_href = page.locator("#download-batch-txt").get_attribute("href")
        assert export_href and export_href.endswith("/export")
        export_resp = page.context.request.get(urljoin(upload_server.url, export_href))
        assert export_resp.status == 200 and export_resp.text().splitlines() == lines
        page.set_viewport_size({"width": 390, "height": 844})
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        assert not errors, errors
    finally:
        page.close()
