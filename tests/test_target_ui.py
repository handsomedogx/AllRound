"""Device selection in the native bar. No running service or real phone required."""

import os
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock

import pytest
from windows import ui_glass

from allround import companion
from allround.history import HistoryWindow
from allround.status import Target

PHONE = Target("android", "192.0.2.1:12345")
COOPERATIVE = Target("cooperative", PHONE.serial)


def bar_stub():
    bar = companion.FloatingBar.__new__(companion.FloatingBar)
    bar.mode = "live"
    bar._offline_since = bar._outcome_heading = bar.active = bar.history_window = None
    bar._sending = bar._initialized = False
    bar._voice = bar.title = ""
    bar.snapshot = {"mode": "live", "ready": True}
    bar.conversation = "old"
    bar.entry = Mock()
    bar._draft = Mock()
    bar._draft.get.return_value = "打开计算器"
    bar._redraw = bar._close_drawer = bar._clear_reply = bar._restore_focus = Mock()
    bar._async, bar._poll = Mock(), Mock()
    return bar


def test_switch_keeps_pending_request_bound_to_phone(monkeypatch):
    bar = bar_stub()
    request = Mock()
    monkeypatch.setattr(companion, "request", request)
    bar._choose_target(PHONE.serial)
    assert bar.target == PHONE and bar.conversation is None
    bar._rich_submit_entry()
    work, sent, _ = bar._async.call_args.args
    bar._choose_target("")
    work()
    request.assert_called_once_with(
        "/api/tasks", mode="live",
        data={"text": "打开计算器", "conversation_id": None, "target": "android", "serial": PHONE.serial},
    )
    sent({"conversation_id": "new"})
    assert bar.target == Target() and bar.conversation is None
    bar._draft.set.assert_not_called()


@pytest.mark.parametrize("target", [PHONE, COOPERATIVE])
def test_restore_device_once_without_redirecting_subsequent_tasks(target):
    bar = bar_stub()
    bar._redraw_rich_bar = bar._show_progress = Mock()
    bar._dismissed = None
    phone = dict(
        id="1", conversation_id="chat", text="task", status="running",
        target=target.kind, serial=target.serial,
    )
    snapshot = {**bar.snapshot, "active_task": phone}
    bar._apply_snapshot(snapshot)
    assert bar.target == target and bar.conversation == "chat"
    bar._choose_target("")
    bar.active = None
    bar._draft.get.return_value = ""
    bar._apply_snapshot(snapshot)
    assert bar.target == Target() and bar.conversation is None


@pytest.mark.parametrize("target", [PHONE, COOPERATIVE])
def test_phone_history_uses_its_own_device_and_transfers_to_bar(target):
    history = HistoryWindow.__new__(HistoryWindow)
    bar = history.owner = bar_stub()
    bar._draft.get.return_value = ""
    history.selected = "chat"
    history.title = "我的会话"
    history.target = target
    history.entry, history.thread, history.win = Mock(), Mock(), Mock()
    history.drafts = {}
    history.entry.get.return_value = "继续"
    history._post = Mock()
    history.send()
    assert history._post.call_args.args[1] == target.submission("继续", "chat")
    history.continue_on_bar()
    assert bar.conversation == "chat" and bar.target == target
    bar._draft.set.assert_called_once_with("继续")


def test_cooperation_requires_setup_and_explicit_phone_selection(monkeypatch):
    bar = bar_stub()
    bar._warn = Mock()
    bar.snapshot["needs_setup"] = True
    bar._choose_target(PHONE.serial, cooperative=True)
    assert bar.target == Target()
    bar.snapshot["needs_setup"] = False
    bar._choose_target("", cooperative=True)
    assert bar.target == Target() and bar._warn.call_count == 2
    bar._choose_target(PHONE.serial)
    bar.conversation = "phone-chat"
    bar._choose_target(PHONE.serial, cooperative=True)
    assert bar.target == COOPERATIVE and bar.conversation is None
    assert "Windows" in bar.target.description and "电脑和手机" in bar.target.notice
    request = Mock()
    monkeypatch.setattr(companion, "request", request)
    bar._rich_submit_entry()
    work, sent, _ = bar._async.call_args.args
    work()
    request.assert_called_once_with(
        "/api/tasks", mode="live",
        data={"text": "打开计算器", "conversation_id": None, "target": "cooperative", "serial": PHONE.serial},
    )
    sent({"conversation_id": "new"})
    assert bar.conversation == "new"
    bar._choose_target(PHONE.serial)
    assert bar.target == PHONE and bar.conversation is None


def test_native_controls():
    # Tcl's icon scripts can fail on Windows if the same Python process
    # initializes a second interpreter after the transcript tests.
    pytest.importorskip("tkinter")
    result = subprocess.run(
        [sys.executable, "-B", "-X", "utf8", __file__],
        env={**os.environ, "PYTHONPATH": os.pathsep.join(sys.path)},
        timeout=45,
    )
    if result.returncode == 77:
        pytest.skip("Tk display unavailable")
    result.check_returncode()


def _native_controls(monkeypatch):
    import tkinter as tk

    try:
        root = tk.Tk()
    except tk.TclError as exc:
        if "display" in str(exc).lower():
            sys.exit(77)
        raise
    try:
        root.withdraw()
        bar = bar_stub()
        del bar._redraw, bar._close_drawer
        bar.root, bar.tk = root, tk
        bar.status_label, bar.theme_pref, bar.dpi_scale = "ready", "light", 1.75
        bar._work_area = lambda: (0, 0, 1920, 1080)
        bar._animate_glass = Mock()

        def hidden(win):
            win.attributes("-alpha", 0)
            win.deiconify()
            win.update()

        def show_card(win):
            win.update_idletasks()
            bar._position_cards()
            hidden(win)

        bar._show_card = show_card
        monkeypatch.setattr(ui_glass, "attach", Mock())
        monkeypatch.setattr(ui_glass, "tint", Mock())
        bar._build_rich_floating_bar()
        assert bar._bar_w == bar._sp(496)
        assert bar._bar_xy[0] == (1920 - bar._bar_w) // 2
        assert [icon for _, icon in bar._tools.values()] == ["pen", "list", "console"]
        assert int(bar._mic.cget("width")) == bar._sp(36)
        assert bar._bar_w - (bar._tool_left + 3 * bar._sp(32)) == bar._sp(10)
        assert not bar._status_visual("")[0]
        canvas = bar.bar_canvas
        line, = (item for item in canvas.find_all() if canvas.type(item) == "line")
        divider = int(canvas.coords(line)[0])
        pen = bar._tools["ink"][0].glyph
        ink = pen.getchannel("A").point(lambda a: 255 if a >= 128 else 0).getbbox()
        pen_left = bar._tool_left + (bar._sp(32) - pen.width) // 2 + ink[0]
        assert abs(pen_left - divider - bar._sp(10)) <= bar._sp(2)
        assert [int(button.place_info()["x"]) for button, _ in bar._tools.values()] == [
            bar._tool_left + i * bar._sp(32) for i in range(3)
        ]
        bar._draft.set("发送")
        assert divider - int(bar._action.place_info()["x"]) == bar._sp(10)
        pos = bar.entry.place_info()
        assert int(pos["x"]) + int(pos["width"]) == divider - bar._sp(10) - bar._sp(30) - bar._sp(7)
        bar.active = {"id": "running"}
        bar._draft.set("")
        assert divider - int(bar._action.place_info()["x"]) == bar._sp(10)
        pos = bar.entry.place_info()
        assert int(pos["x"]) + int(pos["width"]) == divider - bar._sp(10) - bar._sp(65) - bar._sp(7)
        bar.active = None
        bar._redraw_rich_bar()
        bar.entry.focus_force = Mock()
        _check_setup_required(bar)
        _check_phone_drawer(bar, monkeypatch)
        _check_session_drawer(bar, monkeypatch)
        _check_preview_card(bar, monkeypatch)
        _check_resize(bar)
    finally:
        root.destroy()


def widgets(window):
    for child in window.winfo_children():
        yield child
        yield from widgets(child)


def _check_resize(bar):
    bar._rich_ui = True
    root, canvas = bar.root, bar.bar_canvas
    root.attributes("-alpha", 0)
    root.overrideredirect(True)
    root.deiconify()
    bar._select_chat("a", "每周总结", Target())
    root.update()
    assert bar._placeholder.cget("text") == "从 每周总结 继续"
    initial = bar._bar_w
    x, y = bar._bar_xy
    saved = companion._BAR_DATA / "bar-width.json"
    position = companion._BAR_DATA / "bar-position.json"

    def saved_xy():
        pref = companion.BarPositionPreference.load(companion._BAR_DATA)
        return pref.to_pixels(bar._area, (bar._bar_w, bar._bar_h))

    def mouse(sequence, screen_x):
        canvas.event_generate(sequence, x=screen_x - bar._bar_xy[0], y=bar._bar_h // 2,
                              rootx=screen_x, rooty=y + bar._bar_h // 2)

    right = x + initial - 4
    mouse("<Motion>", right)
    assert str(canvas.cget("cursor")) == "sb_h_double_arrow"
    mouse("<ButtonPress-1>", right)
    mouse("<B1-Motion>", right + bar._sp(40))
    root.after(25)
    root.update()
    assert bar._bar_xy == (x, y) and bar._bar_w == initial + bar._sp(40)
    assert not saved.exists() and not position.exists()
    mouse("<B1-Motion>", right + bar._sp(64))
    mouse("<ButtonRelease-1>", right + bar._sp(64))
    root.update()
    assert bar._bar_w == root.winfo_width() == bar._sp(560)
    assert companion.BarWidthPreference.load(companion._BAR_DATA).width == 560
    assert saved_xy() == (x, y)

    bar._select_chat("b", "需要完整保留末尾继续二字的长会话名称" * 3, COOPERATIVE)
    fixed = x + bar._bar_w
    mouse("<ButtonPress-1>", x + 4)
    mouse("<B1-Motion>", fixed + 100)
    mouse("<ButtonRelease-1>", fixed + 100)
    root.update()
    assert bar._bar_w == bar._sp(companion.MIN_BAR_WIDTH)
    assert bar._bar_xy == (fixed - bar._bar_w, y)
    assert saved_xy() == bar._bar_xy
    prompt = bar._placeholder.cget("text")
    assert prompt.startswith("从 ") and prompt.endswith("… 继续")
    assert bar._placeholder.photo.width() <= int(bar._placeholder.place_info()["width"])
    assert companion.BarWidthPreference.load(companion._BAR_DATA).width == companion.MIN_BAR_WIDTH

    bar._draft.set("保留输入和光标")
    bar.entry.icursor(2)
    mouse("<ButtonPress-1>", fixed - 3)
    mouse("<ButtonRelease-1>", bar._area[2] + 200)
    root.update()
    assert bar._bar_xy[0] + bar._bar_w == bar._area[2]
    assert bar.entry.get() == "保留输入和光标" and bar.entry.index("insert") == 2
    stored = saved.read_bytes()
    middle = bar._bar_xy[0] + bar._bar_w // 2
    mouse("<Motion>", middle)
    assert not str(canvas.cget("cursor"))
    mouse("<ButtonPress-1>", middle)
    mouse("<B1-Motion>", middle - 30)
    assert saved_xy() == (bar._area[2] - bar._bar_w, y)
    mouse("<ButtonRelease-1>", middle - 30)
    root.update()
    assert bar._bar_xy[0] + bar._bar_w == bar._area[2] - 30
    assert saved_xy() == bar._bar_xy
    assert saved.read_bytes() == stored

    # The microphone doubles as a drag handle. A click must still start dictation.
    bar._toggle_mic = Mock(return_value="break")
    before = bar._bar_xy
    for sequence, dx, dy in (
        ("<ButtonPress-1>", 0, 0), ("<B1-Motion>", -110, -200), ("<ButtonRelease-1>", -110, -200)
    ):
        bar._mic.event_generate(sequence, x=5, y=5, rootx=before[0] + 25 + dx, rooty=before[1] + 25 + dy)
    root.update()
    bar._toggle_mic.assert_not_called()
    assert saved_xy() == bar._bar_xy == (before[0] - 110, before[1] - 200)
    stored_position = position.read_bytes()
    bar._mic.event_generate("<ButtonPress-1>", x=5, y=5)
    bar._mic.event_generate("<ButtonRelease-1>", x=5, y=5)
    bar._toggle_mic.assert_called_once_with()

    # Restore both axes, then keep the same relative placement at a new scale.
    width = round(bar._bar_w / bar.dpi_scale)
    for screen_width, scale in ((1920, bar.dpi_scale), (1920, 1.25), (700, 1.25)):
        other = bar_stub()
        del other._redraw
        other.root, other.tk = bar.tk.Toplevel(root), bar.tk
        other.root.withdraw()
        other.status_label, other.theme_pref, other.dpi_scale = "ready", "light", scale
        other._work_area = lambda w=screen_width: (0, 0, w, 1080)
        other._animate_glass = Mock()
        other._build_rich_floating_bar()
        assert other._bar_w == min(other._sp(width), screen_width - other._sp(16))
        if scale == bar.dpi_scale:
            assert other._bar_w == bar._bar_w
            assert other._bar_xy == bar._bar_xy
        else:
            for coordinate, size, original, limit, original_limit in (
                (0, other._bar_w, bar._bar_w, screen_width, 1920),
                (1, other._bar_h, bar._bar_h, 1080, 1080),
            ):
                expected = bar._bar_xy[coordinate] * (limit - size) / (original_limit - original)
                assert abs(other._bar_xy[coordinate] - expected) <= 0.5
        other.root.destroy()
    assert saved.read_bytes() == stored
    assert position.read_bytes() == stored_position


def _check_preview_card(bar, monkeypatch):
    from allround import live_preview

    client = Mock()
    client.return_value.drain.return_value = []
    monkeypatch.setattr(live_preview, "PreviewClient", client)
    focus = Mock(return_value=None)
    monkeypatch.setattr(bar.root, "focus_get", focus)
    bar._draft.set("")
    bar.snapshot = dict(mode="live", ready=True, preview_available=True, preview_enabled=True)
    bar.active = {"id": "a", "events": [{"kind": "planning", "message": "正在准备视觉模型连接"}]}
    view = bar._preview = live_preview.LivePreview(bar, on_update=bar._refresh_preview)
    bar._show_progress(bar.active)
    view.sync()
    bar._redraw_rich_bar()
    assert bar._placeholder.cget("text") == "处理中…"
    layout = bar.entry.place_info()
    frame = {"task_id": "a", "call_id": 1, "state": "delta", "text": "示例预览", "stage": "动作生成"}
    view._accept({**frame, "state": "start", "text": ""})
    assert bar._preview_win is None
    view._accept(frame)
    assert bar._placeholder.cget("text") == "处理中…"
    assert bar._draft.get() == "" and bar.entry.place_info() == layout
    win, pane = bar._preview_win, bar._preview_pane
    assert pane.body.get("1.0", "end-1c") == "示例预览"
    assert pane.body.winfo_width() > int(layout["width"])
    x, y = bar._bar_xy
    assert win.winfo_x() == x and win.winfo_width() == bar._bar_w
    assert win.winfo_y() + win.winfo_height() == y - bar._sp(8)
    height = win.winfo_height()
    pane.unfold.event_generate("<ButtonRelease-1>", x=1, y=1)
    bar.root.update()
    assert win.winfo_height() > height and pane.body["height"] == 8
    assert win.winfo_y() + win.winfo_height() == y - bar._sp(8)
    bar._bar_xy = x + 50, 10
    bar._position_cards()
    bar.root.update()
    assert win.winfo_x() == x + 50 and win.winfo_y() == 10 + bar._bar_h + bar._sp(8)
    bar._bar_xy = x, y
    pane.fold.event_generate("<ButtonRelease-1>", x=1, y=1)
    bar.root.update()
    assert win.winfo_height() == height and pane.body["height"] == 2
    focus.return_value = bar.entry
    bar._redraw_rich_bar()
    view._accept({**frame, "text": "聚焦时不显示"})
    assert not bar._placeholder.place_info() and not bar._draft.get() and bar._preview_win is None
    bar._draft.set("我正在输入内容")
    bar.entry.icursor(3)
    bar.entry.selection_range(1, 3)
    focus.return_value = None
    bar._redraw_rich_bar()
    long_text = "长文本" * 200 + "最新片段"
    view._accept({**frame, "text": long_text})
    assert not bar._placeholder.place_info() and bar._preview_win is None
    assert bar.entry.get() == "我正在输入内容" and bar.entry.index("insert") == 3
    assert bar.entry.index("sel.first") == 1 and bar.entry.index("sel.last") == 3
    bar._draft.set("")
    body = bar._preview_pane.body
    assert body.get("1.0", "end-1c") == long_text and body.yview()[1] > 0.98
    bar._toggle_sessions()
    assert bar._preview_win is None
    view.sync()
    assert bar._preview_win is None
    bar._close_drawer()
    view.sync()
    assert bar._preview_win is not None
    view._accept({**frame, "state": "done", "text": "最后一段"})
    bar.active["events"].append({"kind": "action", "message": "准备点击"})
    bar._show_progress(bar.active)
    view.sync()
    assert bar._placeholder.cget("text") == "准备点击"
    bar.active["events"].append({"kind": "warning", "message": "未能完成"})
    bar._show_progress(bar.active)
    view._accept({**frame, "call_id": 2, "text": "不要覆盖告警"})
    assert bar._placeholder.cget("text") == "未能完成"
    bar._preview_pane.dismiss.event_generate("<ButtonRelease-1>", x=1, y=1)
    view.sync()
    assert bar._preview_win is None and view.client is None
    bar.active = {"id": "b", "events": []}
    bar._show_progress(bar.active)
    view.sync()
    assert bar._placeholder.cget("text") == "处理中…" and bar._preview_win is None
    view._accept({**frame, "task_id": "b"})
    assert bar._preview_pane.body.get("1.0", "end-1c") == "示例预览"
    bar.snapshot["preview_enabled"] = False
    view.sync()
    assert bar._preview_win is None and view.frame is None and not view.client
    bar.snapshot["preview_enabled"] = True
    view.sync()
    view._accept({**frame, "task_id": "b"})
    assert bar._preview_win is not None
    bar.active = None
    view.sync()
    assert bar._preview_win is None and view.client is None


def _check_session_drawer(bar, monkeypatch):
    bar._drafts = {}
    bar._draft.set("保留草稿")
    bar._select_chat("chat-0", "工作站", Target())
    chats = [
        {"id": f"chat-{i}", "title": f"会话 {i}",
         "target": "android" if i else "windows", "serial": PHONE.serial if i else ""}
        for i in range(6)
    ]
    request = Mock(return_value={"conversations": chats, "page": 1, "has_more": False})
    monkeypatch.setattr(companion, "request", request)
    assert bar._switch_shortcut(None) == "break"
    work, received, _ = bar._async.call_args.args
    received(work())
    request.assert_called_once_with("/api/conversations?page=1", mode="live")

    def click(label):
        button = next(w for w in widgets(bar._drawer_win) if "text" in w.keys() and label in w["text"])
        button.event_generate("<ButtonRelease-1>", x=0, y=0)
        bar.root.update()

    click("下一页")
    click("会话 5")
    assert bar.conversation == "chat-5" and bar.target == PHONE
    assert not bar._draft.get() and not bar._drawer_win
    bar._draft.set("手机的草稿")
    bar._toggle_drawer("api")
    bar._async.call_args.args[1](request.return_value)
    click("会话 0")
    assert bar.target == Target() and bar._draft.get() == "保留草稿"
    bar._toggle_drawer("api")
    late = bar._async.call_args.args[1]
    bar._toggle_drawer("api")
    late(request.return_value)
    assert bar._drawer_win is None

    def complete(value):
        request.return_value = value
        work, done, _ = bar._async.call_args.args
        done(work())

    def labels():
        return [w for w in widgets(bar._drawer_win) if "text" in w.keys()]

    def action(caption):
        button = next(w for w in labels() if w["text"] == caption)
        button.event_generate("<ButtonRelease-1>", x=0, y=0)
        bar.root.update()

    # Archive the selected conversation. Its draft belongs to this chat and phone drafts stay put.
    recent = {"conversations": chats, "page": 1, "has_more": False}
    archived = {"conversations": [{**chats[0], "archived": True}], "page": 1}
    bar._toggle_sessions()
    complete(recent)
    action("…")
    action("归档")
    complete({"id": "chat-0", "archived": True})
    request.assert_called_with("/api/conversations/chat-0/archive", mode="live", data={"archived": True})
    assert bar.conversation is None and not bar._draft.get()
    assert bar._drafts[("chat-0", Target())] == "保留草稿"
    assert bar._drafts[("chat-5", PHONE)] == "手机的草稿"
    complete({"conversations": chats[1:], "page": 1})
    action("最近")
    stale = bar._async.call_args.args[1]
    action("已归档")
    complete(archived)
    request.assert_called_with("/api/conversations?page=1&archived=true", mode="live")
    stale(recent)
    assert not any("会话 1" in w["text"] for w in labels())
    click("会话 0")
    assert bar._archived and bar.conversation == "chat-0" and bar._draft.get() == "保留草稿"

    # Restoring an archive keeps its active selection. A running row cannot be deleted.
    bar._toggle_sessions()
    complete({"conversations": [{**chats[1], "status": "running"}]})
    action("…")
    assert not any(w["text"] == "删除" for w in labels())
    action("已归档")
    complete(archived)
    action("…")
    action("恢复")
    complete({"id": "chat-0", "archived": False})
    request.assert_called_with("/api/conversations/chat-0/archive", mode="live", data={"archived": False})
    assert not bar._archived and bar.conversation == "chat-0" and bar._draft.get() == "保留草稿"
    complete({"conversations": []})
    assert any("暂无已归档" in w["text"] for w in labels())

    # Cancel must not submit. Deleting the last row of a view returns to the preceding choices.
    action("最近")
    complete(recent)
    action("下一页")
    calls = bar._async.call_count
    action("…")
    action("删除")
    assert any("会话 5" in w["text"] for w in labels())
    note = next(w["text"] for w in labels() if "无法恢复" in w["text"])
    assert "全部任务记录" in note and "无法撤回" in note and "草稿" in note
    action("取消")
    assert bar._async.call_count == calls and bar._drafts[("chat-5", PHONE)] == "手机的草稿"
    action("…")
    action("删除")
    action("确认删除")
    complete({"id": "chat-5"})
    request.assert_called_with("/api/conversations/chat-5/delete", mode="live", data={"confirm": True})
    complete({"conversations": chats[:5]})
    assert any("会话 0" in w["text"] for w in labels())
    assert bar.conversation == "chat-0" and bar._draft.get() == "保留草稿"
    assert ("chat-5", PHONE) not in bar._drafts

    # A confirmed delete can finish after closing the menu. Do not reopen it or clear the text.
    action("…")
    action("删除")
    action("确认删除")
    bar._close_drawer()
    complete({"id": "chat-0"})
    assert bar._drawer_win is None and bar.conversation is None
    assert bar.target == Target() and bar._draft.get() == "保留草稿"

    def selected(count):
        assert any(w["text"] == f"已选 {count} 条" for w in labels())
        assert not any(w["text"] == "…" for w in labels())

    # Row clicks now change the selection only. Switching tabs abandons it.
    bar._select_chat("chat-0", "工作站", Target())
    bar._drafts[("chat-5", PHONE)] = "草稿 5"
    bar._drafts[("unrelated", PHONE)] = "其他草稿"
    bar._toggle_sessions()
    complete(recent)
    action("多选")
    selected(0)
    action("本页全选")
    selected(5)
    click("会话 1")
    selected(4)
    action("下一页")
    click("会话 5")
    selected(5)
    action("上一页")
    selected(5)
    assert bar.conversation == "chat-0" and bar._draft.get() == "保留草稿"
    action("清空")
    selected(0)
    click("会话 1")
    action("已归档")
    complete(archived)
    action("多选")
    selected(0)
    action("取消多选")
    action("最近")
    complete({**recent, "has_more": True})

    # Select across both five-row views and an HTTP page boundary.
    action("多选")
    click("会话 0")
    action("下一页")
    click("会话 5")
    action("下一页")
    page2 = {"conversations": [{**chats[1], "id": "chat-6", "title": "会话 6"}], "page": 2}
    complete(page2)
    request.assert_called_with("/api/conversations?page=2", mode="live")
    selected(2)
    click("会话 6")
    selected(3)
    action("批量归档")
    ids = ["chat-0", "chat-5", "chat-6"]
    complete({"ids": ids, "action": "archive", "count": 3})
    request.assert_called_with("/api/conversations/batch", mode="live", data={"ids": ids, "action": "archive"})
    assert bar.conversation is None and bar._drafts[("chat-0", Target())] == "保留草稿"
    assert bar._drafts[("chat-5", PHONE)] == "草稿 5"
    complete({"conversations": [], "page": 2})
    complete({"conversations": chats[1:5], "page": 1})
    action("已归档")
    complete({"conversations": [chats[0], chats[5]]})
    click("会话 0")
    assert bar.conversation == "chat-0" and bar._archived and bar._draft.get() == "保留草稿"
    bar._toggle_sessions()
    complete(recent)
    action("已归档")
    complete({"conversations": [chats[0], chats[5]]})
    action("多选")
    action("本页全选")
    action("批量恢复")
    ids = ["chat-0", "chat-5"]
    complete({"ids": ids, "action": "restore", "count": 2})
    request.assert_called_with("/api/conversations/batch", mode="live", data={"ids": ids, "action": "restore"})
    assert bar.conversation == "chat-0" and not bar._archived and bar._draft.get() == "保留草稿"
    complete({"conversations": []})

    # Refuse a conflicted delete atomically. The menu stays open with its original selection.
    action("最近")
    complete(recent)
    action("多选")
    click("会话 0")
    action("下一页")
    click("会话 5")
    calls = bar._async.call_count
    action("批量删除")
    assert any("选中的 2 条会话" in w["text"] for w in labels())
    assert any("草稿" in w["text"] and "无法恢复" in w["text"] for w in labels())
    action("取消")
    assert bar._async.call_count == calls
    selected(2)
    bar._warn.reset_mock()
    action("批量删除")
    action("确认删除")
    request.side_effect = companion._RequestError(409, "包含正在运行的会话，未删除任何会话。")
    complete(None)
    request.side_effect = None
    request.assert_called_with(
        "/api/conversations/batch", mode="live", data={"ids": ids, "action": "delete", "confirm": True},
    )
    selected(2)
    assert any("正在运行" in w["text"] for w in labels())
    assert bar.conversation == "chat-0" and bar._draft.get() == "保留草稿"
    assert bar._drafts[("chat-5", PHONE)] == "草稿 5"
    action("批量删除")
    action("确认删除")
    complete({"action": "delete", "count": 2, "ids": ids})
    assert bar.conversation is None and bar._draft.get() == "保留草稿"
    assert bar._drafts == {("unrelated", PHONE): "其他草稿"}
    complete({"conversations": chats[1:5]})

    # A stale ID refreshes the page, with no local changes or separate popup.
    action("多选")
    click("会话 1")
    action("批量归档")
    request.side_effect = companion._RequestError(404, "部分会话已不存在。")
    complete(None)
    request.side_effect = None
    complete({"conversations": chats[2:5]})
    assert any("已不存在" in w["text"] for w in labels())
    assert not any("会话 1" in w["text"] for w in labels())
    assert bar._drafts == {("unrelated", PHONE): "其他草稿"}
    bar._warn.assert_not_called()
    bar._close_drawer()


def _check_phone_drawer(bar, monkeypatch):
    assert "Windows" in bar._target_button.cget("text")
    devices = [
        {"serial": PHONE.serial, "model": "TestPhone", "state": "device"},
        {"serial": "usb", "model": "Locked", "state": "unauthorized"},
    ]
    request = Mock(return_value={"devices": devices, "error": None})
    monkeypatch.setattr(companion, "request", request)
    bar._toggle_targets()
    bar._warn = Mock()
    assert not bar._send_task("打开计算器")
    bar._warn.assert_called_once()
    work, received, _ = bar._async.call_args.args
    received(work())
    request.assert_called_once_with("/api/devices", mode="live")
    rows = [w for w in widgets(bar._drawer_win) if "text" in w.keys()]
    offline = next(w for w in rows if "Locked" in w["text"])
    assert "待授权" in offline["text"] and not offline.bind("<ButtonRelease-1>")
    online = next(w for w in rows if PHONE.serial in w["text"])
    online.event_generate("<ButtonRelease-1>", x=0, y=0)
    online.update()
    assert bar.target == PHONE and "手机" in bar._target_button.cget("text")
    assert bar._drawer_win is None
    bar._toggle_targets()
    work, received, _ = bar._async.call_args.args
    received(work())
    rows = [w for w in widgets(bar._drawer_win) if "text" in w.keys()]
    pair = [w for w in rows if PHONE.serial in w["text"]]
    assert len(pair) == 2 and sum("●" in w["text"] for w in pair) == 1
    cooperative = next(w for w in pair if "协同" in w["text"])
    assert "Windows" in cooperative["text"] and "●" not in cooperative["text"]
    assert not any("协同" in w["text"] and "Locked" in w["text"] for w in rows)
    cooperative.event_generate("<ButtonRelease-1>", x=0, y=0)
    bar.root.update()
    assert bar.target == COOPERATIVE and "协同" in bar._target_button.cget("text")
    assert bar._drawer_win is None
    for text in ("", "输入", "输入文字", ""):
        bar._draft.set(text)
        pos = bar.entry.place_info()
        slot_end = int(bar._target_slot.place_info()["x"]) + bar._target_button.winfo_reqwidth()
        assert int(pos["x"]) > slot_end and int(pos["width"]) > bar._sp(130)


def _check_setup_required(bar):
    bar.snapshot["needs_setup"] = True
    bar._toggle_targets()
    rows = [w for w in widgets(bar._drawer_win) if "text" in w.keys()]
    assert any("请先保存模型配置" in w["text"] for w in rows)
    bar._async.assert_not_called()
    bar._close_drawer()
    bar.snapshot["needs_setup"] = False


if __name__ == "__main__":
    with pytest.MonkeyPatch.context() as patch, TemporaryDirectory() as directory:
        patch.setattr(companion, "_BAR_DATA", Path(directory))
        _native_controls(patch)
