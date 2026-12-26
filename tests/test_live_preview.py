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


def test_preview_skips_blank_or_unconfirmed_frames(tmp_path):
    owner = _owner()
    view = live_preview.LivePreview(owner, tmp_path / "prefs.json")
    view._accept(_frame(state="start", text=""))
    assert view.visible_frame is None
    view._accept(_frame(text="  \n  "))
    assert view.visible_frame is None
    view._accept(_frame(text="长文本" * 100))
    assert view.visible_frame["text"] == "长文本" * 100
    owner.active = None
    assert view.visible_frame is None


def test_idle_disabled_or_stopping_clears_feed(monkeypatch, tmp_path):
    client = Mock()
    monkeypatch.setattr(live_preview, "PreviewClient", client)
    owner = _owner()
    owner.active = None
    updates = Mock()
    view = live_preview.LivePreview(owner, tmp_path / "prefs.json", on_update=updates)
    view.sync()
    client.assert_not_called()
    owner.active = {"id": "first"}
    view.sync()
    view._accept(_frame())
    assert view.frame["text"] == "sample"
    assert updates.call_count >= 1
    owner.snapshot["preview_enabled"] = False
    view.sync()
    assert view.client is None and view.frame is None and view.timer is None
    owner.snapshot["preview_enabled"] = True
    view.sync()
    assert client.call_count == 2
    owner.active["stopping"] = True
    view.sync()
    assert view.client is None and view.frame is None


def test_scope_and_cancellation(monkeypatch, tmp_path):
    client = Mock()
    monkeypatch.setattr(live_preview, "PreviewClient", client)
    o = _owner()
    view = live_preview.LivePreview(o, tmp_path / "prefs.json")
    view.sync()
    client.return_value.start.assert_called_once()
    view._accept(_frame())
    assert view.visible_frame == _frame()
    view._accept(_frame(n=2, text="B"))
    view._accept(_frame(n=1, text="stale"))
    assert view.frame["text"] == "B"
    view._accept(_frame("other", text="X"))
    assert view.visible_frame is None
    o._poll.assert_called_once()
    o.active = {"id": "other"}
    view.sync()
    assert view.visible_frame["text"] == "X"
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


def test_pane_follows_latest_until_scrolled_and_can_expand():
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
        root.configure(bg=owner.p["bar_bg"])
        root.deiconify()
        pane = live_preview.PreviewPane(owner, root, Mock())
        pane.show(_frame(text="A"))
        root.update()
        assert pane.frame.winfo_ismapped() and pane.body.get("1.0", "end-1c") == "A"
        height = pane.frame.winfo_reqheight()
        for msg in ("AB", "ABC", "ABC"):
            pane.show(_frame(text=msg))
        root.update()
        assert pane.body.get("1.0", "end-1c") == "ABC"
        assert pane.frame.winfo_reqheight() == height and pane.body["height"] == 2
        owner._position_cards.assert_not_called()
        pane.toggle()
        root.update()
        assert pane.body["height"] == 8 and pane.frame.winfo_reqheight() > height
        lines = "\n".join(f"第{i}行" for i in range(50))
        pane.show(_frame(text=lines))
        root.update()
        assert pane.body.yview()[1] > 0.98
        pane.wheel(SimpleNamespace(delta=120))
        root.update()
        assert not pane.following and pane.latest.winfo_ismapped()
        before = pane.body.index("@0,0")
        pane.show(_frame(text=lines + "\n新内容"))
        root.update()
        assert pane.body.index("@0,0") == before and not pane.following
        pane.bottom()
        root.update()
        assert pane.following and not pane.latest.winfo_ismapped()
        assert pane.body.yview()[1] > 0.98
        pane.toggle()
        root.update()
        assert pane.body["height"] == 2 and pane.frame.winfo_reqheight() == height
        assert pane.body.get("1.0", "end-1c").endswith("新内容")
        pane.show(_frame(n=2, text="replacement"))
        root.update()
        assert pane.body.get("1.0", "end-1c") == "replacement"
    finally:
        root.destroy()
