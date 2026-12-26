"""Local-only, explicitly selected Android screen-off session."""

import base64
import io
import os
import subprocess
import threading
import time
from pathlib import Path

from .android import AndroidDevice, _executable

SCRCPY = Path(__file__).resolve().parents[2] / "data/tools/scrcpy-win64-v5.2/scrcpy.exe"


def _checked_frame(device):
    frame = device.capture()
    if frame.convert("L").getextrema() == (0, 0):
        raise RuntimeError("截图全黑，请切换到普通桌面后重新检查。")
    return frame


def _preview(device):
    frame = _checked_frame(device)
    frame.thumbnail((640, 1080))
    output = io.BytesIO()
    frame.save(output, "JPEG", quality=78)
    return "data:image/jpeg;base64," + base64.b64encode(output.getvalue()).decode("ascii")


class PhonePanel:
    def __init__(self):
        self.lock = threading.Lock()
        self.sessions = {}
        self.closed = False

    def handle(self, serial, action):
        if not isinstance(serial, str) or not serial.strip() or len(serial) > 256:
            raise RuntimeError("请选择手机。")
        if action not in ("status", "frame", "start", "stop"):
            raise RuntimeError("未知手机操作。")
        with self.lock:
            if self.closed:
                raise RuntimeError("工作站正在停止。")
            session = self.sessions.get(serial)
            if session and session[0].poll() is not None:
                self.sessions.pop(serial)
                session = None
            if action == "stop":
                if session:
                    self._stop(serial)
                return {"running": False}
            if action == "status":
                return {"running": bool(session)}
            device = AndroidDevice(serial)
            if action == "frame":
                return {"running": bool(session), "image": _preview(device)}
            if not session:
                self._start(device)
            return {"running": True}

    def _start(self, device):
        if not SCRCPY.is_file():
            raise RuntimeError("请按 README 安装 scrcpy 便携版。")
        device._check()
        power = device._shell("dumpsys", "power")
        if "mIsPowered=true" not in power:
            raise RuntimeError("未检测到供电，请接电后再启动。")
        original = device._shell("settings", "get", "global", "stay_on_while_plugged_in")
        device._verify_transport()
        process = subprocess.Popen(
            [str(SCRCPY), "-s", device.serial, "--no-window", "--no-video", "--no-audio",
             "--no-power-on", "--turn-screen-off", "--stay-awake"],
            env={**os.environ, "ADB": _executable()},
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        self.sessions[device.serial] = (process, device, original)
        try:
            # A device already kept awake won't have a power-state transition.
            # Otherwise start validation as soon as Android applies scrcpy's request.
            deadline = time.monotonic() + 6
            if "mStayOn=true" in power:
                time.sleep(1)
            while True:
                if process.poll() is not None:
                    raise RuntimeError("关屏服务启动失败，请检查 scrcpy 和 ADB 连接。")
                power = device._shell("dumpsys", "power")
                if "mIsPowered=true" not in power:
                    raise RuntimeError("手机已断开供电，请接电后再启动。")
                if "mStayOn=true" in power:
                    break
                if time.monotonic() >= deadline:
                    raise RuntimeError("系统未确认接电保活，请检查调试权限和设备管理限制。")
                time.sleep(0.15)
            _checked_frame(device)
            if process.poll() is not None:
                raise RuntimeError("关屏服务启动失败，请检查 scrcpy 和 ADB 连接。")
        except (RuntimeError, OSError):
            self._stop(device.serial)
            raise

    def _stop(self, serial):
        process, device, original = self.sessions[serial]
        if process.poll() is None:
            process.terminate()
            process.wait(timeout=5)
        self.sessions.pop(serial)
        # The scrcpy server restores settings when its client disconnects.
        for _ in range(10):
            time.sleep(0.5)
            device._verify_transport()
            if device._shell("settings", "get", "global", "stay_on_while_plugged_in") == original:
                return
        raise RuntimeError(f"请检查手机充电常亮设置，原值为 {original}。")

    def close(self):
        with self.lock:
            self.closed = True
            for serial in list(self.sessions):
                try:
                    self._stop(serial)
                except (RuntimeError, OSError, subprocess.TimeoutExpired):
                    continue
