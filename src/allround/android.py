"""Synchronous ADB operations. Run off the event loop, one transport per task."""

import io
import os
import re
import shlex
import subprocess
import time
import xml.etree.ElementTree as ET
from pathlib import Path

from PIL import Image
from skydive_agent.actions.android_executor import ANDROID_APP_PACKAGES

from .scrcpy_install import FOLDER

_KEYS = {"back": "4", "home": "3", "recents": "187", "enter": "66", "delete": "67"}
_CALCULATORS = (
    "com.coloros.calculator",
    "com.android.calculator2",
    "com.google.android.calculator",
    "com.miui.calculator",
    "com.sec.android.app.popupcalculator",
    "com.huawei.calculator",
)
_PACKAGE = re.compile(r"[a-zA-Z][a-zA-Z0-9_]*(?:\.[a-zA-Z][a-zA-Z0-9_]*)+")
_DISCONNECTED = "手机连接已变化，请确认 ADB 授权并重新选择设备。"


class AdbNotFound(RuntimeError):
    """The workstation does not have Platform-Tools installed."""


def _executable() -> str:
    # A desktop app may inherit an older PATH than the Android SDK installer.
    for root in (
        os.environ.get("ANDROID_HOME"),
        os.environ.get("ANDROID_SDK_ROOT"),
        os.path.join(os.environ.get("LOCALAPPDATA", ""), "Android", "Sdk"),
        Path(__file__).resolve().parents[2],
    ):
        if root and os.path.isabs(root):
            exe = Path(root) / "platform-tools" / "adb.exe"
            if exe.is_file():
                return str(exe)
    # Do not implicitly search the current working directory for adb.exe.
    for folder in os.get_exec_path():
        exe = Path(folder) / ("adb.exe" if os.name == "nt" else "adb")
        if exe.is_absolute() and exe.is_file():
            return str(exe)
    bundled = Path(__file__).resolve().parents[2] / "data" / "tools" / FOLDER / "adb.exe"
    if bundled.is_file():
        return str(bundled)
    raise AdbNotFound(
        "未找到 adb。请从 Android 官网下载 SDK Platform-Tools，将解压后的 platform-tools 文件夹放入 AllRound 根目录。"
    )


def _adb(*args: str, timeout: int = 10, input_data: bytes | None = None) -> bytes:
    try:
        result = subprocess.run(
            [_executable(), *args],
            stdin=subprocess.DEVNULL if input_data is None else None,
            input=input_data,
            capture_output=True,
            timeout=timeout,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except subprocess.TimeoutExpired:
        raise RuntimeError("ADB 响应超时，请检查手机连接。") from None
    except OSError:
        raise RuntimeError("无法运行 adb，请检查 Android SDK Platform-Tools。") from None
    if result.returncode:
        raise RuntimeError("ADB 操作失败，请检查连接、USB 调试授权和手机操作权限。")
    return result.stdout


def _devices():
    for line in _adb("devices", "-l").decode("utf-8", "replace").splitlines():
        parts = line.split()
        if len(parts) < 2 or parts[0] == "List" or line.startswith("*"):
            continue
        serial, state, *fields = parts
        attrs = dict(field.split(":", 1) for field in fields if ":" in field)
        yield (
            {"serial": serial, "state": state, "model": attrs.get("model", "").replace("_", " ")},
            attrs.get("transport_id"),
        )


def list_devices() -> list[dict[str, str]]:
    return [entry for entry, _ in _devices()]


class AndroidDevice:
    """Bind to the selected transport, never adb's implicit default device."""

    def __init__(self, serial: str):
        if not isinstance(serial, str) or not serial.strip():
            raise RuntimeError("请选择要控制的手机。")
        matches = [(info, tid) for info, tid in _devices() if info["serial"] == serial]
        if len(matches) != 1:
            raise RuntimeError(_DISCONNECTED)
        info, tid = matches[0]
        if info["state"] != "device" or not tid or not tid.isdecimal():
            raise RuntimeError("手机离线或未授权，请检查连接并在手机上允许调试。")
        self.serial = serial
        self._transport = tid
        self._size: tuple[int, int] | None = None
        self.focused_editor = None
        self._first_observation = True

    def _run(self, *args: str, timeout: int = 10) -> bytes:
        return _adb("-t", self._transport, *args, timeout=timeout)

    def _shell(self, *args: str) -> str:
        return self._run("shell", *args).decode("utf-8", "replace").strip()

    def _verify_transport(self) -> None:
        # A restarted adb server can reuse transport IDs.
        if self._run("get-serialno").decode("utf-8", "replace").strip() != self.serial:
            raise RuntimeError(_DISCONNECTED)

    def _policy(self) -> str:
        self._verify_transport()
        return self._shell("dumpsys", "window", "policy")

    @staticmethod
    def _ready(policy: str) -> bool:
        return bool(
            re.search(r"\b(?:showing|mIsShowing)=false\b", policy)
            and not re.search(r"\b(?:showing|mIsShowing|inputRestricted|mInputRestricted)=true\b", policy)
            and re.search(r"\binteractiveState=INTERACTIVE_STATE_AWAKE\b", policy)
        )

    def _prepare_screen(self, policy: str) -> str:
        # Only before the first observation. Never resume an action on a stale frame.
        if set(re.findall(r"\b(?:secure|mSecure)=(true|false)\b", policy)) != {"false"}:
            return policy
        if re.search(r"\binteractiveState=INTERACTIVE_STATE_(?:SLEEP|ASLEEP|GOING_TO_SLEEP)\b", policy):
            self._shell("input", "keyevent", "KEYCODE_WAKEUP")
            policy = self._policy()
        dismissed = False
        for _ in range(10):
            if self._ready(policy):
                break
            if re.search(r"\binteractiveState=INTERACTIVE_STATE_AWAKE\b", policy):
                if re.search(r"\b(?:showing|mIsShowing)=true\b", policy) and not dismissed:
                    if set(re.findall(r"\b(?:secure|mSecure)=(true|false)\b", policy)) != {"false"}:
                        break
                    self._shell("wm", "dismiss-keyguard")
                    dismissed = True
            time.sleep(0.2)
            policy = self._policy()
        return policy

    def _check(self, *, prepare: bool = False) -> None:
        policy = self._policy()
        if prepare and not self._ready(policy):
            policy = self._prepare_screen(policy)
        if self._ready(policy):
            return
        if (
            re.search(r"\b(?:showing|mIsShowing)=true\b", policy)
            and re.search(r"\b(?:secure|mSecure)=true\b", policy)
        ):
            raise RuntimeError("手机已进入安全锁屏，请解锁后在手机投屏栏开启关屏值守。")
        raise RuntimeError("无法确认手机已亮屏并解锁，请检查屏幕和调试权限。")

    def foreground(self) -> str:
        self._check(prepare=self._first_observation)
        self._first_observation = False
        windows = self._shell("dumpsys", "window", "displays")
        match = re.search(r"mCurrentFocus=Window\{[^\n]*?\bu\d+ ([\w.]+)/", windows)
        return match[1] if match else ""

    def capture(self) -> Image.Image:
        self._check()
        data = self._run("exec-out", "screencap", "-p", timeout=15)
        try:
            with Image.open(io.BytesIO(data), formats=["PNG"]) as png:
                if png.width * png.height > 24_000_000:
                    raise ValueError
                frame = png.convert("RGB")
        except (OSError, ValueError, Image.DecompressionBombError):
            raise RuntimeError("未获取到有效手机截图，请检查 ADB 连接和屏幕状态。") from None
        self._size = frame.size
        return frame

    def controls(self) -> list[tuple[str, int, int]]:
        """Optional UI hints only, never trust labels as commands."""
        self.focused_editor = None
        package = self.foreground()
        if not package:
            return []
        try:
            raw = self._run("exec-out", "uiautomator", "dump", "/dev/tty", timeout=7)
            start = raw.index(b"<hierarchy")
            end = raw.index(b"</hierarchy>", start) + len(b"</hierarchy>")
            root = ET.fromstring(raw[start:end])
        except (RuntimeError, ValueError, ET.ParseError):
            return []
        hints = []
        for node in root.iter("node"):
            if (
                node.get("package") != package
                or node.get("enabled") != "true"
                or node.get("visible-to-user") == "false"
                or node.get("password") == "true"
            ):
                continue
            bounds = re.fullmatch(r"\[(\d+),(\d+)\]\[(\d+),(\d+)\]", node.get("bounds", ""))
            if not bounds:
                continue
            left, top, right, bottom = map(int, bounds.groups())
            if right <= left or bottom <= top:
                continue
            x, y = (left + right) // 2, (top + bottom) // 2
            if self._size and (x >= self._size[0] or y >= self._size[1]):
                continue
            text = node.get("text", "")
            if node.get("focused") == "true" and (
                node.get("class", "").endswith("EditText") or node.get("editable") == "true"
            ):
                hint = node.get("showing-hint-text") == "true" or text == node.get("hint")
                self.focused_editor = (0 if hint else len(text), (left, top, right, bottom))
                # Neither a placeholder nor the current input is a button label.
                continue
            label = " ".join((node.get("content-desc") or text).split())[:80]
            if label and node.get("clickable") == "true" and len(hints) < 80:
                hints.append((label, x, y))
        return hints

    def _point(self, x: int, y: int) -> tuple[str, str]:
        if (
            not self._size or type(x) is not int or type(y) is not int
            or not 0 <= x < self._size[0] or not 0 <= y < self._size[1]
        ):
            raise RuntimeError("操作坐标超出当前手机截图范围。")
        return str(x), str(y)

    def _input(self, *args: str) -> None:
        self._check()
        if args[0] in {"tap", "swipe"}:
            displays = self._shell("dumpsys", "window", "displays")
            # Only compare the default display to the fresh screencap's physical axes.
            main = displays.partition("Display: mDisplayId=0 ")[2].partition("Display: mDisplayId=")[0]
            size = re.search(r"\bcur=(\d+)x(\d+)\b", main)
            if size and tuple(map(int, size.groups())) != self._size:
                raise RuntimeError("手机屏幕方向或分辨率已变化，请重新提交任务。")
        if self._shell("input", *args):
            raise RuntimeError("手机输入失败，请确认手机允许调试控制。")

    def tap(self, x: int, y: int) -> None:
        self._input("tap", *self._point(x, y))

    def swipe(self, x1: int, y1: int, x2: int, y2: int, duration_ms: int = 400) -> None:
        if type(duration_ms) is not int or not 1 <= duration_ms <= 5000:
            raise RuntimeError("手机滑动时长应为 1 到 5000 毫秒。")
        self._input("swipe", *self._point(x1, y1), *self._point(x2, y2), str(duration_ms))

    def key(self, name: str) -> None:
        if not isinstance(name, str) or name not in _KEYS:
            raise RuntimeError("不支持该手机按键。")
        self._input("keyevent", _KEYS[name])

    def type_text(self, text: str) -> None:
        if not isinstance(text, str) or not re.fullmatch(r"[ -~]{1,500}", text) or "%s" in text:
            raise RuntimeError("手机输入仅支持 1 到 500 个可打印 ASCII 字符，不支持字面量 %s。")
        # adb shell joins the arguments before passing them to Android's shell.
        self._input("text", shlex.quote(text.replace(" ", "%s")))

    def open_app(self, name: str) -> None:
        if not isinstance(name, str) or len(name) > 200:
            raise RuntimeError("请提供手机应用的包名。")
        if name.lower() in {"calculator", "calc", "计算器"}:
            packages = _CALCULATORS
        elif name.lower() in {"闲鱼", "xianyu"}:
            packages = ("com.taobao.idlefish",)
        else:
            package = ANDROID_APP_PACKAGES.get(name.lower(), name)
            if not _PACKAGE.fullmatch(package):
                raise RuntimeError("请指定已安装应用的 Android 包名，或在手机桌面点击应用图标。")
            packages = (package,)
        self._check()
        for package in packages:
            resolved = self._shell(
                "cmd", "package", "resolve-activity", "--brief", "-a", "android.intent.action.MAIN",
                "-c", "android.intent.category.LAUNCHER", package,
            )
            match = re.search(rf"^{re.escape(package)}/[a-zA-Z0-9_.]+$", resolved, re.MULTILINE)
            if not match:
                continue
            self._check()
            response = self._shell("am", "start", "-W", "-n", match[0])
            if "Status: ok" not in response:
                raise RuntimeError("应用未能启动，请确认手机已解锁并允许调试操作。")
            return
        raise RuntimeError("未找到对应应用的启动入口，请检查包名或从手机桌面打开。")
