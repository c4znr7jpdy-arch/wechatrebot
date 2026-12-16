from datetime import datetime, timedelta, timezone

import pytest

from runtime.jiang_instant_memo.intent import parse, next_due
from runtime.jiang_instant_memo.store import Notebook, Scope

CST = timezone(timedelta(hours=8))
NOW = datetime(2026,12,16,12,0,tzinfo=CST)
A = Scope("wxid_a","room@chatroom","alice")
B = Scope("wxid_a","room@chatroom","bob")
OTHER = Scope("wxid_b","room@chatroom","alice")
PRIVATE = Scope("wxid_a","alice","alice")


@pytest.mark.parametrize("text,kind,content", [
    ("记一下，报价单在蓝色文件夹", "note","报价单在蓝色文件夹"),
    ("帮我找上次的客户电话","find","客户电话"),
    ("半小时后提醒我发文件","reminder","发文件"),
    ("每周五 17 点在群里提醒交周报","reminder","交周报"),
    ("明天上午9点提醒我开会","reminder","开会"),
    ("每天 18:30 提醒我吃饭","reminder","吃饭"),
    ("工作日 09:30 提醒我打卡","reminder","打卡"),
])
def test_parse(text,kind,content):
    result = parse(text,NOW)
    assert result.kind == kind
    assert result.text == content


@pytest.mark.parametrize("text",["下周提醒我交周报","晚一点提醒我","提醒我交周报","昨天9点提醒我发文件","每天提醒我打卡","明天30:10提醒我"])
def test_ambiguous(text):
    assert parse(text,NOW).kind == "clarify"


def test_time():
    assert parse("半小时后提醒我发文件",NOW).due == NOW + timedelta(minutes=30)
    assert parse("明天上午9点提醒我开会",NOW).due == (NOW+timedelta(days=1)).replace(hour=9)
    task = parse("每周五 17 点在群里提醒交周报",NOW)
    assert task.group and task.repeat == "weekly"
    assert task.due.weekday() == 4 and task.due.hour == 17
    assert next_due(task.due, "workday",task.due).weekday() == 0
    assert next_due(task.due,"weekly",task.due + timedelta(days=16)) == task.due + timedelta(days=21)
    assert parse("我记得这件事",NOW) is None


def test_owner_chat_and_account_all_required(tmp_path):
    book = Notebook(tmp_path)
    item = book.note(A,"客户电话 123","m1")
    assert item == book.note(A,"客户电话 123","m1")
    assert len(book.notes(A,"电话")) == 1
    for other in (B,OTHER,PRIVATE):
        assert not book.notes(other,"")
        for op in ["delete","pin","edit"]:
            with pytest.raises(ValueError):
                book.mutate(other,item,op,"篡改")
    book.mutate(A,item,"edit","新报价单")
    assert not book.notes(A,"电话")
    book.mutate(A,item,"pin")
    assert book.notes(A,"报价")[0]["pinned"]
    book.mutate(A,item,"delete")
    assert not book.notes(A,"")


def test_group_gate_replay_and_receipt(tmp_path):
    book = Notebook(tmp_path)
    task = parse("每周五 17 点在群里提醒交周报",NOW)
    with pytest.raises(PermissionError):
        book.remind(A,task,"1",admin=False,friend=True)
    key = book.remind(A,task,"1",admin=True,friend=False)
    assert key == book.remind(A,task,"1",admin=True,friend=False)
    assert not book.due("wxid_b",task.due)
    assert not book.due("wxid_a",NOW)
    job, = book.due("wxid_a",task.due)
    assert job["target"] == "room@chatroom" and job["id"] == key
    assert book.claim(job)
    restarted = Notebook(tmp_path)
    assert not restarted.claim(job)
    assert not restarted.due("wxid_a",task.due)
    assert restarted.tasks("wxid_a")[0]["state"] == "unknown"
    restarted.finish(job,"sent",task.due)
    assert not restarted.due("wxid_a",task.due)
    assert restarted.due("wxid_a",task.due+timedelta(days=7))


def test_private_reminders_are_never_redirected_to_group(tmp_path):
    book = Notebook(tmp_path)
    task = parse("半小时后提醒我发文件",NOW)
    with pytest.raises(PermissionError):
        book.remind(A,task,"m1",admin=False,friend=False)
    key = book.remind(A,task,"m1",admin=False,friend=True)
    job, = book.due(A.account,task.due)
    assert job["target"] == "alice"
    book.change(A,key,"pause")
    assert not book.claim(job)
    with pytest.raises(ValueError):
        book.change(B,key,"resume")
    book.change(A,key,"resume")
    job, = book.due(A.account,task.due)
    assert book.claim(job)
    book.change(A,key,"delete")
    assert not book.active(job)
    assert not book.tasks(A.account)


def test_periodic_private_and_group_permissions(tmp_path):
    book = Notebook(tmp_path)
    daily = parse("每天 18:30 提醒我吃饭",NOW)
    with pytest.raises(PermissionError):
        book.remind(A,daily,"1",admin=False,friend=True)
    book.remind(PRIVATE,daily,"1",admin=False,friend=True)
    book.rules(PRIVATE.account,{"user_cap":1})
    with pytest.raises(ValueError):
        book.remind(PRIVATE,parse("十分钟后提醒我回电话",NOW),"2",admin=False,friend=True)
    assert len(book.tasks(PRIVATE.account)) == 1
