"""Cross-device planner tests. No real HTTP, GUI access or ADB processes."""

import asyncio
import json
from unittest.mock import AsyncMock, Mock

import pytest
from PIL import Image

from allround import cooperative as coop
from allround import engine, phone


class Model:
    def __init__(self, *steps):
        self.steps = iter(steps)
        self.states = []
        self.images = []

    async def stream_fast_action(self, messages):
        content = messages[-1]["content"]
        self.states.append(json.loads(content[0]["text"]))
        self.images.append(len(content) == 2)
        yield json.dumps(next(self.steps))


@pytest.fixture
def setup(monkeypatch):
    phone_device = Mock()
    phone_device.foreground.return_value = "example.app"
    phone_device.capture.return_value = Image.new("RGB", (100, 200))
    phone_device.controls.return_value = [("Confirm", 30, 20)]
    monkeypatch.setattr(coop, "AndroidDevice", Mock(return_value=phone_device))
    note = Mock()
    note.read.return_value = ""
    monkeypatch.setattr(coop, "NewNote", Mock(return_value=note))
    monkeypatch.setattr(coop, "_foreground", Mock(return_value=5))
    return phone_device, note


ANDROID = {"action": "switch", "device": "android"}
WINDOWS = {"action": "switch", "device": "windows"}
DONE = {"action": "done", "answer": "completed"}


def run(model, *, restricted=False, screen=None, executor=None):
    events = []
    answer = asyncio.run(coop.run_cooperative(
        "demo", "仅限当前应用和新记事本：测试" if restricted else "test", "", model,
        lambda *event: events.append(event), screen, executor,
    ))
    assert answer == DONE["answer"]
    return events


def test_one_task_can_move_phone_result_to_verified_note(setup):
    device, note = setup
    note.read.side_effect = ["", "answer 401"]
    model = Model(
        ANDROID, {"action": "tap", "label": "Confirm"},
        {**WINDOWS, "handoff": "observed 401"},
        {"action": "new_note"}, {"action": "write_note", "text": "answer 401"}, DONE,
    )
    events = run(model, restricted=True)
    device.tap.assert_called_once_with(30, 20)
    assert model.images == [False, True, True, False, False, False]
    assert model.states[3]["已执行动作"][-1]["handoff"] == "observed 401"
    assert model.states[-1]["新记事本正文（实际读回）"] == "answer 401"
    note.write.assert_called_once_with("answer 401")
    assert "401" not in str(events)
    assert any("Android 手机 → Windows" in e[1] for e in events)


def test_windows_first_and_switch_back_with_fresh_frames(setup):
    device, note = setup
    screen = Mock()
    screen.return_value.data_url.return_value = "data:image/jpeg;base64,abc"
    executor = Mock()
    executor.return_value.execute = AsyncMock()
    model = Model(
        WINDOWS, {"action": "screen"}, {"action": "click", "x": 400, "y": 550},
        {**ANDROID, "handoff": "from PC"}, WINDOWS, DONE,
    )
    run(model, screen=screen, executor=executor)
    assert model.images == [False, False, True, True, True, False]
    assert screen.call_count == 2 and device.capture.call_count == 1
    assert executor.return_value.execute.await_args.args[0].args == {"x": 400, "y": 550}
    note.open.assert_not_called()


@pytest.mark.parametrize("actions", [
    [DONE], [{"action": "switch", "device": "unknown"}] * 2, [ANDROID, ANDROID, ANDROID],
    [WINDOWS, {"action": "screen"}], [WINDOWS, {"action": "write_note", "text": "no"}],
    [ANDROID, {"action": "new_note"}], [ANDROID, {"action": "open", "name": "app"}],
    [ANDROID, {"device": "windows", "action": "tap", "label": "Confirm"}],
])
def test_invalid_action_or_scope_never_acts(setup, actions):
    device, note = setup
    with pytest.raises(phone.PhoneError):
        run(Model(*actions), restricted=True)
    device.tap.assert_not_called()
    device.open_app.assert_not_called()
    note.open.assert_not_called()
    note.write.assert_not_called()


def test_focus_loss_prevents_click(setup, monkeypatch):
    monkeypatch.setattr(coop, "_foreground", Mock(side_effect=[5, 6]))
    screen = Mock()
    screen.return_value.data_url.return_value = "image"
    executor = Mock()
    with pytest.raises(phone.PhoneError, match="前台窗口"):
        run(Model(WINDOWS, {"action": "screen"}, {"action": "click", "x": 50, "y": 50}),
            screen=screen, executor=executor)
    executor.assert_not_called()


def test_repeat_switch_corrects_without_replaying_touch_or_losing_data(setup):
    device, note = setup
    model = Model(
        ANDROID, {"action": "tap", "label": "Confirm"}, {**WINDOWS, "handoff": "123"},
        WINDOWS, {"action": "new_note"}, DONE,
    )
    run(model, restricted=True)
    device.tap.assert_called_once()
    note.open.assert_called_once()
    assert "上一步未执行" in model.states[4]
    assert model.states[4]["已执行动作"][-1]["handoff"] == "123"


def test_offline_does_not_reroute(setup):
    coop.AndroidDevice.side_effect = RuntimeError("离线")
    with pytest.raises(phone.PhoneError, match="离线"):
        run(Model(WINDOWS))
    coop.NewNote.assert_not_called()


def test_cooperative_requires_live_bound_route(tmp_path):
    for live, serial in ((True, ""), (False, "test")):
        service = engine.WindowsEngine(live=live, data_dir=tmp_path)
        with pytest.raises(RuntimeError):
            asyncio.run(service.run("打开计算器", target="cooperative", serial=serial))


def test_windows_retry_receives_original_call_and_field_errors(setup, monkeypatch):
    monkeypatch.setattr(coop, "_foreground", Mock(return_value=5))
    screen = Mock()
    screen.return_value.data_url.return_value = "image"
    invalid = {"action": "scroll", "x": 10, "dy": 0}
    model = Model(WINDOWS, {"action": "screen"}, invalid, DONE)
    run(model, screen=screen, executor=Mock())
    error = model.states[-1]["上一步未执行"]
    assert error["原始指令"] == json.dumps(invalid)
    assert len(error["校验错误"]) == 2
    assert "字段 y" in error["校验错误"][0] and "scroll.dy" in error["校验错误"][1]
    assert screen.call_count == 2


def test_windows_retry_rechecks_focus_before_capture(setup, monkeypatch):
    monkeypatch.setattr(coop, "_foreground", Mock(side_effect=[5, 5, 6]))
    screen = Mock()
    screen.return_value.data_url.return_value = "image"
    model = Model(WINDOWS, {"action": "screen"}, {"action": "click"}, DONE)
    with pytest.raises(phone.PhoneError, match="前台窗口"):
        run(model, screen=screen, executor=Mock())
    assert screen.call_count == 1
