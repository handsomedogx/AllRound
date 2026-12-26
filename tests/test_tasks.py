import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timedelta
from threading import Barrier

import pytest

from allround.tasks import ConversationsBusy, TaskStore


@pytest.fixture
def store(tmp_path):
    with closing(TaskStore(tmp_path / "data" / "tasks.sqlite3")) as db:
        yield db


def test_fifo_and_results(store):
    assert store.counts() == {
        "queued": 0,
        "running": 0,
        "completed": 0,
        "failed": 0,
        "cancelled": 0,
        "interrupted": 0,
    }
    assert store.claim() is None
    with pytest.raises(ValueError):
        store.enqueue("  ")
    first = store.enqueue("测试任务链路")
    second = store.enqueue("查看屏幕尺寸")
    assert first["status"] == "queued"
    assert first["started_at"] is first["finished_at"] is None
    assert not store.finish(first["id"], "completed")
    assert store.claim()["id"] == first["id"]
    assert store.claim() is None
    with pytest.raises(ValueError):
        store.finish(first["id"], "queued")
    assert store.finish(first["id"], "completed", result="正常")
    assert not store.cancel(first["id"])
    done = store.get(first["id"])
    assert (done["status"], done["result"], done["error"]) == ("completed", "正常", None)
    for field in ("created_at", "started_at", "finished_at"):
        assert datetime.fromisoformat(done[field]).utcoffset() == timedelta(0)

    assert store.claim()["id"] == second["id"]
    assert store.finish(second["id"], "failed", error="未连接")
    assert store.get(second["id"])["error"] == "未连接"
    assert store.counts()["completed"] == store.counts()["failed"] == 1
    assert store.claim() is None


def test_cancel_prevents_late_result(store):
    running = store.enqueue("正在处理")
    waiting = store.enqueue("还在排队")
    store.claim()
    assert store.cancel(waiting["id"])
    assert store.cancel(running["id"])
    assert not store.cancel(running["id"])
    assert not store.finish(running["id"], "completed", result="迟到的结果")
    assert store.get(running["id"])["result"] is None
    assert store.get(waiting["id"])["started_at"] is None
    assert store.counts()["cancelled"] == 2
    assert store.claim() is None
    assert store.get("unknown") is None
    assert not store.cancel("unknown")


def test_running_task_stays_visible(store):
    store.enqueue("最早提交")
    active = store.claim()
    store.enqueue("排队中")
    latest = store.enqueue("最后提交")
    assert store.list_recent(limit=2) == [active, latest]
    assert store.list_recent(limit=0) == []
    store.finish(active["id"], "completed")
    assert store.list_recent(limit=1) == [latest]


def test_filtered_history_uses_insertion_order_when_timestamps_tie(store, monkeypatch):
    monkeypatch.setattr("allround.tasks._now", lambda: "2026-01-01T00:00:00+00:00")
    for name in ("A", "B", "C", "D"):
        task = store.enqueue(name)
        if name == "B":
            store.cancel(task["id"])
    active = store.claim()
    assert store.list_recent(limit=1) == [active]
    assert [t["text"] for t in store.list_recent(offset=1)] == ["D", "C", "B"]
    assert [t["text"] for t in store.list_recent(1, status="queued", offset=1)] == ["C"]
    assert store.list_recent(status="running", offset=1) == []


def test_restart_preserves_queue_without_replaying_active_work(tmp_path):
    path = tmp_path / "jobs.sqlite3"
    with closing(TaskStore(path)) as before:
        before.enqueue("可能已执行")
        pending = before.enqueue("未开始")
        active = before.claim()

    with closing(TaskStore(path)) as after:
        assert after.get(active["id"]) == active
        assert after.recover() == 1
        assert after.recover() == 0
        previous = after.get(active["id"])
        assert previous["status"] == "interrupted"
        assert previous["finished_at"] and previous["error"]
        assert after.claim()["id"] == pending["id"]


def test_two_connections_cannot_claim_different_tasks_concurrently(tmp_path):
    path = tmp_path / "shared.sqlite3"
    barrier = Barrier(2)

    def compete(connection):
        barrier.wait(timeout=5)
        return connection.claim()

    with closing(TaskStore(path)) as a, closing(TaskStore(path)) as b:
        first = a.enqueue("任务 A")
        a.enqueue("任务 B")
        with ThreadPoolExecutor(max_workers=2) as pool:
            claimed = list(pool.map(compete, (a, b)))
        assert [row["id"] for row in claimed if row] == [first["id"]]
        assert a.counts()["running"] == b.counts()["queued"] == 1


def test_upgrade_legacy_tasks_and_reopen_without_splitting_new_turns(tmp_path):
    path = tmp_path / "legacy.sqlite3"
    first, second = "a" * 32, "b" * 32
    with closing(sqlite3.connect(path, autocommit=True)) as legacy:
        legacy.execute("""
            CREATE TABLE tasks (
                seq INTEGER PRIMARY KEY, id TEXT NOT NULL UNIQUE, text TEXT NOT NULL,
                status TEXT NOT NULL, result TEXT, error TEXT, created_at TEXT NOT NULL,
                started_at TEXT, finished_at TEXT
            )
        """)
        legacy.executemany(
            "INSERT INTO tasks VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (1, first, "旧任务", "completed", "保留结果", None, "t1", "t2", "t3"),
                (2, second, "旧任务", "failed", None, "旧错误", "t4", "t5", "t6"),
            ],
        )
        legacy.execute("""
            CREATE TABLE task_events (
                id INTEGER PRIMARY KEY, task_id TEXT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
                kind TEXT NOT NULL, message TEXT NOT NULL, created_at TEXT NOT NULL
            )
        """)
        legacy.execute("INSERT INTO task_events VALUES (1, ?, 'model', '旧摘要', 't5')", (second,))
    with closing(TaskStore(path)) as db:
        assert [c["id"] for c in db.conversations()] == [second, first]
        assert db.events(second)[0]["has_reasoning"] is False
        assert db.reasoning(second, 1) is None
        assert db.conversation_title(first) == "旧任务"
        assert db.rename_conversation(first, "恢复的会话") == "恢复的会话"
        assert db.archive_conversation(first, True)
        assert [c["id"] for c in db.conversations()] == [second]
        assert db.get(first)["result"] == "保留结果"
        assert db.get(second)["error"] == "旧错误"
        assert db.get(second)["finished_at"] == "t6"
        new = db.enqueue("继续旧会话", conversation_id=first)
        assert db.claim()["id"] == new["id"]
        assert db.add_event(new["id"], "step", "正在处理")
        assert db.add_event(new["id"], "model", "摘要", reasoning="SYNTHETIC_1")
    with closing(TaskStore(path)) as db:
        assert len(db.conversations()) == 2
        assert db.conversation_title(first) == "恢复的会话"
        assert db.active_task()["conversation_id"] == first
        assert db.recover() == 1
        previous, resumed = db.conversation(first)
        assert previous["id"] == first and previous["events"] == []
        assert resumed["status"] == "interrupted"
        assert resumed["events"][0]["message"] == "正在处理"
        assert resumed["events"][1]["has_reasoning"] is True
        assert db.reasoning(new["id"], resumed["events"][1]["id"]) == "SYNTHETIC_1"
        assert db.active_task() is None


def test_conversation_order_search_and_pagination(store, monkeypatch):
    monkeypatch.setattr("allround.tasks._now", lambda: "2026-01-01T00:00:00+00:00")
    first = store.enqueue("主问题" * 25)
    cid = first["conversation_id"]
    assert cid == first["id"] and len(cid) == 32
    other = store.enqueue("另一会话")
    store.claim()
    store.finish(first["id"], "completed", result="任务 ABC_10% 结束")
    for i in range(31):
        store.enqueue(f"第{i}轮", cid)
    summaries = store.conversations()
    assert [c["id"] for c in summaries] == [cid, other["id"]]
    assert summaries[0] == {
        "id": cid,
        "target": "windows",
        "serial": "",
        "title": first["text"][:40],
        "updated_at": first["created_at"],
        "status": "queued",
        "task_count": 32,
        "last_text": "第30轮",
        "archived": False,
    }
    assert store.conversations(limit=1, offset=1) == summaries[1:]
    assert store.conversations(query="第5轮") == summaries[:1]
    assert store.conversations(query="abc_10%") == summaries[:1]
    assert store.conversations(query="%") == summaries[:1]
    assert store.conversations(query="没有匹配") == []
    page = store.conversation(cid)
    assert [t["text"] for t in page] == [f"第{i}轮" for i in range(1, 31)]
    earlier = store.conversation(cid, before=page[0]["id"])
    assert [t["text"] for t in earlier] == [first["text"], "第0轮"]
    assert store.conversation(cid, before=other["id"]) == []
    assert store.conversation(cid, before="unknown") == []
    assert store.conversation("unknown") == []
    for invalid in ("missing", "0" * 32, page[0]["id"]):
        with pytest.raises(ValueError):
            store.enqueue("无效会话", invalid)


def test_events_only_for_running_task_and_scoped_to_each_turn(store):
    first = store.enqueue("第一轮")["id"]
    second = store.enqueue("第二轮", first)["id"]
    assert not store.add_event(first, "action", "尚未开始")
    assert store.claim() == store.active_task()
    assert store.add_event(first, "action", "检查")
    assert store.add_event(first, "reply", "就绪")
    assert store.finish(first, "completed")
    assert not store.add_event(first, "reply", "迟到")
    store.claim()
    assert store.add_event(second, "action", "开始")
    assert store.cancel(second)
    assert not store.add_event(second, "reply", "已取消")
    a, b = store.conversation(first)
    assert a["events"] == store.events(first)
    assert b["events"] == store.events(second)
    assert [item["message"] for item in a["events"]] == ["检查", "就绪"]
    assert [item["message"] for item in b["events"]] == ["开始"]
    assert a["events"][0]["id"] < a["events"][1]["id"] < b["events"][0]["id"]
    assert set(a["events"][0]) == {"id", "kind", "message", "created_at"}
    assert "events" not in store.list_recent()[0]


def test_model_detail_is_separate_from_task_history_and_scoped_to_its_owner(store):
    first = store.enqueue("第一轮")["id"]
    second = store.enqueue("第二轮", first)["id"]
    store.claim()
    assert store.add_event(first, "action", "模拟操作", reasoning="SYNTHETIC_A")
    assert store.add_event(first, "model", "模型摘要", reasoning=" \n ")
    marker = "SYNTHETIC_B\nSYNTHETIC_C"
    assert store.add_event(first, "model", "模型摘要", reasoning=marker)
    action, empty, model = store.events(first)
    assert "has_reasoning" not in action and store.reasoning(first, action["id"]) is None
    assert empty["has_reasoning"] is False and store.reasoning(first, empty["id"]) is None
    assert model["has_reasoning"] is True and "reasoning" not in model
    assert store.conversation(first)[0]["events"] == [action, empty, model]
    assert store.reasoning(first, model["id"]) == marker
    assert store.reasoning(second, model["id"]) is None
    assert store.conversations(query="SYNTHETIC") == []
    store.finish(first, "completed")
    store.cancel(second)
    assert store.delete_conversation(first)
    assert store.reasoning(first, model["id"]) is None


def test_archive_filters_whole_threads_before_search_and_pagination(store):
    a = store.enqueue("首轮")["id"]
    b = store.enqueue("另一组")["id"]
    assert store.rename_conversation(a, "会话标题")
    assert store.claim()["id"] == a
    store.finish(a, "completed", result="结果关键字")
    store.enqueue("来自第二轮的内容", a)
    c = store.enqueue("独立记录")["id"]
    assert store.archive_conversation(a, True)
    assert store.archive_conversation(c, True)
    assert store.archive_conversation(c, True)
    assert [row["id"] for row in store.conversations(limit=1)] == [b]
    assert store.conversations(query="第二轮") == []
    assert store.conversations(archived=True, limit=1)[0]["id"] == c
    [entry] = store.conversations(archived=True, offset=1)
    assert entry["id"] == a and entry["archived"] is True
    assert entry["task_count"] == 2 and entry["last_text"] == "来自第二轮的内容"
    for query in ("标题", "首轮", "第二轮", "结果关键字"):
        assert store.conversations(archived=True, query=query) == [entry]
    assert not store.archive_conversation("missing", True)
    with pytest.raises(ValueError):
        store.archive_conversation(b, 1)
    with pytest.raises(ValueError):
        store.enqueue("无效设备", a, target="android", serial="test-phone")
    assert store.conversation_info(a)["archived"] is True
    assert not store.delete_conversation(a)
    assert store.archive_conversation(a, False)
    assert store.conversation_info(a)["archived"] is False
    assert [row["id"] for row in store.conversations()] == [a, b]


def test_conversation_delete_is_guarded_and_removes_only_its_own_history(store):
    cid = store.enqueue("第一轮")["id"]
    assert store.rename_conversation(cid, "工作计划") == "工作计划"
    store.claim()
    assert store.add_event(cid, "reply", "第一步")
    store.finish(cid, "completed")
    second = store.enqueue("继续", cid)["id"]
    other = store.enqueue("另一个会话")["id"]
    assert not store.delete_conversation(cid)  # queued follow-up
    store.claim()
    assert not store.delete_conversation(cid)  # still running
    assert store.conversation_title(cid) == "工作计划"
    assert len(store.conversation(cid)) == 2
    assert store.add_event(second, "action", "第二步")
    store.finish(second, "failed", error="测试失败")
    store.claim()
    store.add_event(other, "action", "其他记录")
    untouched = store.conversation(other)
    assert store.delete_conversation(cid)
    assert store.get(cid) is store.get(second) is store.conversation_title(cid) is None
    assert store.events(cid) == store.events(second) == []
    assert store.conversations(query="工作计划") == []
    assert not store.delete_conversation(cid)
    assert store.conversation(other) == untouched


def test_batch_handles_legacy_ids_multiple_turns_and_auto_restore(tmp_path):
    path = tmp_path / "legacy.sqlite3"
    legacy = "a" * 32
    with closing(TaskStore(path)) as db:
        first = db.enqueue("旧会话首轮")["id"]
        second = db.enqueue("继续", first)["id"]
        other = db.enqueue("另一个会话")["id"]
    with closing(sqlite3.connect(path, autocommit=True)) as old:
        old.execute("UPDATE tasks SET conversation_id=? WHERE conversation_id=?", (legacy, first))
    with closing(TaskStore(path)) as db:
        ids = [other, legacy]
        db.rename_conversation(legacy, "旧标题")
        assert db.claim()["id"] == first
        assert db.add_event(first, "action", "已执行")
        previous = db.conversation(legacy)
        assert db.batch_conversations(ids, "archive") == 2
        assert db.batch_conversations(ids, "archive") == 2
        assert not db.conversations()
        assert [row["id"] for row in db.conversations(archived=True)] == ids
        assert db.conversation(legacy) == previous
        assert db.conversation_info(legacy)["archived"] is True
        with pytest.raises(ConversationsBusy, match="2 个会话"):
            db.batch_conversations(ids, "delete")
        assert db.batch_conversations(ids, "restore") == 2
        assert db.batch_conversations(ids, "restore") == 2
        assert not db.conversations(archived=True)
        db.batch_conversations(ids, "archive")
        final = db.enqueue("继续旧会话", legacy)["id"]
        assert [row["id"] for row in db.conversations()] == [legacy]
        assert db.conversation_title(legacy) == "旧标题"
        assert db.archive_conversation(legacy, True)
        assert db.archive_conversation(legacy, False)
        assert [row["id"] for row in db.conversations(archived=True)] == [other]
        assert db.finish(first, "completed")
        assert db.cancel(other)
        with pytest.raises(ConversationsBusy, match="1 个会话"):
            db.batch_conversations(ids, "delete")
        assert db.get(other) and db.events(first)
        assert db.cancel(second) and db.cancel(final)
        assert db.batch_conversations(ids, "delete") == 2
        assert db.list_recent() == db.events(first) == []


def test_batch_preserves_then_cascades_remote_and_schedule_records(store, monkeypatch):
    monkeypatch.setattr("allround.tasks.crypt", lambda data, purpose, decrypt=False: data)
    route = {"target": "windows", "serial": "", "text": "检查运行环境"}
    store.save_schedule("", {**route, "name": "例行检查"}, "t1")
    assert store.advance_schedule(store.schedules()[0], "t2", run_at="t1")
    scheduled = store.claim()["id"]
    assert store.finish(scheduled, "completed")
    mail = {
        **route, "id": "b" * 32, "message_id": "m", "sender": "a@example.org", "files": True, "reply": True,
    }
    assert store.record_mail("mail", 1, 1, mail)
    assert store.claim()["id"] == mail["id"]
    assert store.finish(mail["id"], "completed")
    wechat = {**route, "message_id": "w", "context": "ctx", "receipt": "已收到", "has_input": True}
    assert store.record_wechat("wx", "next", [wechat]) == 1
    chat = store.wechat_reply("wx")["task_id"]
    ids = [mail["id"], chat, scheduled]
    assert store.batch_conversations(ids, "archive") == 3
    assert store.next_reply()["task_id"] == mail["id"]
    assert store.wechat_reply("wx")["task_id"] == chat
    assert store.schedules()[0]["history"][0]["task_id"] == scheduled
    assert store.batch_conversations(ids, "delete") == 3
    assert not store.next_reply() and not store.wechat_reply("wx")
    assert store.mail_cursor("mail") == (1, 1)
    assert store.wechat_seen("wx", "w") and store.wechat_cursor("wx") == "next"
    assert store.schedules()[0]["next_run"] == "t2" and not store.schedules()[0]["history"]
    assert store.record_wechat("wx", "after", [wechat, {**wechat, "message_id": "w2"}]) == 1
    assert store.list_recent()[0]["conversation_id"] != chat


def test_batch_delete_cannot_race_a_follow_up_on_a_second_connection(tmp_path):
    path = tmp_path / "shared.sqlite3"
    with closing(TaskStore(path)) as db, closing(TaskStore(path)) as sender:
        ids = [db.enqueue(text)["id"] for text in ("会话一", "会话二")]
        for cid in ids:
            assert db.cancel(cid)
        ready = Barrier(2, timeout=5)

        def follow_up():
            ready.wait()
            try:
                return sender.enqueue("继续", ids[1])
            except ValueError:
                return None  # Deletion committed first.

        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(follow_up)
            ready.wait()
            try:
                assert db.batch_conversations(ids, "delete") == 2
            except ConversationsBusy:
                assert future.result() == db.list_recent()[0]
                assert all(db.get(cid) for cid in ids)
            else:
                assert future.result() is None
                assert db.list_recent() == []


def test_last_finished_task_uses_completion_order_including_timestamp_ties(store, monkeypatch):
    monkeypatch.setattr("allround.tasks._now", lambda: "2026-01-01T00:00:00.000+00:00")
    older = store.enqueue("先提交")["id"]
    store.claim()
    newer = store.enqueue("后提交")["id"]
    assert store.last_finished_task() is None
    store.cancel(newer)
    assert store.last_finished_task()["id"] == newer
    store.finish(older, "completed", result="最新结果")
    assert store.list_recent(1)[0]["id"] == newer
    assert store.last_finished_task() == store.get(older)
