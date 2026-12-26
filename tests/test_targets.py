"""Device routing from HTTP through durable storage to the engine. No ADB or network."""

import time
from contextlib import closing

import pytest
from starlette.testclient import TestClient

from allround.api import create_app
from allround.config import BASE_URL, Settings
from allround.tasks import TaskStore

PHONE = {"target": "android", "serial": "192.0.2.10:12345"}
COOPERATIVE = {**PHONE, "target": "cooperative"}
DESKTOP = {"target": "windows", "serial": ""}


class Recorder:
    version = "test"

    def __init__(self):
        self.calls = []

    def screen_size(self):
        return None

    async def run(self, text, *, history, target="windows", serial="", **kwargs):
        self.calls.append((text, target, serial, [row["text"] for row in history]))
        return "ok"

    async def close(self):
        pass


def console(tmp_path, engine, *, live=True):
    settings = Settings(live=live, data_root=tmp_path, model="test" if live else "")
    return TestClient(
        create_app(settings, engine=engine),
        base_url=BASE_URL,
        headers={"X-AllRound": "1", "X-AllRound-Mode": settings.mode},
    )


def finished(client, task_id):
    for _ in range(100):
        task = client.get("/api/tasks/" + task_id).json()
        if task["status"] == "completed":
            return task
        time.sleep(0.01)
    pytest.fail(str(task))


@pytest.mark.parametrize(("route", "other_mode"), [(PHONE, COOPERATIVE), (COOPERATIVE, PHONE)])
def test_phone_survives_restart_and_retry_preserves_device_and_history(tmp_path, route, other_mode):
    mode = route["target"]
    with closing(TaskStore(tmp_path / "live/tasks.sqlite3")) as store:
        cid = store.enqueue("打开计算器", **route)["id"]
        desktop = store.enqueue("打开记事本")["id"]
    engine = Recorder()
    with console(tmp_path, engine) as client:
        assert finished(client, cid)["serial"] == PHONE["serial"]
        assert finished(client, desktop)["target"] == "windows"
        assert engine.calls == [
            ("打开计算器", mode, route["serial"], []),
            ("打开记事本", "windows", "", []),
        ]
        # An outdated client or a different phone cannot resume this conversation.
        follow_up = {"text": "继续", "conversation_id": cid}
        for invalid in ({}, DESKTOP, other_mode, {**route, "serial": "usb-other"}):
            assert client.post("/api/tasks", json=follow_up | invalid).status_code == 400
        wrong_cid = {**follow_up, **route, "conversation_id": desktop}
        assert client.post("/api/tasks", json=wrong_cid).status_code == 400
        continued = client.post("/api/tasks", json=follow_up | route).json()
        finished(client, continued["id"])
        retried = client.post(f"/api/tasks/{cid}/retry", json=DESKTOP).json()
        finished(client, retried["id"])
        assert engine.calls[-2:] == [
            ("继续", mode, route["serial"], ["打开计算器"]),
            ("打开计算器", mode, route["serial"], ["打开计算器", "继续"]),
        ]
        thread = client.get("/api/conversations/" + cid).json()
        newest = client.get("/api/conversations").json()["conversations"][0]
        status = client.get("/api/status").json()
        for row in (thread, *thread["tasks"], newest, status["latest_task"], status["last_finished_task"]):
            assert row["target"] == mode and row["serial"] == route["serial"]


def test_malformed_or_local_phone_never_falls_back_to_desktop(tmp_path):
    engine = Recorder()
    with console(tmp_path, engine) as client:
        for route in (
            {"target": None}, {"target": []}, {"target": "phone"}, {"target": "android"},
            {"serial": "usb-device"}, {**PHONE, "serial": []}, {**PHONE, "serial": "-s"},
            {**PHONE, "serial": "a;bad"}, {**PHONE, "serial": "a\nb"},
            {"target": "cooperative"}, {**COOPERATIVE, "serial": ""}, {**COOPERATIVE, "serial": None},
        ):
            response = client.post("/api/tasks", json={"text": "打开计算器", **route})
            assert response.status_code == 400
        assert client.get("/api/tasks").json()["tasks"] == []
    with console(tmp_path, engine, live=False) as client:
        assert client.get("/api/devices").status_code == 403
        for route in (PHONE, COOPERATIVE):
            assert client.post("/api/tasks", json={"text": "打开计算器", **route}).status_code == 422
    assert not engine.calls


def test_local_restart_refuses_cooperative_work_even_with_an_allowed_windows_shortcut(tmp_path):
    with closing(TaskStore(tmp_path / "local/tasks.sqlite3")) as store:
        task_id = store.enqueue("打开记事本", **COOPERATIVE)["id"]
    engine = Recorder()
    with console(tmp_path, engine, live=False) as client:
        for _ in range(100):
            item = client.get("/api/tasks/" + task_id).json()
            if item["status"] == "failed":
                break
            time.sleep(0.01)
        assert item["status"] == "failed"
        assert "本地模式" in item["error"]
        assert client.post(f"/api/tasks/{task_id}/retry", json=DESKTOP).status_code == 422
        assert not engine.calls


def test_devices_require_same_console_and_handle_unavailable_adb(tmp_path, monkeypatch):
    devices = [{"serial": PHONE["serial"], "model": "Test", "state": "device"}]
    monkeypatch.setattr("allround.android.list_devices", lambda: devices)
    with console(tmp_path, Recorder()) as client:
        path = "/api/devices"
        assert client.get(path, headers={"X-AllRound": ""}).status_code == 403
        assert client.get(path, headers={"X-AllRound-Mode": "local"}).status_code == 409
        assert client.get(path).json() == {"devices": devices, "error": None}

        def unavailable():
            raise RuntimeError("未找到 ADB")

        monkeypatch.setattr("allround.android.list_devices", unavailable)
        assert client.get(path).json() == {"devices": [], "error": "未找到 ADB"}

def test_mirror_denies_other_origins(tmp_path):
    from starlette.websockets import WebSocketDisconnect

    with console(tmp_path, Recorder()) as client:
        for origin in ("https://other.example", "null", ""):
            with pytest.raises(WebSocketDisconnect), client.websocket_connect(
                "/api/mirror", headers={"origin": origin}
            ):
                pytest.fail("unexpected websocket")


def test_screenshot_from_phone_to_encrypted_conversation(tmp_path, monkeypatch):
    import json
    from contextlib import asynccontextmanager
    from unittest.mock import AsyncMock, Mock

    from PIL import Image
    from allround import engine, phone

    frame = Image.new("RGB", (101, 201), "blue")
    device = Mock()
    device.foreground.return_value = "test.app"
    device.capture.return_value = frame
    device.controls.return_value = []
    monkeypatch.setattr(phone, "AndroidDevice", Mock(return_value=device))
    monkeypatch.setattr(engine, "GlobalEscMonitor", Mock())
    monkeypatch.setattr(engine.WindowsEngine, "screen_size", lambda _: None)

    class Model:
        aclose = AsyncMock()

        async def stream_fast_action(self, messages):
            state = json.loads(messages[-1]["content"][0]["text"])
            if state["已执行动作"]:
                yield '{"action":"done","answer":"已发送"}'
            else:
                yield '{"action":"screenshot"}'

    @asynccontextmanager
    async def provider(*args, **kwargs):
        yield Model()

    monkeypatch.setattr(engine, "model_for_task", provider)
    service = engine.WindowsEngine(live=True, data_dir=tmp_path, model="test", token="test")
    with console(tmp_path, service) as client:
        task_id = client.post("/api/tasks", json={"text": "请把手机画面截图发我", **PHONE}).json()["id"]
        task = finished(client, task_id)
        event, = [e for e in task["events"] if e["kind"] == "screenshot"]
        assert "has_detail" not in event and "base64," not in json.dumps(task)
        path = f"/api/tasks/{task_id}/events/{event['id']}/screenshot"
        assert client.get(path).json()["screenshot"] == phone._image_url(frame)
        assert client.get(path.replace(task_id, "0" * 32)).status_code == 404
        assert client.get(path, headers={"X-AllRound": "0"}).status_code == 403
        first = task["events"][0]["id"]
        assert client.get(f"/api/tasks/{task_id}/events/{first}/screenshot").status_code == 404
    with console(tmp_path, Recorder()) as client:
        assert client.get(path).json()["screenshot"] == phone._image_url(frame)
        assert client.app.state.worker.store.delete_conversation(task_id)
        assert client.get(path).status_code == 404
