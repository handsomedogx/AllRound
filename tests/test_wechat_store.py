"""Queue and outbox behavior with synthetic WeChat records in disposable databases."""

import os
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from threading import Barrier
from uuid import uuid4

import pytest

from allround import tasks
from allround.tasks import TaskStore


@pytest.fixture(autouse=True)
def protection(monkeypatch):
    if os.name == "nt":
        return  # Exercise the real user-scoped DPAPI with test data on Windows.
    values = {}

    def in_memory(data, purpose, *, decrypt=False):
        if decrypt:
            if (purpose, data) not in values:
                raise OSError("invalid test purpose")
            return values[purpose, data]
        key = uuid4().bytes
        values[purpose, key] = data
        return key

    monkeypatch.setattr(tasks, "crypt", in_memory)


@pytest.fixture
def store(tmp_path):
    with closing(TaskStore(tmp_path / "test.sqlite3")) as db:
        yield db


def job(message_id="message-1", **changes):
    return {
        "message_id": message_id, "text": "查看屏幕尺寸", "target": "windows", "serial": "",
        "context": "private-context-" + message_id, **changes,
    }


def test_thread_is_scoped_to_binding_device_and_route(store):
    assert store.wechat_cursor("binding") == ""
    local = store.enqueue("本地任务")
    assert store.wechat_epoch(local["id"]) is None
    phone = job("phone", target="android", serial="phone-1", text="查看\n  画面")
    both = job("both", target="cooperative", serial="phone-2")
    assert store.record_wechat("binding", "cursor-1", [phone, phone, both]) == 2
    assert store.record_wechat("binding", "cursor-2", [phone, both]) == 0
    assert store.wechat_cursor("binding") == "cursor-2"
    assert store.wechat_cursor("other") == ""
    assert store.record_wechat("other", "", [phone]) == 1
    assert store.wechat_cursor("other") == ""
    other, second, first, original = store.list_recent()
    assert original["id"] == local["id"]
    assert all(task["conversation_id"] == task["id"] for task in (first, second, other))
    assert store.wechat_epoch(first["id"]) == store.wechat_epoch(second["id"]) == "binding"
    assert store.wechat_epoch(other["id"]) == "other"
    assert store.conversation_title(first["id"]) == "微信 · 查看 画面"
    for record, item in ((first, phone), (second, both)):
        assert all(record[key] == item[key] for key in ("target", "serial", "text"))
        assert store.mail_job(record["id"]) is None
    follow = {**phone, "message_id": "next", "text": "继续"}
    assert store.record_wechat("binding", "cursor-3", [
        follow, {**follow, "message_id": "different", "serial": "other-phone"},
        {**follow, "message_id": "coop", "target": "cooperative"},
    ]) == 3
    coop, different, same = store.list_recent(3)
    assert same["conversation_id"] == first["id"]
    assert different["conversation_id"] == different["id"]
    assert coop["conversation_id"] == coop["id"]
    assert store.conversation_title(first["id"]) == "微信 · 查看 画面"


def test_empty_poll_and_missing_cursor(store):
    assert store.record_wechat("a", "initial-cursor", []) == 0
    assert store.record_wechat("a", "", [job()]) == 1
    assert store.wechat_cursor("a") == "initial-cursor"
    assert store.record_wechat("a", "updated", []) == 0
    assert store.wechat_cursor("a") == "updated"


def test_full_queue_retries_only_remaining_messages_even_after_delete(store):
    store.record_wechat("epoch", "before", [])
    jobs = [job(f"m{n}", text=f"任务{n}") for n in range(52)]
    jobs[1]["new_chat"] = True  # Leave the first conversation independently deletable.
    assert store.record_wechat("epoch", "after", jobs) == 50
    assert store.wechat_cursor("epoch") == "before"
    assert store.record_wechat("epoch", "after", jobs) == 0
    assert store.wechat_cursor("epoch") == "before"
    first = store.claim()
    assert first["text"] == "任务0"
    assert store.finish(first["id"], "completed")
    assert store.delete_conversation(first["id"])
    assert store.wechat_epoch(first["id"]) is None
    assert store.wechat_reply("epoch") is None
    assert store.record_wechat("epoch", "after", jobs) == 1
    assert store.wechat_cursor("epoch") == "before"
    assert store.list_recent(1)[0]["text"] == "任务50"
    assert store.claim()["text"] == "任务1"
    assert store.record_wechat("epoch", "after", jobs) == 1
    assert store.wechat_cursor("epoch") == "after"
    assert store.counts()["queued"] == 50
    assert store.record_wechat("epoch", "next", jobs) == 0
    assert store.wechat_cursor("epoch") == "next"


def test_rollback_restores_tasks_cursor_and_deduplication(store, monkeypatch):
    store.record_wechat("a", "before", [])
    with pytest.raises(ValueError):
        store.record_wechat("a", "after", [job(), job("second", target="invalid")])
    assert not store.list_recent() and store.wechat_cursor("a") == "before"

    def fail(*args, **kwargs):
        raise OSError("unavailable")

    with monkeypatch.context() as patch:
        patch.setattr(tasks, "crypt", fail)
        with pytest.raises(OSError):
            store.record_wechat("a", "after", [job()])
    assert not store.list_recent() and store.wechat_cursor("a") == "before"
    assert store.record_wechat("a", "after", [job()]) == 1
    assert store.wechat_cursor("a") == "after"


def test_private_fields_never_reach_history_or_plain_database(store, tmp_path):
    data = job("private-message-id", sender="private-sender", token="private-token")
    store.record_wechat("binding", "private-cursor", [data])
    task = store.claim()
    key = task["id"]
    assert store.finish(key, "completed", result="完成")
    public = str([store.get(key), store.list_recent(), store.conversations(), store.conversation(key)])
    raw = b"".join(file.read_bytes() for file in tmp_path.iterdir() if file.is_file())
    for value in ("private-cursor", data["message_id"], data["context"], data["sender"], data["token"]):
        assert value not in public and value.encode() not in raw
    assert "binding" not in public
    assert store.wechat_reply("binding") == {
        "task_id": key, "status": "completed", "result": "完成", "error": None, "context": data["context"],
    }
    assert store.delete_conversation(key)
    assert store.wechat_reply("binding") is None
    assert not store.wechat_reply_state(key, "sending")


def test_reply_order_and_guarded_transitions(store, monkeypatch):
    monkeypatch.setattr(tasks, "_now", lambda: "2026-01-01T00:00:00+00:00")
    store.record_wechat("a", "cursor", [job("first"), job("second", context="")])
    first = store.claim()["id"]
    second = store.list_recent(1, status="queued")[0]["id"]
    assert store.wechat_reply("a") is None
    assert not store.wechat_reply_state(first, "sending")
    assert store.cancel(second)
    assert store.finish(first, "failed", error="执行失败")
    assert store.wechat_reply("other") is None
    assert store.wechat_reply("a") == {
        "task_id": second, "status": "cancelled", "result": None, "error": None, "context": "",
    }
    assert not store.wechat_reply_state(second, "sent")
    assert store.wechat_reply_state(second, "sending")
    assert not store.wechat_reply_state(second, "sending")
    assert store.wechat_reply_state(second, "sent")
    assert not store.wechat_reply_state(second, "unknown")
    assert store.wechat_reply("a")["error"] == "执行失败"
    assert store.wechat_reply_state(first, "sending")
    assert store.wechat_reply_state(first, "unknown")
    assert not store.wechat_reply_state(first, "sending")
    assert store.wechat_reply("a") is None


def test_recovery_never_replays_an_uncertain_send(tmp_path):
    path = tmp_path / "reopen.sqlite3"
    with closing(TaskStore(path)) as before:
        before.record_wechat("a", "cursor", [job("sent"), job("running"), job("queued")])
        done = before.claim()["id"]
        before.finish(done, "completed")
        assert before.wechat_reply_state(done, "sending")
        running = before.claim()["id"]
    with closing(TaskStore(path)) as after:
        assert after.recover() == 1
        assert after.wechat_cursor("a") == "cursor"
        assert not after.wechat_reply_state(done, "sent")
        assert not after.wechat_reply_state(done, "sending")
        assert after.wechat_reply("a")["task_id"] == running
        assert after.wechat_reply("a")["status"] == "interrupted"
        assert after.claim()["id"] != running
        assert after.record_wechat("a", "cursor", [job("sent"), job("running"), job("queued")]) == 0


def test_concurrent_stores_only_enqueue_and_claim_reply_once(tmp_path):
    path = tmp_path / "shared.sqlite3"
    barrier = Barrier(2)

    def compete(db):
        barrier.wait(timeout=5)
        return db.record_wechat("a", "cursor", [job()])

    def dispatch(db):
        task_id = db.wechat_reply("a")["task_id"]
        barrier.wait(timeout=5)
        return db.wechat_reply_state(task_id, "sending")

    with closing(TaskStore(path)) as first, closing(TaskStore(path)) as second:
        with ThreadPoolExecutor(max_workers=2) as pool:
            assert sorted(pool.map(compete, (first, second))) == [0, 1]
            assert first.finish(first.claim()["id"], "completed")
            assert sorted(pool.map(dispatch, (first, second))) == [False, True]


def upload(key):
    return job(key, id=uuid4().hex, text="收到图片", has_input=True, receipt="已收到附件。")


def test_images_acknowledged_immediately_then_reused_across_restart(tmp_path):
    path = tmp_path / "inbox.sqlite3"
    first, second = upload("first"), upload("second")
    with closing(TaskStore(path)) as before:
        assert before.record_wechat("a", "c1", [first, first, second]) == 2
        assert before.wechat_seen("a", "first") and not before.wechat_seen("other", "first")
        assert before.counts()["completed"] == 2 and before.claim() is None
        assert before.get(first["id"])["started_at"] is None
        assert before.wechat_reply("a") == {
            "task_id": first["id"], "context": first["context"], "status": "completed",
            "result": first["receipt"], "error": None,
        }
        assert before.active_wechat_files("a") == {first["id"], second["id"]}
        assert not before.wechat_files(first["id"])
        for data in (first, second):
            assert before.wechat_reply_state(data["id"], "sending")
            assert before.wechat_reply_state(data["id"], "sent")
        assert not before.active_wechat_files("a")
    with closing(TaskStore(path)) as after:
        assert after.recover() == 0 and after.wechat_cursor("a") == "c1"
        caption = job("question", id=uuid4().hex, files=True, text="概述两张图片")
        assert after.record_wechat("a", "c2", [first, second, caption]) == 1
        key = caption["id"]
        assert after.wechat_files(key)
        assert after.active_wechat_files("a") == {first["id"], second["id"], key}
        assert after.claim()["id"] == key
        assert after.wechat_inputs(key) == [first["id"], second["id"]]
        assert after.get(key)["conversation_id"] == first["id"]
        assert after.active_wechat_files("a") == {first["id"], second["id"], key}
        assert after.finish(key, "completed", result="概述")
        assert after.wechat_reply("a") == {
            "task_id": key, "context": caption["context"], "status": "completed",
            "result": "概述", "error": None, "files": True,
        }
        assert after.active_wechat_files("a") == {key}
        assert after.wechat_reply_state(key, "sending")
        assert after.active_wechat_files("a") == {key}
        assert after.wechat_reply_state(key, "sent")
        assert not after.active_wechat_files("a")


def test_inputs_stop_at_current_turn_and_never_include_other_routes_or_bindings(store):
    first = upload("first")
    current = job("text", id=uuid4().hex, files=True, has_input=True)
    later = upload("later")
    first_id, key, later_id = first["id"], current["id"], later["id"]
    store.record_wechat("a", "1", [first, current, later])
    store.record_wechat("b", "1", [upload("first")])
    store.record_wechat("a", "2", [job("phone", serial="android-1", target="android")])
    [phone, other] = store.list_recent(2)
    assert store.wechat_inputs(first_id) == [first_id]
    assert store.wechat_inputs(key) == [first_id, key]
    assert store.wechat_inputs(later_id) == [first_id, key, later_id]
    assert store.wechat_inputs(other["id"]) == [other["id"]]
    assert not store.wechat_inputs(phone["id"])
    assert not store.wechat_inputs("missing") and not store.wechat_files("missing")
    assert store.wechat_reply_state(later_id, "sending")
    assert store.wechat_reply_state(later_id, "sent")
    assert later_id not in store.active_wechat_files("a")


def test_input_lookup_keeps_latest_fifty_in_chronological_order(store):
    images = [upload(str(index)) for index in range(52)]
    assert store.record_wechat("a", "cursor", [*images, job("caption", files=True)]) == 53
    assert store.counts()["queued"] == 1
    assert store.wechat_inputs(store.claim()["id"]) == [entry["id"] for entry in images[-50:]]


def test_only_committed_wechat_followup_restores_archived_conversation(store):
    first = upload("first")
    cid = first["id"]
    assert store.record_wechat("a", "1", [first]) == 1
    assert store.archive_conversation(cid, True)
    assert store.record_wechat("a", "2", [first]) == 0
    assert store.conversation_info(cid)["archived"] is True
    follow = upload("follow")
    with pytest.raises(ValueError):
        store.record_wechat("a", "3", [follow, job("bad", target="invalid")])
    assert store.conversation_info(cid)["archived"] is True
    assert store.record_wechat("a", "4", [follow]) == 1
    assert store.conversation_info(cid)["archived"] is False
    assert store.wechat_inputs(follow["id"]) == [cid, follow["id"]]
    assert store.archive_conversation(cid, True)
    assert store.record_wechat("a", "5", [job("reset", new_chat=True)]) == 1
    assert store.conversation_info(cid)["archived"] is True


def test_new_chat_persists_until_deleted_and_never_resumes_older_history(tmp_path):
    path = tmp_path / "chat.sqlite3"
    old = upload("old")
    reset = job("reset", text="/new", new_chat=True, receipt="已新建微信会话。")
    with closing(TaskStore(path)) as before:
        before.record_wechat("a", "1", [old, reset, job("next")])
        [latest, marker, previous] = before.list_recent()
        assert previous["id"] == old["id"]
        assert marker["conversation_id"] == marker["id"] == latest["conversation_id"]
        assert before.conversation_title(marker["id"]) == "微信 · /new"
        assert not before.wechat_inputs(latest["id"])
        assert before.claim()["id"] == latest["id"]
        assert before.finish(latest["id"], "completed")
        assert before.delete_conversation(marker["id"])
        assert before.wechat_epoch(latest["id"]) is None
        assert before.wechat_seen("a", "reset")
    with closing(TaskStore(path)) as after:
        assert after.record_wechat("a", "2", [reset, job("fresh")]) == 1
        fresh = after.claim()
        assert fresh["conversation_id"] == fresh["id"] != old["id"]
        assert not after.wechat_inputs(fresh["id"])


def test_queued_turns_exclude_local_other_finished_and_running(store):
    store.record_wechat("a", "1", [job("active"), upload("one"), job("second"), job("third")])
    active = store.claim()
    cid = active["conversation_id"]
    store.enqueue("local", cid)
    store.record_wechat("b", "1", [job("other")])
    store.record_wechat("a", "2", [job("reset", new_chat=True)])
    queued = store.wechat_queued("a", cid)
    assert queued == [store.get(row["id"]) for row in queued]
    assert [row["id"] for row in queued] == [row["id"] for row in store.conversation(cid)[2:4]]
    assert not store.wechat_queued("b", cid)
    assert store.cancel(queued[0]["id"])
    assert store.wechat_queued("a", cid) == queued[1:]


def test_receipts_do_not_consume_capacity_or_displace_running_task(store):
    running = store.enqueue("运行中")
    store.claim()
    waiting = [store.enqueue("本地任务") for _ in range(50)]
    ack = upload("image")
    jobs = [ack, job("ask", files=True)]
    assert store.record_wechat("a", "cursor", jobs) == 1
    assert store.wechat_seen("a", "image") and not store.wechat_seen("a", "ask")
    assert store.wechat_cursor("a") == "" and store.counts()["queued"] == 50
    assert store.active_task()["id"] == running["id"]
    assert store.wechat_reply("a")["task_id"] == ack["id"]
    assert store.cancel(waiting[0]["id"])
    assert store.record_wechat("a", "cursor", jobs) == 1
    assert store.wechat_cursor("a") == "cursor" and store.counts()["queued"] == 50


def test_failed_batch_rolls_back_thread_pointer_and_download_dedup(store):
    previous = upload("one")
    store.record_wechat("a", "1", [previous])
    with pytest.raises(ValueError):
        store.record_wechat("a", "2", [job("new", new_chat=True), job("bad", id="bad/id")])
    assert not store.wechat_seen("a", "new")
    assert store.wechat_cursor("a") == "1"
    assert store.record_wechat("a", "3", [job("next")]) == 1
    assert store.claim()["conversation_id"] == previous["id"]


def test_migrate_existing_jobs_without_granting_file_access(tmp_path):
    path = tmp_path / "legacy.sqlite3"
    with closing(TaskStore(path)) as before:
        before.record_wechat("a", "c", [job("old"), job("latest", new_chat=True)])
        [latest, old] = before.list_recent()
    with closing(sqlite3.connect(path, autocommit=True)) as legacy:
        legacy.executescript("""
            DROP TABLE wechat_threads;
            ALTER TABLE wechat_jobs DROP COLUMN has_input;
            ALTER TABLE wechat_jobs DROP COLUMN files;
        """)
    with closing(TaskStore(path)) as after:
        assert not after.wechat_files(old["id"])
        assert after.wechat_context(old["id"], "a") == job("old")["context"]
        assert after.record_wechat("a", "c2", [job("old"), job("next", files=True)]) == 1
        [new] = after.list_recent(1)
        assert after.wechat_files(new["id"]) and not after.wechat_inputs(new["id"])
        assert new["conversation_id"] == latest["id"]
