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
    pairing = data["action"] == "pair"
    if pairing:
        code = data.get("code")
        if not isinstance(code, str) or not re.fullmatch(r"[0-9]{6}", code):
            raise ValueError("请输入手机显示的六位数字配对码。")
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
            raise ValueError("配对失败，请确认电脑和手机在同一局域网，并重新获取配对端口和配对码。")
    elif not re.fullmatch(r"(?:already )?connected to " + re.escape(address), response, re.I):
        raise ValueError("连接失败，请确认已完成配对，并填写无线调试主页的连接端口。")


def _serial(value) -> str:
    if (not isinstance(value, str) or not 1 <= len(value) <= 256 or not value.isprintable()
            or any(char.isspace() for char in value)):
        raise ValueError("请选择有效的手机。")
    return value


def _alias(value) -> str:
    if not isinstance(value, str) or not value.isprintable() or len(value) > 64:
        raise ValueError("手机别名请使用 64 个以内的可显示字符。")
    return value.strip()


class PhoneRegistry:
    def __init__(self, data_root: Path):
        self.path = data_root / "phones.json"

    def default_serial(self) -> str:
        """Read the default without running ADB or changing a connection."""
        with _LOCK:
            return self._load()[1]

    def _load(self) -> tuple[dict[str, dict], str]:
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
            return phones, default
        except FileNotFoundError:
            return {}, ""
        except (OSError, KeyError, TypeError, ValueError, RecursionError):
            raise ValueError(_FILE_ERROR) from None

    def _save(self, phones: dict, default: str) -> None:
        temp = None
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=self.path.parent, prefix=".phones-", delete=False,
            ) as stream:
                temp = Path(stream.name)
                json.dump({"devices": list(phones.values()), "default_serial": default}, stream, ensure_ascii=False)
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
        if not isinstance(data, dict) or (data and data.get("action") not in (
            "pair", "connect", "remember", "forget", "default",
        )):
            raise ValueError("不支持此手机管理操作。")
        action = data.get("action")
        if action in ("pair", "connect"):
            _wireless(data)

        error = ""
        try:
            live = android.list_devices()
        except android.AdbNotFound as exc:
            live, error = [], str(exc)
        except RuntimeError:
            live, error = [], _LIST_ERROR

        with _LOCK:
            phones, default = self._load()
            if action in ("remember", "default", "forget"):
                serial = data.get("serial")
                if action == "default" and serial == "":
                    default = ""
                elif action == "forget":
                    phones.pop(_serial(serial), None)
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
                self._save(phones, default)

        devices = []
        seen = set()
        for item in live:
            serial = item["serial"]
            seen.add(serial)
            known = phones.get(serial, {})
            devices.append({
                "serial": serial, "state": item["state"], "model": item.get("model") or known.get("model", ""),
                "alias": known.get("alias", ""), "remembered": bool(known),
            })
        for serial, known in phones.items():
            if serial not in seen:
                devices.append({**known, "state": "offline", "remembered": True})
        return {"devices": devices, "default_serial": default, "adb_available": not error, "error": error}
