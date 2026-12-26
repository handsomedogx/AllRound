"""Operation history on simulated devices, with neither ADB nor native Windows calls."""

import asyncio
import json
from unittest.mock import AsyncMock, Mock

import pytest
from PIL import Image
from skydive_agent.types import ActionResult, ScreenFrame

from allround import cooperative, phone
from allround.operation import DetailReporter


@pytest.fixture
def trace():
    events = []

    def receive(kind, message, **kwargs):
        events.append((kind, message, kwargs.get("detail") or ""))

    return DetailReporter(receive), events


@pytest.fixture
def device(monkeypatch):
    fake = Mock()
    fake.foreground.return_value = "org.example.task"
    fake.capture.return_value = Image.new("RGB", (101, 201))
    fake.controls.return_value = [("private-label", 36, 72)]
    monkeypatch.setattr(phone, "AndroidDevice", Mock(return_value=fake))
    monkeypatch.setattr(cooperative, "AndroidDevice", Mock(return_value=fake))
    monkeypatch.setattr(cooperative, "_foreground", Mock(return_value=5))
    monkeypatch.setattr(cooperative, "NewNote", Mock())
    monkeypatch.setattr(asyncio, "sleep", AsyncMock(return_value=None))
    return fake


class FakeModel:
    def __init__(self, *actions):
        self.actions = iter((*actions, {"action": "done", "answer": "complete"}))

    async def stream_fast_action(self, messages):
        yield json.dumps(next(self.actions))


def test_phone_receipts_record_resolved_arguments_and_only_the_return_value(device, trace):
    emit, events = trace
    device.tap.return_value = {"receipt": "device-confirmation"}
    model = FakeModel({"action": "tap", "label": "private-label", "other": "unused-model-data"})
    answer = asyncio.run(phone.run_phone("test-device", "request", "old-history", model, emit))
    assert answer == "complete"
    device.tap.assert_called_once_with(36, 72)
    [sent] = [detail for kind, _, detail in events if kind == "action"]
    [received] = [detail for kind, _, detail in events if kind == "success"]
    assert all(value in sent and value in received for value in ("tap", "36", "72"))
    assert "device-confirmation" in received and "device-confirmation" not in sent
    assert any("org.example.task" in detail for _, _, detail in events)
    for private in ("data:image", "old-history", "unused-model-data", "private-label"):
        assert private not in str(events)


def test_swipe_details_include_duration_and_null_result(device, trace):
    emit, events = trace
    device.swipe.return_value = None
    choice = {"action": "swipe", "x": 500, "y": 1000, "x2": 500, "y2": 250}
    asyncio.run(phone.phone_action(device, choice, (101, 201), [], False, emit))
    device.swipe.assert_called_once_with(50, 200, 50, 50, 400)
    [start, end] = events
    assert start[0] == "action" and end[0] == "success"
    assert all(word in start[2] and word in end[2] for word in ("duration_ms", "400", "200"))
    assert "返回内容" not in start[2] and "无返回值" in end[2]


def test_type_goes_to_device_but_credentials_are_redacted_from_receipts(device, trace):
    emit, events = trace
    device.type_text.return_value = None
    choice = {"action": "type", "text": "abc token=private-value"}
    asyncio.run(phone.phone_action(device, choice, (2, 2), [], False, emit))
    device.type_text.assert_called_once_with(choice["text"])
    assert all("abc" in detail and "private-value" not in detail for _, _, detail in events)


def test_device_error_does_not_copy_error_payload(device, trace):
    emit, events = trace
    device.key.side_effect = RuntimeError("private-transport-error")
    with pytest.raises(phone.PhoneError):
        choice = {"action": "key", "name": "enter"}
        asyncio.run(phone.phone_action(device, choice, (2, 2), [], False, emit))
    assert [kind for kind, _, _ in events] == ["action", "warning"]
    assert "private-transport-error" not in str(events)
    assert "enter" in events[-1][2] and "error" in events[-1][2]


def test_cooperative_switch_handoff_and_note_readback_are_private_details(device, trace):
    emit, events = trace
    note = cooperative.NewNote.return_value
    note.open.return_value = note.write.return_value = None
    note.read.side_effect = ["", "note-content"]
    model = FakeModel(
        {"action": "switch", "device": "android"},
        {"action": "switch", "device": "windows", "handoff": "handoff-value", "unrelated": "ignore-me"},
        {"action": "new_note"}, {"action": "write_note", "text": "note-content"},
    )
    asyncio.run(cooperative.run_cooperative(
        "test-device", "仅限当前应用和新记事本：测试", "", model, emit, None, None,
    ))
    note.write.assert_called_once_with("note-content")
    assert note.read.call_count == 2
    assert "ignore-me" not in str(events)
    summaries = [message for _, message, _ in events]
    assert "handoff-value" not in str(summaries) and "note-content" not in str(summaries)
    assert any("switch" in d and "handoff-value" in d for _, _, d in events)
    assert any("write_note" in d and "note-content" in d for _, _, d in events)
    assert any("read_note" in d and "note-content" in d for _, _, d in events)


def test_cooperative_windows_uses_actual_executor_command_without_frame_bytes(device, trace):
    emit, events = trace
    frame = ScreenFrame(b"private-frame", 1600, 900)

    async def execute(cmd, screen):
        assert screen is frame
        return ActionResult(command=cmd, elapsed_ms=21.5)

    executor = Mock()
    executor.return_value.execute = execute
    model = FakeModel(
        {"action": "switch", "device": "windows"}, {"action": "screen"},
        {"action": "key", "name": "enter", "unrelated": "ignore-me"},
    )
    asyncio.run(cooperative.run_cooperative(
        "test-device", "test", "", model, emit, lambda step: frame, executor,
    ))
    assert any("press" in d and "enter" in d and "21.5" in d for _, _, d in events)
    assert any("1600" in d and "900" in d for _, _, d in events)
    assert all(value not in str(events) for value in ("private-frame", "data:image", "ignore-me"))
