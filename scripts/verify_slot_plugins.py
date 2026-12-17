"""Check imports and page registrations in a disposable data root. No bot startup."""
from __future__ import annotations

import asyncio
import importlib
import json
import os
from pathlib import Path
import sys
from types import SimpleNamespace


PAGE_PLUGINS = {
    "jiang_bili": "BiliSubscriptions",
    "jiang_knowledge_base": "LocalKnowledge",
    "jiang_instant_memo": "InstantMemo",
}


def _offline(event, args):
    # On Windows asyncio uses loopback socket pairs for its own event loops.
    if event in {"socket.connect", "socket.bind"} and args[1][0] in ("127.0.0.1", "::1"):
        return
    if event in {"socket.connect", "socket.bind", "os.system", "subprocess.Popen"}:
        raise RuntimeError(f"Unexpected activity during isolated plugin check: {event}")


async def verify_knowledge_index(root: Path) -> bool:
    """Exercise the packaged SQLite and FAISS backends without a remote model."""
    from data.plugins.jiang_knowledge_base import native
    from data.plugins.jiang_knowledge_base.catalog import Library

    class LocalEmbedding:
        provider_config = {"id": "offline-check", "model": "offline"}

        def get_dim(self):
            return 2

        async def get_embedding(self, text):
            return [1.0, 0.0] if "列车" in text else [0.0, 1.0]

        async def get_embeddings_batch(self, texts, **kwargs):
            return [await self.get_embedding(text) for text in texts]

    model = LocalEmbedding()

    async def provider(name):
        return model if name == "offline-check" else None

    async def check():
        pass

    context = SimpleNamespace(
        provider_manager=SimpleNamespace(get_provider_by_id=provider),
        get_all_embedding_providers=lambda: [model],
    )
    # Match the account partition length and force Windows Unicode file I/O.
    path = root / "data/plugin_data/jiang_knowledge_base/accounts" / ("a" * 64) / "中文 空格"
    catalog = Library(path)
    row = catalog.create("检查", "offline-check", native.signature(context, "offline-check"))
    docs = [{"id": "d1", "name": "时刻表", "chunks": ["列车每天九点出发。", "公交车下午两点到达。"]}]
    await native.build(context, catalog, row, docs, "offline-check", lambda _: None, check)
    # A new catalog and a new engine instance must open the persisted files.
    hits = await native.search(context, Library(path), [row["id"]], "列车几点出发", 1)
    if not hits or hits[0]["kb_id"] != row["id"] or "九点" not in hits[0]["content"]:
        raise RuntimeError("Offline knowledge index readback failed")
    return True


async def verify(slot: Path, root: Path) -> dict:
    engine = slot / "app/engine/python"
    plugins = slot / "app/astrbot/data/plugins"
    legacy = root / "data/plugins/astrbot_plugin_parser"
    legacy.mkdir(parents=True)
    (legacy / "main.py").write_text("raise ImportError('stale parser')\n", encoding="utf-8")
    os.chdir(root)
    os.environ.update(
        ASTRBOT_ROOT=str(root), ASTRBOT_PLUGIN_PATH=str(plugins), ASTRBOT_CLI="1",
        WECHATREBOT_INSTALL_ROOT=str(root.parents[1]), WECHATREBOT_VERSION_ROOT=str(slot),
    )
    sys.addaudithook(_offline)
    sys.path[:0] = [str(root), str(engine)]
    from astrbot.core.star.star_manager import PluginManager
    from astrbot.dashboard.services.plugin_page_service import PluginPageService

    routes = set()
    context = SimpleNamespace(register_web_api=lambda route, *_: routes.add(route))
    manager = PluginManager(context, {})
    pages = PluginPageService(manager)
    checked = []
    for name in (*PAGE_PLUGINS, "astrbot_plugin_parser", "astrbot_plugin_twitter"):
        module = importlib.import_module(f"data.plugins.{name}.main")
        if Path(module.__file__).resolve() != plugins / name / "main.py":
            raise RuntimeError(f"Unexpected plugin source for {name}")
        checked.append(name)
        if name not in PAGE_PLUGINS:
            continue
        meta = manager._load_plugin_metadata(str(plugins / name))
        if meta is None or meta.name != name:
            raise RuntimeError(f"Missing plugin metadata for {name}")
        meta.root_dir_name = name
        page = await pages.resolve_plugin_page_file(meta, "manage", "")
        if page != plugins / name / "pages/manage/index.html" or not page.stat().st_size:
            raise RuntimeError(f"Missing management page for {name}")
        instance = getattr(module, PAGE_PLUGINS[name])(context)
        try:
            if not {f"/{name}/overview", f"/{name}/manage"} <= routes:
                raise RuntimeError(f"Missing management API for {name}")
        finally:
            await instance.terminate()
    return {
        "plugins": checked, "pages": list(PAGE_PLUGINS), "routes": sorted(routes),
        "knowledge_index_readback": await verify_knowledge_index(root),
    }


if __name__ == "__main__":
    slot, root, output = (Path(value).resolve() for value in sys.argv[1:])
    result = asyncio.run(verify(slot, root))
    output.write_text(json.dumps(result, indent=2), encoding="utf-8")
