"""Shared workstation preferences, launcher and phone routes, with no real GUI or devices."""

import importlib.util
import json
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from starlette.testclient import TestClient

from allround import android, companion
from allround.api import create_app
from allround.config import BASE_URL, Settings
from allround.workstation import (
    MAX_BAR_WIDTH,
    MIN_BAR_WIDTH,
    BarPositionPreference,
    BarPreference,
    BarWidthPreference,
    PreviewPreference,
)


def _client(root, live, *, record_reasoning=True, **kwargs):
    settings = Settings(live=live, data_root=root, model="test" if live else "", record_reasoning=record_reasoning)
    engine = Mock(
        version="fake", screen_size=Mock(return_value=None),
        run=AsyncMock(return_value="完成"), close=AsyncMock(),
    )
    return TestClient(
        create_app(settings, engine=engine, **kwargs), base_url=BASE_URL,
        headers={"X-AllRound": "1", "X-AllRound-Mode": settings.mode},
    )


def test_bar_preference_requires_boolean_and_replaces_atomically(tmp_path, monkeypatch):
    path = tmp_path / "workstation.json"
    assert BarPreference.load(tmp_path).bar_enabled
    for raw in ("?", "null", "{}", '{"bar_enabled": 0}', '{"bar_enabled": "false"}'):
        path.write_text(raw, encoding="utf-8")
        assert BarPreference.load(tmp_path).bar_enabled
    BarPreference(False).save(tmp_path)
    assert json.loads(path.read_text(encoding="utf-8")) == {"bar_enabled": False}
    monkeypatch.setattr(Path, "replace", Mock(side_effect=OSError("busy")))
    with pytest.raises(OSError):
        BarPreference().save(tmp_path)
    assert not BarPreference.load(tmp_path).bar_enabled
    assert list(tmp_path.iterdir()) == [path]


@pytest.mark.parametrize("width", [MIN_BAR_WIDTH, 685, MAX_BAR_WIDTH])
def test_bar_width_is_independent_and_atomic(tmp_path, monkeypatch, width):
    assert (MIN_BAR_WIDTH, MAX_BAR_WIDTH) == (420, 16384)
    root = tmp_path / "data"
    assert BarWidthPreference.load(root).width == 496
    BarWidthPreference(width).save(root)
    path = root / "bar-width.json"
    assert list(root.iterdir()) == [path]
    assert json.loads(path.read_text(encoding="utf-8")) == {"width": width}
    BarPreference(False).save(root)
    PreviewPreference(False).save(root)
    assert BarWidthPreference.load(root).width == width
    original = {p.name: p.read_bytes() for p in root.iterdir()}
    monkeypatch.setattr(Path, "replace", Mock(side_effect=OSError("busy")))
    with pytest.raises(OSError):
        BarWidthPreference(850).save(root)
    assert {p.name: p.read_bytes() for p in root.iterdir()} == original


@pytest.mark.parametrize("width", [False, True, 419, 16385, 500.0, "500", None, [], {}])
def test_bar_width_rejects_invalid_values_and_ignores_bad_files(tmp_path, width):
    with pytest.raises(ValueError):
        BarWidthPreference(width)
    path = tmp_path / "bar-width.json"
    path.write_text(json.dumps({"width": width}), encoding="utf-8")
    assert BarWidthPreference.load(tmp_path).width == 496


def test_bar_width_load_leaves_damaged_preference_untouched(tmp_path):
    path = tmp_path / "bar-width.json"
    for raw in (b"?", b"null", b"{}", b"[800]", b"\xff"):
        path.write_bytes(raw)
        assert BarWidthPreference.load(tmp_path).width == 496
        assert path.read_bytes() == raw


def test_position_persists_independently_and_atomically(tmp_path, monkeypatch):
    root = tmp_path / "data"
    assert BarPositionPreference.load(root) is None
    BarPreference(False).save(root)
    BarWidthPreference(720).save(root)
    PreviewPreference(False).save(root)
    other = {p.name: p.read_bytes() for p in root.iterdir()}
    position = BarPositionPreference(0.25, 1.0)
    position.save(root)
    path = root / "bar-position.json"
    assert json.loads(path.read_text(encoding="utf-8")) == {"x": 0.25, "y": 1.0}
    assert BarPositionPreference.load(root) == position
    monkeypatch.setattr(Path, "replace", Mock(side_effect=OSError("busy")))
    with pytest.raises(OSError):
        BarPositionPreference(1, 0).save(root)
    assert BarPositionPreference.load(root) == position
    assert {p.name: p.read_bytes() for p in root.iterdir() if p != path} == other


@pytest.mark.parametrize(
    "value", [False, True, -0.01, 1.01, float("nan"), float("inf"), -float("inf"), "0.5", None, [], {}],
)
def test_position_rejects_invalid_ratios_and_ignores_corrupt_values(tmp_path, value):
    path = tmp_path / "bar-position.json"
    for x, y in ((value, 0), (1, value)):
        with pytest.raises(ValueError):
            BarPositionPreference(x, y)
        path.write_text(json.dumps({"x": x, "y": y}), encoding="utf-8")
        assert BarPositionPreference.load(tmp_path) is None


def test_position_damaged_file_is_not_overwritten(tmp_path):
    path = tmp_path / "bar-position.json"
    for raw in (b"?", b"null", b'{"x": 0}', b'{"y": 1}', b"[0,1]", b"\xff"):
        path.write_bytes(raw)
        assert BarPositionPreference.load(tmp_path) is None
        assert path.read_bytes() == raw


def test_position_roundtrip_and_scaling_on_offset_displays(tmp_path):
    area, size = (-1920, -400, 0, 640), (497, 63)
    for xy in ((-1920, -400), (-497, 577), (-1517, 199), (-498, -399)):
        position = BarPositionPreference.from_pixels(xy, area, size)
        position.save(tmp_path)
        assert BarPositionPreference.load(tmp_path).to_pixels(area, size) == xy
    # Exactly half a pixel of travel rounds up on both axes, even on a negative display.
    assert BarPositionPreference(0.5, 0.5).to_pixels(area, size) == (-1208, 89)
    assert BarPositionPreference(0.25, 1).to_pixels((10, 20, 1010, 820), (600, 100)) == (110, 720)
    assert BarPositionPreference.from_pixels((-2300, 900), area, size) == BarPositionPreference(0, 1)
    assert BarPositionPreference.from_pixels((500, -800), area, size) == BarPositionPreference(1, 0)


def test_position_handles_zero_travel_per_axis():
    area = (50, -200, 550, 100)
    for size in ((500, 300), (600, 500)):
        assert BarPositionPreference.from_pixels((320, -65), area, size) == BarPositionPreference(0, 0)
        assert BarPositionPreference(1, 1).to_pixels(area, size) == (50, -200)
    assert BarPositionPreference.from_pixels((99, -80), area, (500, 60)) == BarPositionPreference(0, 0.5)
    assert BarPositionPreference(0.75, 1).to_pixels(area, (100, 300)) == (350, -200)


def test_preview_uses_legacy_file_and_preserves_existing_choice_on_write_failure(tmp_path, monkeypatch):
    path = tmp_path / "preview.json"
    assert PreviewPreference.load(tmp_path).preview_enabled
    for raw in ("?", "null", "{}", '{"show": 1}', '{"show": "true"}', '{"show": false}'):
        path.write_text(raw, encoding="utf-8")
        assert not PreviewPreference.load(tmp_path).preview_enabled
    PreviewPreference(True).save(tmp_path)
    assert json.loads(path.read_text(encoding="utf-8")) == {"show": True}
    monkeypatch.setattr(Path, "replace", Mock(side_effect=OSError("busy")))
    with pytest.raises(OSError):
        PreviewPreference(False).save(tmp_path)
    assert PreviewPreference.load(tmp_path).preview_enabled
    assert list(tmp_path.iterdir()) == [path]


@pytest.mark.parametrize("live", [True, False])
def test_controls_are_console_only_and_live_across_restarts(tmp_path, live, monkeypatch):
    show, shutdown = Mock(), Mock()
    adb = Mock(side_effect=AssertionError("unauthorized phone operation"))
    monkeypatch.setattr(android, "list_devices", adb)
    mode, other = ("live", "local") if live else ("local", "live")
    with _client(tmp_path, live, show_bar=show, shutdown=shutdown) as client:
        for path in ("/api/workstation", "/api/phones"):
            for headers, status in [({"X-AllRound": ""}, 403), ({"X-AllRound-Mode": other}, 409)]:
                assert client.get(path, headers=headers).status_code == status
                assert client.post(path, headers=headers, json={"bar_enabled": False}).status_code == status
        path = "/api/workstation"
        assert client.get(path).json() == {"mode": mode, "bar_enabled": True, "preview_enabled": True}
        for bad in (
            {}, {"show": True}, {"bar_enabled": 0}, {"bar_enabled": None}, {"bar_enabled": "false"},
            {"preview_enabled": 1}, {"preview_enabled": None}, {"preview_enabled": "true"},
            {"bar_enabled": False, "preview_enabled": []}, {"bar_enabled": 1, "preview_enabled": False},
        ):
            assert client.post(path, json=bad).status_code == 400
        assert client.get("/api/status").json()["bar_enabled"] is True
        off = client.post(path, json={"bar_enabled": False})
        assert off.json() == {"mode": mode, "bar_enabled": False, "preview_enabled": True}
        assert not (tmp_path / "preview.json").exists()
        status = client.get("/api/status").json()
        assert status["ready"] and not status["bar_enabled"]
        shutdown.assert_not_called()
        show.assert_not_called()
        adb.assert_not_called()
    with _client(tmp_path, not live, show_bar=show) as client:
        assert client.get(path).json() == {"mode": other, "bar_enabled": False, "preview_enabled": True}
        assert client.get("/api/status").json()["bar_enabled"] is False
        enabled = client.post(path, json={"bar_enabled": True})
        assert enabled.json() == {"mode": other, "bar_enabled": True, "preview_enabled": True}
        assert client.get("/api/status").json()["bar_enabled"] is True
        assert BarPreference.load(tmp_path).bar_enabled
        show.assert_called_once_with()


@pytest.mark.parametrize(("live", "record"), [(True, True), (True, False), (False, True)])
def test_preview_can_be_toggled_independently_of_bar_and_capture(tmp_path, live, record):
    show = Mock()
    path = "/api/workstation"
    (tmp_path / "preview.json").write_text('{"show":false}', encoding="utf-8")
    with _client(tmp_path, live, record_reasoning=record, show_bar=show) as client:
        assert not client.get(path).json()["preview_enabled"]
        status = client.get("/api/status").json()
        assert status["preview_enabled"] is False
        assert status["preview_available"] is (live and record)
        saved = client.post(path, json={"preview_enabled": True}).json()
        assert saved["bar_enabled"] and saved["preview_enabled"]
        assert not (tmp_path / "workstation.json").exists()
        assert PreviewPreference.load(tmp_path).preview_enabled
        status = client.get("/api/status").json()
        assert status["preview_enabled"] and status["preview_available"] is (live and record)
        off = client.post(path, json={"bar_enabled": False, "preview_enabled": False}).json()
        assert not off["bar_enabled"] and not off["preview_enabled"]
        show.assert_not_called()
    with _client(tmp_path, not live, show_bar=show) as client:
        status = client.get("/api/status").json()
        assert not status["bar_enabled"] and not status["preview_enabled"]
        assert not client.post(path, json={"preview_enabled": True}).json()["bar_enabled"]
        assert client.get("/api/status").json()["preview_enabled"]
        show.assert_not_called()


def test_preference_failures_leave_status_consistent(tmp_path, monkeypatch):
    show = Mock(side_effect=OSError("private-path"))
    BarPreference(False).save(tmp_path)
    with _client(tmp_path, False, show_bar=show) as client:
        path = "/api/workstation"
        failed = client.post(path, json={"bar_enabled": True})
        assert failed.status_code == 500 and "private-path" not in failed.text
        assert client.get(path).json()["bar_enabled"] is True
        monkeypatch.setattr(BarPreference, "save", Mock(side_effect=OSError("private-path")))
        failed = client.post(path, json={"bar_enabled": False})
        assert failed.status_code == 500 and "private-path" not in failed.text
        assert client.get("/api/status").json()["bar_enabled"] is True
        failed = client.post(path, json={"bar_enabled": False, "preview_enabled": False})
        assert failed.status_code == 500 and "private-path" not in failed.text
        assert client.get(path).json()["preview_enabled"] is True
        assert PreviewPreference.load(tmp_path).preview_enabled
        monkeypatch.setattr(PreviewPreference, "save", Mock(side_effect=OSError("private-path")))
        failed = client.post(path, json={"preview_enabled": False})
        assert failed.status_code == 500 and "private-path" not in failed.text
        assert client.get("/api/status").json()["preview_enabled"] is True


@pytest.mark.parametrize("target", ["android", "cooperative"])
def test_phone_preferences_apply_to_new_tasks_only(tmp_path, target, monkeypatch):
    devices = [{"model": "Fake", "serial": s, "state": "device"} for s in ("usb-a", "usb-b")]
    monkeypatch.setattr(android, "list_devices", lambda: devices)
    phones, tasks = "/api/phones", "/api/tasks"
    task = {"text": "看当前页面", "target": target}
    with _client(tmp_path, False) as client:
        assert client.get(phones).json()["mode"] == "local"
        assert client.post(phones, json={"action": "bad"}).status_code == 400
        saved = client.post(phones, json={"action": "default", "serial": "usb-a", "alias": "工作手机"})
        assert saved.json()["default_serial"] == "usb-a"
        assert client.post(tasks, json=task).status_code == 422
        assert client.get("/api/devices").status_code == 403
    with _client(tmp_path, True) as client:
        info = client.get(phones).json()
        assert info["mode"] == "live" and info["devices"][0]["alias"] == "工作手机"
        assert client.get("/api/devices").json()["default_serial"] == "usb-a"
        first = client.post(tasks, json=task).json()
        assert first["serial"] == "usb-a"
        assert client.post(phones, json={"action": "default", "serial": "usb-b"}).status_code == 200
        assert client.post(tasks, json=task).json()["serial"] == "usb-b"
        assert client.post(tasks, json={**task, "serial": "usb-a"}).json()["serial"] == "usb-a"
        assert client.post(tasks, json={"text": "检查"}).json()["target"] == "windows"
        continuation = {**task, "conversation_id": first["conversation_id"]}
        assert client.post(tasks, json=continuation).status_code == 400
        assert client.post(tasks, json={**continuation, "serial": "usb-b"}).status_code == 400
        assert client.post(tasks, json={**continuation, "serial": "usb-a"}).status_code == 202
        path = f"{tasks}/{first['id']}"
        for _ in range(100):
            if client.get(path).json()["status"] == "completed":
                break
            time.sleep(0.01)
        assert client.post(path + "/retry", json={}).json()["serial"] == "usb-a"


def test_wireless_disconnect_blocked_while_busy(tmp_path, monkeypatch):
    monkeypatch.setattr(android, "list_devices", Mock(side_effect=AssertionError("unexpected ADB access")))
    with _client(tmp_path, True) as client:
        worker = client.app.state.worker
        monkeypatch.setattr(type(worker), "busy", property(lambda self: True))
        response = client.post("/api/phones", json={"action": "disconnect", "serial": "192.168.0.5:35700"})
        assert response.status_code == 409


def test_native_poll_exits_only_the_bar(monkeypatch):
    bar = companion.FloatingBar.__new__(companion.FloatingBar)
    bar._quit_app, request = Mock(), Mock()
    monkeypatch.setattr(companion, "request", request)
    bar._polled({"bar_enabled": False})
    bar._quit_app.assert_called_once_with()
    request.assert_not_called()


@pytest.fixture
def launcher(monkeypatch):
    monkeypatch.setattr(sys, "path", sys.path.copy())
    monkeypatch.setattr(sys, "dont_write_bytecode", True)
    spec = importlib.util.spec_from_file_location("launcher", Path(__file__).parents[1] / "run.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.os = SimpleNamespace(name="nt")
    module.show_companion, module.webbrowser = Mock(), Mock()
    return module


def test_launcher_respects_saved_preference_and_no_ui(tmp_path, launcher):
    settings = Settings(data_root=tmp_path, model="test")
    current = {"mode": "live", "ready": True}
    BarPreference(False).save(tmp_path)
    launcher.start(settings, current, True)
    BarPreference(True).save(tmp_path)
    launcher.start(settings, current, False, web=True)
    launcher.webbrowser.open.assert_not_called()
    launcher.show_companion.assert_not_called()
    launcher.start(settings, current, True)
    launcher.show_companion.assert_called_once_with(settings)


@pytest.mark.parametrize(("flag", "route"), [
    ("--settings", "/#settings"), ("--console", "/"), ("--configure", "/#model"),
])
def test_settings_launcher_never_switches_active_mode(tmp_path, monkeypatch, launcher, flag, route):
    settings = Settings(data_root=tmp_path, model="test")
    launcher.start = Mock(return_value={"mode": "live", "ready": True})
    launcher.status = Mock(side_effect=[{"mode": "live"}, None])
    monkeypatch.setattr(sys, "argv", ["run.py", "start", flag])
    monkeypatch.setattr(Settings, "load", Mock(return_value=settings))
    launcher.main()
    launcher.start.assert_not_called()
    Settings.load.assert_not_called()
    launcher.webbrowser.open.assert_called_once_with(BASE_URL + route)
    launcher.main()
    Settings.load.assert_called_once_with(True)
    launcher.start.assert_called_once_with(settings, None, show_ui=False)
    launcher.webbrowser.open.assert_called_with(BASE_URL + route)
