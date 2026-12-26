"""Local console integration tests with no device access or provider calls."""

import asyncio
import json
import sqlite3
import time
from contextlib import closing
from threading import Event

import pytest
from starlette.testclient import TestClient

from allround import preview
from allround.api import create_app
from allround.config import BASE_URL, ModelConfig, Settings
from allround.tasks import TaskStore


class TestDesktop:
    __test__ = False
    version = "test"

    def __init__(self):
        self.started = Event()
        self.release = Event()
        self.executed = []
        self.histories = []
        self.closed = False

    def screen_size(self):
        return {"width": 1366, "height": 768}

    async def run(self, text, *, history, report, on_model_call, on_model_preview=None):
        self.executed.append(text)
        self.histories.append(history)
        report("planning", "正在等待模型返回操作")
        if text == "检查运行环境":
            self.started.set()
            while not self.release.is_set():
                await asyncio.sleep(0.005)
        if text == "测试任务链路":
            raise RuntimeError("模拟模型不可用")
        return text + " 成功"

    async def close(self):
        self.closed = True


def client_for(root, desktop, *, live=False, shutdown=None, timeout=3.0, record_reasoning=True):
    config = Settings(
        data_root=root, live=live, token="secret", model="test" if live else "",
        timeout_s=timeout, record_reasoning=record_reasoning,
    )
    return TestClient(
        create_app(config, engine=desktop, shutdown=shutdown),
        base_url=BASE_URL,
        headers={"X-AllRound": "1", "X-AllRound-Mode": config.mode},
    )


def submit(client, text):
    response = client.post("/api/tasks", json={"text": text})
    assert response.status_code == 202, response.text
    return "/api/tasks/" + response.json()["id"]


def wait_for(client, path, expected_status):
    for _ in range(100):
        item = client.get(path).json()
        if item["status"] == expected_status:
            return item
        time.sleep(0.01)
    pytest.fail(f"Expected {expected_status}, got {item}")


def test_stop_cancel_retry_and_restart(tmp_path):
    desktop = TestDesktop()
    with client_for(tmp_path, desktop) as client:
        for path in ("/", "/app.js", "/style.css", "/api/status"):
            response = client.get(path)
            assert response.status_code == 200
            assert response.headers["cache-control"] == "no-store"
            assert "secret" not in response.text
        assert client.get("/api/status").json()["mode"] == "local"
        first = submit(client, "检查运行环境")
        assert desktop.started.wait(1)
        second = submit(client, "查看屏幕尺寸")
        assert client.get(second).json()["status"] == "queued"
        assert client.post(second + "/retry", json={}).status_code == 409
        assert client.post(second + "/cancel", json={}).json()["status"] == "cancelled"
        cancellation = client.post(first + "/cancel", json={})
        assert cancellation.status_code == 202 and cancellation.json()["stopping"]
        wait_for(client, first, "cancelled")
        other = client.post(second + "/retry", json={})
        assert other.status_code == 202
        retried = "/api/tasks/" + other.json()["id"]
        assert wait_for(client, retried, "completed")["result"] == "查看屏幕尺寸 成功"
        assert client.post(retried + "/cancel", json={}).status_code == 409
        assert client.get("/api/tasks/missing").status_code == 404
        assert desktop.executed == ["检查运行环境", "查看屏幕尺寸"]
    assert desktop.closed
    with client_for(tmp_path, TestDesktop()) as client:
        assert len(client.get("/api/tasks").json()["tasks"]) == 3
        assert client.get(retried).json()["status"] == "completed"
    with client_for(tmp_path, TestDesktop(), live=True) as client:
        assert client.get("/api/tasks").json()["tasks"] == []
        arbitrary = submit(client, "普通文字任务")
        wait_for(client, arbitrary, "completed")


def test_error_and_timeout_do_not_block_queue(tmp_path):
    with client_for(tmp_path, TestDesktop(), timeout=0.08) as client:
        timeout = submit(client, "检查运行环境")
        error = submit(client, "测试任务链路")
        success = submit(client, "查看屏幕尺寸")
        assert "超时" in wait_for(client, timeout, "failed")["error"]
        assert "模拟模型不可用" == wait_for(client, error, "failed")["error"]
        wait_for(client, success, "completed")


def test_stopping_stays_visible_until_desktop_is_released(tmp_path):
    drained = Event()

    class SlowDesktop(TestDesktop):
        async def run(self, text, *, history, report, on_model_call, on_model_preview=None):
            try:
                return await super().run(
                    text, history=history, report=report, on_model_call=on_model_call
                )
            except asyncio.CancelledError:
                while not drained.is_set():
                    await asyncio.sleep(0.005)
                raise

    desktop = SlowDesktop()
    with client_for(tmp_path, desktop) as client:
        first = submit(client, "检查运行环境")
        assert desktop.started.wait(1)
        task = client.get(first).json()
        assert client.get("/api/status").json()["last_finished_task"] is None
        second = submit(client, "查看屏幕尺寸")
        assert client.post(second + "/cancel", json={}).status_code == 200
        try:
            for _ in range(2):
                response = client.post(first + "/cancel", json={})
                assert response.status_code == 202
                assert response.json()["status"] == "running" and response.json()["stopping"]
            status = client.get("/api/status").json()
            assert status["stopping_id"] == task["id"]
            assert status["active_task"]["stopping"] and client.get(first).json()["stopping"]
            assert status["last_finished_task"]["id"] == client.get(second).json()["id"]
            address = "/api/conversations/" + task["conversation_id"]
            assert client.post(address + "/delete", json={"confirm": True}).status_code == 409
        finally:
            drained.set()
        wait_for(client, first, "cancelled")
        status = client.get("/api/status").json()
        assert status["stopping_id"] is status["active_task"] is None
        assert status["latest_task"]["id"] == client.get(second).json()["id"]
        assert status["last_finished_task"]["id"] == task["id"]
        assert status["last_finished_task"]["conversation_id"] == task["conversation_id"]
        assert "events" not in status["last_finished_task"]


def test_conversation_management_and_confirmation(tmp_path):
    desktop = TestDesktop()
    with client_for(tmp_path, desktop) as client:
        path = submit(client, "检查运行环境")
        assert desktop.started.wait(1)
        cid = client.get(path).json()["conversation_id"]
        address = "/api/conversations/" + cid
        rename, delete = address + "/rename", address + "/delete"
        assert client.get(address).json()["title"] == "检查运行环境"
        for value in (None, 1, " ", "a" * 81, "a\n", "b\x00c", "\x7f", "\u200b"):
            assert client.post(rename, json={"title": value}).status_code == 400
        title = "当天记录" * 20
        assert client.post(rename, json={"title": title}).json() == {"id": cid, "title": title}
        assert client.get(address).json()["title"] == title
        found = client.get("/api/conversations", params={"q": "当天"}).json()["conversations"]
        assert len(found) == 1 and found[0]["title"] == title
        assert client.post(delete, json={"confirm": True}).status_code == 409
        desktop.release.set()
        finished = wait_for(client, path, "completed")
        latest = client.get("/api/status").json()["last_finished_task"]
        assert latest["text"] == "检查运行环境" and latest["result"] == finished["result"]

    with client_for(tmp_path, TestDesktop()) as client:
        assert client.get(address).json()["title"] == title
        for payload in ({}, {"confirm": False}, {"confirm": 1}, {"confirm": "true"}):
            assert client.post(delete, json=payload).status_code == 400
        assert client.post(delete, json={"confirm": True}, headers={"X-AllRound": ""}).status_code == 403
        wrong_mode = {"X-AllRound-Mode": "live"}
        assert client.post(delete, json={"confirm": True}, headers=wrong_mode).status_code == 409
        assert client.post(delete, json={"confirm": True}).json() == {"id": cid, "deleted": True}
        assert client.get(address).status_code == 404
        assert client.get(path).status_code == 404
        assert client.post(delete, json={"confirm": True}).status_code == 404
        assert client.post(rename, json={"title": "不存在"}).status_code == 404
        assert client.get("/api/status").json()["last_finished_task"] is None


def test_archive_restore_and_delete_across_restarts(tmp_path):
    desktop = TestDesktop()
    with client_for(tmp_path, desktop) as client:
        path = submit(client, "检查运行环境")
        assert desktop.started.wait(1)
        cid = client.get(path).json()["conversation_id"]
        url = "/api/conversations/" + cid
        archive = url + "/archive"
        status = "/api/status?conversation_id=" + cid
        assert client.get(url).json()["archived"] is False
        for bad in (None, 0, 1, "true", []):
            assert client.post(archive, json={"archived": bad}).status_code == 400
        body = {"archived": True}
        assert client.post(archive, json={}).status_code == 400
        assert client.post(archive, json=body, headers={"X-AllRound": ""}).status_code == 403
        assert client.post(archive, json=body, headers={"X-AllRound-Mode": "live"}).status_code == 409
        assert client.get("/api/conversations?archived=invalid").status_code == 400
        assert client.get("/api/status?conversation_id=invalid").status_code == 400
        assert client.post("/api/conversations/bad/archive", json=body).status_code == 400
        assert client.post(archive, json=body).json() == {"id": cid, "archived": True}
        assert client.get("/api/conversations").json()["conversations"] == []
        assert client.post(url + "/delete", json={"confirm": True}).status_code == 409
        state = client.get(status).json()
        assert state["active_task"]["archived"] is state["latest_task"]["archived"] is True
        assert state["selected_conversation"] == {"id": cid, "archived": True, "title": "检查运行环境"}
        desktop.release.set()
        wait_for(client, path, "completed")
        assert client.get(status).json()["last_finished_task"]["archived"] is True
        before = client.get(url).json()
    with client_for(tmp_path, TestDesktop()) as client:
        assert client.get(url).json() == before and before["archived"] is True
        [item] = client.get("/api/conversations?archived=true&q=运行").json()["conversations"]
        assert item["archived"] is True and item["id"] == cid
        assert client.post(archive, json={"archived": False}).json() == {"id": cid, "archived": False}
        assert client.get("/api/conversations").json()["conversations"][0]["id"] == cid
        assert client.post(archive, json=body).is_success
        task = client.post("/api/tasks", json={"conversation_id": cid, "text": "查看屏幕尺寸"}).json()
        wait_for(client, "/api/tasks/" + task["id"], "completed")
        detail = client.get(url).json()
        assert detail["archived"] is False and len(detail["tasks"]) == 2
        assert client.post(archive, json=body).is_success
        assert client.post(url + "/delete", json={"confirm": False}).status_code == 400
        assert client.post(url + "/delete", json={"confirm": True}).is_success
        assert client.get(url).status_code == 404
        assert client.post(archive, json=body).status_code == 404
        assert client.get(status).json()["selected_conversation"] == {"id": cid, "missing": True}
        assert not client.get("/api/conversations?archived=true").json()["conversations"]


def test_batch_requires_console_mode_valid_unique_ids_and_explicit_deletion(tmp_path):
    path = "/api/conversations/batch"
    with client_for(tmp_path, TestDesktop()) as client:
        task = submit(client, "查看屏幕尺寸")
        cid = wait_for(client, task, "completed")["conversation_id"]
        body = {"ids": [cid], "action": "archive"}
        assert client.post(path, json=body, headers={"X-AllRound": ""}).status_code == 403
        assert client.post(path, json=body, headers={"X-AllRound-Mode": "live"}).status_code == 409
        for invalid in (
            None, [], cid, {}, [cid, cid], [cid, None], [cid, []], [cid, 1], ["A" * 32],
            ["a" * 31], ["z" * 32], [cid + "\n"], [f"{n:032x}" for n in range(501)],
        ):
            assert client.post(path, json={**body, "ids": invalid}).status_code == 400
        for invalid in (
            {}, {"action": "archive"}, {"ids": [cid]}, {**body, "action": []},
            {**body, "action": "remove"}, {**body, "all": True}, {**body, "confirm": True},
        ):
            assert client.post(path, json=invalid).status_code == 400
        delete = {**body, "action": "delete"}
        confirmations = ({}, {"confirm": 1}, {"confirm": False}, {"confirm": "true"}, {"confirm": None})
        for confirmation in confirmations:
            assert client.post(path, json=delete | confirmation).status_code == 400
        assert client.get("/api/conversations/" + cid).json()["archived"] is False
    with client_for(tmp_path, TestDesktop(), live=True) as client:
        assert client.post(path, json=body).status_code == 404


def test_batch_visibility_and_delete_are_all_or_nothing(tmp_path):
    root = "/api/conversations"
    path = root + "/batch"
    desktop = TestDesktop()
    with client_for(tmp_path, desktop, timeout=15) as client:
        done = submit(client, "查看屏幕尺寸")
        first = wait_for(client, done, "completed")["id"]
        running = submit(client, "检查运行环境")
        assert desktop.started.wait(1)
        active = client.get(running).json()["id"]
        waiting = submit(client, "查看屏幕尺寸")
        queued = client.get(waiting).json()["id"]
        ids = [first, queued, active]
        before = client.get(root + "/" + first).json()

        def batch(action, selected=ids):
            data = {"action": action, "ids": selected}
            if action == "delete":
                data["confirm"] = True
            return client.post(path, json=data)

        assert batch("archive", [first, "f" * 32]).status_code == 404
        assert client.get(root + "/" + first).json() == before
        assert batch("archive").json() == {"ids": ids, "action": "archive", "count": 3}
        assert client.get(root).json()["conversations"] == []
        assert batch("restore", [first, "f" * 32]).status_code == 404
        assert batch("delete", [first, "f" * 32, active]).status_code == 404
        blocked = batch("delete")
        assert blocked.status_code == 409 and "2 个会话" in blocked.json()["error"]
        assert client.get(root + "/" + first).json() == {**before, "archived": True}
        archived = client.get(root + "?archived=1").json()["conversations"]
        assert {row["id"] for row in archived} == set(ids)
        assert batch("restore").json() == {"ids": ids, "action": "restore", "count": 3}
        assert client.get(root + "/" + first).json() == before
        desktop.release.set()
        wait_for(client, running, "completed")
        wait_for(client, waiting, "completed")
        assert batch("delete", [first, queued]).json() == {
            "ids": [first, queued], "action": "delete", "count": 2,
        }
        assert client.get(done).status_code == client.get(waiting).status_code == 404
        assert client.get(running).json()["status"] == "completed"
        assert batch("delete").status_code == 404
        assert client.get(root + "/" + active).status_code == 200


def test_batch_limit_accepts_500_conversations_in_one_request(tmp_path):
    path = tmp_path / "local/tasks.sqlite3"
    ids = [f"{n:032x}" for n in range(500)]
    TaskStore(path).close()
    with closing(sqlite3.connect(path)) as db:
        db.executemany(
            """INSERT INTO tasks(id,conversation_id,text,status,created_at,finished_at)
               VALUES (?, ?, '查看屏幕尺寸', 'cancelled', 't1', 't2')""",
            ((cid, cid) for cid in ids),
        )
        db.commit()
    with client_for(tmp_path, TestDesktop()) as client:
        url = "/api/conversations/batch"
        assert client.post(url, json={"ids": ids, "action": "archive"}).json()["count"] == 500
        assert not client.get("/api/conversations").json()["conversations"]
        payload = {"ids": ids, "action": "delete", "confirm": True}
        assert client.post(url, json=payload).json()["count"] == 500
        assert not client.get("/api/tasks").json()["tasks"]


def test_model_detail_requires_explicit_request_and_matching_mode(tmp_path):
    desktop = TestDesktop()
    marker = "SYNTHETIC_DETAIL"
    with client_for(tmp_path, desktop, live=True) as client:
        path = submit(client, "检查运行环境")
        assert desktop.started.wait(1)
        task_id = path.rsplit("/", 1)[1]
        assert client.app.state.worker.store.add_event(task_id, "model", "摘要", reasoning=marker)
        other = submit(client, "另一任务")
        thread = "/api/conversations/" + task_id
        for route in ("/api/status", "/api/tasks", path, "/api/conversations", thread):
            response = client.get(route)
            assert response.is_success and marker not in response.text
        event = client.get(path).json()["events"][-1]
        assert event["has_reasoning"] is True and event["message"] == "摘要"
        suffix = f"/events/{event['id']}/reasoning"
        detail = path + suffix
        for headers, code in [
            ({"X-AllRound": ""}, 403),
            ({"X-AllRound-Mode": ""}, 409),
            ({"X-AllRound-Mode": "local"}, 409),
            ({"Origin": "https://other.example"}, 403),
            ({"Sec-Fetch-Site": "cross-site"}, 403),
        ]:
            response = client.get(detail, headers=headers)
            assert response.status_code == code and marker not in response.text
        assert client.get(other + suffix).status_code == 404
        for invalid in ("0", "-1", "bad", "9" * 19, "1" * 100):
            assert client.get(f"{path}/events/{invalid}/reasoning").status_code == 404
        response = client.get(detail)
        assert response.headers["cache-control"] == "no-store"
        assert response.json() == {"reasoning": marker}
        desktop.release.set()
        wait_for(client, other, "completed")
    with client_for(tmp_path, TestDesktop()) as client:
        assert client.get(detail).status_code == 404
    with client_for(tmp_path, TestDesktop(), live=True) as client:
        assert client.get(detail).json() == {"reasoning": marker}
        assert client.post(thread + "/delete", json={"confirm": True}).is_success
        assert client.get(detail).status_code == 404


def test_preview_requires_opt_in_mode_and_same_origin_headers(tmp_path):
    path = "/api/companion/stream"
    for live, record in [(False, True), (True, False)]:
        with client_for(tmp_path, TestDesktop(), live=live, record_reasoning=record) as client:
            assert client.get("/api/status").json()["preview_available"] is False
            assert client.get(path).status_code == 403
    with client_for(tmp_path, TestDesktop(), live=True) as client:
        assert client.get("/api/status").json()["preview_available"] is True
        for headers, code in [
            ({"Host": "other.example"}, 403),
            ({"Origin": "https://other.example"}, 403),
            ({"Sec-Fetch-Site": "cross-site"}, 403),
            ({"X-AllRound": ""}, 403),
            ({"X-AllRound-Mode": "local"}, 409),
        ]:
            assert client.get(path, headers=headers).status_code == code
        assert client.head(path).status_code == 200


def test_preview_stream_reconnects_without_persisting_samples(tmp_path, monkeypatch):
    marker = "SYNTHETIC_SSE"

    class WithSample(TestDesktop):
        async def run(self, text, *, history, report, on_model_call, on_model_preview):
            on_model_preview(1, "动作生成", "delta", marker)
            return await super().run(text, history=history, report=report, on_model_call=on_model_call)

    # TestClient buffers a whole response. Use short leases to test normal EOF and reconnection.
    monkeypatch.setattr(preview, "_LIFETIME", 0.06)
    monkeypatch.setattr(preview, "_HEARTBEAT", 0.015)
    desktop = WithSample()
    path = "/api/companion/stream"
    with client_for(tmp_path, desktop, live=True) as client:
        task_path = submit(client, "检查运行环境")
        assert desktop.started.wait(1)
        task_id = task_path.rsplit("/", 1)[1]
        for _ in range(2):
            response = client.get(path)
            assert response.headers["content-type"].startswith("text/event-stream")
            assert response.headers["cache-control"] == "no-store"
            assert ": heartbeat" in response.text
            assert json.loads(response.text.splitlines()[0].removeprefix("data: ")) == {
                "task_id": task_id,
                "call_id": 1,
                "stage": "动作生成",
                "state": "delta",
                "text": marker,
            }
        for url in ("/api/status", task_path, "/api/conversations/" + task_id):
            assert marker not in client.get(url).text
        desktop.release.set()
        wait_for(client, task_path, "completed")
        assert marker not in client.get(path).text
    with closing(TaskStore(tmp_path / "live/tasks.sqlite3")) as db:
        assert marker not in str(db.conversation(task_id))
        assert all(db.reasoning(task_id, e["id"]) is None for e in db.events(task_id))


def test_history_pages_after_restart(tmp_path):
    with closing(TaskStore(tmp_path / "local/tasks.sqlite3")) as db:
        for i in range(21):
            task = db.enqueue(str(i))
            db.cancel(task["id"])
        db.enqueue("中断任务")
        db.claim()
    with client_for(tmp_path, TestDesktop()) as client:
        first = client.get("/api/tasks?status=").json()
        assert (first["page"], first["page_size"], first["total"]) == (1, 20, 22)
        assert len(first["tasks"]) == 20
        assert first["tasks"][0]["status"] == "interrupted"
        page = client.get("/api/tasks?status=cancelled&page=2").json()
        assert page["total"] == 21 and page["page"] == 2
        assert [task["text"] for task in page["tasks"]] == ["0"]
        assert client.get("/api/tasks?page=3").json()["tasks"] == []
        assert client.head("/api/tasks?page=2").status_code == 200
        for query in ("status=other", "page=0", "page=-1", "page=1.5", "page=", "page=" + "9" * 19):
            assert client.get("/api/tasks?" + query).status_code == 400
        assert client.head("/api/tasks?page=-1").status_code == 400


def test_shutdown_preserves_waiting_work_and_never_replays_running(tmp_path):
    desktop = TestDesktop()
    stop_called = Event()
    with client_for(tmp_path, desktop, shutdown=stop_called.set) as client:
        first = submit(client, "检查运行环境")
        assert desktop.started.wait(1)
        pending = submit(client, "查看屏幕尺寸")
        assert client.post("/api/shutdown", json={"only_if_idle": True}).status_code == 409
        assert not stop_called.is_set()
        assert client.post("/api/shutdown", json={}).is_success
        assert stop_called.is_set()
        assert client.post("/api/tasks", json={"text": "检查运行环境"}).status_code == 503
    with closing(TaskStore(tmp_path / "local/tasks.sqlite3")) as db:
        assert db.counts()["interrupted"] == 1
        assert db.counts()["queued"] == 1
    after = TestDesktop()
    with client_for(tmp_path, after) as client:
        assert client.get(first).json()["status"] == "interrupted"
        wait_for(client, pending, "completed")
        assert after.executed == ["查看屏幕尺寸"]


def test_console_guards_and_validation(tmp_path):
    with client_for(tmp_path, TestDesktop()) as client:
        navigation = {"Sec-Fetch-Site": "cross-site", "Sec-Fetch-Mode": "navigate"}
        assert client.get("/", headers=navigation).status_code == 200
        assert client.get("/api/tasks", headers=navigation).status_code == 403
        for headers, code in [
            ({"Host": "not.local"}, 403),
            ({"Origin": "https://other.example"}, 403),
            ({"X-AllRound": ""}, 403),
            ({"X-AllRound-Mode": "live"}, 409),
            ({"Sec-Fetch-Site": "cross-site"}, 403),
            ({"Content-Type": "text/plain"}, 415),
        ]:
            assert client.post("/api/tasks", headers=headers, json={}).status_code == code
        for payload in ([], {}, {"text": ""}, {"text": 42}, {"text": "a" * 2001}):
            assert client.post("/api/tasks", json=payload).status_code == 400
        for payload in (b"invalid", b'{"text":"\\udfff"}'):
            response = client.post(
                "/api/tasks", content=payload, headers={"Content-Type": "application/json"}
            )
            assert response.status_code == 400
        assert client.post("/api/tasks", json={"text": "x" * 25000}).status_code == 413
        assert client.post("/api/tasks", json={"text": "打开记事本 --bad"}).status_code == 422
        assert client.get("/api/tasks").json()["tasks"] == []


def test_credentials_are_opt_in(tmp_path, monkeypatch):
    env = tmp_path / ".env"
    env.write_text("SKYDIVE_API_BASE_URL=https://example.org/v1\nSKYDIVE_MODEL=test\n")
    monkeypatch.setenv("SKYDIVE_API_TOKEN", "legacy")
    with pytest.raises(ValueError):
        Settings.load(True, tmp_path)
    stored = ModelConfig("https://example.org/v1", "gui", "super-secret")
    monkeypatch.setattr(ModelConfig, "load", lambda path: stored)
    assert not Settings.load(False, tmp_path).token
    settings = Settings.load(True, tmp_path)
    assert settings.token == "super-secret" and "super-secret" not in repr(settings)
    assert settings.model == "gui"


def test_conversation_survives_restart_and_queue_supplies_the_right_context(tmp_path):
    first = TestDesktop()
    with client_for(tmp_path, first, live=True) as client:
        path = submit(client, "检查运行环境")
        assert first.started.wait(1)
        active = client.get("/api/status").json()["active_task"]
        assert active["events"][-1]["kind"] == "planning"
        cid = active["conversation_id"]
        address = "/api/conversations/" + cid
        assert client.get(address).json()["tasks"][0]["events"] == active["events"]
        second = client.post("/api/tasks", json={"text": "继续检查", "conversation_id": cid}).json()
        first.release.set()
        wait_for(client, path, "completed")
        wait_for(client, "/api/tasks/" + second["id"], "completed")
        assert first.histories[1][0]["result"] == "检查运行环境 成功"
        assert first.histories[1][0]["events"] == active["events"]
        assert client.get("/api/conversations?q=继续").json()["conversations"][0]["task_count"] == 2

    resumed = TestDesktop()
    with client_for(tmp_path, resumed, live=True) as client:
        thread = client.get(address).json()
        assert [t["text"] for t in thread["tasks"]] == ["检查运行环境", "继续检查"]
        assert not resumed.executed
        last = client.post("/api/tasks", json={"conversation_id": cid, "text": "接着做"}).json()
        wait_for(client, "/api/tasks/" + last["id"], "completed")
        assert [t["text"] for t in resumed.histories[0]] == ["检查运行环境", "继续检查"]
        separate = submit(client, "单独工作")
        wait_for(client, separate, "completed")
        assert resumed.histories[-1] == []
        assert client.get("/api/conversations?page=-1").status_code == 400
        assert (
            client.post("/api/tasks", json={"text": "错号", "conversation_id": "f" * 32}).status_code
            == 400
        )

    with client_for(tmp_path, TestDesktop()) as client:
        assert client.get(address).status_code == 404
        assert (
            client.post("/api/tasks", json={"text": "查看屏幕尺寸", "conversation_id": cid}).status_code
            == 400
        )
