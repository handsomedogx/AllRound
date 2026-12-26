"""Exercise the complete phone route without sending data or touching a real phone."""

import asyncio
import functools
import json
import threading
from unittest.mock import Mock

import httpx
import pytest
from PIL import Image

from allround import engine, phone

TARGET = {"target": "android", "serial": "test-phone"}


@pytest.fixture
def device(monkeypatch):
    device = Mock()
    device.foreground.return_value = "com.example.app"
    device.capture.return_value = Image.new("RGB", (101, 201))
    device.controls.return_value = [("提交", 36, 72)]
    monkeypatch.setattr(phone, "AndroidDevice", Mock(return_value=device))
    monkeypatch.setattr(engine, "GlobalEscMonitor", Mock())
    monkeypatch.setattr(engine, "_DesktopExecutor", Mock(side_effect=AssertionError("desktop input")))
    monkeypatch.setattr(engine, "_desktop_frame", Mock(side_effect=AssertionError("desktop capture")))
    return device


def test_phone_overrides_windows_shortcut_and_records_calls(tmp_path, monkeypatch, device):
    requests = []
    actions = iter([{"action": "tap", "label": "提交"}, {"action": "done", "answer": "完成 secret"}])

    def provider(request):
        if request.method != "POST":
            return httpx.Response(404)
        requests.append(json.loads(request.content))
        delta = {"choices": [{"delta": {"content": json.dumps(next(actions))}}]}
        return httpx.Response(200, text=f"data: {json.dumps(delta)}\n\ndata: [DONE]\n")

    monkeypatch.setattr(httpx, "AsyncClient", functools.partial(
        httpx.AsyncClient, transport=httpx.MockTransport(provider)
    ))
    service = engine.WindowsEngine(
        live=True, data_dir=tmp_path, base_url="https://example.org/v1", model="vision", token="secret"
    )
    observer = Mock()
    result = asyncio.run(service.run("打开计算器", **TARGET, on_model_call=observer))
    assert result == "完成 [已隐藏]"
    phone.AndroidDevice.assert_called_once_with(TARGET["serial"])
    assert observer.call_count == len(requests) == device.capture.call_count == 2
    for request in requests:
        content = request["messages"][-1]["content"]
        assert request["model"] == "vision"
        assert content[1]["image_url"]["url"].startswith("data:image/jpeg;base64,")
    assert json.loads(content[0]["text"])["已执行动作"] == [{"action": "tap", "label": "提交"}]
    device.tap.assert_called_once_with(36, 72)
    engine.GlobalEscMonitor.return_value.stop.assert_called_once()
    assert not list(tmp_path.iterdir())


def test_reject_local_and_unbound_device(tmp_path, device):
    service = engine.WindowsEngine(live=False, data_dir=tmp_path)
    for route in (TARGET, {"target": "android"}, {"target": "other"}, {"serial": "one"}):
        with pytest.raises(RuntimeError):
            asyncio.run(service.run("打开计算器", **route))
    phone.AndroidDevice.assert_not_called()


@pytest.mark.parametrize("choice", [
    {"action": "shell", "text": "anything"},
    {"action": "tap", "label": "不在屏幕上"},
    {"action": "tap", "x": -1, "y": 20},
    {"action": "tap", "x": True, "y": 20},
    {"action": "open", "name": "计算器"},
    {"action": "key", "name": "home"},
])
def test_reject_bad_or_out_of_scope_actions(device, choice):
    with pytest.raises(phone.PhoneError):
        phone._command(device, choice, (100, 200), [], True)
    assert not device.mock_calls


def test_swipe_mapping(device):
    choice = {"action": "swipe", "x": 500, "y": 1000, "x2": 500, "y2": 250}
    _, fn, args = phone._command(device, choice, (101, 201), [], False)
    assert fn is device.swipe and args == (50, 200, 50, 50, 400)


def test_foreground_changed_during_inference(device):
    class Model:
        async def stream_fast_action(self, messages):
            device.foreground.return_value = "com.other.app"
            yield '{"action":"tap","label":"提交"}'

    with pytest.raises(phone.PhoneError, match="切换"):
        asyncio.run(phone.run_phone("test-phone", "测试", "", Model(), Mock()))
    device.tap.assert_not_called()


def test_cancel_drains_adb_action():
    entered = threading.Event()
    release = threading.Event()

    def touch():
        entered.set()
        release.wait(3)

    async def run():
        task = asyncio.create_task(phone._device_call(touch))
        assert await asyncio.to_thread(entered.wait, 2)
        task.cancel()
        await asyncio.sleep(0.01)
        assert not task.done()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(run())
