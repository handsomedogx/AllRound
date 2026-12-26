"""Wall time and the execution engine are simulated. All queues use temporary SQLite files."""

import asyncio
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime
from threading import Barrier
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from allround import scheduler
from allround.scheduler import Scheduler
from allround.tasks import TaskStore
from allround.worker import Worker

DAILY = {
    "action": "save", "name": "每天检查", "text": "检查运行环境", "frequency": "daily", "time": "10:00",
    "target": "windows", "serial": "", "enabled": True,
}
ONCE = {**DAILY, "frequency": "once", "date": "2026-01-05"}
INTERVAL = {**DAILY, "frequency": "interval", "time": "", "interval_minutes": 15}


@pytest.fixture
def clock(monkeypatch):
    state = SimpleNamespace(now=datetime(2026, 1, 5, 9, 30, 17))  # Monday, workstation local time.
    monkeypatch.setattr(scheduler, "_now", lambda: state.now)
    return state


def _scheduler(store, *, live=True):
    return Scheduler(SimpleNamespace(store=store, ready=True, wake=Mock()), live=live)


@pytest.fixture
def app(tmp_path, clock):
    with closing(TaskStore(tmp_path / "tasks.sqlite3")) as store:
        yield _scheduler(store)


def _one(app, data=None):
    entry, = app.handle(data)["schedules"]
    return entry


def test_once_survives_shutdown_fires_once_while_busy_and_tracks_the_real_conversation(tmp_path, clock):
    path = tmp_path / "persistent.sqlite3"
    with closing(TaskStore(path)) as store:
        app = _scheduler(store)
        assert app.handle() == {"schedules": []}
        created = _one(app, ONCE)
        assert created["enabled"] and created["next_run"] == "2026-01-05T10:00:00"
        assert not created["history"] and created["last_task_id"] == created["last_run"] == ""
        app.tick()
        assert not store.list_recent()
    clock.now = datetime(2026, 1, 9, 11)
    with closing(TaskStore(path)) as store:
        app = _scheduler(store)
        active = store.enqueue("桌面已有任务")
        assert store.claim()["id"] == active["id"]
        app.tick()
        app.tick()
        app.worker.wake.assert_called_once_with()
        fired = _one(app)
        assert not fired["enabled"] and not fired["next_run"]
        assert fired["last_run"] == "2026-01-09T11:00:00" and fired["last_status"] == "queued"
        task_id = fired["last_task_id"]
        task = store.get(task_id)
        assert task["conversation_id"] == task_id and task["text"] == DAILY["text"]
        assert store.conversation_title(task_id) == "定时 · 每天检查"
        assert store.finish(active["id"], "completed")
        assert store.claim()["id"] == task_id and _one(app)["last_status"] == "running"
        assert store.finish(task_id, "completed", result="完成")
        assert _one(app)["history"] == [{"task_id": task_id, "status": "completed", "run": fired["last_run"]}]
    with closing(TaskStore(path)) as store:
        app = _scheduler(store)
        app.tick()
        assert len(store.list_recent()) == 2
        assert _one(app)["last_task_id"] == task_id
        with pytest.raises(ValueError, match="未来"):
            app.handle({"action": "resume", "id": created["id"]})


@pytest.mark.parametrize("config, expected, next_time", [
    (DAILY, "2026-01-05T10:00:00", "2026-01-15T10:00:00"),
    ({**DAILY, "time": "09:30"}, "2026-01-06T09:30:00", "2026-01-15T09:30:00"),
    ({**DAILY, "frequency": "weekly", "weekdays": [4, 1]}, "2026-01-05T10:00:00", "2026-01-15T10:00:00"),
    ({**DAILY, "frequency": "weekly", "weekdays": [1]}, "2026-01-05T10:00:00", "2026-01-19T10:00:00"),
    ({**DAILY, "frequency": "weekly", "weekdays": [7]}, "2026-01-11T10:00:00", "2026-01-18T10:00:00"),
    (INTERVAL, "2026-01-05T09:45:17", "2026-01-14T11:15:17"),
])
def test_missed_recurrences_coalesce_and_keep_original_cadence(app, clock, config, expected, next_time):
    saved = _one(app, config)
    assert saved["next_run"] == expected
    assert saved["weekdays"] == sorted(config.get("weekdays", []))
    clock.now = datetime(2026, 1, 14, 11, 5, 30)
    app.tick()
    app.tick()
    assert len(app.store.list_recent()) == 1 and _one(app)["next_run"] == next_time
    clock.now = datetime.fromisoformat(next_time)
    app.tick()
    assert len(app.store.list_recent()) == 2
    clock.now = datetime(2026, 1, 14, 11, 5, 30)
    app.tick()
    assert len(app.store.list_recent()) == 2


def test_pause_manual_run_resume_and_edit_leave_existing_queue_entries_unchanged(app, clock):
    first = _one(app, {**INTERVAL, "target": "android", "serial": "phone-1"})
    key = first["id"]
    assert not _one(app, {"action": "pause", "id": key})["next_run"]
    clock.now = datetime(2026, 1, 6, 15, 1, 42)
    app.tick()
    assert not app.store.list_recent()
    manual = _one(app, {"action": "run", "id": key})
    assert not manual["enabled"] and manual["last_status"] == "queued"
    assert _one(app, {"action": "resume", "id": key})["next_run"] == "2026-01-06T15:16:42"
    clock.now = datetime(2026, 1, 6, 15, 4)
    assert _one(app, {"action": "resume", "id": key})["next_run"] == "2026-01-06T15:16:42"
    assert _one(app, {"action": "run", "id": key})["next_run"] == "2026-01-06T15:16:42"
    second = _one(app, {
        **DAILY, "id": key, "text": "新要求", "target": "cooperative", "serial": "192.168.0.3:33455",
    })
    assert second["next_run"] == "2026-01-07T10:00:00" and len(second["history"]) == 2
    clock.now = datetime(2026, 1, 7, 10)
    app.tick()
    new, before, original = app.store.list_recent()
    assert len({task["conversation_id"] for task in (new, before, original)}) == 3
    assert (new["target"], new["serial"], new["text"]) == ("cooperative", "192.168.0.3:33455", "新要求")
    assert original["id"] == manual["last_task_id"]
    for old in (before, original):
        assert (old["target"], old["serial"], old["text"]) == ("android", "phone-1", DAILY["text"])
    assert app.handle({"action": "delete", "id": key}) == {"schedules": []}
    assert len(app.store.list_recent()) == 3
    with pytest.raises(ValueError, match="不存在"):
        app.handle({**DAILY, "id": key})


def test_history_is_bounded_and_deleted_conversations_have_no_dangling_links(app):
    key = _one(app, DAILY)["id"]
    ids = []
    for _ in range(12):
        recent = _one(app, {"action": "run", "id": key})
        ids.append(recent["last_task_id"])
        assert app.store.cancel(ids[-1])
    assert [row["task_id"] for row in _one(app)["history"]] == ids[::-1][:10]
    assert app.store.delete_conversation(ids[-1])
    assert _one(app)["last_task_id"] == ids[-2] and _one(app)["last_status"] == "cancelled"


def test_full_queue_preserves_overdue_trigger_and_manual_run_fails_cleanly(app, clock):
    key = _one(app, ONCE)["id"]
    jobs = [app.store.enqueue(str(i)) for i in range(50)]
    clock.now = datetime(2026, 1, 5, 10)
    app.tick()
    with pytest.raises(RuntimeError, match="已满"):
        app.handle({"action": "run", "id": key})
    assert _one(app)["enabled"] and not _one(app)["history"]
    app.store.cancel(jobs[0]["id"])
    app.tick()
    assert app.store.counts()["queued"] == 50
    assert not _one(app)["enabled"]
    app.worker.wake.assert_called_once()


def test_transaction_rolls_back_if_an_insert_fails_and_retry_enqueues_once(app, clock, monkeypatch):
    original = app.store.enqueue

    def fail_after_insert(*args, **kwargs):
        original(*args, **kwargs)
        raise sqlite3.OperationalError("private-error")

    entry = _one(app, ONCE)
    clock.now = datetime(2026, 1, 5, 10)
    with monkeypatch.context() as mp:
        mp.setattr(app.store, "enqueue", fail_after_insert)
        with pytest.raises(sqlite3.OperationalError):
            app.tick()
        with pytest.raises(RuntimeError, match="无法读写") as exc:
            app.handle({"action": "run", "id": entry["id"]})
        assert "private-error" not in str(exc.value)
    assert not app.store.list_recent() and _one(app) == entry
    app.tick()
    assert len(app.store.list_recent()) == 1 and not _one(app)["enabled"]


def test_two_connections_reading_the_same_due_row_enqueue_only_once(tmp_path, clock, monkeypatch):
    path = tmp_path / "shared.sqlite3"
    barrier = Barrier(2)

    def pause_after_read(read):
        def paused(**kwargs):
            rows = read(**kwargs)
            if "due" in kwargs:
                barrier.wait(timeout=5)
            return rows
        return paused

    with closing(TaskStore(path)) as one, closing(TaskStore(path)) as two:
        first, second = _scheduler(one), _scheduler(two)
        first.handle(DAILY)
        clock.now = datetime(2026, 1, 5, 10)
        for store in (one, two):
            monkeypatch.setattr(store, "schedules", pause_after_read(store.schedules))
        with ThreadPoolExecutor(max_workers=2) as workers:
            list(workers.map(lambda instance: instance.tick(), (first, second)))
        assert len(one.list_recent()) == len(_one(second)["history"]) == 1
        assert first.worker.wake.call_count + second.worker.wake.call_count == 1


def test_local_mode_checks_both_save_and_execution_and_rejects_unavailable_worker(app, clock):
    local = _scheduler(app.store, live=False)
    for bad in ({"text": "任意模型指令"}, {"target": "android", "serial": "phone"}):
        with pytest.raises(ValueError, match="内置指令"):
            local.handle({**DAILY, **bad})
    entry = _one(app, {**DAILY, "target": "cooperative", "serial": "phone"})
    with pytest.raises(ValueError, match="内置指令"):
        local.handle({"action": "run", "id": entry["id"]})
    clock.now = datetime(2026, 1, 5, 10)
    local.tick()
    assert not _one(local)["enabled"] and not local.store.list_recent()
    local.handle({**DAILY, "id": entry["id"], "text": "打开计算器"})
    local.worker.ready = False
    with pytest.raises(RuntimeError, match="未就绪"):
        local.handle({"action": "run", "id": entry["id"]})
    clock.now = datetime(2026, 1, 6, 10)
    local.tick()
    assert not local.store.list_recent()
    local.worker.ready = True
    local.tick()
    assert local.store.list_recent()[0]["text"] == "打开计算器"


@pytest.mark.parametrize("bad", [
    {"enabled": 1}, {"name": " "}, {"name": "x" * 81}, {"name": "bad\nname"},
    {"text": "\x00"}, {"text": "\ud800"}, {"text": "x" * 2001}, {"text": " "},
    {"frequency": "monthly"}, {"time": "1:10"}, {"time": "24:00"}, {"time": "20:60"},
    {"time": "12:00:00"}, {"time": None}, {"date": "2026-02-01"}, {"weekdays": [2]},
    {"frequency": "once", "date": "2026-02-29"}, {"frequency": "once", "date": "20260107"},
    {"frequency": "once", "date": "2026-01-01"}, {"frequency": "weekly", "weekdays": []},
    {"frequency": "weekly", "weekdays": [0, 7]}, {"frequency": "weekly", "weekdays": [True]},
    {"frequency": "weekly", "weekdays": [5, 5]}, {"frequency": "weekly", "weekdays": "12"},
    {"frequency": "interval", "time": "", "interval_minutes": True},
    {"frequency": "interval", "time": "", "interval_minutes": 0},
    {"frequency": "interval", "time": "", "interval_minutes": 525601},
    {"target": "phone"}, {"target": "android"}, {"target": "cooperative", "serial": "adb;command"},
    {"serial": "unexpected"}, {"id": "bad"}, {"action": "run"}, {"action": []},
])
def test_invalid_configuration_never_persists_or_enqueues(app, bad):
    with pytest.raises(ValueError):
        app.handle({**DAILY, **bad})
    assert app.handle() == {"schedules": []} and not app.store.list_recent()


def test_scheduler_lifecycle_wakes_real_worker_for_overdue_task(tmp_path, clock):
    async def run():
        with closing(TaskStore(tmp_path / "worker.sqlite3")) as store:
            engine = Mock(run=AsyncMock(return_value="已执行"), close=AsyncMock())
            worker = Worker(store, engine, 10, preview_enabled=False)
            app = Scheduler(worker, live=False)
            app.handle(ONCE)
            clock.now = datetime(2026, 1, 5, 10)
            worker.start()
            try:
                app.start()
                app.start()
                async with asyncio.timeout(3):
                    while _one(app)["last_status"] != "completed":
                        await asyncio.sleep(0.01)
                engine.run.assert_awaited_once()
                assert engine.run.await_args.args == (ONCE["text"],)
                assert not engine.run.await_args.kwargs["history"]
            finally:
                await app.close()
                await app.close()
                await worker.close()

    asyncio.run(run())
