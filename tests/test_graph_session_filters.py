"""Run the shipped session directory and scoped queries with SQLite and a fake WeChat."""
import asyncio
from contextlib import asynccontextmanager, closing
import json
import sqlite3
import sys
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import pytest

from runtime.jiang_shared import account
from test_hot_config_runtime import _runtime_function
from test_livingmemory_patch import patched_plugin  # noqa: F401


GROUP = "wechat:GroupMessage:1@chatroom"
PRIVATE = "wechat:FriendMessage:u"


class Cursor:
    def __init__(self, cursor):
        self.cursor = cursor

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        self.cursor.close()

    def __await__(self):
        return self.__aenter__().__await__()

    async def __aiter__(self):
        for row in self.cursor:
            yield row

    async def fetchone(self):
        return self.cursor.fetchone()

    async def fetchall(self):
        return self.cursor.fetchall()


@pytest.fixture
def connection():
    with closing(sqlite3.connect(":memory:")) as db:
        db.row_factory = sqlite3.Row
        db.executescript("""
            CREATE TABLE sessions(session_id, message_count, last_active_at);
            CREATE TABLE documents(id, metadata);
            CREATE TABLE graph_nodes(id, node_key, node_type, node_value, canonical_value, metadata);
            CREATE TABLE graph_edges(id, source_memory_id);
            CREATE TABLE graph_entries(id, session_id, source_memory_id);
            CREATE TABLE graph_entry_nodes(node_id, entry_id);
            INSERT INTO graph_entries VALUES (1,'a',1),(2,'a',1),(3,'b',2);
            INSERT INTO graph_nodes VALUES (1,'1','topic','出行','出行','{}'),(2,'2','topic','出行周末','出行周末','{}');
            INSERT INTO graph_entry_nodes VALUES (1,1),(1,2),(2,3);
            INSERT INTO graph_edges VALUES (1,1),(2,2),(3,2);
        """)
        db.executemany("INSERT INTO sessions VALUES (?, 1, 1)", [(GROUP,), (PRIVATE,)])
        db.executemany("INSERT INTO documents VALUES (?, ?)",
                       [(i, json.dumps({"session_id": "a" if i < 20 else "b"})) for i in range(21)])
        yield NS(execute=lambda *args: Cursor(db.execute(*args)))


def test_contact_names_only_for_requested_type_and_login(monkeypatch, patched_plugin, connection):
    code = (patched_plugin / "core/page_api_modules/graph_sessions.py").read_text("utf-8")
    monkeypatch.setitem(sys.modules, "astrbot.core.jiang", NS(account=account))
    sessions = _runtime_function(code, "graph_sessions", {"logger": Mock()})
    login = {"user_id": "test", "account_session": "login"}
    bot = NS(get_login_info=AsyncMock(return_value=login),
             get_group_list=AsyncMock(return_value=[{"group_id": "1@chatroom", "group_name": "春游群"},
                                                    {"group_id": "u", "group_name": "错误类型"}]),
             get_friend_list=AsyncMock(return_value=[{"user_id": "u", "nickname": "小林", "remark": "林老师"}]))
    platform = NS(bot=bot, meta=lambda: NS(id="wechat", name="aiocqhttp"))
    context = NS(get_platform=lambda _: platform, get_platform_inst=lambda _: platform)
    conv = NS(store=NS(connection=connection))
    groups = asyncio.run(sessions(context, conv, "group"))
    assert groups["available"] and groups["items"] == [{"id": GROUP, "name": "春游群", "nickname": ""}]
    bot.get_friend_list.assert_not_awaited()
    users = asyncio.run(sessions(context, conv, "private"))
    assert users["items"] == [{"id": PRIVATE, "name": "林老师", "nickname": "小林"}]
    bot.get_login_info.side_effect = [login, {**login, "account_session": "new"}]
    assert asyncio.run(sessions(context, conv, "private")) == {
        "available": False, "items": [{"name": "u", "id": PRIVATE}]
    }
    with pytest.raises(ValueError):
        asyncio.run(sessions(context, conv, "invalid"))


def test_graph_counts_ignore_overview_limits_and_only_include_this_session(patched_plugin, connection):
    read = (patched_plugin / "storage/graph_store_read.py").read_text("utf-8")
    handler = (patched_plugin / "core/page_api_modules/graph_handler.py").read_text("utf-8")

    @asynccontextmanager
    async def connect():
        yield connection

    store = NS(_connect=connect, _NODE_TOKEN_QUERY_BATCH_SIZE=200, _from_json=json.loads)
    count = _runtime_function(read, "get_memory_entry_stats", {})
    store.get_memory_entry_stats = lambda sid: count(store, sid)
    stats = _runtime_function(handler, "_graph_stats", {})
    engine = NS(db_connection=connection)
    assert asyncio.run(stats(engine, store, "a")) == {
        "graph_nodes": 1, "graph_edges": 1, "graph_entries": 2, "session_memories": 20,
    }
    assert asyncio.run(stats(engine, store, "b")) == {
        "graph_nodes": 1, "graph_edges": 2, "graph_entries": 1, "session_memories": 1,
    }
    assert not any(asyncio.run(stats(engine, store, "unknown")).values())
    assert asyncio.run(stats(engine, store, None)) == {"graph_nodes": 2, "graph_edges": 3, "graph_entries": 3}
    search = _runtime_function(read, "search_nodes_by_tokens", {"aiosqlite": sqlite3})
    hits = asyncio.run(search(store, ["出行"], limit=1, session_id="b"))
    assert [hit["id"] for hit in hits] == [2]


def test_focus_ignores_memory_outside_selected_session(patched_plugin):
    handler = (patched_plugin / "core/page_api_modules/graph_handler.py").read_text("utf-8")
    graph = NS(get_subgraph_for_memories=AsyncMock(return_value={}))
    request = NS(get_json=AsyncMock(return_value={"session_id": GROUP, "memory_id": 22}))
    query = _runtime_function(handler, "query_graph", {"request": request, "logger": Mock()})
    engine = NS(get_memory=AsyncMock(return_value={"metadata": {"session_id": PRIVATE}}))
    instance = NS(_graph_stats=AsyncMock(return_value={}), utils=NS(
        get_graph_store=lambda _: graph, optional_text=lambda v: v, normalize_metadata=lambda m: m,
        error=lambda m: {"status": "error", "message": m}, ok=lambda data: data,
        build_graph_view_payload=lambda *args, **kw: kw,
    ))
    refused = asyncio.run(query(instance, engine))
    assert refused["status"] == "error" and "当前会话" in refused["message"]
    graph.get_subgraph_for_memories.assert_not_awaited()
    engine.get_memory.return_value = {"metadata": {"session_id": GROUP}}
    assert asyncio.run(query(instance, engine))["mode"] == "memory_focus"
    graph.get_subgraph_for_memories.assert_awaited_once()
