import sqlite3
import zipfile
from contextlib import closing
import pytest

from wechatrebot_manager import backup as b, ab_update as ab
from test_backup import _install


def test_refused_slot_switch_has_no_customer_side_effects(tmp_path):
    slot = tmp_path/"versions"/"1.0.40"
    rel = "app/astrbot/data/config/plugin_new.json"
    (slot/rel).parent.mkdir(parents=True)
    (slot/rel).write_text("{}")
    (slot/ab.VERSION_MANIFEST_FILE).write_text("{}")
    shell = tmp_path/"stub"
    shell.touch()
    journal = tmp_path/ab.ENVIRONMENT_JOURNAL
    journal.parent.mkdir()
    journal.write_text("{}")
    with pytest.raises(ab.UpdateError):
        ab.apply_ab_update(ab.PreparedABUpdate(None,slot.name,"fake",slot,shell,tmp_path),tmp_path,launch=False)
    assert not (tmp_path/rel).exists()


def test_failed_snapshot_preserves_previous(tmp_path, monkeypatch):
    root = tmp_path/'install'
    _install(root)
    dest = tmp_path/'old.zip'
    dest.write_bytes(b'old')
    with closing(sqlite3.connect(root/'data'/'test.db')) as connection:
        connection.execute("CREATE TABLE test(i)")
    def failed(*args, **kwargs):
        raise sqlite3.OperationalError("mock")
    monkeypatch.setattr(b.sqlite3,"connect",failed)
    with pytest.raises(b.BackupError):
        b.create_customer_backup(root,dest)
    assert dest.read_bytes() == b'old'


def test_backup_limits_and_customer_scope(tmp_path,monkeypatch):
    root = tmp_path/'install'
    _install(root)
    dest = tmp_path/'good.zip'
    receipt = root/'config'/'installed-payload.json'
    receipt.write_text('old')
    b.create_customer_backup(root,dest, account_id='wxid_A')
    with zipfile.ZipFile(dest) as z:
        assert "config/installed-payload.json" not in z.namelist()
    receipt.write_text('new')
    with pytest.raises(b.BackupError):
        b.restore_customer_backup(root,dest,account_id='wxid_B')
    b.restore_customer_backup(root,dest,account_id='wxid_A')
    assert receipt.read_text() == 'new'
    before = dest.read_bytes()
    for name in ("MAX_RESTORE_FILES","MAX_RESTORE_BYTES","MAX_MANIFEST_BYTES"):
        with monkeypatch.context() as ctx:
            ctx.setattr(b,name,1)
            with pytest.raises(b.BackupError):
                b.create_customer_backup(root,dest)
            assert dest.read_bytes() == before


def test_same_account_restore_only(tmp_path):
    from wechatrebot_manager.customer_maintenance import CustomerMaintenanceService, MaintenanceError
    root=tmp_path/"root"
    _install(root)
    owner=["wxid_a"]
    service = CustomerMaintenanceService(root, is_running=lambda:False, verified_account=lambda:owner[0])
    archive=service.create_backup()["id"]
    owner[0]="wxid_b"
    with pytest.raises(MaintenanceError):
        service.restore_backup(archive)
    owner[0]=""
    with pytest.raises(MaintenanceError):
        service.restore_backup(archive)
    owner[0]="wxid_a"
    assert service.restore_backup(archive)["restored_file_count"] > 0


def test_stopped_backup_identity_only_comes_from_fresh_pre_stop_probe():
    from types import SimpleNamespace
    from wechatrebot_manager.app_shell import ApplicationApi

    app = ApplicationApi.__new__(ApplicationApi)
    login = SimpleNamespace(wechat_logged_in=True, wechat_identity="A",
                            account_status_available=True, account_session="s1")
    app._lifecycle = SimpleNamespace(fresh_runtime_snapshot=lambda: login)
    active = [True]
    app._runtime_active = lambda: active[0]
    authorized = ["A"]
    app._license_client = lambda: SimpleNamespace(snapshot=lambda account:
        {"authorized": authorized[0] == account, "account": authorized[0]})
    app._prepare_maintenance_identity("request_stop")
    active[0] = False
    assert app._verified_maintenance_account() == "A"
    authorized[0] = "B"
    assert not app._verified_maintenance_account()
    app._prepare_maintenance_identity("start")
    authorized[0] = "A"
    assert not app._verified_maintenance_account()
    active[0] = True
    app._maintenance_account = "A"
    login.wechat_identity = "B"
    assert not app._verified_maintenance_account()
    login.account_status_available = False
    app._prepare_maintenance_identity("force_stop")
    active[0] = False
    assert not app._verified_maintenance_account()
    active[0] = True
    login.account_status_available = True
    login.wechat_logged_in = False
    app._prepare_maintenance_identity("request_stop")
    active[0] = False
    assert not app._verified_maintenance_account()
