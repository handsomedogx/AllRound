import smtplib
import ssl
import traceback
from dataclasses import replace
from email import policy
from email.parser import BytesParser
from io import BytesIO
from unittest.mock import MagicMock

import pytest

from allround.mail_config import MailConfig
from allround.mail_imap import MailError
from allround.mail_smtp import RetryableMailError, _wire_size, check_smtp, send_reply
from allround.status import STATES


@pytest.fixture
def smtp(monkeypatch):
    config = MailConfig(
        enabled=True, address="host@example.invalid", reply=True, smtp_host="smtp.example.invalid",
        password="dummy-password", code="test_code", senders=("sender@example.invalid",),
        allow_model=True, attachments=True,
    )
    connect = MagicMock()
    client = connect.return_value.__enter__.return_value
    client.send_message.return_value = {}
    client.esmtp_features = {}
    monkeypatch.setattr(smtplib, "SMTP_SSL", connect)
    return config, connect, client


def reply(config, **changes):
    fields = dict(
        recipient=config.senders[0], message_id="<incoming_id@example.invalid>", task_id="12abc",
        status="completed", result="已保存", files=[],
    )
    return send_reply(config, **(fields | changes))


def parsed(client):
    message = client.send_message.call_args.args[0]
    return BytesParser(policy=policy.default).parsebytes(message.as_bytes())


def test_check_logs_in_over_verified_tls_and_never_sends(smtp):
    config, connect, client = smtp
    check_smtp(replace(config, reply=False, enabled=False))
    assert connect.call_args.args == (config.smtp_host, 465)
    assert 0 < connect.call_args.kwargs["timeout"] <= 30
    context = connect.call_args.kwargs["context"]
    assert context.check_hostname and context.verify_mode == ssl.CERT_REQUIRED
    client.login.assert_called_once_with(config.address, config.password)
    client.send_message.assert_not_called()
    connect.return_value.__exit__.assert_called_once()


def test_single_recipient_threaded_plain_text_and_exact_redaction(smtp):
    config, _, client = smtp
    reply(config, result=f"{config.password} {config.code} 已完成 {config.code} other_code")
    client.send_message.assert_called_once()
    assert client.send_message.call_args.kwargs == {
        "from_addr": config.address, "to_addrs": [config.senders[0]],
    }
    message = parsed(client)
    assert message["From"] == config.address and message["To"] == config.senders[0]
    assert message["Bcc"] is None and message["Cc"] is None
    assert message["Auto-Submitted"] == "auto-replied"
    assert message["In-Reply-To"] == "<incoming_id@example.invalid>"
    assert message["Message-ID"] and message["Date"]
    assert "12abc" in message["Subject"] and "已完成" in message["Subject"]
    assert not message["Subject"].startswith("[任务")
    assert message.get_content_type() == "text/plain"
    content = message.get_content()
    assert "已完成" in content and "other_code" in content
    assert config.password not in content and config.code not in content


@pytest.mark.parametrize("status", ["failed", "cancelled", "interrupted"])
def test_no_results_diagnostics_or_files_for_unsuccessful_task(smtp, status):
    config, _, client = smtp
    reply(config, status=status, result="internal-error", files=[("secret.txt", b"private")])
    message = parsed(client)
    assert STATES[status][0] in message["Subject"]
    assert STATES[status][0] in message.get_content()
    assert "internal-error" not in message.get_content()
    assert not list(message.iter_attachments())


@pytest.mark.parametrize("recipient", [
    "other@example.invalid", "sender@example.invalid,other@example.invalid",
    "sender@example.invalid\r\nBcc: other@example.invalid", "Sender <sender@example.invalid>",
    " sender@example.invalid ", "SENDER@EXAMPLE.INVALID", "",
])
def test_whitelist_checked_before_connect(smtp, recipient):
    config, connect, _ = smtp
    with pytest.raises(MailError) as caught:
        reply(config, recipient=recipient)
    assert type(caught.value) is MailError
    connect.assert_not_called()


@pytest.mark.parametrize("flags", [{"reply": False}, {"enabled": False}])
def test_disabled_never_sends(smtp, flags):
    config, connect, _ = smtp
    with pytest.raises(MailError):
        reply(replace(config, **flags))
    connect.assert_not_called()


@pytest.mark.parametrize("mid", [
    "", "<a@b> <other@b>", "<a@b>\r\nCc: x@y", "<test_code@b>", "a@b",
])
def test_untrusted_message_id_is_not_echoed(smtp, mid):
    config, _, client = smtp
    reply(config, message_id=mid)
    message = parsed(client)
    assert message["In-Reply-To"] is None and message["Cc"] is None


@pytest.mark.parametrize(("suffix", "mime"), [
    ("PNG", "image/png"), ("jpg", "image/jpeg"), ("jpeg", "image/jpeg"),
    ("webp", "image/webp"), ("gif", "image/gif"), ("pdf", "application/pdf"),
    ("txt", "text/plain"), ("md", "text/markdown"), ("csv", "text/csv"),
    ("json", "application/json"),
    ("docx", "application/vnd.openxmlformats-officedocument.wordprocessingml.document"),
    ("xlsx", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"),
    ("pptx", "application/vnd.openxmlformats-officedocument.presentationml.presentation"),
])
def test_mime_preserves_unicode_names_and_bytes(smtp, suffix, mime):
    config, _, client = smtp
    name, raw = f"任务结果.{suffix}", b"\x00\xff\r\n123abc"
    reply(config, files=[(name, raw)])
    [attachment] = parsed(client).iter_attachments()
    assert attachment.get_filename() == name
    assert attachment.get_content_type() == mime
    assert attachment.get_payload(decode=True) == raw


def test_disabled_attachments_not_forwarded(smtp):
    config, _, client = smtp
    reply(replace(config, attachments=False), files=[("secret.txt", b"private")])
    assert not list(parsed(client).iter_attachments())


@pytest.mark.parametrize("excess", ["数量", "总大小"])
def test_local_limits_omit_all_attachments_and_return_notice(smtp, excess):
    config, _, client = smtp
    config = replace(config, attachment_count=2, attachment_mb=1)
    files = [("1.txt", b"x"), ("2.txt", b"x" * config.attachment_limit)]
    if excess == "数量":
        files = [(f"{index}.png", b"x") for index in range(3)]
    note = reply(config, files=files)
    assert excess in note and "未附带" in note
    client.send_message.assert_called_once()
    message = parsed(client)
    assert message.get_content_type() == "text/plain"
    assert note in message.get_content() and "已保存" in message.get_content()


def test_local_limits_inclusive_and_upload_timeout_is_bounded(smtp):
    config, _, client = smtp
    config = replace(config, attachment_count=2, attachment_mb=1)
    files = [("1.txt", b"x"), ("2.txt", b"x" * (config.attachment_limit - 1))]
    assert reply(config, files=files) == ""
    assert len(list(parsed(client).iter_attachments())) == 2
    upload, reset = client.sock.settimeout.call_args_list
    assert 15 < upload.args[0] <= 120 and reset.args[0] == 15


@pytest.mark.parametrize("size", [0, 1, 56, 57, 58, 128, 65536])
def test_wire_size_counts_base64_line_endings_and_headers(smtp, size, monkeypatch):
    config, _, client = smtp
    files = [("输出结果.png", b"a" * size), ("other.txt", b"\xff\r\n")]
    assert reply(config, files=files) == ""
    message = client.send_message.call_args.args[0]
    expected = message.as_bytes()
    serialize = message.as_bytes

    def serialize_shell():
        assert all(not part.get_payload() for part in message.iter_attachments())
        return serialize()

    monkeypatch.setattr(message, "as_bytes", serialize_shell)
    assert _wire_size(message) == len(expected)
    assert serialize() == expected


def test_server_limit_applies_to_whole_encoded_message_before_submission(smtp):
    config, _, client = smtp
    client.esmtp_features["size"] = "10000"
    note = reply(config, result="已完成 test_code", files=[("report.pdf", b"x" * 8000)])
    assert "服务器" in note and "未附带" in note
    client.send_message.assert_called_once()
    message = parsed(client)
    assert message.get_content_type() == "text/plain" and note in message.get_content()
    assert "已完成" in message.get_content() and config.code not in message.get_content()
    assert message["In-Reply-To"] == "<incoming_id@example.invalid>"


@pytest.mark.parametrize("size", ["0", "", "invalid", "1000000"])
def test_no_positive_limit_or_size_is_sufficient(smtp, size):
    config, _, client = smtp
    client.esmtp_features["size"] = size
    assert reply(config, files=[("ok.png", b"x")]) == ""
    [part] = parsed(client).iter_attachments()
    assert part.get_payload(decode=True) == b"x"


@pytest.mark.parametrize("failure", [
    smtplib.SMTPDataError(552, b"dummy-password"),
    smtplib.SMTPSenderRefused(552, b"dummy-password", "host@example.invalid"),
    smtplib.SMTPRecipientsRefused({"sender@example.invalid": (552, b"dummy-password")}),
])
def test_explicit_552_falls_back_to_text_once(smtp, failure):
    config, _, client = smtp
    client.send_message.side_effect = [failure, {}]
    note = reply(config, files=[("ok.png", b"x")])
    assert "未附带" in note and config.password not in note
    first, second = client.send_message.call_args_list
    assert first.kwargs == second.kwargs and first.args[0].is_multipart()
    assert not second.args[0].is_multipart()
    assert first.args[0]["Message-ID"] == second.args[0]["Message-ID"]
    assert note in parsed(client).get_content()


def test_552_then_lost_confirmation_never_retries(smtp):
    config, _, client = smtp
    client.send_message.side_effect = [smtplib.SMTPDataError(552, b"limit"), TimeoutError("test")]
    with pytest.raises(MailError) as caught:
        reply(config, files=[("ok.png", b"x")])
    assert type(caught.value) is MailError
    assert client.send_message.call_count == 2
    assert parsed(client).get_content_type() == "text/plain"


@pytest.mark.parametrize("failure", [TimeoutError, smtplib.SMTPServerDisconnected])
def test_unknown_attachment_submission_result_is_not_retried(smtp, failure):
    config, _, client = smtp
    client.send_message.side_effect = failure("test")
    with pytest.raises(MailError) as caught:
        reply(config, files=[("ok.png", b"x")])
    assert type(caught.value) is MailError
    client.send_message.assert_called_once()
    client.sock.settimeout.assert_called_with(15)


def test_plain_552_and_other_errors_do_not_trigger_another_submission(smtp):
    config, _, client = smtp
    client.send_message.side_effect = smtplib.SMTPDataError(552, b"no")
    with pytest.raises(RetryableMailError):
        reply(config)
    client.send_message.assert_called_once()
    client.send_message.reset_mock()
    client.send_message.side_effect = smtplib.SMTPDataError(554, b"no")
    with pytest.raises(RetryableMailError):
        reply(config, files=[("ok.png", b"x")])
    client.send_message.assert_called_once()


@pytest.mark.parametrize("item", [
    ("../secret.txt", b"data"), ("a\r\nBcc: x@y", b"data"), ("test_code.txt", b"data"),
    ("out.txt", b"dummy-password"),
])
def test_suspicious_attachment_stops_submission(smtp, item):
    config, connect, _ = smtp
    with pytest.raises(MailError):
        reply(config, files=[item])
    connect.assert_not_called()


@pytest.mark.parametrize("failure", [
    ssl.SSLCertVerificationError("dummy-password"), OSError("dummy-password"),
    smtplib.SMTPAuthenticationError(535, b"dummy-password"), TimeoutError("dummy-password"),
])
def test_pre_submission_error_is_safe_to_retry_and_sanitized(smtp, failure):
    config, _, client = smtp
    client.login.side_effect = failure
    with pytest.raises(RetryableMailError) as caught:
        reply(config)
    assert config.password not in "".join(traceback.format_exception(caught.value))
    client.send_message.assert_not_called()


def test_explicit_smtp_refusal_is_retryable(smtp):
    config, _, client = smtp
    client.send_message.side_effect = smtplib.SMTPRecipientsRefused(
        {config.senders[0]: (450, b"dummy-password")}
    )
    with pytest.raises(RetryableMailError) as caught:
        reply(config)
    assert config.password not in str(caught.value)
    client.send_message.assert_called_once()


@pytest.mark.parametrize("failure", [TimeoutError, smtplib.SMTPServerDisconnected])
def test_unknown_submission_result_is_never_retried(smtp, failure):
    config, _, client = smtp
    client.send_message.side_effect = failure(config.password)
    with pytest.raises(MailError) as caught:
        reply(config)
    assert type(caught.value) is MailError
    assert config.password not in "".join(traceback.format_exception(caught.value))
    client.send_message.assert_called_once()


def test_quit_error_after_success_is_not_a_failed_delivery(smtp):
    config, connect, client = smtp
    connect.return_value.__exit__.side_effect = TimeoutError(config.password)
    reply(config)
    client.send_message.assert_called_once()


def test_smtplib_wire_single_envelope_and_utf8_receipt(monkeypatch):
    config = MailConfig(
        enabled=True, address="host@example.invalid", reply=True, smtp_host="smtp.example.invalid",
        password="dummy-password", senders=("sender@example.invalid",),
    )
    # Use real smtplib except for DNS and socket setup.
    sock = MagicMock()
    sock.makefile.return_value = BytesIO(
        b"220 ready\r\n250-server\r\n250 AUTH PLAIN\r\n235 logged in\r\n"
        b"250 sender accepted\r\n250 recipient accepted\r\n354 data\r\n250 accepted\r\n221 bye\r\n"
    )
    monkeypatch.setattr(smtplib.socket, "getfqdn", lambda: "test.example.invalid")
    monkeypatch.setattr(smtplib.SMTP_SSL, "_get_socket", lambda self, host, port, timeout: sock)
    reply(config, result="这是回信正文")
    sent = [c.args[0] for c in sock.sendall.call_args_list]
    assert sent[2:5] == [
        b"mail FROM:<host@example.invalid>\r\n", b"rcpt TO:<sender@example.invalid>\r\n", b"data\r\n",
    ]
    assert sent[5].endswith(b"\r\n.\r\n")
    message = BytesParser(policy=policy.default).parsebytes(sent[5][:-3])
    assert "这是回信正文" in message.get_content()
    assert sent[6:] == [b"QUIT\r\n"]
