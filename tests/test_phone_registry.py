"""All registry state is under tmp_path. No test starts ADB or accesses a phone."""

import json
import subprocess
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import Mock

import pytest

from allround import android, phone_registry
from allround.phone_registry import PhoneRegistry

ADDRESS = "192.168.1.42:34567"
CODE = "004958"


@pytest.fixture(autouse=True)
def no_adb(monkeypatch, tmp_path):
    monkeypatch.setattr(android.subprocess, "run", Mock(side_effect=AssertionError("external I/O")))
    monkeypatch.setattr(android, "__file__", str(tmp_path / "src" / "allround" / "android.py"))
    monkeypatch.setattr(android.os, "get_exec_path", lambda: [])
    for name in ("ANDROID_HOME", "ANDROID_SDK_ROOT", "LOCALAPPDATA"):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def devices(monkeypatch):
    live = [
        {"serial": "phone-A", "model": "Model A", "state": "device"},
        {"serial": "phone-B", "model": "", "state": "unauthorized"},
        {"serial": "phone-C", "model": "Model C", "state": "offline"},
    ]
    monkeypatch.setattr(android, "list_devices", lambda: live)
    return live


def test_remember_alias_default_reload_offline_and_forget(tmp_path, devices, monkeypatch):
    root = tmp_path / "data"
    one = PhoneRegistry(root)
    two = PhoneRegistry(root)
    assert one.default_serial() == ""
    assert one.handle() == two.handle({}) == {
        "devices": [{**row, "remembered": False, "alias": ""} for row in devices],
        "default_serial": "", "adb_available": True, "error": "",
    }
    assert not root.exists()
    one.handle({"action": "remember", "serial": "phone-A", "alias": "  工位手机  "})
    result = two.handle({"action": "default", "serial": "phone-A"})
    assert result["default_serial"] == one.default_serial() == "phone-A"
    assert result["devices"][0] == {**devices[0], "alias": "工位手机", "remembered": True}
    assert json.loads((root / "phones.json").read_text(encoding="utf-8")) == {
        "devices": [{"serial": "phone-A", "alias": "工位手机", "model": "Model A"}],
        "default_serial": "phone-A",
    }
    devices.clear()
    assert two.handle()["devices"] == [{
        "serial": "phone-A", "state": "offline", "model": "Model A", "alias": "工位手机", "remembered": True,
    }]
    renamed = two.handle({"action": "remember", "serial": "phone-A", "alias": "备用手机"})
    assert renamed["devices"][0]["alias"] == "备用手机"
    assert one.handle({"action": "default", "serial": ""})["default_serial"] == ""
    devices.append({"serial": "phone-A", "state": "device", "model": "New model"})
    assert two.handle({"action": "default", "serial": "phone-A"})["devices"][0]["model"] == "New model"
    result = one.handle({"action": "forget", "serial": "phone-A"})
    assert result["default_serial"] == "" and result["devices"] == [
        {**devices[0], "alias": "", "remembered": False},
    ]
    monkeypatch.setattr(android, "list_devices", Mock(side_effect=AssertionError("unwanted ADB refresh")))
    assert two.default_serial() == ""


def test_default_remembers_authorized_device_and_survives_missing_adb(tmp_path, devices, monkeypatch):
    registry = PhoneRegistry(tmp_path)
    snapshot = registry.handle({"action": "default", "serial": "phone-A", "alias": "主手机"})
    assert snapshot["default_serial"] == "phone-A" and snapshot["devices"][0]["remembered"]
    monkeypatch.setattr(android, "list_devices", Mock(side_effect=android.AdbNotFound("请从 Android 官网下载")))
    result = registry.handle()
    assert not result["adb_available"] and "官网下载" in result["error"]
    assert result["default_serial"] == "phone-A" and result["devices"][0]["state"] == "offline"
    assert not registry.handle({"action": "forget", "serial": "phone-A"})["devices"]
    assert not registry.default_serial()


def test_remove_hides_stale_adb_entries_until_authorized_again(tmp_path, devices):
    registry = PhoneRegistry(tmp_path)
    registry.handle({"action": "remove", "serial": "phone-B"})
    registry.handle({"action": "remove", "serial": "phone-C"})
    registry.handle({"action": "default", "serial": "phone-A"})
    reloaded = PhoneRegistry(tmp_path)
    assert [row["serial"] for row in reloaded.handle()["devices"]] == ["phone-A"]
    assert reloaded.default_serial() == "phone-A"
    devices[1]["state"] = "device"
    assert reloaded.handle()["devices"][1] == {**devices[1], "alias": "", "remembered": False}
    devices[1]["state"] = "offline"
    assert [row["serial"] for row in registry.handle()["devices"]] == ["phone-A", "phone-B"]
    android.subprocess.run.assert_not_called()


def test_disconnect_targets_one_wireless_phone_and_keeps_preferences(tmp_path, devices, monkeypatch):
    registry = PhoneRegistry(tmp_path)
    devices.append({"serial": ADDRESS, "model": "WiFi", "state": "device"})
    registry.handle({"action": "default", "serial": ADDRESS, "alias": "备用"})
    before = registry.path.read_bytes()
    adb = Mock(side_effect=lambda *args, **kwargs: devices.pop())
    monkeypatch.setattr(android, "_adb", adb)
    result = registry.handle({"action": "disconnect", "serial": ADDRESS})
    adb.assert_called_once_with("disconnect", ADDRESS, timeout=5)
    assert registry.path.read_bytes() == before and result["default_serial"] == ADDRESS
    assert result["devices"][0]["state"] == "device"
    assert result["devices"][-1]["state"] == "offline" and result["devices"][-1]["alias"] == "备用"


@pytest.mark.parametrize("serial", ["", None, "phone-A", "127.0.0.1:5555", "8.8.8.8:123", ADDRESS])
def test_disconnect_requires_an_online_lan_address(tmp_path, devices, serial):
    devices.append({"serial": ADDRESS, "state": "offline"})
    with pytest.raises(ValueError):
        PhoneRegistry(tmp_path).handle({"action": "disconnect", "serial": serial})
    android.subprocess.run.assert_not_called()


def test_disconnect_checks_response_by_refreshing_inventory(tmp_path, devices, monkeypatch):
    devices.append({"serial": ADDRESS, "state": "device"})
    monkeypatch.setattr(android, "_adb", Mock(return_value=b"error: no such device"))
    with pytest.raises(ValueError, match="仍在线"):
        PhoneRegistry(tmp_path).handle({"action": "disconnect", "serial": ADDRESS})


@pytest.mark.parametrize("state", ["device", "offline", "unauthorized", None])
def test_remove_clears_saved_alias_and_default_but_keeps_live_connections(tmp_path, devices, state):
    registry = PhoneRegistry(tmp_path)
    registry.handle({"action": "default", "serial": "phone-A", "alias": "主手机"})
    phone = devices[0]
    if state is None:
        devices.remove(phone)
    else:
        phone["state"] = state
    result = registry.handle({"action": "remove", "serial": "phone-A"})
    assert result["default_serial"] == registry.default_serial() == ""
    assert json.loads(registry.path.read_text(encoding="utf-8"))["devices"] == []
    if state == "device":
        assert result["devices"][0] == {**phone, "alias": "", "remembered": False}
    else:
        assert all(row["serial"] != "phone-A" for row in result["devices"])
        devices[:] = [{**phone, "state": "offline"}]
        assert not PhoneRegistry(tmp_path).handle()["devices"]
    android.subprocess.run.assert_not_called()


@pytest.mark.parametrize("serial", ["missing", "phone-A", "invalid serial", "", None])
def test_remove_rejects_unknown_or_unsaved_online_device(tmp_path, devices, serial):
    registry = PhoneRegistry(tmp_path)
    with pytest.raises(ValueError):
        registry.handle({"action": "remove", "serial": serial})
    assert not registry.path.exists()


def test_online_phone_stays_visible_when_preferences_are_read_only(tmp_path, devices, monkeypatch):
    registry = PhoneRegistry(tmp_path)
    registry.handle({"action": "remove", "serial": "phone-C"})
    devices[2]["state"] = "device"
    monkeypatch.setattr(phone_registry.os, "replace", Mock(side_effect=PermissionError()))
    assert registry.handle()["devices"][2]["serial"] == "phone-C"
    with pytest.raises(ValueError, match="保存"):
        registry.handle({"action": "remove", "serial": "phone-B"})


@pytest.mark.parametrize("serial", ["phone-B", "phone-C", "stale", "phone-A", None])
def test_require_a_single_authorized_device_to_add(tmp_path, devices, serial):
    devices.append(devices[0].copy())
    registry = PhoneRegistry(tmp_path)
    for action in ("remember", "default"):
        with pytest.raises(ValueError):
            registry.handle({"action": action, "serial": serial})
    assert not registry.path.exists()


@pytest.mark.parametrize("data", [
    {"action": "shell"}, {"serial": "phone-A"}, {"action": "default"}, {"action": "forget", "serial": ""},
    {"action": "remember", "serial": "phone-A", "alias": "a\nb"},
    {"action": "remember", "serial": "phone-A", "alias": "x" * 65},
    {"action": "default", "serial": "phone-A", "alias": None}, [], {"action": {}},
])
def test_invalid_input_cannot_mutate_preferences(tmp_path, devices, data):
    registry = PhoneRegistry(tmp_path)
    with pytest.raises(ValueError):
        registry.handle(data)
    assert not registry.path.exists()


def test_parallel_instances_serialize_atomic_saves(tmp_path, devices):
    devices[:] = [{"state": "device", "model": "M", "serial": f"usb{k}"} for k in range(10)]

    def remember(row):
        PhoneRegistry(tmp_path).handle({"action": "remember", "serial": row["serial"]})

    with ThreadPoolExecutor(max_workers=4) as workers:
        list(workers.map(remember, devices))
    assert all(row["remembered"] for row in PhoneRegistry(tmp_path).handle()["devices"])
    assert [entry.name for entry in tmp_path.iterdir()] == ["phones.json"]


def test_corrupt_registry_and_failed_replacement_preserve_previous_content(tmp_path, devices, monkeypatch):
    registry = PhoneRegistry(tmp_path)
    registry.handle({"action": "default", "serial": "phone-A"})
    before = registry.path.read_bytes()
    monkeypatch.setattr(phone_registry.os, "replace", Mock(side_effect=PermissionError("private")))
    with pytest.raises(ValueError, match="保存"):
        registry.handle({"action": "forget", "serial": "phone-A"})
    assert registry.path.read_bytes() == before and list(tmp_path.iterdir()) == [registry.path]
    registry.path.write_text("{bad", encoding="utf-8")
    with pytest.raises(ValueError, match="读取"):
        registry.handle({"action": "default", "serial": ""})
    assert registry.path.read_text(encoding="utf-8") == "{bad"


def test_adb_discovery_uses_project_root_only(tmp_path, monkeypatch):
    root = tmp_path / "AllRound"
    fake_cwd = tmp_path / "cwd"
    impostor = fake_cwd / "platform-tools" / "adb.exe"
    impostor.parent.mkdir(parents=True)
    impostor.touch()
    monkeypatch.chdir(fake_cwd)
    monkeypatch.setattr(android, "__file__", str(root / "src" / "allround" / "android.py"))
    with pytest.raises(android.AdbNotFound, match="官网"):
        android._executable()
    registry = PhoneRegistry(tmp_path / "data")
    assert "官网" in registry.handle()["error"]
    with pytest.raises(ValueError, match="官网"):
        registry.handle({"action": "connect", "address": ADDRESS})
    local = root / "platform-tools" / "adb.exe"
    local.parent.mkdir(parents=True)
    local.touch()
    assert android._executable() == str(local)


@pytest.mark.parametrize("address", [
    "example.com:5555", "127.0.0.1:5555", "0.0.0.0:5555", "169.254.1.1:5555",
    "100.64.0.1:5555", "172.15.1.1:5555", "172.32.0.1:5555", "198.51.100.2:5555",
    "8.8.8.8:5555", "224.0.0.1:5555", "255.255.255.255:5555", "10.0.0.0:5555",
    "10.255.255.255:5555", "192.168.1.250", "192.168.1.300:5555", "[::1]:5555",
    "192.168.01.1:5555", "192.168.1.1:65536", "192.168.1.1:0", "192.168.1.1:5555; whoami",
    "192.168.1.1:5555\n", "192.168.1.1:5555 --other", "192.168.1.0/24:5555", None,
])
def test_wireless_requires_explicit_private_ip_and_port(tmp_path, address):
    for action in ("connect", "pair"):
        with pytest.raises(ValueError, match="局域网"):
            PhoneRegistry(tmp_path).handle({"action": action, "address": address, "code": CODE})
    android.subprocess.run.assert_not_called()


@pytest.mark.parametrize("code", [
    123456, "12345", "１２３４５６",  # noqa: RUF001 - Full-width digits must be rejected.
    "123456\n", "123456;test", None,
])
def test_pair_requires_six_ascii_digits(tmp_path, code):
    with pytest.raises(ValueError, match="六位"):
        PhoneRegistry(tmp_path).handle({"action": "pair", "address": ADDRESS, "code": code})
    android.subprocess.run.assert_not_called()


@pytest.mark.parametrize("response", ["connected to", "already connected to"])
def test_pair_stdin_only_then_separate_connect_and_refresh(tmp_path, monkeypatch, response, caplog):
    monkeypatch.setattr(android, "_executable", lambda: "fake/adb.exe")
    registry = PhoneRegistry(tmp_path)
    connect = "192.168.1.42:45678"
    outputs = [
        f"Enter pairing code: Successfully paired to {ADDRESS} [guid=adb-Example]\r\n",
        "List of devices attached\n",
        f"{response} {connect}\r\n",
        f"List of devices attached\n{connect} device model:Example_Droid transport_id:1\n",
    ]
    android.subprocess.run.side_effect = [subprocess.CompletedProcess([], 0, text.encode()) for text in outputs]
    paired = registry.handle({"action": "pair", "address": ADDRESS, "code": CODE})
    assert not paired["devices"]
    result = registry.handle({"action": "connect", "address": connect})
    assert result["devices"] == [
        {"serial": connect, "model": "Example Droid", "state": "device", "alias": "", "remembered": False},
    ]
    calls = android.subprocess.run.call_args_list
    assert [call.args[0] for call in calls] == [
        ["fake/adb.exe", "pair", ADDRESS], ["fake/adb.exe", "devices", "-l"],
        ["fake/adb.exe", "connect", connect], ["fake/adb.exe", "devices", "-l"],
    ]
    assert calls[0].kwargs["input"] == (CODE + "\n").encode()
    assert not any(call.kwargs.get("input") for call in calls[1:])
    assert all(not call.kwargs.get("shell") and call.kwargs["timeout"] for call in calls)
    assert CODE not in caplog.text + repr(paired) + repr(result) and not registry.path.exists()


@pytest.mark.parametrize("action, address, status", [
    ("pair", ADDRESS, 0), ("pair", ADDRESS, 1),
    ("connect", "10.0.0.1:1", 0), ("connect", "172.31.5.100:65535", 1),
])
def test_adb_stdout_failures_and_exit_errors_are_sanitized(tmp_path, monkeypatch, action, address, status):
    monkeypatch.setattr(android, "_executable", lambda: "fake/adb.exe")
    fail = f"Failed to authenticate private {CODE}".encode()
    android.subprocess.run.side_effect = [subprocess.CompletedProcess([], status, fail, fail)]
    with pytest.raises(ValueError, match="失败") as exc:
        PhoneRegistry(tmp_path).handle({"action": action, "address": address, "code": CODE})
    assert "private" not in str(exc.value) and CODE not in str(exc.value)
    assert android.subprocess.run.call_count == 1 and not list(tmp_path.iterdir())


def test_bundled_adb_fallback(tmp_path):
    from allround.scrcpy_install import FOLDER

    bundled = tmp_path / "data" / "tools" / FOLDER / "adb.exe"
    bundled.parent.mkdir(parents=True)
    bundled.touch()
    assert android._executable() == str(bundled)
    local = tmp_path / "platform-tools" / "adb.exe"
    local.parent.mkdir()
    local.touch()
    assert android._executable() == str(local)
