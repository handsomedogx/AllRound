"""Send a single, bounded task receipt through the configured TLS mailbox."""

import re
import smtplib
import ssl
from contextlib import suppress
from copy import copy
from email.message import EmailMessage
from email.policy import SMTP
from email.utils import formatdate, make_msgid
from pathlib import PureWindowsPath

from .mail_config import MailConfig, address
from .mail_imap import MailError
from .status import STATES
from .task_files import TYPES as _TYPES

_TIMEOUT = 15
_UPLOAD_TIMEOUT = 90
_SERVER_LIMIT = "邮件大小超过发信服务器限制，未附带输出文件。"


class RetryableMailError(MailError):
    """The server has not accepted the message. Another attempt is safe."""


def _wire_size(message: EmailMessage) -> int:
    # SMTP turns the LF in each base64 line into CRLF. Serialize only the MIME
    # headers, boundaries and text, keeping the existing attachment strings.
    parts = [(part, part.get_payload()) for part in message.iter_attachments()]
    try:
        for part, _ in parts:
            part.set_payload("")
        return len(message.as_bytes()) + sum(len(data) + data.count("\n") for _, data in parts)
    finally:
        for part, data in parts:
            part.set_payload(data)


def _text_only(message: EmailMessage) -> EmailMessage:
    plain = copy(message)
    plain.clear_content()
    body = message.get_body(("plain",)).get_content()
    plain.set_content(f"{body}\n{_SERVER_LIMIT}", charset="utf-8", cte="base64")
    return plain


def _submit(client, config: MailConfig, message: EmailMessage) -> str:
    recipient = str(message["To"])
    if not message.is_multipart():
        client.send_message(message, from_addr=config.address, to_addrs=[recipient])
        return ""

    size = str(client.esmtp_features.get("size", "")).strip()
    limit = int(size) if size.isdecimal() and len(size) <= 20 else 0
    if not limit or _wire_size(message) <= limit:
        client.sock.settimeout(_UPLOAD_TIMEOUT)
        try:
            client.send_message(message, from_addr=config.address, to_addrs=[recipient])
            return ""
        except smtplib.SMTPRecipientsRefused as exc:
            if exc.recipients.get(recipient, (None,))[0] != 552:
                raise
        except smtplib.SMTPResponseException as exc:
            if exc.smtp_code != 552:
                raise
        finally:
            if client.sock is not None:
                with suppress(OSError):
                    client.sock.settimeout(_TIMEOUT)
    # A 552 explicitly rejects this message. A disconnect or timeout must
    # propagate instead, since the server may have accepted it.
    client.send_message(_text_only(message), from_addr=config.address, to_addrs=[recipient])
    return _SERVER_LIMIT


def _smtp(config: MailConfig, message: EmailMessage | None = None) -> str:
    submitting = accepted = False
    note = ""
    error = "无法连接发信服务器，请检查网络及 SMTP 设置。"
    try:
        with smtplib.SMTP_SSL(
            config.smtp_host, config.smtp_port, timeout=_TIMEOUT, context=ssl.create_default_context()
        ) as client:
            error = "发信登录失败，请检查邮箱地址、授权码及 SMTP 开关。"
            client.login(config.address, config.password)
            if message is not None:
                submitting = True
                note = _submit(client, config, message)
            accepted = True
        return note
    except (
        smtplib.SMTPHeloError, smtplib.SMTPSenderRefused, smtplib.SMTPRecipientsRefused,
        smtplib.SMTPDataError, smtplib.SMTPNotSupportedError,
    ):
        # These errors explicitly indicate that the server did not accept this envelope.
        submitting = False
        error = "发信服务器拒绝请求，请检查 SMTP 设置、收件地址和邮件大小。"
    except ssl.SSLCertVerificationError:
        error = "发信服务器证书验证失败，请检查服务器地址和系统时间。"
    except TimeoutError:
        error = "连接发信服务器超时，请稍后重试。"
    except Exception:  # noqa: BLE001 - never surface server text or credentials.
        pass
    if accepted:
        return note  # A failed QUIT cannot undo a successful submission.
    if submitting:
        raise MailError("回信提交后未能确认送达，请检查已发送邮件。")
    raise RetryableMailError(error)


def check_smtp(config: MailConfig) -> None:
    """Check connectivity and login only, even when replies are disabled."""
    _smtp(config)


def send_reply(
    config: MailConfig, *, recipient: str, message_id: str, task_id: str,
    status: str, result: str, files: list[tuple[str, bytes]],
) -> str:
    """Return a notice if the successful receipt had to omit requested attachments."""
    if not config.enabled or not config.reply:
        raise MailError("邮件回信已关闭。")
    try:
        if recipient != address(recipient) or recipient not in config.senders:
            raise MailError("回信地址不在白名单中。")
        if config.address != address(config.address):
            raise MailError("发信邮箱地址无效。")
        if status not in {"completed", "failed", "cancelled", "interrupted"}:
            raise MailError("任务尚未结束，无法发送回信。")
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", task_id):
            raise MailError("任务编号无效。")
        secrets = sorted(filter(None, (config.password, config.code)), key=len, reverse=True)
        label = STATES[status][0]
        message = EmailMessage(policy=SMTP)
        message["From"] = config.address
        message["To"] = recipient
        message["Date"] = formatdate(localtime=True)
        message["Message-ID"] = make_msgid(domain=config.address.split("@")[1])
        message["Auto-Submitted"] = "auto-replied"
        message["Subject"] = f"执行回执 · {label} · {task_id}"
        if (
            message_id and len(message_id) <= 512 and message_id.isascii() and message_id.isprintable()
            and re.fullmatch(r"<[^ <>@]+@[^ <>@]+>", message_id)
            and not any(secret in message_id for secret in secrets)
        ):
            message["In-Reply-To"] = message_id
        body = f"任务编号  {task_id}\n任务状态  {label}"
        if status == "completed" and result:
            for secret in secrets:
                result = result.replace(secret, "[已隐藏]")
            body += f"\n\n{result}"
        note = ""
        if status == "completed" and config.attachments:
            if len(files) > config.attachment_count:
                note = "输出文件数量超过本机限制，未附带输出文件。"
            elif sum(len(content) for _, content in files) > config.attachment_limit:
                note = "输出文件总大小超过本机限制，未附带输出文件。"
        else:
            files = []
        message.set_content(body + (f"\n\n{note}" if note else ""), charset="utf-8", cte="base64")
        if not note:
            for name, content in files:
                path = PureWindowsPath(name)
                if not name or path.name != name or any(ord(c) < 32 for c in name):
                    raise MailError("回信附件名称无效。")
                if any(secret in name or secret.encode() in content for secret in secrets):
                    raise MailError("附件中包含邮件凭据，已停止回信。")
                mime = _TYPES.get(path.suffix.lower(), "application/octet-stream")
                main, sub = mime.split("/")
                message.add_attachment(content, maintype=main, subtype=sub, filename=name)
    except MailError:
        raise
    except Exception:  # noqa: BLE001 - MIME errors can contain input data.
        raise MailError("无法生成回信，请检查收件地址和附件。") from None
    return _smtp(config, message) or note
