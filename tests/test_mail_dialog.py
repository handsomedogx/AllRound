"""Isolated Tk checks with fake API responses, no credentials or connected devices."""

import os
import subprocess
import sys
from unittest.mock import Mock

import pytest
from windows import ui_glass

from allround import companion
from allround.mail_dialog import MailDialog

SETTINGS = dict(
    enabled=True, mode="live", address="tasks@example.test", host="", port=993, has_password=True,
    senders=["me@example.test"], reply=False, smtp_host="", smtp_port=465, allow_model=True,
    attachments=True, serial="", has_code=False, status="已连接", last_result="等待新任务",
    attachment_mb=30, attachment_count=9,
)


def test_test_connection_uses_mode_and_longer_timeout(monkeypatch):
    conn = Mock()
    conn.return_value.getresponse.return_value.status = 200
    conn.return_value.getresponse.return_value.read.return_value = b"{}"
    monkeypatch.setattr(companion.http.client, "HTTPConnection", conn)
    companion.request("/api/mail/test", mode="live", data={})
    assert conn.call_args.kwargs["timeout"] >= 40
    assert conn.return_value.request.call_args.args[3]["X-AllRound-Mode"] == "live"
    conn.return_value.close.assert_called_once()


def test_sender_list_and_validation():
    dialog = MailDialog.__new__(MailDialog)
    dialog.options = {"enabled": True, "reply": True}
    dialog.saved = {}
    dialog.fields = {}
    values = dict(port="993", smtp_port="465", code="-", senders="a@b.cn，c@d.cn;  e@f.cn")
    for key, value in values.items():
        dialog.fields[key] = Mock()
        dialog.fields[key].get.return_value = value
    payload = dialog._payload()
    assert payload["senders"] == ["a@b.cn", "c@d.cn", "e@f.cn"]
    assert not payload["allow_model"] and not payload["attachments"] and not payload["serial"]
    assert payload["attachment_mb"] == 16 and payload["attachment_count"] == 5
    assert payload["code"] == "-" and payload["reply"] and payload["port"] == 993
    dialog.fields["senders"].get.return_value = ""
    with pytest.raises(ValueError, match="发件人"):
        dialog._payload()
    assert dialog._payload(test=True)["senders"] == []
    dialog.fields["port"].get.return_value = "65536"
    with pytest.raises(ValueError, match="端口"):
        dialog._payload(test=True)


@pytest.mark.parametrize("key, invalid", [
    ("attachment_mb", "0"), ("attachment_mb", "101"), ("attachment_mb", "1.5"),
    ("attachment_count", "-1"), ("attachment_count", "51"), ("attachment_count", ""),
])
def test_attachment_validation_only_blocks_active_fields(key, invalid):
    dialog = MailDialog.__new__(MailDialog)
    dialog.options = dict(enabled=False, attachments=True, allow_model=True)
    dialog.saved = dict(attachment_mb=25, attachment_count=8)
    dialog.fields = {}
    values = dict(port="993", smtp_port="465", code="", senders="", attachment_mb="100", attachment_count="50")
    for name, value in values.items():
        dialog.fields[name] = Mock()
        dialog.fields[name].get.return_value = value
    payload = dialog._payload()
    assert payload["attachment_mb"] == 100 and payload["attachment_count"] == 50
    dialog.fields[key].get.return_value = "1"
    assert dialog._payload(test=True)[key] == 1
    dialog.fields[key].get.return_value = invalid
    for test in (True, False):
        with pytest.raises(ValueError, match="整数"):
            dialog._payload(test)
    dialog.options["attachments"] = False
    assert dialog._payload()[key] == dialog.saved[key]
    assert dialog.fields[key].get() == invalid


def test_mail_settings_native():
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
    try:
        root.withdraw()
        bar = companion.FloatingBar.__new__(companion.FloatingBar)
        bar.mode, bar.tk, bar.root = "live", tk, root
        bar.theme_pref, bar.ui_language_pref, bar.dpi_scale = "light", "zh-CN", 1.5
        bar._chinese_face = "Microsoft YaHei UI"
        bar._area, bar.p = (0, 0, 1024, 720), bar._palette()
        bar._async, bar._close_drawer = Mock(), Mock()
        request, exclude = Mock(return_value=SETTINGS), Mock()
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
        bar._open_mail_window()
        dialog = bar.mail_window
        bar._open_mail_window()
        assert dialog is bar.mail_window
        bar._async.assert_called_once()
        work, loaded, _ = bar._async.call_args.args
        loaded(work())
        root.update()
        request.assert_called_once_with("/api/mail", mode="live")
        exclude.assert_called_with(dialog.win)
        assert dialog.win.winfo_height() < 720
        assert dialog.body.winfo_height() > dialog.body.master.winfo_height()
        _check_form(dialog, bar, request)
        bar.mode = "local"
        bar._open_mail_window()
        local = bar.mail_window
        bar._async.call_args.args[1]({**SETTINGS, "mode": "local", "allow_model": False})
        assert "serial" not in local.fields and "allow_model" not in local.options
        assert not local._payload()["attachments"]
        assert "attachment_mb" not in local.fields and local._payload()["attachment_mb"] == 30
        local.close()
    finally:
        root.destroy()


def _check_form(dialog, bar, request):
    fields = dialog.fields
    assert not fields["host"].winfo_ismapped()
    assert fields["password"]["show"] and fields["code"]["show"]
    assert not fields["password"].get() and not fields["code"].get()
    assert dialog._payload()["allow_model"] and dialog._payload()["attachments"]
    assert fields["attachment_mb"].get() == "30" and fields["attachment_count"].get() == "9"
    for key, value in (("attachment_mb", "64"), ("attachment_count", "15")):
        fields[key].delete(0, "end")
        fields[key].insert(0, value)
    dialog.options["attachments"] = False
    dialog._show_attachment_options()
    assert not dialog.attachment_options.winfo_manager()
    dialog.options["attachments"] = True
    dialog._show_attachment_options()
    assert dialog.attachment_options.winfo_manager()
    dialog._scan()
    work, devices, _ = bar._async.call_args.args
    work()
    request.assert_called_with("/api/devices", mode="live")
    devices({"devices": [
        {"state": "unauthorized", "serial": "other"}, {"state": "device", "serial": "abc"},
    ]})
    assert not fields["serial"].get()
    button, = dialog.devices.winfo_children()
    button.update()
    button.event_generate("<ButtonRelease-1>", x=0, y=0)
    assert fields["serial"].get() == "abc"
    fields["code"].insert(0, "test-code")
    fields["password"].insert(0, "example-pass")
    dialog.refresh()
    _, refresh, _ = bar._async.call_args.args
    refresh({**SETTINGS, "status": "已刷新"})
    assert dialog.status["text"] == "已刷新" and fields["code"].get() == "test-code"
    assert fields["attachment_mb"].get() == "64" and fields["attachment_count"].get() == "15"
    bar._async.reset_mock()
    dialog.submit(test=True)
    dialog.submit()
    bar._async.assert_called_once()
    work, _, failed = bar._async.call_args.args
    work()
    request.assert_called_with("/api/mail/test", mode="live", data=dialog._payload())
    assert request.call_args.kwargs["data"]["attachment_mb"] == 64
    assert request.call_args.kwargs["data"]["attachment_count"] == 15
    failed("错误 example-pass test-code")
    assert "example-pass" not in dialog.message["text"] and "test-code" not in dialog.message["text"]
    assert fields["password"].get() == "example-pass"
    _, stale, _ = bar._async.call_args.args
    dialog.submit()
    work, saved, _ = bar._async.call_args.args
    work()
    request.assert_called_with("/api/mail", mode="live", data=dialog._payload())
    assert request.call_args.kwargs["data"]["attachment_mb"] == 64
    assert request.call_args.kwargs["data"]["attachment_count"] == 15
    saved({**SETTINGS, "has_code": True, "host": "imap.example.test", "smtp_host": "smtp.example.test"})
    stale({**SETTINGS, "status": "已过期"})
    assert dialog.status["text"] != "已过期" and "已保存" in dialog.code_hint["text"]
    assert not fields["password"].get() and not fields["code"].get()
    assert fields["host"].get() == "imap.example.test"
    fields["address"].delete(0, "end")
    fields["address"].insert(0, "tasks@different.test")
    dialog.submit(test=True)
    assert not fields["host"].get() and not fields["smtp_host"].get()
    dialog.close()
    assert bar.mail_window is None
    bar._async.call_args.args[1](SETTINGS)


if __name__ == "__main__":
    with pytest.MonkeyPatch.context() as patch:
        _native(patch)
