"""In-memory iLink client and agent with a real temporary task queue. Never contacts WeChat."""

import asyncio
import os
from contextlib import asynccontextmanager
from dataclasses import replace
from unittest.mock import AsyncMock, Mock, call
from uuid import UUID

import httpx
import pytest

from allround import tasks, wechat_progress
from allround.config import Settings
from allround.tasks import TaskStore
from allround.wechat_client import SessionExpired, WeChatError
from allround.wechat_service import Binding, WeChatService, _job, _result
from allround.worker import Worker

CFG = Binding(
    owner="test-owner", bot="test-bot", token="test-credential", base_url="https://example.invalid",
    enabled=True, serial="test-phone", epoch="binding-1", since=1000,
)


def item(text):
    return {"type": 1, "text_item": {"text": text}}


def message(text="查看屏幕尺寸", **changes):
    return {
        "from_user_id": CFG.owner, "to_user_id": CFG.bot, "create_time_ms": CFG.since,
        "message_type": 1, "message_state": 2, "message_id": 321, "context_token": "context-1",
        "item_list": [item(text)], **changes,
    }


def batch(*messages, cursor="new-cursor"):
    return {"msgs": list(messages), "get_updates_buf": cursor}


class Client:
    def __init__(self):
        self.incoming = asyncio.Queue()
        self.updates = AsyncMock(side_effect=self.receive)
        self.lifecycle = AsyncMock()
        self.ticket = AsyncMock(return_value="typing-ticket")
        self.typing = AsyncMock(spec=self.record_typing, side_effect=self.record_typing)
        self.progress = AsyncMock(side_effect=self.record_progress)
        self.send = AsyncMock(spec=self.record_send, side_effect=self.record_send)
        self.timeline = []
        self.reports = []

    async def record_typing(self, base_url, token, to, ticket, active):
        self.timeline.append(("typing", active))

    async def record_progress(self, base_url, token, to, context, run_id, call_id, name, status=None):
        self.timeline.append(("progress", status))
        self.reports.append((base_url, token, to, context, run_id, call_id, name, status))

    async def record_send(self, base_url, token, to, context, text, client_id, run_id):
        self.timeline.append(("send", run_id))

    async def receive(self, base_url, token, cursor, timeout):
        result = await self.incoming.get()
        if isinstance(result, Exception):
            raise result
        return result


@pytest.fixture(autouse=True)
def client(monkeypatch):
    fake = Client()
    monkeypatch.setattr(WeChatService, "_client", AsyncMock(return_value=fake))

    def deny(*args, **kwargs):
        pytest.fail("unexpected network request")

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", deny)
    if os.name != "nt":
        monkeypatch.setattr(tasks, "crypt", lambda data, purpose, **kwargs: data)
    return fake


def service(tmp_path, cfg=CFG):
    settings = Settings(live=True, data_root=tmp_path)
    store = TaskStore(settings.data_dir / "test.sqlite3")
    agent = Mock(run=AsyncMock(return_value="任务结果"), close=AsyncMock())
    app = WeChatService(settings, Worker(store, agent, 10, preview_enabled=False))
    app.cfg = cfg
    return app


@asynccontextmanager
async def running(app):
    app.worker.start()
    app.start()
    try:
        yield app
    finally:
        await app.close()
        await app.worker.close()
        app.store.close()


async def until(condition):
    async with asyncio.timeout(5):
        while not condition():
            await asyncio.sleep(0.01)


@pytest.mark.parametrize("changes", [
    {"from_user_id": "stranger"}, {"from_user_id": CFG.bot}, {"to_user_id": "other-bot"},
    {"group_id": "room"}, {"delete_time_ms": 1001}, {"message_type": 2},
    {"message_type": True}, {"message_type": 1.0}, {"message_state": 1}, {"message_state": 2.0},
    {"create_time_ms": CFG.since - 1}, {"create_time_ms": "1000"}, {"create_time_ms": None},
    {"message_id": None}, {"message_id": " "}, {"message_id": True}, {"message_id": "x" * 257},
    {"context_token": "x" * 16385}, {"context_token": {"bad": 1}}, {"context_token": "bad\x00"},
    {"item_list": None}, {"item_list": []}, {"item_list": [None]}, {"item_list": [item("\ud800")]},
    {"item_list": [item("bad\x00")]}, {"item_list": [item("text"), {"type": 2}]},
    {"item_list": [{"type": 1, "text_item": "not an object"}]},
    {"item_list": [{**item("x"), "type": True}]},
    {"item_list": [{**item("x"), "is_completed": False}]},
    {"item_list": [{**item("x"), "is_completed": 0}]},
])
def test_skip_untrusted_or_incomplete_messages(changes):
    assert _job(CFG, message(**changes)) is None


@pytest.mark.parametrize(("prefix", "target"), [
    ("", "windows"), ("电脑：", "windows"), ("WINDows  : ", "windows"),
    ("手机:", "android"), ("协同 ： ", "cooperative"),
])
def test_routes_and_multi_item_text_do_not_import_quoted_content(prefix, target):
    packet = message(
        message_id=None, client_id="fallback-id", item_list=[
            {**item(" " + prefix + "第一行"), "ref_msg": {"message_item": item("untrusted quote")}},
            item("第二行 "),
        ],
    )
    assert _job(CFG, packet) == {
        "message_id": "fallback-id", "context": "context-1", "text": "第一行\n第二行",
        "target": target, "serial": "" if target == "windows" else CFG.serial,
    }


@pytest.mark.parametrize("text", [" ", "手机：", "协同: 查询", "内容" * 1001])
def test_empty_oversized_or_unbound_phone_never_falls_back_to_windows(text):
    with pytest.raises(ValueError):
        _job(replace(CFG, serial=""), message(text))
    assert len(_job(CFG, message("电脑：" + "字" * 2000))["text"]) == 2000


def test_record_deduplicates_and_wakes_worker_only_for_new_jobs(tmp_path, client):
    app = service(tmp_path)
    app.worker.wake = Mock()
    try:
        def record(*messages, **kwargs):
            asyncio.run(app._record(CFG, batch(*messages, **kwargs), client))

        record(message(from_user_id="stranger"), message(" "), cursor="skipped")
        assert app.store.wechat_cursor(CFG.epoch) == "skipped"
        app.worker.wake.assert_not_called()
        record(message(" "), message(), message(), message("手机: 查询", message_id=2))
        record(message(), message(message_id=2), cursor="next")
        app.worker.wake.assert_called_once()
        assert app.store.wechat_cursor(CFG.epoch) == "next"
        phone, desktop = app.store.list_recent()
        assert phone["serial"] == CFG.serial and phone["text"] == "查询"
        assert desktop["target"] == "windows" and desktop["text"] == "查看屏幕尺寸"
        assert app.store.wechat_epoch(phone["id"]) == CFG.epoch
        local = app.store.enqueue("本地任务")
        app.check_task(phone)
        app.cfg = replace(CFG, serial="changed-phone")
        app.check_task(desktop)
        with pytest.raises(RuntimeError, match="手机"):
            app.check_task(phone)
        for cfg in (replace(CFG, enabled=False), replace(CFG, epoch="new"), Binding()):
            app.cfg = cfg
            app.check_task(local)
            with pytest.raises(RuntimeError):
                app.check_task(desktop)
    finally:
        app.store.close()


def test_disabled_queue_skips_stale_wechat_tasks_but_runs_local_tasks(tmp_path, client):
    async def check():
        app = service(tmp_path)
        await app._record(CFG, batch(message()), client)
        [stale] = app.store.list_recent()
        app.cfg = replace(CFG, enabled=False)
        local = app.store.enqueue("普通任务")
        async with running(app):
            await until(lambda: not app.worker.busy)
            assert app.store.get(stale["id"])["status"] == "failed"
            assert app.store.get(local["id"])["status"] == "completed"
            app.worker.engine.run.assert_awaited_once()
            assert app.worker.engine.run.await_args.args == ("普通任务",)
            client.updates.assert_not_awaited()
            client.send.assert_not_awaited()

    asyncio.run(check())


@pytest.mark.parametrize("failure", ["", "engine", "reply"])
def test_start_receive_original_context_reply_and_restart_without_replay(tmp_path, client, failure):
    async def check():
        app = service(tmp_path)
        incoming = message("协同：整理数据", context_token="reply-context")
        client.incoming.put_nowait(batch(message(from_user_id="other"), incoming, incoming))
        if failure == "engine":
            app.worker.engine.run.side_effect = RuntimeError("设备离线")
        if failure == "reply":
            client.send.side_effect = TimeoutError("private-error")
        async with running(app):
            await until(lambda: client.send.await_count)
            [task] = app.store.list_recent()
            assert task["status"] == ("failed" if failure == "engine" else "completed")
            app.worker.engine.run.assert_awaited_once()
            call = app.worker.engine.run.await_args
            assert call.args == ("整理数据",) and not call.kwargs["history"]
            assert call.kwargs["target"] == "cooperative" and call.kwargs["serial"] == CFG.serial
            expected = "任务失败。设备离线" if failure == "engine" else "任务结果"
            client.send.assert_awaited_once_with(
                CFG.base_url, CFG.token, CFG.owner, "reply-context", expected, "allround-" + task["id"],
                run_id=str(UUID(task["id"])),
            )
            assert app.store.wechat_reply(CFG.epoch) is None
            assert ("未能确认" if failure == "reply" else "已回复") in app.last_result
            assert all(v not in str(app.public()) for v in (CFG.token, "private-error", "reply-context"))
            assert client.updates.await_args_list[0].args[:3] == (CFG.base_url, CFG.token, "")
        client.updates.reset_mock()
        client.incoming.put_nowait(batch(incoming, cursor="after-restart"))
        async with running(service(tmp_path)) as resumed:
            await until(lambda: resumed.store.wechat_cursor(CFG.epoch) == "after-restart")
            assert client.updates.await_args_list[0].args[2] == "new-cursor"
            assert resumed.store.wechat_reply(CFG.epoch) is None
            assert len(resumed.store.list_recent()) == 1
            resumed.worker.engine.run.assert_not_awaited()
            client.send.assert_awaited_once()

    asyncio.run(check())


def test_wechat_follow_up_waits_for_current_action_and_keeps_progress(tmp_path, client):
    async def check():
        app = service(tmp_path)
        started, draining, release = asyncio.Event(), asyncio.Event(), asyncio.Event()

        async def execute(text, *, report, **kwargs):
            if not started.is_set():
                report("success", "已经输入了表头")
                started.set()
                try:
                    await asyncio.Event().wait()
                finally:
                    draining.set()
                    await release.wait()
            return "补充完成"

        agent = app.worker.engine.run
        agent.side_effect = execute
        async with running(app):
            client.incoming.put_nowait(batch(message("填写表格")))
            await asyncio.wait_for(started.wait(), 3)
            client.incoming.put_nowait(batch(
                message("改用英文", context_token="context-2", message_id=322), cursor="next"
            ))
            await asyncio.wait_for(draining.wait(), 3)
            assert agent.await_count == 1
            release.set()
            await until(lambda: client.send.await_count == 2)
            assert agent.await_count == 2
            last = agent.await_args
            assert "填写表格" in last.args[0] and "改用英文" in last.args[0]
            history = last.kwargs["history"]
            assert history[-1]["status"] == "interrupted"
            assert history[-1]["events"][-1]["message"] == "已经输入了表头"
            assert client.send.await_args.args[3:5] == ("context-2", "补充完成")
            assert len(app.store.conversations()) == 1

    asyncio.run(check())


@pytest.mark.parametrize("new", ["手机：继续查找", "/new", "duplicate"])
def test_other_route_reset_or_duplicate_does_not_interrupt(tmp_path, client, new):
    async def check():
        app = service(tmp_path)
        release = asyncio.Event()

        async def execute(*args, **kwargs):
            await release.wait()
            return "完成"

        app.worker.engine.run.side_effect = execute
        async with running(app):
            client.incoming.put_nowait(batch(message("原任务")))
            await until(lambda: app.worker.engine.run.await_count == 1)
            msg = message(new, message_id=321 if new == "duplicate" else 322)
            client.incoming.put_nowait(batch(msg, cursor="next"))
            await until(lambda: app.store.wechat_cursor(CFG.epoch) == "next")
            assert app.worker.stopping_id is None and app.store.active_task()["text"] == "原任务"
            release.set()
            await until(lambda: not app.worker.busy)
            assert all(t["status"] == "completed" for t in app.store.list_recent())

    asyncio.run(check())


def test_expired_session_ends_polling(tmp_path, client):
    async def check():
        client.incoming.put_nowait(SessionExpired("需要重新扫码"))
        async with running(service(tmp_path)) as app:
            await until(lambda: "重新扫码" in app.status)
            client.updates.assert_awaited_once()
            app.worker.engine.run.assert_not_awaited()
            client.send.assert_not_awaited()

    asyncio.run(check())


@pytest.mark.parametrize(("progress", "fail"), [(True, False), (True, True), (False, False)])
def test_lifecycle_is_opt_in_and_failures_do_not_block_receipts(tmp_path, client, progress, fail):
    async def check():
        if fail:
            client.lifecycle.side_effect = WeChatError("状态服务不可用")
        client.incoming.put_nowait(batch(message()))
        async with running(service(tmp_path, replace(CFG, progress=progress))) as app:
            await until(lambda: client.send.await_count)
            app.worker.engine.run.assert_awaited_once()
            client.send.assert_awaited_once()
            if progress:
                client.lifecycle.assert_awaited_once_with(CFG.base_url, CFG.token, True)
        if progress:
            assert client.lifecycle.await_args_list == [
                call(CFG.base_url, CFG.token, True), call(CFG.base_url, CFG.token, False),
            ]
        else:
            client.lifecycle.assert_not_awaited()

    asyncio.run(check())


def test_long_reply_respects_utf8_boundaries_and_points_to_local_result():
    job = {"status": "completed", "result": "结果" * 1500}
    receipt = _result(job)
    assert len(receipt.encode()) <= 3800 and "会话记录" in receipt
    assert "\ufffd" not in receipt and job["result"] == "结果" * 1500


@pytest.mark.parametrize("outcome", ["completed", "failed", "cancelled"])
def test_live_progress_pairs_action_and_task_before_final_reply(tmp_path, client, outcome):
    async def check():
        release = asyncio.Event()

        async def execute(text, *, report, **kwargs):
            report("action", "准备输入文字", detail="private-parameters")
            await release.wait()
            if outcome == "failed":
                raise RuntimeError("模拟执行失败")
            report("success", "已输入文字", detail="private-receipt")
            return "private-result"

        app = service(tmp_path)
        app.worker.engine.run.side_effect = execute
        client.incoming.put_nowait(batch(message("private-task")))
        async with running(app):
            assert app.public()["progress"] is True
            # A blocked operation must already be visible to the owner in real time.
            await until(lambda: len(client.reports) >= 2 and ("typing", True) in client.timeline)
            [task] = app.store.list_recent()
            assert task["status"] == "running"
            assert all(report[-1] is None for report in client.reports)
            client.send.assert_not_awaited()
            if outcome == "cancelled":
                assert app.worker.cancel(task["id"])
            else:
                release.set()
            await until(lambda: client.send.await_count)
            assert app.store.get(task["id"])["status"] == outcome
            run_id = str(UUID(task["id"]))
            assert client.timeline[-1] == ("send", run_id)
            client.ticket.assert_awaited_once_with(CFG.base_url, CFG.token, CFG.owner, "context-1")
            typing = [active for kind, active in client.timeline if kind == "typing"]
            assert typing == [True, False]
            client.typing.assert_has_awaits([
                call(CFG.base_url, CFG.token, CFG.owner, "typing-ticket", active) for active in typing
            ])

            pairs = {}
            for base, token, to, context, run, call_id, name, status in client.reports:
                assert (base, token, to, context, run) == (
                    CFG.base_url, CFG.token, CFG.owner, "context-1", run_id,
                )
                assert call_id and name
                pairs.setdefault(call_id, []).append((name, status))
            assert len(pairs) == 2
            assert {pair[0][0] for pair in pairs.values()} == {"电脑任务", "输入文字"}
            expected = {"completed": "completed", "failed": "failed", "cancelled": "blocked"}[outcome]
            for (start, pending), (end, state) in pairs.values():
                assert start == end and pending is None
                assert state == expected
            assert "private-" not in str(client.reports)
            assert "模拟执行失败" not in str(client.reports)
            client.send.assert_awaited_once()

    asyncio.run(check())


def test_typing_refresh_uses_same_ticket_and_stops_after_completion(tmp_path, client, monkeypatch):
    assert wechat_progress._REFRESH == 5
    monkeypatch.setattr(wechat_progress, "_REFRESH", 0.03)

    async def check():
        release = asyncio.Event()

        async def execute(text, *, report, **kwargs):
            report("action", "准备点击 (712, 853)")
            await release.wait()
            report("success", "已点击 (712, 853)")
            return "完成"

        app = service(tmp_path)
        app.worker.engine.run.side_effect = execute
        client.incoming.put_nowait(batch(message("手机：private-task")))
        async with running(app):
            await until(lambda: client.typing.await_count >= 3)
            assert all(active for kind, active in client.timeline if kind == "typing")
            client.send.assert_not_awaited()
            release.set()
            await until(lambda: client.send.await_count)
            count = client.typing.await_count
            await asyncio.sleep(wechat_progress._REFRESH * 2)
            assert client.typing.await_count == count
            client.ticket.assert_awaited_once_with(CFG.base_url, CFG.token, CFG.owner, "context-1")
            client.typing.assert_has_awaits([
                call(CFG.base_url, CFG.token, CFG.owner, "typing-ticket", active)
                for active in [True] * (count - 1) + [False]
            ])
            assert [entry[-2:] for entry in client.reports] == [
                ("手机任务", None), ("点击", None), ("点击", "completed"), ("手机任务", "completed"),
            ]
            assert client.timeline[-1][0] == "send"

    asyncio.run(check())


@pytest.mark.parametrize("fault", ["ticket", "typing", "progress"])
def test_progress_transport_failure_does_not_interrupt_agent_or_receipt(tmp_path, client, fault):
    async def check():
        app = service(tmp_path)
        getattr(client, fault).side_effect = TimeoutError("private-network-error")
        client.incoming.put_nowait(batch(message()))
        async with running(app):
            await until(lambda: client.send.await_count)
            assert getattr(client, fault).await_count
            app.worker.engine.run.assert_awaited_once()
            [task] = app.store.list_recent()
            assert task["status"] == "completed"
            client.send.assert_awaited_once()
            assert client.send.await_args.args[4] == "任务结果"
            assert "private-network-error" not in str(app.public())

    asyncio.run(check())


@pytest.mark.parametrize("local", [True, False])
def test_no_wechat_progress_for_local_jobs_or_disabled_progress(tmp_path, client, local):
    async def check():
        async def execute(text, *, report, **kwargs):
            report("action", "准备输入文字")
            report("success", "已输入文字")
            return "完成"

        app = service(tmp_path, replace(CFG, progress=local))
        app.worker.engine.run.side_effect = execute
        async with running(app):
            if local:
                app.worker.submit("本地任务")
                await until(lambda: not app.worker.busy)
                client.send.assert_not_awaited()
            else:
                assert app.public()["progress"] is False
                client.incoming.put_nowait(batch(message()))
                await until(lambda: client.send.await_count)
                client.send.assert_awaited_once()
            app.worker.engine.run.assert_awaited_once()
            client.ticket.assert_not_awaited()
            client.typing.assert_not_awaited()
            client.progress.assert_not_awaited()

    asyncio.run(check())
