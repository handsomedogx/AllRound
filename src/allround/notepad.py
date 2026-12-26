"""A task-owned Notepad tab. No clipboard, global typing or model-provided paths."""

import ctypes
import os
import subprocess
import time
from ctypes import wintypes
from pathlib import Path
from uuid import uuid4

from .config import ROOT

_CHANGED = "记事本窗口、标签页或正文已变化，请核对后重试。"
_WM_GETTEXT = 0x000D
_EM_REPLACESEL = 0x00C2
_MAX_TEXT = 4000


class _Win32:
    def __init__(self):
        self.api = ctypes.WinDLL("user32")
        self.callback = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
        self.api.SendMessageTimeoutW.argtypes = (
            wintypes.HWND, wintypes.UINT, wintypes.WPARAM, ctypes.c_void_p,
            wintypes.UINT, wintypes.UINT, ctypes.POINTER(ctypes.c_size_t),
        )
        self.api.SendMessageTimeoutW.restype = ctypes.c_ssize_t

    def _windows(self, parent=None):
        handles = []

        @self.callback
        def visit(hwnd, _):
            if self.api.IsWindowVisible(wintypes.HWND(hwnd)):
                handles.append(hwnd)
            return True

        if parent is None:
            self.api.EnumWindows(visit, 0)
        else:
            self.api.EnumChildWindows(wintypes.HWND(parent), visit, 0)
        return handles

    def _property(self, hwnd, fn):
        buf = ctypes.create_unicode_buffer(512)
        fn(wintypes.HWND(hwnd), buf, len(buf))
        return buf.value.lower()

    def editor(self, stem):
        """Identify exactly one visible Notepad editor, including on tabbed Windows 11."""
        editors = []
        for hwnd in self._windows():
            if self._property(hwnd, self.api.GetClassNameW) != "notepad":
                continue
            if stem.lower() not in self._property(hwnd, self.api.GetWindowTextW):
                continue
            for child in self._windows(hwnd):
                kind = self._property(child, self.api.GetClassNameW)
                if kind in {"edit", "richeditd2dpt", "richedit50w"}:
                    editors.append((hwnd, child))
        return editors[0] if len(editors) == 1 else None

    def _send(self, hwnd, message, param, buf):
        result = ctypes.c_size_t()
        if not self.api.SendMessageTimeoutW(
            hwnd, message, param, buf, 0x0002 | 0x0020, 2000, ctypes.byref(result)
        ):
            raise RuntimeError("记事本未响应，已停止，请核对实际内容。")
        return result.value

    def read(self, hwnd):
        # Allow UTF-16 surrogate pairs and CRLFs. Never return a truncated prefix.
        buf = ctypes.create_unicode_buffer(2 * _MAX_TEXT + 2)
        if self._send(hwnd, _WM_GETTEXT, len(buf), buf) >= len(buf) - 1:
            raise RuntimeError(_CHANGED)
        return _normalize(buf.value)

    def insert(self, hwnd, text):
        buf = ctypes.create_unicode_buffer(text.replace("\n", "\r\n"))
        # Unlike WM_SETTEXT, this leaves an undoable unsaved edit.
        self._send(hwnd, _EM_REPLACESEL, 1, buf)


def _normalize(text):
    return text.replace("\r\n", "\n").replace("\r", "\n")


class NewNote:
    """Open an empty file as a unique tab marker and leave verified edits unsaved."""

    def __init__(self, directory: Path | None = None):
        self._directory = directory or ROOT / "data" / "live" / "notes"
        self.path: Path | None = None
        self._target = None
        self._expected = ""
        self._attempted = False

    def open(self) -> None:
        if self.path is not None:
            raise RuntimeError("此任务已打开记事本，请勿重复打开。")
        try:
            self._win = _Win32()
            self._directory.mkdir(parents=True, exist_ok=True)
            self.path = self._directory / f"AllRound-{uuid4().hex[:14]}.txt"
            self.path.touch(exist_ok=False)
            exe = Path(os.environ["SystemRoot"]) / "System32" / "notepad.exe"
            subprocess.Popen([str(exe), str(self.path)], stdin=subprocess.DEVNULL)
        except (AttributeError, KeyError, OSError):
            raise RuntimeError("无法创建新记事本文档，请检查系统记事本和数据目录。") from None

        deadline = time.monotonic() + 12
        while time.monotonic() < deadline:
            self._target = self._win.editor(self.path.stem)
            if self._target:
                self.read()
                return
            time.sleep(0.15)
        raise RuntimeError("未能定位新记事本的编辑框，已停止，未发送按键。")

    def _check(self):
        if not self._target or self._win.editor(self.path.stem) != self._target:
            raise RuntimeError(_CHANGED)

    def read(self) -> str:
        self._check()
        value = self._win.read(self._target[1])
        self._check()
        if value != self._expected:
            raise RuntimeError(_CHANGED)
        return value

    def write(self, text: str) -> None:
        if self._attempted:
            raise RuntimeError("本轮已尝试写入记事本，请先核对结果。")
        if (
            not isinstance(text, str) or not text.strip() or len(text) > _MAX_TEXT
            or "\x00" in text or any(0xD800 <= ord(c) <= 0xDFFF for c in text)
        ):
            raise RuntimeError("请输入 1 至 4000 字的有效记事本文本。")
        self.read()  # Must still be our exact blank document.
        self._attempted = True
        self._expected = _normalize(text)
        self._win.insert(self._target[1], self._expected)
        self.read()
