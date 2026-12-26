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


def test_unconfigured_bar_opens_setup_and_keeps_the_draft(monkeypatch):
    bar = make_bar()
    bar.snapshot["needs_setup"] = True
    browser = Mock(return_value=True)
    monkeypatch.setattr(companion.webbrowser, "open", browser)
    bar._rich_submit_entry()
    browser.assert_called_once_with(companion.BASE_URL + "/#model")
    bar._async.assert_not_called()
    bar._draft.set.assert_not_called()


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


def test_archived_latest_is_not_auto_selected_on_startup():
    bar = make_bar()
    bar.conversation, bar.title, bar._initialized = None, "", False
    bar._redraw_rich_bar, bar._show_progress = Mock(), Mock()
    row = {"id": "active", "conversation_id": "archived", "archived": True, "status": "running",
           "target": "android", "serial": "phone", "text": "旧请求"}
    bar._apply_snapshot({"mode": "live", "ready": True, "active_task": row, "latest_task": row})
    assert bar.conversation is None and not bar.title and not bar.target.serial
    bar._show_progress.assert_called_once_with(row)


def test_status_tracks_only_selected_chat_and_preserves_draft_on_external_removal(monkeypatch):
    bar = make_bar()
    bar._initialized, bar._offline_since, bar._poll_id = True, None, 0
    bar._redraw_rich_bar = Mock()
    bar.conversation = "a" * 32
    fetch = Mock()
    monkeypatch.setattr(companion, "request", fetch)
    companion.FloatingBar._poll(bar)
    bar._async.call_args.args[0]()
    fetch.assert_called_once_with("/api/status?conversation_id=" + bar.conversation)

    def status(**record):
        bar._apply_snapshot({
            "mode": "live", "ready": True, "selected_conversation": record,
        })

    status(id="other", missing=True)
    assert bar.conversation == "a" * 32 and not bar._archived
    status(id=bar.conversation, archived=True, title="我的文档")
    assert bar._archived and "发送将恢复" in bar._t("bar_placeholder")
    assert bar.title == "我的文档"
    status(id=bar.conversation, archived=False, title="已恢复")
    assert not bar._archived and bar._t("bar_placeholder") == "从 已恢复 继续"
    status(id=bar.conversation, missing=True)
    assert bar.conversation is None and not bar.title
    bar._warn.assert_called_once()
    bar._draft.set.assert_not_called()
    fetch.reset_mock()
    companion.FloatingBar._poll(bar)
    bar._async.call_args.args[0]()
    fetch.assert_called_once_with("/api/status")


def test_explicit_continuation_restores_only_after_server_acknowledgement(monkeypatch):
    bar = make_bar()
    bar._archived = True
    fetch = Mock()
    monkeypatch.setattr(companion, "request", fetch)
    bar._rich_submit_entry()
    work, sent, _ = bar._async.call_args.args
    work()
    fetch.assert_called_once_with(
        "/api/tasks", mode="live", data={"conversation_id": "old", "text": "检查运行环境"}
    )
    bar._sync_selection({"id": "old", "missing": True})
    assert bar.conversation == "old" and bar._archived
    sent({"conversation_id": "old"})
    assert not bar._archived and bar.conversation == "old"
    bar._draft.set.assert_called_once_with("")


def test_external_deletion_restores_the_devices_parked_new_chat_draft_if_entry_is_empty():
    bar = make_bar()
    bar._draft.get.return_value = ""
    bar._drafts = {(None, bar.target): "还未发送的新任务", ("other", bar.target): "另一条草稿"}
    bar._sync_selection({"id": "old", "missing": True})
    assert bar.conversation is None and not bar._archived
    bar._draft.set.assert_called_once_with("还未发送的新任务")
    assert bar._drafts == {("other", bar.target): "另一条草稿"}


def test_batch_limit_uses_unique_ids_and_whole_visible_page():
    menu = companion._SessionMenu.__new__(companion._SessionMenu)
    menu._draw = Mock()
    menu.index = 5
    menu.selection = {str(i): {"id": str(i)} for i in range(499)}
    menu.data = {"conversations": [{"id": str(i)} for i in range(492, 503)]}
    menu._pick()
    assert len(menu.selection) == 499 and "500" in menu._draw.call_args.kwargs["notice"]
    menu._pick({"id": "499"})
    assert len(menu.selection) == 500
    menu._pick({"id": "501"})
    assert len(menu.selection) == 500 and "501" not in menu.selection
    menu._pick({"id": "499"})
    assert "499" not in menu.selection
    menu._pick(clear=True)
    menu._pick()
    assert list(menu.selection) == ["497", "498", "499", "500", "501"]
    menu._pick()
    assert len(menu.selection) == 5


def test_pending_batch_inhibits_only_affected_chat():
    bar = make_bar()
    bar._session_change = frozenset(("old", "second"))
    bar._sync_selection({"id": "old", "missing": True})
    assert bar.conversation == "old"
    bar._rich_submit_entry()
    bar._async.assert_not_called()
    bar._draft.set.assert_not_called()
    bar.conversation = "unrelated"
    bar._rich_submit_entry()
    bar._async.assert_called_once()


def test_microphone_focuses_entry_and_waits_for_modifiers_without_auto_submit(monkeypatch):
    bar = make_bar()
    bar.root, bar.entry, bar._closed = Mock(), Mock(), False
    bar.root.focus_get.return_value = bar.entry
    start = Mock()
    monkeypatch.setattr(companion.dictation, "start_voice_typing", start)
    monkeypatch.setattr(companion.dictation, "modifiers_pressed", Mock(side_effect=[True, False]))
    bar._toggle_mic()
    bar.entry.focus_force.assert_called_once()
    bar.root.after.call_args.args[1]()
    start.assert_not_called()
    bar.root.after.call_args.args[1]()
    start.assert_called_once()
    bar._async.assert_not_called()
    bar._draft.set.assert_not_called()
    assert not bar.live_on and not bar._voice_pending


def test_microphone_cancels_if_focus_leaves_before_windows_shortcut(monkeypatch):
    bar = make_bar()
    bar.root, bar.entry, bar._closed = Mock(), Mock(), False
    start = Mock()
    monkeypatch.setattr(companion.dictation, "start_voice_typing", start)
    bar._toggle_mic()
    bar.root.focus_get.return_value = None
    bar.root.after.call_args.args[1]()
    start.assert_not_called()
    assert not bar._voice_pending


def test_console_opens_web_chat_without_loading_a_native_management_window(monkeypatch):
    bar = make_bar()
    browser = Mock(return_value=True)
    monkeypatch.setattr(companion.webbrowser, "open", browser)
    assert bar._console_shortcut(None) == "break"
    browser.assert_called_once_with(companion.BASE_URL + "/#old")
    bar.active = {"id": "example", "conversation_id": "running"}
    bar._open_console()
    browser.assert_called_with(companion.BASE_URL + "/#running")
    bar._open_settings_dialog()
    browser.assert_called_with(companion.BASE_URL + "/#settings")
    bar._async.assert_not_called()


def test_active_step_stays_in_entry_and_does_not_open_an_overlay():
    bar = make_bar()
    bar._floating_window = Mock()
    bar._show_progress({"id": "run", "events": [{"kind": "action", "message": "正在点击"}]})
    assert bar._t("bar_placeholder_busy") == "正在点击"
    bar._floating_window.assert_not_called()


def test_bar_skips_setup_and_capture_boilerplate_without_mutating_the_event_log():
    bar = make_bar()
    events = []
    for kind, message in (
        ("planning", "正在准备视觉模型连接"), ("observe", "正在查看当前屏幕"),
        ("planning", "已获取屏幕画面，正在等待模型选择操作"),
        ("verify", "正在核对操作结果"), ("model", "第 1 次 · 费时 2 秒"),
    ):
        events.append({"kind": kind, "message": message})
        bar._show_progress({"events": events})
        assert bar._t("bar_placeholder_busy") == "处理中…"
    assert len(events) == 5 and events[0]["message"] == "正在准备视觉模型连接"
