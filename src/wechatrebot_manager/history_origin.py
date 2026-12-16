"""Map a physical message journal to a durable namespace, including pre-ID stores."""
from __future__ import annotations

import hashlib
from pathlib import Path
import re
import sqlite3
import uuid


def _file_identity(path: Path) -> str:
    # A rename preserves the identity, replacing an installation does not.
    info = path.stat()
    identity = (info.st_dev, info.st_ino, getattr(info, "st_birthtime_ns", 0))
    return "file:" + hashlib.sha256(repr(identity).encode()).hexdigest()


def key_for(source: sqlite3.Connection, path: Path) -> str:
    if source.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='wrb_history_source'").fetchone():
        marker = source.execute("SELECT identity FROM wrb_history_source WHERE singleton=1").fetchone()
        if not marker or not re.fullmatch("[a-f0-9]{32}", str(marker[0])):
            raise sqlite3.DatabaseError("无效的消息库标识。")
        return "journal:" + marker[0]
    return _file_identity(path)


def same_event(previous, current) -> bool:
    if not current:
        return False
    return (all(previous[k] == current[k] for k in ("session_id", "role", "sender_id", "content", "timestamp"))
            and (not previous["account_id"] or previous["account_id"] == current["account_id"]))


def recover_origin(target, source, path, key, account_expr):
    """Adopt a legacy cursor only with evidence, inside the import transaction."""
    if target.execute("SELECT 1 FROM import_sources WHERE source_key=?", (key,)).fetchone():
        return
    for previous in dict.fromkeys((_file_identity(path), str(path.resolve()).casefold())):
        if key == previous:
            continue
        cursor = target.execute("SELECT last_message_id,updated_at FROM import_sources WHERE source_key=?",
                                (previous,)).fetchone()
        if not cursor:
            continue
        anchors = target.execute(
            "SELECT source_message_id,session_id,role,sender_id,content,timestamp,account_id FROM messages "
            "WHERE source_key=? ORDER BY source_message_id DESC LIMIT 3", (previous,),
        ).fetchall()
        if not anchors:
            # No retained sample after a manual deletion. Reuse the old path cursor only
            # if this is the same file, or its creation predates the previous import.
            if previous != _file_identity(path):
                from datetime import datetime
                born = getattr(path.stat(), "st_birthtime", None)
                if not born or born > datetime.fromisoformat(cursor["updated_at"]).timestamp():
                    continue
        elif not all(same_event(row, source.execute(
                f"SELECT session_id, role, sender_id, content, timestamp, {account_expr} AS account_id "
                "FROM messages WHERE id=?", (row["source_message_id"],)
        ).fetchone()) for row in anchors):
            continue
        target.execute("UPDATE messages SET source_key=? WHERE source_key=?", (key, previous))
        target.execute("UPDATE import_sources SET source_key=? WHERE source_key=?", (key, previous))
        break


def journal_key(target, source, identity, *, reading=False):
    """A restored snapshot can reuse its UUID and numeric IDs with a different tail."""
    checkpoint = target.execute(
        "SELECT source_key, last_id, event_hash FROM history_checkpoint WHERE identity=?", (identity,),
    ).fetchone()
    if checkpoint is None:
        return identity
    observed = source.execute("SELECT dedup_key FROM messages WHERE id=?", (checkpoint[1],)).fetchone()
    if observed and hashlib.sha256(str(observed[0]).encode()).digest() == checkpoint[2]:
        return checkpoint[0]
    if reading:
        raise ValueError("消息来源已更新，请刷新聊天记录。")
    return identity + ":" + uuid.uuid4().hex


def checkpoint(target, identity, key, row):
    if row["dedup_key"]:
        target.execute("INSERT OR REPLACE INTO history_checkpoint VALUES (?,?,?,?)",
                       (identity, key, row["id"], hashlib.sha256(str(row["dedup_key"]).encode()).digest()))


def accept_event(target, item):
    # A retained event digest also protects deletions when a backup is replayed.
    if not item["account_id"] or not item["dedup_key"]:
        return True
    digest = hashlib.sha256((str(item["account_id"]) + "\0" + str(item["dedup_key"])).encode()).digest()
    return bool(target.execute("INSERT OR IGNORE INTO history_event_keys VALUES (?)", (digest,)).rowcount)
