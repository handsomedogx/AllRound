from unittest.mock import Mock

import pytest
from PIL import Image

from allround import phone_power


@pytest.fixture
def panel(monkeypatch):
    device = Mock(serial="test")
    device.capture.side_effect = lambda: Image.new("RGB", (800, 1200), "red")
    device._shell.side_effect = lambda *args: (
        "mIsPowered=true mStayOn=true" if args[0] == "dumpsys" else "0"
    )
    process = Mock()
    process.poll.return_value = None
    popen = Mock(return_value=process)
    monkeypatch.setattr(phone_power, "SCRCPY", Mock())
    monkeypatch.setattr(phone_power, "_executable", lambda: "adb")
    monkeypatch.setattr(phone_power, "AndroidDevice", Mock(return_value=device))
    monkeypatch.setattr(phone_power.subprocess, "Popen", popen)
    monkeypatch.setattr(phone_power.time, "sleep", lambda _: None)
    return phone_power.PhonePanel(), device, process, popen


def test_panel_isolated_by_serial(panel):
    service, device, process, popen = panel
    assert service.handle("test", "frame")["image"].startswith("data:image/jpeg;base64,")
    device._shell.assert_not_called()
    popen.assert_not_called()
    for _ in range(2):
        assert service.handle("test", "start") == {"running": True}
    popen.assert_called_once()
    assert popen.call_args.args[0][1:3] == ["-s", "test"]
    assert not service.handle("other", "stop")["running"]
    process.terminate.assert_not_called()
    service.close()
    process.terminate.assert_called_once()


def test_black_screen_rolls_back(panel):
    service, device, process, _ = panel
    device.capture.side_effect = [Image.new("RGB", (5, 5), "black")]
    with pytest.raises(RuntimeError, match="全黑"):
        service.handle("test", "start")
    process.terminate.assert_called_once()
    assert not service.handle("test", "status")["running"]


def test_unplugged_refuses_standby(panel):
    service, device, _, popen = panel
    device._shell.side_effect = None
    device._shell.return_value = "mIsPowered=false"
    with pytest.raises(RuntimeError, match="供电"):
        service.handle("test", "start")
    popen.assert_not_called()
    device.capture.assert_not_called()


def test_start_checks_one_frame_when_power_ready(panel, monkeypatch):
    service, device, _, _ = panel
    sleep = Mock()
    monkeypatch.setattr(phone_power.time, "sleep", sleep)
    device._shell.side_effect = ["mIsPowered=true", "0", "mIsPowered=true", "mIsPowered=true mStayOn=true"]
    assert service.handle("test", "start")["running"]
    sleep.assert_called_once_with(0.15)
    device.capture.assert_called_once()


def test_failed_start_does_not_capture(panel):
    service, device, process, _ = panel
    process.poll.return_value = 1
    device._shell.side_effect = ["mIsPowered=true", "0", "0"]
    with pytest.raises(RuntimeError, match="启动失败"):
        service.handle("test", "start")
    device.capture.assert_not_called()
