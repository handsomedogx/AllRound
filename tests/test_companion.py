"""Exercise the original bar's entry callback without a desktop or microphone."""

from unittest.mock import Mock

from windows.miniskydive_win import MiniSkydiveWindowsClient

from allround import companion


def make_bar():
    bar = companion.FloatingBar.__new__(companion.FloatingBar)
    bar.mode = "live"
    bar._voice = ""
    bar.history_window = None
    bar.snapshot = {"ready": True}
    bar._outcome_heading = None
    bar.live_on = False
    bar._sending = False
    bar.active = None
    bar.conversation = "old"
    bar.title = "第一轮"
    bar._draft = Mock()
    bar._draft.get.return_value = "检查运行环境"
    for name in (
        "_async",
        "_close_drawer",
        "_clear_reply",
        "_restore_focus",
        "_warn",
        "_redraw",
        "_poll",
    ):
        setattr(bar, name, Mock())
    return bar


def test_bar_submits_to_selected_thread_only_clearing_after_ack(monkeypatch):
    bar = make_bar()
    assert bar._rich_submit_entry.__func__ is MiniSkydiveWindowsClient._rich_submit_entry
    request = Mock()
    monkeypatch.setattr(companion, "request", request)
    bar._rich_submit_entry()
    bar._draft.set.assert_not_called()
    work, sent, _ = bar._async.call_args.args
    work()
    request.assert_called_once_with(
        "/api/tasks", mode="live", data={"conversation_id": "old", "text": "检查运行环境"}
    )
    sent({"conversation_id": "old"})
    bar._draft.set.assert_called_once_with("")
    assert bar.title == "第一轮" and not bar._sending


def test_connection_error_keeps_input_and_never_submits_twice():
    bar = make_bar()
    bar._rich_submit_entry()
    bar._rich_submit_entry()
    bar._async.assert_called_once()
    bar._async.call_args.args[2]("连接失败")
    assert not bar._sending
    bar._draft.set.assert_not_called()
    bar._warn.assert_called_once_with("连接失败")


def test_microphone_is_opt_in_and_download_needs_confirmation(monkeypatch):
    bar = make_bar()
    bar.root = Mock()
    monkeypatch.setattr(companion.dictation, "cached", lambda: False)
    monkeypatch.setattr(companion.messagebox, "askyesno", lambda *a, **kw: False)
    bar._toggle_mic()
    bar._async.assert_not_called()
    assert not bar.live_on


def test_history_uses_one_native_window_and_opens_the_requested_conversation(monkeypatch):
    from allround import history

    bar = make_bar()
    factory = Mock()
    monkeypatch.setattr(history, "HistoryWindow", factory)
    bar._open_history_window()
    factory.return_value.show.assert_called_once_with("old")
    bar.active = {"id": "example", "conversation_id": "running"}
    bar._open_active_history()
    factory.return_value.show.assert_called_with("running")
    factory.assert_called_once_with(bar, companion.request)
