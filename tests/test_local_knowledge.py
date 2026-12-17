import asyncio
import io
from zipfile import ZipFile
from unittest.mock import AsyncMock

import pytest

from runtime.jiang_knowledge_base.documents import split, csv_text, inspect_file
from runtime.jiang_knowledge_base.catalog import Library
from runtime.jiang_shared.service import Modes, grounded, service_question
from wechatrebot_manager.plugin_center_web import _extension_body_limit


def test_upload_only_raises_knowledge_limit():
    ct = "multipart/form-data; boundary=x"
    base = "/api/plug/jiang_knowledge_base/upload"
    assert 32 * 1024**2 < _extension_body_limit(base, ct) <= 33 * 1024**2
    assert _extension_body_limit(base, "application/json") == 4 * 1024**2
    assert _extension_body_limit(base + "/other", ct) == 12 * 1024**2
    assert _extension_body_limit("/api/plug/other/upload", ct) == 12 * 1024**2


@pytest.mark.parametrize("encoding", ["utf-8-sig", "gb18030", "utf-16"])
def test_header_and_csv_encoding(encoding):
    text = csv_text('产品,报价,说明\n小号,12,"蓝色,白色"\n'.encode(encoding))
    assert "产品" in text and "12" in text and "蓝色,白色" in text
    assert split(text)
    assert all(len(part) <= 512 for part in split("长文。" * 4000))


@pytest.mark.parametrize("bad", ["../a.pdf","..\\a.txt","bad.exe","a.xlsx","file.pdf"])
def test_bad_files(bad):
    with pytest.raises(ValueError):
        inspect_file(bad, b"not an office file")


def test_bounded_file():
    inspect_file("data.md", b"a" * (32*1024*1024))
    with pytest.raises(ValueError):
        inspect_file("data.md", b"a" * (32*1024*1024 + 1))


def test_kb_switch_is_atomic_and_does_not_escape_account(tmp_path):
    store = Library(tmp_path / "A")
    row = store.create("产品", "model", "sig")
    other = Library(tmp_path / "B")
    key = row["id"]
    with pytest.raises(ValueError):
        other.get(key)
    drafts = [{"id":"doc", "name":"价格表", "chunks":["10元"]}]
    store.publish(key, "", "a"*32, drafts, "model","sig")
    with pytest.raises(ValueError):
        store.publish(key,"","b"*32, drafts, "model","sig")
    assert store.get(key)["generation"] == "a"*32
    assert store.documents(key) == drafts
    store.rename(key,"报价")
    assert store.get(key)["name"] == "报价"
    store.delete(key)
    with pytest.raises(ValueError):
        store.get(key)


def test_service_scope_cannot_match_suffix_or_wrong_account(tmp_path):
    a = Modes(tmp_path / "A")
    b = Modes(tmp_path / "B")
    chat = "wechat:GroupMessage:abc@chatroom"
    config = {"mode":"service", "libraries":["lib"], "fallback":"查不到", "limit":3}
    a.save("template", config, {"lib"})
    a.bind(chat, "template")
    assert a.resolve(chat)["fallback"] == "查不到"
    assert a.resolve("other:GroupMessage:abc@chatroom")["mode"] == "chat"
    assert b.resolve(chat)["mode"] == "chat"
    with pytest.raises(ValueError):
        a.bind("abc@chatroom", "template")
    with pytest.raises(ValueError):
        b.save("", config, set())
    a.save("", config, {"lib"})
    a.save("chat", {"mode":"chat"}, set())
    a.bind(chat,"chat")
    assert a.resolve(chat)["mode"] == "chat"
    assert a.resolve("wechat:FriendMessage:wxid_friend")["mode"] == "service"


def test_strict_faq_and_price_fallback():
    opts = {"fallback":"未找到", "strict": True}
    query = "套餐价格是多少"
    model = AsyncMock(return_value="套餐价格是 999 元")
    answer = lambda rows: asyncio.run(grounded(query, rows, opts, model))
    assert answer([]) == "未找到"
    assert answer([{"content":"周日休息"}]) == "未找到"
    hit = {"content":"问：套餐价格是多少\n答：套餐价格是 20 元", "doc_name":"常见问答"}
    assert "20 元" in answer([hit])
    assert answer([hit, {**hit, "content":hit["content"].replace("20","30")}]) == "未找到"
    assert service_question("什么时候能发货？", True, False)
    assert not service_question("晚安", True, False)
    assert service_question("你好", True, True)
    assert service_question("你好", False, False)


def test_model_cannot_introduce_unverified_claims():
    result = asyncio.run(grounded("怎么维修", [{"content":"维修请联系客服"}],
                                  {"fallback":"未找到","strict": True},
                                  AsyncMock(return_value="承诺退款 999 元")))
    assert "999" not in result


@pytest.mark.parametrize("question,facts", [
    ("月度套餐价格是多少", ["问：年度套餐价格是多少\n答：300 元"]),
    ("蓝色款多少钱", ["红色款价格是 25 元"]),
    ("套餐价格是多少", ["问：套餐价格是多少\n答：套餐价格是 20 元", "套餐价格是 30 元。"]),
    ("A10售价", ["问：A100售价\n答：900 元"]),
    ("保修多久", ["保修时请提供凭证。"]),
    ("支持退货吗", ["支持退货。", "不支持退货。"]),
])
def test_service_never_returns_a_different_products_terms(question, facts):
    model = AsyncMock(return_value=facts[0])
    answer = asyncio.run(grounded(question, [{"content": f} for f in facts],
                                  {"fallback":"请核实"}, model))
    assert answer == "请核实"


def test_removed_core_template_no_longer_selects_private_library(tmp_path, monkeypatch):
    import json
    import sys
    from types import SimpleNamespace
    from runtime.jiang_shared.service import account_mode
    from runtime.jiang_shared.account import Identity
    monkeypatch.setitem(sys.modules, "astrbot.core.utils.astrbot_path",
                        SimpleNamespace(get_astrbot_plugin_data_path=lambda: str(tmp_path)))
    user = Identity("account", "wechat", "login")
    store = Modes(user.folder(tmp_path / "jiang_knowledge_base"))
    origin = user.origin("buyer")
    store.save("", {"mode": "chat"}, set())
    store.save("template", {"mode":"service", "libraries":["123"]}, {"123"})
    store.bind(origin, "template")
    path = tmp_path / "astrbot_plugin_angel_heart/chat_profiles.json"
    path.parent.mkdir()
    path.write_text(json.dumps({"templates":[{"id":"template"}]}))
    assert account_mode("account", origin)["mode"] == "service"
    path.write_text(json.dumps({"templates":[]}))
    assert account_mode("account", origin)["mode"] == "chat"
    path.write_text("broken")
    with pytest.raises(ValueError):
        account_mode("account", origin)


@pytest.mark.parametrize("bad", ["..", "z"*32, "a"*31, "x/../../etc", "a"*32 + "/.."])
def test_index_rejects_invalid_path_identifiers(tmp_path, bad):
    catalog = Library(tmp_path)
    for key, generation in [(bad, "a"*32), ("a"*32, bad)]:
        with pytest.raises(ValueError):
            catalog.folder(key, generation, new=True)


def test_index_paths_are_compact_unique_and_keep_existing_layout(tmp_path):
    catalog = Library(tmp_path / "微信 账号")
    key, gen = "a"*32, "1"*32
    old = catalog.root / "libraries" / key / gen
    old.mkdir(parents=True)
    assert catalog.folder(key, gen) == old
    current = catalog.folder(key, "2"*32, new=True)
    assert current.parent == catalog.root
    assert len(current.name) <= 36
    assert current != catalog.folder("b"*32, "2"*32, new=True)
    assert current != catalog.folder(key, "3"*32, new=True)
    current.mkdir()
    assert Library(catalog.root).folder(key, "2"*32) == current
    assert catalog.folder(key, gen) == old


def test_rebuild_does_not_discard_existing_generation_on_failure(tmp_path):
    import asyncio
    from types import SimpleNamespace
    from runtime.jiang_knowledge_base import native

    catalog = Library(tmp_path)
    model = SimpleNamespace(provider_config={"id": "fixture"}, get_dim=lambda: 2)
    context = SimpleNamespace(get_all_embedding_providers=lambda: [model])
    sig = native.signature(context, "fixture")
    key = catalog.create("资料", "fixture", sig)["id"]
    gen = "1"*32
    old = catalog.root / "libraries" / key / gen
    old.mkdir(parents=True)
    (old / "marker").write_text("intact", encoding="utf8")
    docs = [{"id":"doc", "name":"FAQ", "chunks":["原有资料"]}]
    catalog.publish(key, "", gen, docs, "fixture", sig)
    row = catalog.get(key)

    async def refuse():
        raise PermissionError("login expired")

    async def allow():
        pass

    with pytest.raises(PermissionError):
        asyncio.run(native.build(context, catalog, row, [], "fixture", lambda _: None, refuse))
    assert catalog.get(key) == row and catalog.documents(key) == docs
    assert (old / "marker").read_text("utf8") == "intact"
    assert not list(catalog.root.glob("i-*"))
    asyncio.run(native.build(context, catalog, row, [], "fixture", lambda _: None, allow))
    latest = catalog.get(key)
    assert latest["id"] == key and latest["generation"] != gen
    assert len(latest["generation"]) == 32
    assert catalog.folder(key, latest["generation"]).is_dir()
    assert not old.exists()
