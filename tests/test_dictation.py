"""Synthetic Win32 calls only. Never capture audio or press an actual key."""

import ctypes
from types import SimpleNamespace
from unittest.mock import Mock, call

import pytest

from allround import dictation

WIN, H = 0x5B, 0x48
KEYS = [(WIN, 0), (H, 0), (H, 2), (WIN, 2)]


@pytest.fixture(autouse=True)
def api(monkeypatch):
    fake = SimpleNamespace(GetAsyncKeyState=Mock(return_value=0), SendInput=Mock(return_value=4))
    fake.load = Mock(return_value=fake)
    monkeypatch.setattr(dictation, "sys", SimpleNamespace(
        platform="win32", getwindowsversion=lambda: SimpleNamespace(major=10),
    ))
    monkeypatch.setattr(dictation.ctypes, "WinDLL", fake.load, raising=False)
    dictation._user32.cache_clear()
    yield fake
    dictation._user32.cache_clear()


def _sent(api):
    batches = []
    for invocation in api.SendInput.call_args_list:
        count, inputs, size = invocation.args
        assert size == (40 if ctypes.sizeof(ctypes.c_void_p) == 8 else 28)
        assert count == len(inputs)
        batch = []
        for entry in inputs:
            assert entry.type == 1
            key = entry.data.ki
            assert key.wScan == key.time == key.dwExtraInfo == 0
            batch.append((key.wVk, key.dwFlags))
        batches.append(batch)
    return batches


def test_only_one_win_h_chord_and_no_text_or_submit(api):
    # Low-order bits report earlier state changes, not an active key.
    api.GetAsyncKeyState.return_value = 1
    assert dictation.modifiers_pressed() is False
    assert dictation.start_voice_typing() is None
    assert _sent(api) == [KEYS]
    api.load.assert_called_once_with("user32", use_last_error=True)
    assert api.SendInput.argtypes == (ctypes.c_uint, ctypes.POINTER(dictation._Input), ctypes.c_int)
    assert api.SendInput.restype is ctypes.c_uint
    assert api.GetAsyncKeyState.restype is ctypes.c_int16


@pytest.mark.parametrize("held", [0x5B, 0x5C, 0xA0, 0xA1, 0xA2, 0xA3, 0xA4, 0xA5, H])
def test_user_held_keys_are_never_released_or_combined_with_the_shortcut(api, held):
    api.GetAsyncKeyState.side_effect = lambda key: -32768 if key == held else 0
    assert dictation.modifiers_pressed() is (held != H)
    with pytest.raises(RuntimeError, match="松开"):
        dictation.start_voice_typing()
    assert call(held) in api.GetAsyncKeyState.call_args_list
    api.SendInput.assert_not_called()


@pytest.mark.parametrize("count, releases", [
    (0, []), (1, [[(WIN, 2)]]), (2, [[(H, 2)], [(WIN, 2)]]), (3, [[(WIN, 2)]]),
])
def test_partial_input_releases_only_keys_left_pressed(api, count, releases):
    api.SendInput.side_effect = [count, 1, 1]
    with pytest.raises(RuntimeError, match=r"Win\+H"):
        dictation.start_voice_typing()
    assert _sent(api) == [KEYS, *releases]


def test_native_failure_still_attempts_both_releases_even_when_first_release_fails(api):
    api.SendInput.side_effect = [OSError("private"), OSError("private"), 1]
    with pytest.raises(RuntimeError, match="语音键入") as error:
        dictation.start_voice_typing()
    assert "private" not in str(error.value)
    assert _sent(api) == [KEYS, [(H, 2)], [(WIN, 2)]]


@pytest.mark.parametrize("where", ["load", "GetAsyncKeyState"])
def test_unavailable_api_does_not_send_input_or_expose_native_errors(api, where):
    getattr(api, where).side_effect = OSError("private")
    for action in (dictation.modifiers_pressed, dictation.start_voice_typing):
        with pytest.raises(RuntimeError, match="Windows") as error:
            action()
        assert "private" not in str(error.value)
    api.SendInput.assert_not_called()


@pytest.mark.parametrize("platform, major", [("linux", 0), ("win32", 6)])
def test_incompatible_platform_never_loads_user32(api, platform, major):
    dictation.sys.platform = platform
    dictation.sys.getwindowsversion = lambda: SimpleNamespace(major=major)
    with pytest.raises(RuntimeError, match="Windows 10"):
        dictation.start_voice_typing()
    api.load.assert_not_called()
