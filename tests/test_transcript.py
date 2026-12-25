"""Exercise the real Tk canvas off-screen, with synthetic data and no live service."""

from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from windows.miniskydive_win import MiniSkydiveWindowsClient

from allround.transcript import Transcript, _timing


def _turn(index, status="completed"):
    return {
        "id": str(index),
        "text": f"测试指令 {index}",
        "status": status,
        "created_at": "2026-12-25T19:30:00.010+00:00",
        "started_at": "2026-12-25T19:30:01.200+00:00",
        "finished_at": "2026-12-25T19:30:04.900+00:00" if status == "completed" else None,
        "result": "测试已完成" if status == "completed" else None,
        "error": "测试错误" if status == "failed" else None,
        "events": [
            {"kind": "action", "message": "执行测试", "created_at": "2026-12-25T19:30:02+00:00"},
        ],
    }


@pytest.fixture(scope="module")
def tk_root():
    # One Tcl interpreter per module, as in the desktop app. Repeated Tk()
    # initialization on Windows can leave Tcl's bundled icon scripts unusable.
    tk = pytest.importorskip("tkinter")
    try:
        root = tk.Tk()
    except tk.TclError as exc:
        if "display" in str(exc).lower():
            pytest.skip(f"Tk display unavailable: {exc}")
        raise
    try:
        root.withdraw()
        root.attributes("-alpha", 0)
        yield tk, root
    finally:
        root.destroy()


@pytest.fixture
def chat(request, tk_root):
    tk, root = tk_root
    errors = []
    root.report_callback_exception = lambda *args: errors.append(args[1])
    try:
        owner = MiniSkydiveWindowsClient.__new__(MiniSkydiveWindowsClient)
        owner.tk, owner.root = tk, root
        owner.theme_pref, owner.dpi_scale = getattr(request, "param", ("light", 1))
        owner.ui_language_pref = "zh-CN"
        owner._chinese_face = owner._chinese_medium = "Microsoft YaHei UI"
        owner.p = owner._palette()
        root.geometry(f"{owner._sp(470)}x{owner._sp(430)}+0+0")
        root.configure(bg=owner.p["win_bg"])
        owner.earlier = Mock()
        owner.load_reasoning = Mock()
        log = Transcript(root, owner, on_cancel=Mock(), on_retry=Mock(), on_earlier=owner.earlier)
        root.deiconify()
        root.update()
        yield log
    finally:
        root.withdraw()
        for child in root.winfo_children():
            child.destroy()
        root.update()
    assert not errors


def _render(chat, turns, **kwargs):
    chat.render(turns, **kwargs)
    chat.owner.root.update()
    return [
        chat.canvas.itemcget(i, "text") for i in chat.canvas.find_all() if chat.canvas.type(i) == "text"
    ]


def test_duration():
    assert _timing(_turn(0)).endswith("3.7 秒")
    assert _timing(_turn(1, "running")).endswith("开始")
    assert not _timing({})


def test_empty_views_controls_and_legacy_turn(chat):
    _render(chat, [], reset=True)
    assert chat.empty.winfo_ismapped()
    task = _turn(0, "running")
    task.pop("events")
    assert "执行中" in _render(chat, [task], has_more=True)
    chat.earlier.event_generate("<ButtonRelease-1>")
    chat.earlier.update()
    chat.owner.earlier.assert_called_once_with()
    chat.rows["0"].buttons["停止"].event_generate("<ButtonRelease-1>")
    chat.canvas.update()
    chat.cancel.assert_called_once_with("0")
    task["stopping"] = True
    assert "正在停止" in _render(chat, [task])
    assert not chat.rows["0"].buttons
    assert "测试错误" in _render(chat, [_turn(0, "failed")])
    chat.rows["0"].buttons["重试"].event_generate("<ButtonRelease-1>")
    chat.canvas.update()
    chat.retry.assert_called_once_with("0")


def test_prepend_anchor_in_place_updates_and_follow(chat):
    turns = [_turn(i) for i in range(10, 20)]
    _render(chat, turns, has_more=True, reset=True)
    c = chat.canvas
    assert c.yview()[1] == 1
    _render(chat, [*turns, _turn(20)], has_more=True)
    assert c.yview()[1] == 1
    c.yview_moveto(0.33)
    c.update()
    row = chat.rows["14"]
    before = row.top - c.canvasy(0)
    earlier = [_turn(i) for i in range(10)]
    _render(chat, earlier + turns + [_turn(20)])
    assert chat.rows["14"] is row
    assert abs(row.top - c.canvasy(0) - before) <= 1
    turns[-1]["events"].append({"kind": "verify", "message": "核对结果"})
    _render(chat, earlier + turns)
    assert abs(row.top - c.canvasy(0) - before) <= 1
    assert chat.jump.winfo_ismapped()
    chat.bottom()
    c.update()
    assert c.yview()[1] == 1
    assert chat.rows["19"].expanded and not row.expanded
    chat._fold(chat.rows["19"])
    c.update()
    assert "核对结果" not in _render(chat, earlier + turns)
    assert "核对结果" in _render(chat, earlier + turns, reset=True)


@pytest.mark.parametrize("chat", [("light", 1), ("dark", 1.5), ("glass", 2)], indirect=True)
def test_wrap_resize_and_copy(chat, monkeypatch):
    task = _turn(8)
    task["text"] = "测试中文换行和长英文指令" * 90
    task["result"] = "x" * 1200 + "\n第二段文本"
    task["events"][0]["message"] *= 80
    _render(chat, [task])
    c = chat.canvas
    old_height = chat.rows["8"].height
    toggle = next(iter(chat.rows["8"].buttons.values()))
    x0, _, x1, _ = c.bbox("turn-8")
    assert 0 <= x0 < x1 <= c.winfo_width()
    chat.owner.root.geometry(f"{chat.sp(830)}x{chat.sp(430)}+0+0")
    c.update()
    assert chat.rows["8"].height < old_height
    assert toggle is next(iter(chat.rows["8"].buttons.values()))
    assert c.yview()[1] == 1
    monkeypatch.setattr(c, "gettags", lambda tag: ("turn-8",))
    monkeypatch.setattr(chat.menu, "tk_popup", Mock())
    monkeypatch.setattr(c, "clipboard_clear", Mock())
    monkeypatch.setattr(c, "clipboard_append", Mock())
    chat._copy_menu(SimpleNamespace(x_root=0, y_root=0))
    chat.menu.invoke(0)
    c.clipboard_append.assert_called_once_with(task["result"])


def _model_turn():
    task = _turn(7)
    task["events"] = [
        {"id": i, "kind": "model", "has_reasoning": i < 3, "message": "合成模型记录"} for i in (1, 2, 3)
    ]
    return task


def _click_detail(chat, event_id):
    button = chat.rows["7"].buttons["7", event_id]
    button.event_generate("<ButtonRelease-1>")
    chat.canvas.update()


def test_model_details_are_opt_in_per_event_and_render_as_plain_text(chat):
    task = _model_turn()
    task["events"].append({"id": 4, "kind": "model", "message": "无附加字段"})
    task["events"].append({"id": 5, "kind": "reply", "message": "测试", "has_reasoning": True})
    _render(chat, [task])
    chat.owner.load_reasoning.assert_not_called()
    buttons = chat.rows["7"].buttons
    assert [key for key in buttons if isinstance(key, tuple)] == [("7", 1), ("7", 2)]
    assert buttons["7", 1]["text"] == "展开思考"
    _click_detail(chat, 1)
    _click_detail(chat, 2)
    first, second = chat.owner.load_reasoning.call_args_list
    assert first.args[:2] == ("7", 1)
    assert second.args[:2] == ("7", 2)
    marker = "<test>合成标记</test>\n第二行 [text]"
    second.args[2]("标记 B")
    first.args[2](marker)
    items = _render(chat, [task])
    assert marker in items and "标记 B" in items
    assert chat.turns == [task] and chat.rows["7"].task == task
    assert chat.rows["7"].buttons["7", 2]["text"] == "收起思考"
    _click_detail(chat, 1)
    assert marker not in _render(chat, [task])
    assert list(chat._details) == [("7", 2)]
    chat._fold(chat.rows["7"])
    assert "标记 B" not in _render(chat, [task])
    assert not chat._details


def test_old_callbacks_cannot_reopen_or_cross_conversations(chat):
    task = _model_turn()
    _render(chat, [task])
    _click_detail(chat, 1)
    old = chat.owner.load_reasoning.call_args.args
    _click_detail(chat, 1)
    _click_detail(chat, 1)
    current = chat.owner.load_reasoning.call_args.args
    current[2]("标记 A")
    old[2]("迟到的标记")
    items = _render(chat, [task])
    assert "标记 A" in items and "迟到的标记" not in items
    _click_detail(chat, 2)
    pending = chat.owner.load_reasoning.call_args.args
    assert "标记 A" not in _render(chat, [task], reset=True)
    pending[2]("过期标记")
    assert "过期标记" not in _render(chat, [task])
    assert not chat._details
    _click_detail(chat, 1)
    failed = chat.owner.load_reasoning.call_args.args
    failed[3]("模拟错误标记")
    items = _render(chat, [task])
    assert "模拟错误标记" not in items and task["result"] in items
    assert chat._details["7", 1].failed
    _click_detail(chat, 2)
    after_close = chat.owner.load_reasoning.call_args.args
    chat.frame.destroy()
    after_close[2]("关闭后返回")
    assert not chat._details


@pytest.mark.parametrize("chat", [("glass", 1.5)], indirect=True)
def test_long_model_detail_scroll_and_disappearing_field(chat):
    task = _model_turn()
    _render(chat, [task])
    _click_detail(chat, 1)
    callback = chat.owner.load_reasoning.call_args.args[2]
    marker = "这是一段合成文本。" * 250
    callback(marker)
    assert marker in _render(chat, [task])
    c = chat.canvas
    assert c.yview()[1] < 1
    assert c.bbox("turn-7")[2] <= c.winfo_width()
    chat.bottom()
    assert c.yview()[1] == 1
    task["events"][0]["has_reasoning"] = False
    assert marker not in _render(chat, [task])
    assert not chat._details
