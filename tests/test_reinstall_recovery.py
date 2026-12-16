"""Reinstallation and account switching across independent chat journals."""
import json
from contextlib import closing
import sqlite3
from types import SimpleNamespace

import pytest

from wechatrebot_manager.chat_api import ChatApiMixin
from wechatrebot_manager.chat_history import ChatHistoryService


def write_rows(path, account, prefix, count, *, key=None):
    path.parent.mkdir(exist_ok=True, parents=True)
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("""CREATE TABLE IF NOT EXISTS messages (
            id INTEGER PRIMARY KEY AUTOINCREMENT, account_id TEXT,session_id TEXT,role TEXT,
            content TEXT,sender_id TEXT,sender_name TEXT,group_id TEXT,timestamp REAL,
            metadata TEXT,dedup_key TEXT)""")
        if key:
            db.execute("CREATE TABLE IF NOT EXISTS wrb_history_source(singleton INTEGER PRIMARY KEY, identity TEXT)")
            db.execute("INSERT OR IGNORE INTO wrb_history_source VALUES(1,?)", (key,))
        for i in range(count):
            db.execute("INSERT INTO messages VALUES(NULL,?,'client','user',?,'client','alias','',?,'{}',?)",
                       (account, f"{prefix}-{i}", 100 + i, f"in:{account}:{prefix}{i}"))


def service(root):
    return ChatHistoryService(root / "bot", local_app_data=root / "local")


@pytest.mark.parametrize("count", [1, 5, 40])
@pytest.mark.parametrize("with_identity", [True, False])
def test_reinstall_and_return(tmp_path, count, with_identity):
    s = service(tmp_path)
    p = s.bridge_source
    write_rows(p, "wxid_a", "old", 4, key="1"*32 if with_identity else None)
    assert s.sync(strict=True) == 4
    p.rename(p.with_suffix(".old"))
    write_rows(p, "wxid_a", "new", count, key="2"*32 if with_identity else None)
    s = service(tmp_path)
    assert s.sync(strict=True) == count
    assert len(s.messages("client", account_id="wxid_a")) == 4 + count
    assert not s.messages("client", account_id="wxid_b")
    write_rows(p, "wxid_b", "other", 2)
    assert len(s.messages("client", account_id="wxid_b")) == 2
    assert s.delete_conversation("client", account_id="wxid_b") == 2
    assert service(tmp_path).sync(strict=True) == 0
    assert len(s.messages("client", account_id="wxid_a")) == 4 + count


def test_replayed_events_do_not_resurrect_deletions(tmp_path):
    s = service(tmp_path)
    write_rows(s.bridge_source, "wxid_a", "same", 3, key="3"*32)
    s.sync(strict=True)
    assert s.delete_conversation("client", account_id="wxid_a") == 3
    s.bridge_source.unlink()
    write_rows(s.bridge_source, "wxid_a", "same", 4, key="4"*32)
    assert [r["content"] for r in s.messages("client", account_id="wxid_a")] == ["same-3"]


def test_path_cursor_migration_identifies_only_matching_rows(tmp_path):
    s = service(tmp_path)
    p = s.bridge_source
    write_rows(p, "", "unowned", 2)
    s.sync(strict=True)
    with s._connect() as db:
        path_key = str(p.resolve()).casefold()
        db.execute("UPDATE messages SET source_key=?", (path_key,))
        db.execute("UPDATE import_sources SET source_key=?,account_backfill_complete=0", (path_key,))
    p.unlink()
    write_rows(p, "wxid_b", "unrelated", 2, key="5"*32)
    s = service(tmp_path)
    assert {r['content'] for r in s.messages("client", account_id="wxid_b")} == {"unrelated-0", "unrelated-1"}
    assert len(s.messages("client", include_unassigned=True)) == 2


def test_stale_original_image_id_is_not_reused(tmp_path,monkeypatch):
    s = service(tmp_path)
    write_rows(s.bridge_source,"wxid_a","photo",1,key="6"*32)
    monkeypatch.setattr("wechatrebot_manager.chat_history._media_previews", lambda raw: ["tiny"])
    mid = s.messages("client",account_id="wxid_a")[0]["id"]
    assert s.image_source_id("client",mid,0,account_id="wxid_a") == 1
    s.bridge_source.unlink()
    write_rows(s.bridge_source,"wxid_a","new",1,key="7"*32)
    with pytest.raises(ValueError):
        s.image_source_id("client",mid,0,account_id="wxid_a")


def test_history_rejects_original_login_after_round_trip_switch():
    identity = SimpleNamespace(wechat_identity="wxid_a", wechat_logged_in=True,
                               account_status_available=True, account_session="1")
    api = ChatApiMixin()
    api._lifecycle = SimpleNamespace(fresh_runtime_snapshot=lambda: identity)
    api._license_client = lambda: SimpleNamespace(snapshot=lambda a: {"authorized":True,"account":a})
    original = api._history_data_identity()
    identity.account_session = "3"
    with pytest.raises(ValueError):
        api._require_history_account(original)


def test_same_journal_restored_and_then_diverged(tmp_path):
    s = service(tmp_path)
    write_rows(s.bridge_source,"wxid_a","base",2,key="e"*32)
    saved = s.bridge_source.read_bytes()
    write_rows(s.bridge_source,"wxid_a","older",2)
    assert s.sync(strict=True) == 4
    s.bridge_source.write_bytes(saved)
    write_rows(s.bridge_source,"wxid_a","replacement",3)
    assert s.sync(strict=True) == 3
    assert len(s.messages("client",account_id="wxid_a")) == 7
    assert not s.sync(strict=True)


def test_backfill_and_original_image_verify_each_row_even_if_last_three_match(tmp_path, monkeypatch):
    s = service(tmp_path)
    p = s.bridge_source
    write_rows(p, "", "unowned", 5, key="8"*32)
    monkeypatch.setattr("wechatrebot_manager.chat_history._media_previews", lambda raw: ["tiny"])
    s.sync(strict=True)
    with s._connect() as db:
        db.execute("UPDATE import_sources SET account_backfill_complete=0, account_backfill_cursor=0")
    with closing(sqlite3.connect(p)) as db, db:
        db.execute("UPDATE messages SET account_id='wxid_a'")
        db.execute("UPDATE messages SET content='unrelated' WHERE id=1")
    rows = s.messages("client", account_id="wxid_a")
    assert {r["content"] for r in rows} == {f"unowned-{i}" for i in range(1, 5)}
    visible = next(row for row in rows if row["content"] == "unowned-1")
    assert s.image_source_id("client", visible["id"], 0, account_id="wxid_a") == 2
    with closing(sqlite3.connect(p)) as db, db:
        db.execute("UPDATE messages SET content='replaced' WHERE id=2")
    with pytest.raises(ValueError):
        s.image_source_id("client", visible["id"], 0, account_id="wxid_a")


def test_old_unverified_path_is_not_migrated_by_matching_tail_only(tmp_path):
    s = service(tmp_path)
    p = s.bridge_source
    write_rows(p, "", "legacy", 6)
    s.sync(strict=True)
    with s._connect() as db:
        previous = str(p.resolve()).casefold()
        db.execute("UPDATE messages SET source_key=?", (previous,))
        db.execute("UPDATE import_sources SET source_key=?,account_backfill_complete=0", (previous,))
    p.rename(p.with_suffix(".saved"))
    write_rows(p, "wxid_b", "legacy", 6, key="9"*32)
    with closing(sqlite3.connect(p)) as db, db:
        db.execute("UPDATE messages SET content='new account message' WHERE id=1")
    results = {row["content"] for row in s.messages("client", account_id="wxid_b")}
    assert "legacy-0" not in results
    assert "new account message" in results
    with s._connect() as db:
        assert db.execute("SELECT count(*) FROM messages WHERE account_id=''").fetchone()[0] == 6
