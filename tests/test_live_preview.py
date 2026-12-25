"""UI tests use synthetic markers. Never connect to a provider or a real desktop."""

from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from windows.miniskydive_win import MiniSkydiveWindowsClient

from allround import live_preview


def _frame(key="first", n=1, state="delta", text="sample"):
    return {"task_id": key, "call_id": n, "stage": "动作生成", "text": text, "state": state}


def _owner():
    return SimpleNamespace(
        mode="live",
        active={"id": "first"},
        snapshot={"preview_available": True},
        _offline_since=None,
        _dismissed=None,
        _poll=Mock(),
        root=Mock(),
    )


def test_scope_and_cancellation(monkeypatch, tmp_path):
    client = Mock()
    monkeypatch.setattr(live_preview, "PreviewClient", client)
    o = _owner()
    view = live_preview.LivePreview(o, tmp_path / "prefs.json")
    view.pane = Mock()
    view.sync()
    client.return_value.start.assert_called_once()
    view._accept(_frame())
    view.pane.show.assert_called_once_with(_frame())
    view._accept(_frame(n=2, text="B"))
    view._accept(_frame(n=1, text="stale"))
    assert view.frame["text"] == "B"
    view._accept(_frame("other", text="X"))
    assert view.pane.show.call_args[0][0]["text"] == "B"
    o._poll.assert_called_once()
    o.active = {"id": "other"}
    view.sync()
    assert view.pane.show.call_args[0][0]["text"] == "X"
    view._accept({"state": "clear", "task_id": "first"})
    assert view.frame["text"] == "X"
    o.active["stopping"] = True
    view.sync()
    assert view.frame is None
    view._accept(_frame("other", text="late"))
    assert view.frame is None
    o._offline_since = 1
    view.sync()
    client.return_value.close.assert_called_once()
    view.close()
    assert view.timer is None and view.frame is None


def test_disabled_or_local_never_subscribes(monkeypatch, tmp_path):
    client = Mock()
    monkeypatch.setattr(live_preview, "PreviewClient", client)
    o = _owner()
    source = tmp_path / "prefs.json"
    source.write_text('{"show":false}', encoding="utf-8")
    view = live_preview.LivePreview(o, source)
    view.sync()
    view.enabled = True
    o.snapshot["preview_available"] = False
    view.sync()
    o.snapshot["preview_available"] = True
    o.mode = "local"
    view.sync()
    client.assert_not_called()


def test_text_updates_once_per_frame_and_clears_on_stop(tmp_path):
    tk = pytest.importorskip("tkinter")
    try:
        root = tk.Tk()
    except tk.TclError as exc:
        if "display" in str(exc).lower():
            pytest.skip("No Tk display")
        raise
    root.withdraw()
    root.attributes("-alpha", 0)
    root.geometry("540x285")
    try:
        owner = MiniSkydiveWindowsClient.__new__(MiniSkydiveWindowsClient)
        owner.tk, owner.root = tk, root
        owner.theme_pref, owner.dpi_scale = "dark", 1.0
        owner.ui_language_pref = "zh-CN"
        owner._chinese_face = owner._chinese_medium = "Microsoft YaHei UI"
        owner.p = owner._palette()
        owner._position_cards = Mock()
        owner.mode = "live"
        owner.active = {"id": "first"}
        owner.snapshot = {"preview_available": True}
        owner._offline_since = owner._dismissed = None
        owner._warn = Mock()
        root.configure(bg=owner.p["bar_bg"])
        root.deiconify()
        view = live_preview.LivePreview(owner, tmp_path / "prefs.json")
        view.attach(root)
        pane = view.pane
        view._accept(_frame(state="start", text=""))
        root.update()
        assert not pane.frame.winfo_ismapped()
        view._accept(_frame(text="A"))
        root.update()
        assert pane.frame.winfo_ismapped() and pane.body.get("1.0", "end-1c") == "A"
        height = pane.frame.winfo_reqheight()
        for msg in ("AB", "ABC", "ABC"):
            view._accept(_frame(text=msg))
        root.update()
        assert pane.body.get("1.0", "end-1c") == "ABC"
        assert pane.frame.winfo_reqheight() == height
        owner._position_cards.assert_called_once()
        view._accept(_frame(text="line\n" * 50))
        root.update()
        assert pane.body.yview()[1] > 0.98
        pane.wheel(SimpleNamespace(delta=120))
        assert not pane.following
        pane.bottom()
        assert pane.following
        pane.toggle()
        view._accept(_frame(text="replacement"))
        root.update()
        assert not pane.body.winfo_ismapped() and pane.body.get("1.0", "end-1c") == ""
        pane.toggle()
        root.update()
        assert pane.body.get("1.0", "end-1c") == "replacement"
        view._accept(_frame(n=2, state="start", text=""))
        root.update()
        assert not pane.frame.winfo_ismapped()
        view._accept(_frame(n=2, text="D"))
        view._accept({"state": "clear", "task_id": "first"})
        root.update()
        assert not pane.frame.winfo_ismapped() and pane.body.get("1.0", "end-1c") == ""
    finally:
        root.destroy()
