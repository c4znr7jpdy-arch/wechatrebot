"""Run AstrBot hybrid retrieval in an isolated, immutable index generation."""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import hashlib
import json
from pathlib import Path
import shutil
import sqlite3
from contextlib import closing
import uuid


def models(context):
    result = {}
    for provider in context.get_all_embedding_providers():
        config = provider.provider_config
        identifier = str(config.get("id") or "")
        if identifier and config.get("enable", True):
            content = [identifier, config.get("model"), config.get("provider_source_id"), provider.get_dim()]
            result[identifier] = hashlib.sha256(json.dumps(content).encode()).hexdigest()
    return result


def signature(context, provider):
    if value := models(context).get(provider):
        return value
    raise ValueError("请选择已配置且可用的文本向量模型。")


@asynccontextmanager
async def isolated(context, folder, key, provider, *, create=False):
    # Override only the persistence roots. Default engine tools never see customer libraries.
    from astrbot.core.knowledge_base.kb_mgr import CHUNKER, KBHelper, KBSQLiteDatabase, KnowledgeBase, KnowledgeBaseManager

    class Manager(KnowledgeBaseManager):
        async def _init_kb_database(self):
            self.kb_db = KBSQLiteDatabase((folder / "kb.db").as_posix())
            await self.kb_db.initialize()
            await self.kb_db.migrate_to_v1()

        async def load_kbs(self):
            if create:
                record = KnowledgeBase(kb_id=key, kb_name=key, embedding_provider_id=provider)
                async with self.kb_db.get_db() as db:
                    db.add(record)
                    await db.commit()
            record = await self.kb_db.get_kb_by_id(key)
            if record is None or record.embedding_provider_id != provider:
                raise ValueError("资料与向量模型不一致。")
            helper = KBHelper(kb_db=self.kb_db, kb=record, provider_manager=self.provider_manager,
                              kb_root_dir=str(folder), chunker=CHUNKER,
                              compact_storage=folder.name.startswith("i-"))
            self.kb_insts[key] = helper
            await helper.initialize()
            self.ready = True

    mgr = Manager(context.provider_manager)
    try:
        await mgr.initialize()
        if not getattr(mgr, "ready", False):
            raise ValueError("索引不可用，请检查模型并重建。")
        yield mgr, mgr.kb_insts[key]
    finally:
        await mgr.terminate()


def digest(folder, key):
    data = folder / ("k" if folder.name.startswith("i-") else key)
    values = {}
    # PRAGMA optimize, WAL checkpoints and backup() legitimately change SQLite pages.
    # Hash stable logical records, including the integer IDs used by the FAISS index.
    for path, queries in (
        (folder / "kb.db", ("SELECT kb_id,kb_name,embedding_provider_id FROM knowledge_bases ORDER BY id",
                            "SELECT kb_id,doc_id,doc_name FROM kb_documents ORDER BY id")),
        (data / "doc.db", ("SELECT id,doc_id,text,metadata FROM documents ORDER BY id",)),
    ):
        digest = hashlib.sha256()
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
            for query in queries:
                for row in db.execute(query):
                    digest.update(json.dumps(row, ensure_ascii=False).encode())
        values[path.name] = digest.hexdigest()
    with (data / "index.faiss").open("rb") as f:
        values["index.faiss"] = hashlib.file_digest(f, "sha256").hexdigest()
    return values


def checked(folder, key):
    try:
        return json.loads((folder / "index.json").read_text("utf-8")) == digest(folder, key)
    except (OSError, ValueError, sqlite3.Error):
        return False


async def verify(helper):
    store = helper.vec_db
    index = store.embedding_storage.index
    count = await store.count_documents()
    if not count or index.ntotal != count or index.d != store.embedding_provider.get_dim():
        raise ValueError("文档与索引不一致，请重新构建。")


async def build(context, catalog, row, docs, provider, progress, check, *, publish_lock=None):
    key, previous = row["id"], row["generation"]
    sig = signature(context, provider)
    generation = uuid.uuid4().hex
    folder = catalog.folder(key, generation, new=True)
    folder.mkdir(parents=True)
    published = False
    try:
        if docs:
            async with isolated(context, folder, key, provider, create=True) as (_, helper):
                for i, doc in enumerate(docs):
                    await check()
                    progress(f"建立索引 {i+1}/{len(docs)}")
                    await helper.upload_document(file_name=doc["name"], file_content=None, file_type="txt",
                                                 pre_chunked_text=doc["chunks"], max_retries=1)
                await verify(helper)
            sums = await asyncio.to_thread(digest, folder, key)
            (folder / "index.json").write_text(json.dumps(sums), encoding="utf-8")
        # Build the new generation without blocking searches of the active one.
        # Readers release their references before the old directory is removed.
        async with publish_lock or asyncio.Lock():
            await check()
            if signature(context, provider) != sig:
                raise ValueError("处理期间模型发生变化，请重试。")
            catalog.publish(key, previous, generation, docs, provider, sig)
            published = True
    finally:
        if not published:
            await asyncio.to_thread(shutil.rmtree, folder, ignore_errors=True)
    if previous:
        await asyncio.to_thread(shutil.rmtree, catalog.folder(key, previous), ignore_errors=True)


async def search(context, catalog, keys, question, limit):
    if not keys or len(keys) > 8 or not question.strip():
        raise ValueError("请选择知识库并输入检索内容。")
    results = []
    limit = min(max(int(limit), 1), 10)
    for key in keys:
        row = catalog.get(key)
        if not row["count"] or row["signature"] != signature(context, row["provider"]):
            raise ValueError("资料为空或模型已改变，请重建索引。")
        folder = catalog.folder(key, row["generation"])
        if not await asyncio.to_thread(checked, folder, key):
            raise ValueError("文档和索引未通过一致性检查，请重建。")
        async with isolated(context, folder, key, row["provider"]) as (mgr, helper):
            await verify(helper)
            output = await mgr.retrieve(query=question[:1000], kb_names=[key], top_m_final=limit)
            for hit in (output or {}).get("results", []):
                if hit["kb_id"] == key:
                    results.append({**hit, "kb_name": row["name"], "generation": row["generation"]})
    return sorted(results, key=lambda r: float(r["score"]), reverse=True)[:limit]
