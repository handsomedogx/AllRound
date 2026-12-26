"""Open Windows voice typing for the focused task entry. Windows manages the microphone."""

import ctypes
import sys
from contextlib import suppress
from functools import cache

_WIN = 0x5B
_H = 0x48
_MODIFIERS = (_WIN, 0x5C, 0xA0, 0xA1, 0xA2, 0xA3, 0xA4, 0xA5)  # Win, Shift, Ctrl, Alt (both sides).
_INPUT_KEYBOARD = 1
_KEYUP = 2
_FAILURE = "无法打开 Windows 语音键入，请点击输入框后手动按 Win+H。"
_API_ERRORS = (OSError, AttributeError, ctypes.ArgumentError, TypeError, ValueError)


class _KeyboardInput(ctypes.Structure):
    _fields_ = (
        ("wVk", ctypes.c_uint16), ("wScan", ctypes.c_uint16), ("dwFlags", ctypes.c_uint32),
        ("time", ctypes.c_uint32), ("dwExtraInfo", ctypes.c_size_t),
    )


class _MouseInput(ctypes.Structure):
    _fields_ = (
        ("dx", ctypes.c_int32), ("dy", ctypes.c_int32), ("mouseData", ctypes.c_uint32),
        ("dwFlags", ctypes.c_uint32), ("time", ctypes.c_uint32), ("dwExtraInfo", ctypes.c_size_t),
    )


class _InputData(ctypes.Union):
    # SendInput needs the size of the entire union, including the larger mouse variant.
    _fields_ = (("ki", _KeyboardInput), ("mi", _MouseInput))


class _Input(ctypes.Structure):
    _fields_ = (("type", ctypes.c_uint32), ("data", _InputData))


@cache
def _user32():
    if sys.platform != "win32" or sys.getwindowsversion().major < 10:
        raise RuntimeError("语音键入需要 Windows 10 或更高版本。")
    dll = ctypes.WinDLL("user32", use_last_error=True)
    dll.GetAsyncKeyState.argtypes = (ctypes.c_int,)
    dll.GetAsyncKeyState.restype = ctypes.c_int16
    dll.SendInput.argtypes = (ctypes.c_uint, ctypes.POINTER(_Input), ctypes.c_int)
    dll.SendInput.restype = ctypes.c_uint
    return dll


def _pressed(keys: tuple[int, ...]) -> bool:
    try:
        api = _user32()
        # Only the high bit reports whether the key is currently down.
        return any(api.GetAsyncKeyState(key) & 0x8000 for key in keys)
    except _API_ERRORS:
        raise RuntimeError(_FAILURE) from None


def modifiers_pressed() -> bool:
    """Allow the entry to wait for the bar's own keyboard shortcut to be released."""
    return _pressed(_MODIFIERS)


def _send(*events: tuple[int, int]) -> int:
    inputs = (_Input * len(events))()
    for entry, (key, flags) in zip(inputs, events, strict=True):
        entry.type = _INPUT_KEYBOARD
        entry.data.ki.wVk = key
        entry.data.ki.dwFlags = flags
    return _user32().SendInput(len(inputs), inputs, ctypes.sizeof(_Input))


def start_voice_typing() -> None:
    """Ask Windows to type in the already focused entry without submitting its contents."""
    if _pressed((*_MODIFIERS, _H)):
        raise RuntimeError("请松开快捷键后重试语音键入。")
    try:
        sent = _send((_WIN, 0), (_H, 0), (_H, _KEYUP), (_WIN, _KEYUP))
    except _API_ERRORS:
        sent = None  # Unknown state after a native call failure, try both releases.
    if sent == 4:
        return
    # SendInput returns the number of inserted events. Never synthesize another key-down.
    if sent in (2, None):
        with suppress(*_API_ERRORS):
            _send((_H, _KEYUP))
    if sent != 0:
        with suppress(*_API_ERRORS):
            _send((_WIN, _KEYUP))
    raise RuntimeError(_FAILURE)
