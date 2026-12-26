"""NewNote safety tests. No windows opened and no real Windows messages."""

from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from allround import notepad


@pytest.fixture
def note(tmp_path, monkeypatch):
    launcher = Mock()
    win = Mock()
    win.editor.return_value = (501, 502)
    win.read.return_value = ""

    def insert(_, text):
        win.read.return_value = text

    win.insert.side_effect = insert
    monkeypatch.setenv("SystemRoot", "C:/Windows")
    monkeypatch.setattr(notepad.subprocess, "Popen", launcher)
    monkeypatch.setattr(notepad, "_Win32", lambda: win)
    return notepad.NewNote(tmp_path), win, launcher


def test_unique_note_writes_to_verified_editor_once(note):
    doc, win, launcher = note
    launcher.assert_not_called()
    doc.open()
    assert doc.path.read_bytes() == b""
    launcher.assert_called_once_with(
        [str(notepad.Path("C:/Windows/System32/notepad.exe")), str(doc.path)],
        stdin=notepad.subprocess.DEVNULL,
    )
    assert doc.read() == ""
    doc.write("手机结果\r\n3 × 9 = 27")
    win.insert.assert_called_once_with(502, "手机结果\n3 × 9 = 27")
    assert doc.read() == "手机结果\n3 × 9 = 27"
    assert doc.path.read_bytes() == b""
    with pytest.raises(RuntimeError):
        doc.open()
    with pytest.raises(RuntimeError):
        doc.write("duplicate")
    win.read.return_value = "user changed contents"
    with pytest.raises(RuntimeError, match="变化"):
        doc.read()
    assert win.insert.call_count == 1


def test_unopened_changed_or_closed_document(note):
    doc, win, _ = note
    with pytest.raises(RuntimeError):
        doc.write("too early")
    doc.open()
    win.read.return_value = "private"
    with pytest.raises(RuntimeError, match="变化") as exc:
        doc.write("don't replace")
    assert "private" not in str(exc.value)
    win.read.return_value = ""
    for new_target in (None, (501, 503), (500, 502)):
        win.editor.return_value = new_target
        with pytest.raises(RuntimeError):
            doc.write("wrong window")
    win.insert.assert_not_called()


def test_failed_insert_never_retried(note):
    doc, win, _ = note
    doc.open()
    win.insert.side_effect = None
    with pytest.raises(RuntimeError):
        doc.write("first")
    with pytest.raises(RuntimeError):
        doc.write("again")
    assert win.insert.call_count == 1


def test_malformed_text_is_rejected(note):
    doc, win, _ = note
    doc.open()
    for invalid in (None, "   ", "x" * 4001, "a\x00b", "\ud800"):
        with pytest.raises(RuntimeError):
            doc.write(invalid)
    win.insert.assert_not_called()


def test_ambiguous_editors_are_rejected():
    win = notepad._Win32.__new__(notepad._Win32)
    win.api = SimpleNamespace(GetClassNameW="class", GetWindowTextW="title")
    children = {None: [10, 11], 10: [20, 21], 11: [22]}
    titles = {10: "other.txt", 11: "allround-123.txt - 记事本"}
    classes = {10: "notepad", 11: "notepad", 20: "edit", 21: "button", 22: "richeditd2dpt"}
    win._windows = lambda parent=None: children[parent]
    win._property = lambda hwnd, prop: (classes if prop == "class" else titles)[hwnd]
    assert win.editor("AllRound-123") == (11, 22)
    titles[10] = titles[11]
    assert win.editor("AllRound-123") is None
    titles[11] = "other"
    assert win.editor("AllRound-123") == (10, 20)
    classes[21] = "edit"
    assert win.editor("AllRound-123") is None
