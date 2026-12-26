"""Offline checks of the native model form and on-demand history requests."""

import os
import subprocess
import sys
from unittest.mock import Mock

import pytest
from windows import ui_glass

from allround import companion

PROFILE = dict(
    mode="live", configured=True, base_url="https://model.example.test/v1", model="vision-1",
    has_token=True, record_reasoning=True,
)


def test_wechat_opens_the_local_console_only(monkeypatch):
    browser = Mock(return_value=True)
    monkeypatch.setattr(companion.webbrowser, "open", browser)
    bar = companion.FloatingBar.__new__(companion.FloatingBar)
    bar._close_drawer = Mock()
    bar._open_wechat()
    bar._close_drawer.assert_called_once()
    browser.assert_called_once_with(companion.BASE_URL + "/#wechat")


@pytest.mark.parametrize("field", ["detail", "reasoning"])
def test_history_reads_the_requested_field_in_the_original_mode(monkeypatch, field):
    bar = companion.FloatingBar.__new__(companion.FloatingBar)
    bar.mode, bar._async = "live", Mock()
    request = Mock(return_value={"detail": "操作", "reasoning": "思考"})
    monkeypatch.setattr(companion, "request", request)
    done, fail = Mock(), Mock()
    getattr(bar, "load_" + field)("t", 42, done, fail)
    request.assert_not_called()
    bar.mode = "local"
    work, receive, error = bar._async.call_args.args
    assert receive is done and error is fail
    receive(work())
    request.assert_called_once_with(f"/api/tasks/t/events/42/{field}", mode="live")
    done.assert_called_once_with(request.return_value[field])


def test_requests_use_current_mode_and_longer_test_timeout(monkeypatch):
    conn = Mock()
    response = conn.return_value.getresponse.return_value
    response.status, response.read.return_value = 200, b"{}"
    monkeypatch.setattr(companion.http.client, "HTTPConnection", conn)
    companion.request("/api/model", mode="live")
    conn.return_value.request.assert_called_once_with(
        "GET", "/api/model", headers={"X-AllRound": "1", "X-AllRound-Mode": "live"}
    )
    conn.return_value.getresponse.side_effect = TimeoutError("ignored")
    with pytest.raises(RuntimeError, match="模型测试超时"):
        companion.request("/api/model/test", mode="local", data={})
    assert conn.call_args.kwargs["timeout"] == 60
    headers = conn.return_value.request.call_args.args[3]
    assert headers["X-AllRound"] == "1" and headers["X-AllRound-Mode"] == "local"
    assert conn.return_value.close.call_count == 2


def test_native_model_editor():
    pytest.importorskip("tkinter")
    result = subprocess.run(
        [sys.executable, "-B", "-X", "utf8", __file__],
        env={**os.environ, "PYTHONPATH": os.pathsep.join(sys.path)},
        timeout=35,
    )
    if result.returncode == 77:
        pytest.skip("Tk display unavailable")
    result.check_returncode()


def _native(monkeypatch):
    import tkinter as tk

    try:
        root = tk.Tk()
    except tk.TclError as exc:
        if "display" in str(exc).lower():
            sys.exit(77)
        raise
    errors = []
    root.report_callback_exception = lambda *args: errors.append(args[1])
    try:
        root.withdraw()
        bar = companion.FloatingBar.__new__(companion.FloatingBar)
        bar.mode, bar.tk, bar.root = "live", tk, root
        bar.theme_pref, bar.ui_language_pref, bar.dpi_scale = "dark", "zh-CN", 1.5
        bar._chinese_face = "Microsoft YaHei UI"
        bar._area, bar.p = (0, 0, 1024, 720), bar._palette()
        bar._async, bar._close_drawer = Mock(), Mock()
        bar.model, bar.snapshot = PROFILE["model"], {"preview_available": True}
        bar._preview, bar._poll = Mock(), Mock()
        request, exclude = Mock(return_value=PROFILE), Mock()
        monkeypatch.setattr(companion, "request", request)
        monkeypatch.setattr(companion, "_exclude_capture", exclude)
        monkeypatch.setattr(ui_glass, "attach", Mock())
        monkeypatch.setattr(tk.Toplevel, "focus_force", Mock())
        make_window = bar._window

        def hidden(*args):
            win = make_window(*args)
            win.attributes("-alpha", 0)
            return win

        bar._window = hidden
        bar._open_model_window()
        dialog = bar.model_window
        bar._open_model_window()
        assert dialog is bar.model_window
        bar._async.assert_called_once()
        work, loaded, _ = bar._async.call_args.args
        loaded(work())
        root.update()
        request.assert_called_once_with("/api/model", mode="live")
        exclude.assert_called_with(dialog.win)
        assert dialog.win.winfo_height() < 720
        assert dialog.body.winfo_height() > dialog.body.master.winfo_height()
        _live(bar, dialog, request)
        _local(bar, request)
        assert not errors
    finally:
        root.destroy()


def _live(bar, dialog, request):
    fields = dialog.fields
    assert fields["token"]["show"] and not fields["token"].get()
    assert not dialog.clear_row.winfo_manager() and dialog._payload()["token"] == ""
    fields["token"].insert(0, "first-key")
    dialog.url.set("https://other.example.test/v1")
    assert not fields["token"].get()
    bar._async.reset_mock()
    dialog.submit(test=True)
    bar._async.assert_not_called()
    assert "密钥" in dialog.message["text"]
    fields["token"].insert(0, "draft-key")
    fields["model"].insert("end", "-new")
    dialog.switches["record_reasoning"].event_generate("<ButtonRelease-1>", x=0, y=0)
    dialog.refresh()
    bar._async.call_args.args[1](PROFILE)
    assert fields["token"].get() == "draft-key" and not dialog.options["record_reasoning"]
    bar._async.reset_mock()
    dialog.submit(test=True)
    dialog.submit()
    bar._async.assert_called_once()
    work, tested, _ = bar._async.call_args.args
    work()
    payload = dict(
        base_url="https://other.example.test/v1", model="vision-1-new", token="draft-key",
        clear_token=False, record_reasoning=False,
    )
    request.assert_called_with("/api/model/test", mode="live", data=payload)
    tested({"message": "连接成功 draft-key"})
    assert "draft-key" not in dialog.message["text"] and fields["token"].get() == "draft-key"
    bar._poll.assert_not_called()
    dialog.submit()
    bar._async.call_args.args[2]("正在执行任务 draft-key")
    assert "draft-key" not in dialog.message["text"] and "正在执行任务" in dialog.message["text"]
    assert fields["token"].get() == "draft-key"
    dialog.refresh()
    stale = bar._async.call_args.args[1]
    dialog.submit()
    work, saved, _ = bar._async.call_args.args
    work()
    request.assert_called_with("/api/model", mode="live", data=payload)
    saved({**PROFILE, "model": payload["model"], "base_url": payload["base_url"], "record_reasoning": False})
    stale(PROFILE)
    assert not fields["token"].get() and bar.model == fields["model"].get() == "vision-1-new"
    assert not bar.snapshot["preview_available"]
    bar._preview.sync.assert_called_once()
    bar._poll.assert_called_once()
    dialog.close()
    assert bar.model_window is None


def _local(bar, request):
    bar.mode, bar.model = "local", None
    bar._preview.reset_mock()
    bar._open_model_window()
    local = bar.model_window
    profile = {**PROFILE, "mode": "local", "base_url": "http://[::1]:8040/v1"}
    bar._async.call_args.args[1](profile)
    bar.root.update()
    assert local.clear_row.winfo_manager()
    local.switches["clear_token"].event_generate("<ButtonRelease-1>", x=0, y=0)
    local.submit()
    work, saved, _ = bar._async.call_args.args
    work()
    request.assert_called_with("/api/model", mode="local", data=local._payload())
    assert local._payload()["clear_token"] and not local._payload()["token"]
    saved({**profile, "has_token": False})
    assert not local.clear_row.winfo_manager() and "start-live.bat" in local.message["text"]
    assert bar.model is None
    bar._preview.sync.assert_not_called()
    local.submit(test=True)
    after_close = bar._async.call_args.args[1]
    local.close()
    after_close({"message": "已关闭"})


if __name__ == "__main__":
    with pytest.MonkeyPatch.context() as patch:
        _native(patch)
