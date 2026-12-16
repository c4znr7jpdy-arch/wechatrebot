import json
from datetime import datetime, timedelta, timezone
from zipfile import ZipFile

import pytest

from test_backup import _install
from wechatrebot_manager.backup import account_fingerprint, create_customer_backup, restore_customer_backup, BackupError
from runtime.jiang_instant_memo.store import Notebook, Scope
from runtime.jiang_instant_memo.intent import Intent


def test_backup_never_adopts_other_login_and_reminders_restore_paused(tmp_path):
    root = tmp_path / "install"
    _install(root)
    folders = root / "app/astrbot/data/plugin_data/jiang_instant_memo/accounts"
    scopes = {}
    for name in ("alice","bob"):
        folder = folders / account_fingerprint(name)
        folder.mkdir(parents=True)
        book = Notebook(folder)
        scope = scopes[name] = Scope(name,"friend","friend")
        book.note(scope,f"private {name}","n")
        book.remind(scope,Intent("reminder","text",datetime.now(timezone.utc)+timedelta(hours=1)),
                    "m",admin=False,friend=True)
    group_policy = root / "data/manager/group-policies.json"
    group_policy.parent.mkdir()
    group_policy.write_text(json.dumps({"schema_version":1, "accounts":{"alice":{}, "bob":{"secret":True}}}))
    path = tmp_path / "a.zip"
    create_customer_backup(root,path,account_id="alice")
    with ZipFile(path) as archive:
        assert not any(account_fingerprint("bob") in name for name in archive.namelist())
        assert json.loads(archive.read("data/manager/group-policies.json"))["accounts"] == {"alice":{}}
    with pytest.raises(BackupError):
        restore_customer_backup(root,path,account_id="bob",require_owner=True)
    group_policy.write_text(json.dumps({"schema_version":1,"accounts":{"bob":{"new":True}}}))
    restore_customer_backup(root,path,account_id="alice",require_owner=True)
    assert json.loads(group_policy.read_text())["accounts"] == {"alice":{},"bob":{"new":True}}
    assert Notebook(folders/account_fingerprint("alice")).tasks("alice")[0]["state"] == "paused"
    assert Notebook(folders/account_fingerprint("bob")).tasks("bob")[0]["state"] == "active"


def test_admin_schedule_archive_includes_only_verified_rows_and_preserves_new_foreign_jobs(tmp_path):
    from test_task_store import task
    from wechatrebot_manager.task_store import TaskStore
    root = tmp_path / "install"
    _install(root)
    name = "data/manager/scheduled-tasks.db"
    store = TaskStore(root / name)
    for owner in ("wxid_A","wxid_B"):
        item = store.save({**task(task_id=owner+"-1"), "account_id": owner})
        store.claim_due(datetime.fromisoformat(item["next_run_time"])+timedelta(seconds=3),owner)
    path = tmp_path / "customer.zip"
    create_customer_backup(root,path,account_id="wxid_A")
    with ZipFile(path) as archive:
        blob = archive.read(name)
        assert b"wxid_B" not in blob
        (tmp_path / "inspection.db").write_bytes(blob)
        snapshot = TaskStore(tmp_path / "inspection.db")
        assert len(snapshot.list("wxid_A")) == 1 and not snapshot.list("wxid_B")
    store.save({**task(task_id="wxid_B-2"), "account_id": "wxid_B"})
    before = store.list("wxid_B")
    restore_customer_backup(root,path,account_id="wxid_A",require_owner=True)
    assert store.list("wxid_B") == before and len(before) == 2
    assert not store.get("wxid_A", "wxid_A-1")["enabled"]
    assert store.runs("wxid_A", "wxid_A-1")[0]["status"] != "running"
    assert store.runs("wxid_B", "wxid_B-1")[0]["status"] == "running"
