"""Per-account document catalog. Publish the index and its sources in one transaction."""
from contextlib import contextmanager, closing
import hashlib
import json
import re
import sqlite3
import uuid


def label(name):
    name = str(name or "").strip()
    if not 1 <= len(name) <= 100:
        raise ValueError("名称需为 1 至 100 个字符。")
    return name


class Library:
    def __init__(self, root):
        self.root = root
        root.mkdir(parents=True, exist_ok=True)
        with self.db() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS libraries(id TEXT PRIMARY KEY, name TEXT UNIQUE,
                    provider TEXT, signature TEXT, generation TEXT DEFAULT '', count INTEGER DEFAULT 0);
                CREATE TABLE IF NOT EXISTS sources(library TEXT, id TEXT, data TEXT,
                    PRIMARY KEY(library,id), FOREIGN KEY(library) REFERENCES libraries(id) ON DELETE CASCADE);
            """)

    @contextmanager
    def db(self):
        with closing(sqlite3.connect(self.root / "catalog.db", timeout=2)) as db, db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys=ON")
            yield db

    def folder(self, key, gen, *, new=False):
        if not all(re.fullmatch("[a-f0-9]{32}", part) for part in (key, gen)):
            raise ValueError("无效的资料编号。")
        # Keep full account and logical IDs, including the old generation format.
        # Only the physical directory needs a short, collision-resistant name.
        name = hashlib.blake2s((key + gen).encode("ascii"), digest_size=16).hexdigest()
        compact = self.root / ("i-" + name)
        if new or compact.is_dir():
            return compact
        # Open an existing pre-1.0.42 index in place until a rebuild succeeds.
        return self.root / "libraries" / key / gen

    def create(self, name, provider, signature):
        key = uuid.uuid4().hex
        with self.db() as db:
            db.execute("INSERT INTO libraries(id,name,provider,signature) VALUES(?,?,?,?)",
                       (key, label(name), provider, signature))
        return self.get(key)

    def get(self, key):
        with self.db() as db:
            row = db.execute("SELECT * FROM libraries WHERE id=?", (key,)).fetchone()
            if not row:
                raise ValueError("该知识库已删除或不属于当前微信。")
            return dict(row)

    def all(self):
        with self.db() as db:
            return [dict(row) for row in db.execute("SELECT * FROM libraries ORDER BY rowid")]

    def documents(self, key):
        self.get(key)
        with self.db() as db:
            return [json.loads(r[0]) for r in db.execute("SELECT data FROM sources WHERE library=? ORDER BY rowid", (key,))]

    def publish(self, key, previous, gen, docs, provider, signature):
        self.folder(key, gen)
        with self.db() as db:
            if db.execute("""UPDATE libraries SET generation=?,provider=?,signature=?,count=?
                    WHERE id=? AND generation=?""",
                          (gen, provider, signature, len(docs), key, previous)).rowcount != 1:
                raise ValueError("资料已更新，请重新读取。")
            db.execute("DELETE FROM sources WHERE library=?", (key,))
            db.executemany("INSERT INTO sources VALUES(?,?,?)", (
                (key, doc["id"], json.dumps(doc, ensure_ascii=False)) for doc in docs))

    def rename(self, key, name):
        with self.db() as db:
            db.execute("UPDATE libraries SET name=? WHERE id=?", (label(name), key))

    def delete(self, key):
        with self.db() as db:
            db.execute("DELETE FROM libraries WHERE id=?", (key,))
