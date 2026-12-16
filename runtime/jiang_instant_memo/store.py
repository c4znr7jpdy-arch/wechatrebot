"""Private note and scheduled delivery storage. All mutation keys include the complete scope."""
from contextlib import contextmanager, closing
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import json
import sqlite3
import time

from .intent import next_due

CST = timezone(timedelta(hours=8))
DEFAULTS = {"enabled":True, "personal":True, "groups":True, "user_cap":20, "group_cap":8,
            "daily":10, "quiet":"delay", "polish":False}
WHERE = "account=? AND chat=? AND creator=?"


@dataclass(frozen=True)
class Scope:
    account: str
    chat: str
    creator: str

    def __post_init__(self):
        if not self.account or not self.chat or not self.creator or self.creator.endswith("@chatroom"):
            raise ValueError("无法核实备忘的归属。")
        if not self.chat.endswith("@chatroom") and self.chat != self.creator:
            raise ValueError("私人备忘仅限本人。")

    @property
    def key(self):
        return self.account, self.chat, self.creator


def content(text):
    if not isinstance(text, str) or not 1 <= len(text.strip()) <= 2000:
        raise ValueError("内容需为 1 至 2000 字。")
    return text.strip()


class Notebook:
    def __init__(self, root):
        self.path = root / "memo.db"
        with self.db() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS notes(
                    id INTEGER PRIMARY KEY AUTOINCREMENT, account TEXT, chat TEXT, creator TEXT,
                    text TEXT, pinned INTEGER DEFAULT 0, updated INTEGER, nonce TEXT,
                    UNIQUE(account,chat,creator,nonce));
                CREATE TABLE IF NOT EXISTS tasks(
                    id INTEGER PRIMARY KEY AUTOINCREMENT, account TEXT, chat TEXT, creator TEXT,
                    text TEXT, target TEXT, repeat TEXT, scheduled INTEGER, ready INTEGER,
                    state TEXT, nonce TEXT, reason TEXT DEFAULT '', version INTEGER DEFAULT 1,
                    UNIQUE(account,chat,creator,nonce));
                CREATE TABLE IF NOT EXISTS receipts(
                    account TEXT, id INTEGER, scheduled INTEGER, target TEXT,
                    creator TEXT, day TEXT, result TEXT, PRIMARY KEY(account,id,scheduled,target));
                CREATE INDEX IF NOT EXISTS agenda ON tasks(account,state,ready);
                CREATE INDEX IF NOT EXISTS quotas ON receipts(account,creator,day);
                CREATE TABLE IF NOT EXISTS settings(account TEXT PRIMARY KEY, data TEXT);
            """)

    @contextmanager
    def db(self):
        with closing(sqlite3.connect(self.path, timeout=1)) as db, db:
            db.row_factory = sqlite3.Row
            yield db

    def rules(self, account, changes=None):
        with self.db() as db:
            row = db.execute("SELECT data FROM settings WHERE account=?", (account,)).fetchone()
            rules = DEFAULTS | (json.loads(row[0]) if row else {})
            if changes is not None:
                if not isinstance(changes, dict) or set(changes) - DEFAULTS.keys():
                    raise ValueError("未知的规则选项。")
                rules.update(changes)
                if (any(type(rules[k]) is not bool for k in ("enabled","personal","groups","polish"))
                        or any(type(rules[k]) is not int or not 1 <= rules[k] <= 100
                               for k in ("user_cap","group_cap","daily"))
                        or rules["quiet"] not in ("skip","delay")):
                    raise ValueError("请检查权限、安静时段和配额。")
                db.execute("INSERT OR REPLACE INTO settings VALUES(?,?)", (account,json.dumps(rules)))
            return rules

    def note(self, scope, text, nonce):
        with self.db() as db:
            db.execute("INSERT OR IGNORE INTO notes(account,chat,creator,text,updated,nonce) VALUES(?,?,?,?,?,?)",
                       (*scope.key, content(text), int(time.time()), nonce))
            return db.execute(f"SELECT id FROM notes WHERE {WHERE} AND nonce=?", (*scope.key, nonce)).fetchone()[0]

    def notes(self, scope, keyword):
        with self.db() as db:
            return [dict(r) for r in db.execute(f"""SELECT * FROM notes WHERE {WHERE}
                AND instr(lower(text),lower(?))>0 ORDER BY pinned DESC, updated DESC,id DESC LIMIT 50""",
                (*scope.key,keyword))]

    def search(self, account, keyword, chat=""):
        with self.db() as db:
            return [dict(r) for r in db.execute("""SELECT * FROM notes WHERE account=? AND
               (?='' OR chat=?) AND instr(lower(text),lower(?))>0 ORDER BY pinned DESC,updated DESC LIMIT 200""",
               (account, chat, chat, keyword))]

    def mutate(self, scope, key, action, text=""):
        with self.db() as db:
            if action == "delete":
                query, params = "DELETE FROM notes", ()
            elif action == "edit":
                query, params = "UPDATE notes SET text=?,updated=unixepoch()", (content(text),)
            elif action in ("pin","unpin"):
                query, params = "UPDATE notes SET pinned=?", (action == "pin",)
            else:
                raise ValueError("操作无效。")
            if not db.execute(query + f" WHERE {WHERE} AND id=?", (*params,*scope.key,key)).rowcount:
                raise ValueError("本人当前会话没有该备忘。")

    def remind(self, scope, task, nonce, *, admin, friend):
        rules = self.rules(scope.account)
        group = scope.chat.endswith("@chatroom")
        if (not rules["enabled"] or (task.group and not (group and admin and rules["groups"]))
                or (group and task.repeat != "once" and not admin)
                or (not task.group and not (friend and rules["personal"]))):
            raise PermissionError("请核对群管理权限或本人好友关系。")
        if task.repeat not in ("once","daily","workday","weekly") or not task.due or not task.due.tzinfo:
            raise ValueError("请指定明确的日期、时间和重复规则。")
        target = scope.chat if task.group else scope.creator
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(f"SELECT id FROM tasks WHERE {WHERE} AND nonce=?", (*scope.key,nonce)).fetchone()
            if row:
                return row[0]
            for field, value, cap in (("creator", scope.creator, rules["user_cap"]),
                                      ("chat", scope.chat, rules["group_cap"] if group else 101)):
                total = db.execute(f"""SELECT count(*) FROM tasks WHERE account=? AND {field}=?
                    AND state NOT IN ('done','deleted')""", (scope.account,value)).fetchone()[0]
                if total >= cap:
                    raise ValueError("当前个人或群聊的活跃提醒已达上限。")
            due = int(task.due.timestamp())
            return db.execute("""INSERT INTO tasks(account,chat,creator,text,target,repeat,scheduled,ready,state,nonce)
                VALUES(?,?,?,?,?,?,?,?,'active',?)""", (*scope.key, content(task.text),target,task.repeat,due,due,nonce)).lastrowid

    def tasks(self, account, scope=None):
        with self.db() as db:
            where = "account=?" if scope is None else WHERE
            values = (account,) if scope is None else scope.key
            return [dict(r) for r in db.execute(f"""SELECT * FROM tasks WHERE {where}
                AND state!='deleted' ORDER BY state='done',ready LIMIT 500""",values)]

    def change(self, scope, key, action, due=None, text=None):
        with self.db() as db:
            row = db.execute(f"SELECT * FROM tasks WHERE {WHERE} AND id=? AND state!='deleted'",
                             (*scope.key,key)).fetchone()
            if not row:
                raise ValueError("本人当前会话没有该提醒。")
            if action not in ("delete","pause","resume","edit"):
                raise ValueError("操作无效。")
            if row["state"] in ("unknown","done") and action not in ("delete","edit"):
                raise ValueError("请先核对投递结果，另选新的提醒时间。")
            if action == "edit" and not due:
                raise ValueError("请填写新的执行时间。")
            scheduled = int(due.timestamp()) if due else row["scheduled"]
            if action == "edit" and scheduled == row["scheduled"] and row["state"] in ("unknown","done"):
                raise ValueError("新时间不能与已投递的轮次相同。")
            state = {"pause":"paused","delete":"deleted"}.get(action,"active")
            value = "" if action == "delete" else content(text if text is not None else row["text"])
            db.execute("""UPDATE tasks SET state=?,version=version+1,scheduled=?,ready=?,text=?,reason=''
                WHERE id=?""", (state,scheduled,scheduled,value,key))

    def due(self, account, now):
        with self.db() as db:
            return [dict(r) for r in db.execute("""SELECT * FROM tasks WHERE account=? AND
                state='active' AND ready<=? ORDER BY ready,id LIMIT 100""", (account,int(now.timestamp())))]

    @staticmethod
    def identity(job):
        return job["account"],job["id"],job["scheduled"],job["target"]

    def active(self, job):
        with self.db() as db:
            return bool(db.execute("""SELECT 1 FROM tasks WHERE account=? AND id=? AND scheduled=? AND target=?
              AND version=? AND state='unknown'""", (*self.identity(job),job["version"])).fetchone())

    def claim(self, job, now=None):
        now = now or datetime.now(CST)
        rules = self.rules(job["account"])
        if not rules["enabled"] or not rules["groups" if job["target"].endswith("@chatroom") else "personal"]:
            return False
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            count = db.execute("""SELECT count(*) FROM receipts WHERE account=? AND creator=? AND day=?
               AND result IN ('sent','unknown')""", (job["account"],job["creator"],now.date().isoformat())).fetchone()[0]
            if count >= rules["daily"]:
                return False
            if db.execute("""SELECT 1 FROM receipts WHERE account=? AND id=? AND scheduled=? AND target=?""",
                          self.identity(job)).fetchone():
                return False
            if not db.execute("""UPDATE tasks SET state='unknown',reason='回执待核查'
                    WHERE account=? AND id=? AND scheduled=? AND target=? AND version=? AND state='active'""",
                              (*self.identity(job),job["version"])).rowcount:
                return False
            db.execute("INSERT INTO receipts VALUES(?,?,?,?,?,?,'unknown')",
                       (*self.identity(job),job["creator"],now.date().isoformat()))
            return True

    def defer(self, job, until, reason):
        with self.db() as db:
            db.execute("""UPDATE tasks SET ready=?,reason=? WHERE account=? AND id=? AND scheduled=? AND target=?
                AND version=? AND state='active'""", (int(until.timestamp()),reason,*self.identity(job),job["version"]))

    def finish(self, job, result, now):
        with self.db() as db:
            if result == "blocked":
                db.execute("DELETE FROM receipts WHERE account=? AND id=? AND scheduled=? AND target=? AND result='unknown'",
                           self.identity(job))
                state, scheduled, ready, reason = "active",job["scheduled"],int(now.timestamp())+600,"等待权限或可用额度"
            elif result in ("sent","skip"):
                db.execute("UPDATE receipts SET result=? WHERE account=? AND id=? AND scheduled=? AND target=?",
                           (result,*self.identity(job)))
                due = next_due(datetime.fromtimestamp(job["scheduled"],CST),job["repeat"],now)
                state = "active" if due else "done"
                scheduled = ready = int(due.timestamp()) if due else job["scheduled"]
                reason = "上次已跳过" if result == "skip" else "已送达"
            else:
                return
            db.execute("""UPDATE tasks SET state=?,scheduled=?,ready=?,reason=?,version=version+1
               WHERE account=? AND id=? AND scheduled=? AND target=? AND version=? AND state='unknown'""",
               (state, scheduled, ready, reason, *self.identity(job),job["version"]))
