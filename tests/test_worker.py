"""Task completion must wait for the desktop, even when cancellation races shutdown."""

import asyncio
import json
from contextlib import closing
from unittest.mock import AsyncMock

import pytest

from allround.tasks import TaskStore
from allround.worker import Worker


@pytest.fixture
def store(tmp_path):
    with closing(TaskStore(tmp_path / "tasks.sqlite3")) as db:
        yield db


class DrainingEngine:
    """Hold one in-flight operation open after cancel() until the test releases it."""

    def __init__(self):
        self.started = asyncio.Event()
        self.draining = asyncio.Event()
        self.release = asyncio.Event()
        self.next_started = asyncio.Event()
        self.cancel_count = 0

    async def run(self, text, *, history, report, on_model_call, on_model_preview=None):
        if text != "第一项":
            self.next_started.set()
            return "其他任务"
        self.emit_preview = on_model_preview
        if on_model_preview:
            on_model_preview(1, "动作生成", "delta", "SYNTHETIC_PREVIEW")
        self.started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            self.draining.set()
            await self.release.wait()
            self.cancel_count = asyncio.current_task().cancelling()
            report("warning", "收尾已完成")
            return "迟到的结果"

    async def close(self):
        pass


def test_cancel_is_not_terminal_until_native_action_drains(store):
    async def check():
        desktop = DrainingEngine()
        worker = Worker(store, desktop, timeout_s=60)
        worker.start()
        first = worker.submit("第一项")["id"]
        second = worker.submit("第二项")["id"]
        third = worker.submit("第三项")["id"]
        try:
            await asyncio.wait_for(desktop.started.wait(), 2)
            assert worker.cancel(third)
            assert store.get(third)["status"] == "cancelled"
            assert worker.stopping_id is None
            assert worker.cancel(first)
            assert worker.stopping_id == first
            await asyncio.wait_for(desktop.draining.wait(), 2)
            assert worker.cancel(first)
            assert store.get(first)["status"] == "running"
            assert store.get(first)["finished_at"] is None
            assert worker.busy and not desktop.next_started.is_set()
            assert store.get(second)["status"] == "queued"
            desktop.release.set()
            await asyncio.wait_for(desktop.next_started.wait(), 2)
            assert desktop.cancel_count == 1
            assert worker.stopping_id is None
            assert not worker.cancel(first)
            finished = store.get(first)
            assert finished["status"] == "cancelled" and finished["finished_at"]
            assert finished["result"] is None
            assert store.events(first)[-1]["message"] == "收尾已完成"
        finally:
            desktop.release.set()
            await worker.close()

    asyncio.run(check())


def test_preview_clears_before_cancelled_action_finishes_draining(store):
    async def check():
        desktop = DrainingEngine()
        worker = Worker(store, desktop, timeout_s=30)
        worker.start()
        first = worker.submit("第一项")["id"]
        try:
            await asyncio.wait_for(desktop.started.wait(), 2)
            stream = worker.preview.stream()
            assert b"SYNTHETIC_PREVIEW" in await anext(stream)
            assert worker.cancel(first)
            await asyncio.wait_for(desktop.draining.wait(), 2)
            assert store.get(first)["status"] == "running"
            desktop.emit_preview(1, "动作生成", "done", "LATE_SYNTHETIC")
            frame = json.loads((await anext(stream)).removeprefix(b"data: "))
            assert frame["task_id"] == first and frame["state"] == "clear"
            assert frame["text"] == ""
            assert store.events(first) == []
            worker.request_stop()
            assert await anext(stream, None) is None
        finally:
            desktop.release.set()
            await worker.close()

    asyncio.run(check())


def test_short_model_reply_reaches_waiting_reader_before_clear(store):
    async def check():
        desktop = AsyncMock()

        async def quick_reply(text, *, on_model_preview, **kwargs):
            on_model_preview(1, "动作生成", "start", "")
            on_model_preview(1, "动作生成", "delta", "SYNTHETIC_FAST")
            on_model_preview(1, "动作生成", "done", "SYNTHETIC_FAST")
            return "完成"

        desktop.run.side_effect = quick_reply
        worker = Worker(store, desktop, timeout_s=30)
        worker.start()
        stream = worker.preview.stream()
        try:
            await anext(stream)  # Initial idle snapshot.
            task = worker.submit("短任务")
            frames = []
            async with asyncio.timeout(1):
                async for chunk in stream:
                    if chunk.startswith(b"data: "):
                        frame = json.loads(chunk[6:])
                        assert frame["task_id"] == task["id"]
                        frames.append((frame["state"], frame["text"]))
                        if frame["state"] == "clear":
                            break
            assert frames == [("start", ""), ("done", "SYNTHETIC_FAST"), ("clear", "")]
        finally:
            await stream.aclose()
            await worker.close()

    asyncio.run(check())


@pytest.mark.parametrize(
    ("source", "expected"), [("user", "cancelled"), ("shutdown", "interrupted"), ("timeout", "failed")]
)
def test_first_stop_reason_wins_during_cleanup(store, source, expected):
    async def check():
        desktop = DrainingEngine()
        worker = Worker(store, desktop, timeout_s=0.05 if source == "timeout" else 60)
        worker.start()
        target = worker.submit("第一项")["id"]
        try:
            await asyncio.wait_for(desktop.started.wait(), 2)
            if source == "user":
                assert worker.cancel(target)
            elif source == "shutdown":
                worker.request_stop()
            await asyncio.wait_for(desktop.draining.wait(), 2)
            worker.request_stop()
            assert worker.cancel(target)
            assert worker.stopping_id == target and worker.busy
            assert store.get(target)["status"] == "running"
        finally:
            desktop.release.set()
            await worker.close()
        assert desktop.cancel_count == 1
        assert worker.stopping_id is None and not worker.busy
        task = store.get(target)
        assert task["status"] == expected and task["result"] is None
        if source == "timeout":
            assert "超时" in task["error"]

    asyncio.run(check())


def test_cancellation_cannot_replace_an_already_returned_result(store):
    async def check():
        attempted = []
        desktop = AsyncMock()

        async def done(*args, **kwargs):
            # Run before the worker has had a chance to persist the returned value.
            asyncio.get_running_loop().call_soon(lambda: attempted.append(worker.cancel(task_id)))
            return "已返回"

        desktop.run.side_effect = done
        worker = Worker(store, desktop, timeout_s=60)
        worker.start()
        task_id = worker.submit("第一项")["id"]
        async with asyncio.timeout(2):
            while worker.busy:
                await asyncio.sleep(0)
        await worker.close()
        assert attempted == [False]
        assert store.get(task_id)["status"] == "completed"
        assert store.get(task_id)["result"] == "已返回"

    asyncio.run(check())
