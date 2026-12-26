"""Loopback console and scheduler share the same queue, even with no Tk or browser."""

import time
from unittest.mock import AsyncMock, Mock

import pytest
from starlette.testclient import TestClient

from allround.api import create_app
from allround.config import BASE_URL, Settings

URL = "/api/schedules"
FORM = {
    "action": "save", "name": "每日工作站检查", "frequency": "daily", "time": "08:30",
    "target": "windows", "serial": "", "text": "查看屏幕尺寸", "enabled": True,
}


def console(path, *, live=False):
    settings = Settings(live=live, data_root=path, model="test" if live else "")
    engine = Mock(
        version="test", screen_size=Mock(return_value=None),
        run=AsyncMock(return_value="已检查"), close=AsyncMock(),
    )
    return TestClient(create_app(settings, engine=engine), base_url=BASE_URL, headers={
        "X-AllRound": "1", "X-AllRound-Mode": settings.mode,
    })


def test_private_schedule_console_and_persistence(tmp_path):
    with console(tmp_path) as client:
        assert client.get(URL, headers={"X-AllRound": ""}).status_code == 403
        assert client.get(URL, headers={"X-AllRound-Mode": "live"}).status_code == 409
        assert client.post(URL, json=FORM, headers={"Origin": "https://other.invalid"}).status_code == 403
        response = client.get(URL)
        assert response.json()["mode"] == "local" and response.json()["schedules"] == []
        assert response.headers["cache-control"] == "no-store"
        record = client.post(URL, json=FORM).json()["schedules"][0]
        assert record["name"] == FORM["name"] and record["next_run"]
        key = record["id"]
        paused = client.post(URL, json={"action": "pause", "id": key}).json()["schedules"][0]
        assert not paused["enabled"] and not paused["next_run"]
    with console(tmp_path, live=True) as client:
        assert client.get(URL).json()["schedules"] == []
    with console(tmp_path) as client:
        record = client.get(URL).json()["schedules"][0]
        assert record["id"] == key and not record["enabled"]
        resumed = client.post(URL, json={"action": "resume", "id": key}).json()["schedules"][0]
        assert resumed["enabled"] and resumed["next_run"]
        assert client.post(URL, json={"action": "delete", "id": key}).json()["schedules"] == []


@pytest.mark.parametrize("bad", [
    {"frequency": "yearly"}, {"time": "25:45"}, {"text": "执行任意任务"},
    {"target": "android", "serial": "phone-1"}, {"action": "invalid"},
])
def test_invalid_schedules_do_not_queue_anything(tmp_path, bad):
    with console(tmp_path) as client:
        assert client.post(URL, json={**FORM, **bad}).status_code == 400
        assert client.get(URL).json()["schedules"] == []
        client.app.state.worker.engine.run.assert_not_awaited()


def test_run_now_uses_normal_worker_and_preserves_phone_binding(tmp_path):
    with console(tmp_path, live=True) as client:
        form = {**FORM, "target": "android", "serial": "usb-a", "text": "检查手机", "enabled": False}
        record = client.post(URL, json=form).json()["schedules"][0]
        response = client.post(URL, json={"action": "run", "id": record["id"]})
        assert response.status_code == 200
        for _ in range(150):
            after = client.get(URL).json()["schedules"][0]
            if after["last_status"] == "completed":
                break
            time.sleep(0.01)
        assert after["last_status"] == "completed" and not after["enabled"]
        run = client.app.state.worker.engine.run
        run.assert_awaited_once()
        assert run.await_args.kwargs["serial"] == "usb-a" and run.await_args.kwargs["target"] == "android"
        task = client.app.state.worker.store.get(after["last_task_id"])
        assert task["result"] == "已检查" and task["id"] == task["conversation_id"]
