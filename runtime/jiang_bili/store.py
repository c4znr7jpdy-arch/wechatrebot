"""Independent cursor and delivery history for every (author, chat) subscription."""
from contextlib import contextmanager, closing
import re
import sqlite3
import time


def normalize_item(raw):
    item_id = str(raw.get("id_str") or "")
    if not re.fullmatch(r"[1-9]\d{0,25}", item_id):
        return None
    dynamic = raw.get("modules", {}).get("module_dynamic", {}) or {}
    major = dynamic.get("major") or {}
    kind = {"DYNAMIC_TYPE_AV": "video", "DYNAMIC_TYPE_ARTICLE": "article"}.get(raw.get("type"), "post")
    detail = major.get({"video": "archive", "article": "article"}.get(kind, "opus")) or {}
    title = str(detail.get("title") or (dynamic.get("desc") or {}).get("text") or "发布了新动态")
    bv = str(detail.get("bvid") or "")
    url = (f"https://www.bilibili.com/video/{bv}" if re.fullmatch("BV[0-9a-zA-Z]{10}", bv)
           else f"https://t.bilibili.com/{item_id}")
    return {"id": item_id, "kind": kind, "title": title[:500], "url": url}


class Feed:
    def __init__(self, folder):
        self.path = folder / "subscriptions.db"
        with self.db() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS subscriptions(
                    uid TEXT, name TEXT, avatar TEXT, target TEXT, scope TEXT, ai INTEGER,
                    cursor TEXT, paused INTEGER, PRIMARY KEY(uid,target));
                CREATE TABLE IF NOT EXISTS requesters(
                    uid TEXT, target TEXT, sender TEXT, display TEXT, source TEXT,
                    PRIMARY KEY(uid,target,sender));
                CREATE INDEX IF NOT EXISTS by_target ON subscriptions(target,uid);
                INSERT INTO requesters(uid,target,sender,display,source)
                    SELECT uid,target,'','','legacy' FROM subscriptions s
                    WHERE NOT EXISTS (SELECT 1 FROM requesters r
                                      WHERE r.uid=s.uid AND r.target=s.target);
                CREATE TABLE IF NOT EXISTS jobs(
                    uid TEXT, target TEXT, item_id TEXT, title TEXT, url TEXT,
                    state TEXT, ready INTEGER, updated INTEGER, attempts INTEGER DEFAULT 0,
                    PRIMARY KEY(uid,target,item_id));
                CREATE INDEX IF NOT EXISTS queue ON jobs(state, ready);
                CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT);
            """)

    @contextmanager
    def db(self):
        with closing(sqlite3.connect(self.path, timeout=1)) as db, db:
            db.row_factory = sqlite3.Row
            yield db

    def subscribe(self, uid, name, avatar, target, scope, ai, items, *, sender="", display="", source="panel"):
        if scope not in ("video", "article", "all"):
            raise ValueError("请选择动态范围。")
        cursor = max((int(i["id"]) for i in items), default=0)
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            created = db.execute("""INSERT OR IGNORE INTO subscriptions
                (uid,name,avatar,target,scope,ai,cursor,paused) VALUES(?,?,?,?,?,?,?,0)""",
                (uid, name, avatar, target, scope, bool(ai), str(cursor))).rowcount
            if not sender and not created:
                # Editing preferences in the panel does not turn a member's follow into a panel follow.
                db.execute("""UPDATE subscriptions SET name=?,avatar=?,scope=?,ai=?
                              WHERE uid=? AND target=?""", (name, avatar, scope, bool(ai), uid, target))
                return False
            return self._join(db, uid, target, sender, display, source)

    @staticmethod
    def _join(db, uid, target, sender, display, source):
        return bool(db.execute("INSERT OR IGNORE INTO requesters VALUES(?,?,?,?,?)",
                               (uid, target, sender, display, source)).rowcount)

    def join_existing(self, uid, target, sender, display, source):
        """Share one delivery per chat. Do not reset cursors, scope or a moderator's pause."""
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            if not db.execute("SELECT 1 FROM subscriptions WHERE uid=? AND target=?", (uid, target)).fetchone():
                return None
            return self._join(db, uid, target, sender, display, source)

    @staticmethod
    def _delete(db, uid, target):
        db.execute("DELETE FROM requesters WHERE uid=? AND target=?", (uid, target))
        db.execute("DELETE FROM subscriptions WHERE uid=? AND target=?", (uid, target))
        db.execute("UPDATE jobs SET state='canceled' WHERE uid=? AND target=? AND state='retry'",
                   (uid, target))

    def leave(self, uid, target, sender):
        """Only the last member leaving a chat-created subscription cancels its pending deliveries."""
        if not sender:
            raise ValueError("无法识别订阅人。")
        with self.db() as db:
            if not db.execute("DELETE FROM requesters WHERE uid=? AND target=? AND sender=?",
                              (uid, target, sender)).rowcount:
                return "missing"
            if db.execute("SELECT 1 FROM requesters WHERE uid=? AND target=?", (uid, target)).fetchone():
                return "shared"
            self._delete(db, uid, target)
            return "removed"

    def change(self, uid, target, action):
        with self.db() as db:
            if action == "delete":
                self._delete(db, uid, target)
            elif action in ("pause", "resume"):
                db.execute("UPDATE subscriptions SET paused=? WHERE uid=? AND target=?",
                           (action == "pause", uid, target))
            else:
                raise ValueError("操作无效。")

    def ingest(self, uid, items):
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            for sub in db.execute("SELECT * FROM subscriptions WHERE uid=? AND NOT paused", (uid,)).fetchall():
                cursor = int(sub["cursor"])
                for item in sorted(items, key=lambda i: int(i["id"])):
                    if int(item["id"]) <= cursor:
                        continue
                    cursor = int(item["id"])
                    if not (item["kind"] == "video" or sub["scope"] == "all"
                            or sub["scope"] == item["kind"] == "article"):
                        continue
                    db.execute("""INSERT OR IGNORE INTO jobs(uid,target,item_id,title,url,state,ready,updated)
                       VALUES(?,?,?,?,?,'retry',0,?)""",
                               (uid, sub["target"], item["id"], item["title"], item["url"], int(time.time())))
                db.execute("UPDATE subscriptions SET cursor=? WHERE uid=? AND target=?",
                           (str(cursor), uid, sub["target"]))

    def pending(self):
        with self.db() as db:
            return [dict(r) for r in db.execute("""SELECT j.*,s.name,s.ai FROM jobs j
              JOIN subscriptions s USING(uid,target) WHERE NOT s.paused AND j.state='retry'
              AND j.ready<=? ORDER BY j.ready, length(item_id), item_id LIMIT 100""", (int(time.time()),))]

    @staticmethod
    def key(job):
        return job["uid"], job["target"], job["item_id"]

    def active(self, job):
        with self.db() as db:
            return bool(db.execute("""SELECT 1 FROM jobs JOIN subscriptions USING(uid,target)
              WHERE uid=? AND target=? AND item_id=? AND NOT paused AND state='unknown'""", self.key(job)).fetchone())

    def claim(self, job):
        with self.db() as db:
            return db.execute("""UPDATE jobs SET state='unknown', attempts=attempts+1,
              updated=unixepoch() WHERE uid=? AND target=? AND item_id=? AND state='retry'
              AND ready<=unixepoch() AND EXISTS(SELECT 1 FROM subscriptions s
                WHERE s.uid=jobs.uid AND s.target=jobs.target AND NOT s.paused)""", self.key(job)).rowcount == 1

    def finish(self, job, state, delay=600):
        with self.db() as db:
            db.execute("""UPDATE jobs SET state=?, ready=unixepoch()+?, updated=unixepoch()
                WHERE uid=? AND target=? AND item_id=? AND state='unknown'""", (state, delay, *self.key(job)))

    def options(self, minutes=None, quiet=None):
        with self.db() as db:
            if minutes is not None:
                if not 5 <= int(minutes) <= 1440 or quiet not in ("delay", "skip"):
                    raise ValueError("轮询间隔应为 5 至 1440 分钟。")
                db.executemany("INSERT OR REPLACE INTO settings VALUES(?,?)", [("minutes", minutes), ("quiet", quiet)])
            return {"minutes": "10", "quiet": "delay"} | dict(db.execute("SELECT * FROM settings"))

    def chat_rows(self, target, sender):
        """No contact IDs, member names or other chats are exposed to the chat or model."""
        with self.db() as db:
            return [dict(r) for r in db.execute("""SELECT s.uid,s.name,s.scope,s.paused,
                EXISTS(SELECT 1 FROM requesters r WHERE r.uid=s.uid AND r.target=s.target
                       AND r.sender=?) AS mine FROM subscriptions s WHERE s.target=? ORDER BY s.name,s.uid""",
                (sender, target))]

    def rows(self, *, include_requesters=False):
        with self.db() as db:
            db.execute("BEGIN")
            rows = [dict(r) for r in db.execute("SELECT * FROM subscriptions ORDER BY name,target,uid")]
            if include_requesters:
                mapping = {(r["uid"], r["target"]): [] for r in rows}
                for r in db.execute("SELECT * FROM requesters ORDER BY display,sender"):
                    people = mapping.get((r["uid"], r["target"]))
                    if people is not None:
                        people.append({key: r[key] for key in ("sender", "display", "source")})
                for r in rows:
                    r["requesters"] = mapping[r["uid"], r["target"]]
            return rows

    def history(self):
        with self.db() as db:
            return [dict(r) for r in db.execute("SELECT * FROM jobs ORDER BY updated DESC LIMIT 50")]
