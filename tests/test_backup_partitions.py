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
