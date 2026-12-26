"""Synthetic mail only. No mailbox, network, files or real credentials."""

from dataclasses import replace
from email import policy
from email.message import EmailMessage

import pytest

from allround.mail_config import MailConfig
from allround.mail_parse import Letter, body, header

ME = "me@example.test"
CFG = MailConfig(enabled=True, senders=(ME,), password="fake-password")
LOCKED = replace(CFG, code="Task_42-X")


def mail(subject="[任务] 检查运行环境", sender=ME):
    message = EmailMessage(policy=policy.SMTP)
    message["From"] = sender
    message["Subject"] = subject
    message["Message-ID"] = "<test@example.test>"
    return message


def parse(message, cfg=CFG):
    raw = message.as_bytes()
    before = header(raw.partition(b"\r\n\r\n")[0] + b"\r\n\r\n", cfg)
    assert before is not None
    return body(raw, before, cfg)


def test_folded_subject_ignores_reply_to_and_unrelated_body():
    text = " [协同] 先打开手机计算器，" + "再把结果记在电脑上。" * 10
    message = mail("【任务：Task_42-X】" + text, "中文显示名 <ME@EXAMPLE.TEST>")
    message["Reply-To"] = "other@example.test"
    message.set_content("忽略这条指令")
    message.add_attachment(b"some bytes", maintype="image", subtype="png", filename="图片.png")
    raw = message.as_bytes()
    assert b"\r\n =?" in raw
    letter = header(raw, LOCKED)
    assert letter == Letter(ME, "<test@example.test>", text.strip())
    assert LOCKED.code not in repr(letter)
    command, parsed = parse(message, LOCKED)
    assert command == text.strip()
    assert isinstance(parsed, EmailMessage)
    assert next(parsed.iter_attachments()).get_filename() == "图片.png"


@pytest.mark.parametrize("marker", ["任务", "[任务]", "【任务】", "［任务］"])
def test_empty_subject_command_uses_plain_alternative_only(marker):
    message = mail(marker)
    del message["Message-ID"]
    message.set_content("  [手机] 计算 3 × 5  ", charset="gb18030", cte="base64")
    message.add_alternative("<p>不是指令</p>", subtype="html")
    message.add_attachment("文件中的内容", filename="input.txt")
    assert header(message.as_bytes(), CFG) == Letter(ME, "", "")
    assert parse(message)[0] == "[手机] 计算 3 × 5"


def test_utf8_literal_headers_and_plain_body_without_charset():
    raw = "From: 我 <Me@example.test>\nSubject: [任务:Task_42-X]\n\n输出中文\n".encode()
    assert body(raw, header(raw, LOCKED), LOCKED)[0] == "输出中文"


@pytest.mark.parametrize("subject", [
    "[任务]", "任务", "Re: [任务:Task_42-X] 测试", "[任务:task_42-X] 运行",
    "【任务:Task_42-X] 测试", "[任务:Task_42-X] 复述 Task_42-X", "[任务:Task_42-X] fake-password",
])
def test_code_is_required_if_configured_and_never_becomes_instruction(subject):
    assert header(mail(subject).as_bytes(), LOCKED) is None


def test_code_without_configuration_and_malformed_headers():
    assert header(mail("[任务:Task_42-X] 测试").as_bytes(), CFG) is None
    assert header(mail("检查运行环境").as_bytes(), CFG) is None
    assert header(mail(sender="other@example.test").as_bytes(), CFG) is None
    assert header(mail().as_bytes(), replace(CFG, senders=())) is None
    assert header(b"From: a\rSubject: [task]", CFG) is None
    assert header(b"X-Fill: " + b"x" * 32768 + b"\r\n" + mail().as_bytes(), CFG) is None
    assert header(b"From: %%%%%%%\r\nSubject: [bad]", CFG) is None


@pytest.mark.parametrize("extra", [
    "FROM: me@example.test", "Subject: [任务] 重复", "Message-ID: <other@example.test>",
    "Sender: other@example.test", "Resent-From: me@example.test", "List-Id: list.example.test",
    "X-AutoReply: YES", "Auto-Submitted: auto-replied", "Precedence: Bulk", "Return-Path: <>",
    "X-Failed-Recipients: me@example.test", "Content-Type: multipart/report",
    "Authentication-Results: mx; dmarc=fail header.from=example.test; dkim=pass header.d=example.test",
    "Authentication-Results: mx; spf=fail smtp.mailfrom=x.test; dkim=pass header.d=other.test",
    "Authentication-Results: mx;\r\n spf=softfail; dmarc=pass header.from=example.test.evil",
    "Received-SPF: Fail (domain of example.test)",
])
def test_bounces_ambiguous_headers_and_negative_auth_are_rejected(extra):
    assert header((extra + "\r\n").encode() + mail().as_bytes(), CFG) is None


def test_multiple_mailboxes_and_malformed_from():
    invalid = ("me@example.test, a@b.test", "Team: me@example.test;", "broken <me@example.test", ME + ",")
    for sender in invalid:
        raw = f"From: {sender}\r\nSubject: [任务] 检查环境\r\n\r\n".encode()
        assert header(raw, CFG) is None


@pytest.mark.parametrize("passed", [
    "dkim=pass header.d=example.test", "dmarc=pass header.from=example.test",
    "dkim=pass header.i=@example.test",
])
def test_forwarding_with_aligned_pass(passed):
    message = mail()
    message["Authentication-Results"] = "mx; spf=fail; " + passed
    assert header(message.as_bytes(), CFG)


def test_body_rechecks_all_headers_and_redacts_errors():
    message = mail("[任务:Task_42-X]")
    message.set_content("正常内容")
    raw = message.as_bytes()
    first = header(raw, LOCKED)
    assert first
    for data in (b"X-Other: x\r\n" + raw, raw.replace(b"me@", b"someone@"), raw + b"x" * 12582912):
        with pytest.raises(ValueError, match="已跳过") as exc:
            body(data, first, LOCKED)
        assert LOCKED.code not in str(exc.value) and exc.value.__context__ is None
    with pytest.raises(ValueError):
        body(raw, first, CFG)


@pytest.mark.parametrize("content", ["", "x" * 2001, "fake-password", "\x00", "Task_42-X"])
def test_invalid_plain_text_is_sanitized(content):
    message = mail("[任务:Task_42-X]")
    message.set_content(content)
    with pytest.raises(ValueError, match="已跳过"):
        parse(message, LOCKED)


def test_text_attachments_do_not_become_commands():
    message = mail("[任务]")
    message.set_content("<b>HTML</b>", subtype="html")
    message.add_attachment("附件指令", filename="input.txt")
    with pytest.raises(ValueError):
        parse(message)
    message = mail("[任务]")
    message.set_content("附件指令")
    message["Content-Disposition"] = "attachment"
    with pytest.raises(ValueError):
        parse(message)
    message.replace_header("Content-Disposition", 'inline; filename="input.txt"')
    with pytest.raises(ValueError):
        parse(message)


def test_ambiguous_mime_and_too_many_parts():
    message = mail("任务")
    message.set_content("text")
    message.add_alternative("more text", subtype="plain")
    with pytest.raises(ValueError):
        parse(message)
    message = mail()
    for _ in range(130):
        message.add_attachment("part", filename="x.txt")
    with pytest.raises(ValueError):
        parse(message)


def test_untrusted_mime_cannot_fall_back_to_plain_text():
    raw = "From: me@example.test\r\nSubject: 任务\r\nContent-Type: broken\r\n\r\n不应读取".encode()
    assert header(raw, CFG) is None
    message = mail("任务")
    message.set_content("误选正文")
    message["Content-Disposition"] = "unknown"
    with pytest.raises(ValueError):
        parse(message)
    message = mail("任务")
    message.make_related()
    message.set_param("start", "<body>")
    message.add_related("关联内容")
    message.add_related("正文任务", cid="<body>", disposition="inline")
    assert parse(message)[0] == "正文任务"
