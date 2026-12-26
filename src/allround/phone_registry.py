"""Local phone preferences shared by the two workstation modes. No device secrets are stored."""

import json
import os
import re
from contextlib import suppress
from ipaddress import IPv4Address, IPv4Network
from pathlib import Path
from tempfile import NamedTemporaryFile
from threading import Lock

from . import android
from .phone_pairing import QrPairing

_LOCK = Lock()  # A request may be handled by a different registry instance or worker thread.
_LAN = tuple(IPv4Network(prefix) for prefix in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"))
_ADDRESS_ERROR = "请填写手机无线调试页面显示的局域网 IPv4 地址和端口，例如 192.168.1.20:37123。"
_LIST_ERROR = "无法读取 ADB 设备列表，请检查 Android SDK Platform-Tools 和手机连接。"
_FILE_ERROR = "无法读取已记住的手机，请检查 data/phones.json 文件。"


def _address(value) -> str:
    match = re.fullmatch(r"([0-9.]{7,15}):([0-9]{1,5})", value) if isinstance(value, str) else None
    if not match or not 1 <= int(match[2]) <= 65535:
        raise ValueError(_ADDRESS_ERROR)
    try:
        ip = IPv4Address(match[1])
    except ValueError:
        raise ValueError(_ADDRESS_ERROR) from None
    if not any(net.network_address < ip < net.broadcast_address for net in _LAN):
        raise ValueError(_ADDRESS_ERROR)
    return f"{ip}:{int(match[2])}"


def _wireless(data: dict) -> None:
    address = _address(data.get("address"))
    code = None
    if data["action"] == "pair":
        code = data.get("code")
        if not isinstance(code, str) or not re.fullmatch(r"[0-9]{6}", code):
            raise ValueError("请输入手机显示的六位数字配对码。")
    _run_wireless(address, code)


def _run_wireless(address: str, code: str | None) -> None:
    pairing = code is not None
    try:
        if pairing:
            # adb prompts on stdin when no code is passed in the argument list.
            output = android._adb("pair", address, input_data=(code + "\n").encode("ascii"), timeout=15)
        else:
            output = android._adb("connect", address, timeout=15)
    except android.AdbNotFound as exc:
        raise ValueError(str(exc)) from None
    except RuntimeError:
        output = b""
    # Some versions print failures on stdout with exit status 0. Never echo ADB output.
    response = output.decode("utf-8", "replace").strip()
    if pairing:
        pattern = r"(?:Enter pairing code:\s*)?Successfully paired to " + re.escape(address)
        if not re.fullmatch(pattern + r"(?: \[guid=[^\r\n]+\])?", response, re.I):
            raise ValueError("配对失败，请确认电脑和手机在同一局域网，并重新获取二维码或配对码。")
    elif not re.fullmatch(r"(?:already )?connected to " + re.escape(address), response, re.I):
        raise ValueError("连接失败，请确认已完成配对，并填写无线调试主页的连接端口。")


def _serial(value) -> str:
    if (not isinstance(value, str) or not 1 <= len(value) <= 256 or not value.isprintable()
            or any(char.isspace() for char in value)):
        raise ValueError("请选择有效的手机。")
    return value


def _disconnect(serial, live: list[dict]) -> None:
    # An unqualified "adb disconnect" would drop every wireless device.
    address = _address(serial)
    matches = [item for item in live if item["serial"] == address]
    if serial != address or len(matches) != 1 or matches[0]["state"] != "device":
        raise ValueError("连接已变化，请刷新设备。")
    try:
        android._adb("disconnect", address, timeout=5)
    except RuntimeError:
        raise ValueError("未能断开无线连接，请刷新设备。") from None


def _alias(value) -> str:
    if not isinstance(value, str) or not value.isprintable() or len(value) > 64:
        raise ValueError("手机别名请使用 64 个以内的可显示字符。")
    return value.strip()


class PhoneRegistry:
    def __init__(self, data_root: Path):
        self.path = data_root / "phones.json"
        self._qr = QrPairing()

    def default_serial(self) -> str:
        """Read the default without running ADB or changing a connection."""
        with _LOCK:
            return self._load()[1]

    def _load(self) -> tuple[dict[str, dict], str, set[str]]:
        try:
            saved = json.loads(self.path.read_text(encoding="utf-8"))
            if not isinstance(saved["devices"], list):
                raise ValueError
            phones = {}
            for entry in saved["devices"]:
                serial = _serial(entry["serial"])
                model = entry["model"]
                if serial in phones or not isinstance(model, str) or not model.isprintable():
                    raise ValueError
                phones[serial] = {"serial": serial, "model": model, "alias": _alias(entry["alias"])}
            default = saved["default_serial"]
            if default != "" and default not in phones:
                raise ValueError
            removed = saved.get("hidden_serials", [])
            if not isinstance(removed, list):
                raise ValueError
            hidden = {_serial(value) for value in removed}
            if not hidden.isdisjoint(phones):
                raise ValueError
            return phones, default, hidden
        except FileNotFoundError:
            return {}, "", set()
        except (OSError, KeyError, TypeError, ValueError, RecursionError):
            raise ValueError(_FILE_ERROR) from None

    def _save(self, phones: dict, default: str, hidden: set[str]) -> None:
        saved = {"devices": list(phones.values()), "default_serial": default}
        if hidden:
            saved["hidden_serials"] = sorted(hidden)
        temp = None
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=self.path.parent, prefix=".phones-", delete=False,
            ) as stream:
                temp = Path(stream.name)
                json.dump(saved, stream, ensure_ascii=False)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temp, self.path)
        except OSError:
            if temp:
                with suppress(OSError):
                    temp.unlink(missing_ok=True)
            raise ValueError("无法保存手机列表，请检查 data 文件夹的写入权限。") from None

    def handle(self, data: dict | None = None) -> dict:
        if data is None:
            data = {}
        if not isinstance(data, dict):
            raise ValueError("不支持此手机管理操作。")
        action = data.get("action")
        if action == "qr_start":
            return self._qr.start()
        if action == "qr_cancel":
            return {"cancelled": self._qr.cancel(data.get("session"))}
        if action == "qr_poll":
            match = self._qr.poll(data.get("session"))
            if match:
                address, code = match
                _run_wireless(_address(address), code)
            return {"paired": bool(match)}
        if data and action not in ("pair", "connect", "disconnect", "remember", "forget", "remove", "default"):
            raise ValueError("不支持此手机管理操作。")
        if action in ("pair", "connect"):
            _wireless(data)

        error = ""
        try:
            live = android.list_devices()
            if action == "disconnect":
                _disconnect(data.get("serial"), live)
                live = android.list_devices()
                if any(item["serial"] == data["serial"] and item["state"] == "device" for item in live):
                    raise ValueError("设备仍在线，请检查无线调试状态。")
        except android.AdbNotFound as exc:
            live, error = [], str(exc)
        except RuntimeError:
            live, error = [], _LIST_ERROR

        seen = {item["serial"] for item in live}
        online = {item["serial"] for item in live if item["state"] == "device"}
        with _LOCK:
            phones, default, hidden = self._load()
            # ADB may keep reporting a removed device until it reconnects.
            restored = hidden & online
            hidden.difference_update(online)
            if action in ("remember", "default", "forget", "remove"):
                serial = data.get("serial")
                if action == "default" and serial == "":
                    default = ""
                elif action in ("forget", "remove"):
                    serial = _serial(serial)
                    if action == "remove":
                        if serial not in phones and (serial not in seen or serial in online):
                            raise ValueError("没有可删除的手机记录，请刷新设备。")
                        if serial not in online:
                            hidden.add(serial)
                    phones.pop(serial, None)
                    if default == serial:
                        default = ""
                else:
                    serial = _serial(serial)
                    known = phones.get(serial, {})
                    matches = [item for item in live if item["serial"] == serial]
                    if len(matches) > 1:
                        raise ValueError("发现重复的手机序列号，请断开重复连接后刷新。")
                    if not known and (not matches or matches[0]["state"] != "device"):
                        raise ValueError(error or "请先连接手机并在手机上允许调试，再记住此手机。")
                    model = matches[0].get("model") if matches else ""
                    if not model or not model.isprintable():
                        model = known.get("model", "")
                    phones[serial] = {
                        "serial": serial,
                        "model": model,
                        "alias": _alias(data.get("alias", known.get("alias", ""))),
                    }
                    if action == "default":
                        default = serial
                self._save(phones, default, hidden)
            elif restored:
                # A read-only preferences file must not hide an authorized phone.
                with suppress(ValueError):
                    self._save(phones, default, hidden)

        devices = []
        for item in live:
            serial = item["serial"]
            if serial in hidden:
                continue
            known = phones.get(serial, {})
            devices.append({
                "serial": serial, "state": item["state"], "model": item.get("model") or known.get("model", ""),
                "alias": known.get("alias", ""), "remembered": bool(known),
            })
        for serial, known in phones.items():
            if serial not in seen:
                devices.append({**known, "state": "offline", "remembered": True})
        return {"devices": devices, "default_serial": default, "adb_available": not error, "error": error}
