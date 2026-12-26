"""Admit a bounded task header, then verify it again against the full MIME message."""

import hashlib
import hmac
import re
from dataclasses import dataclass, field
from email import policy
from email.errors import UndecodableBytesDefect
from email.message import EmailMessage
from email.parser import BytesHeaderParser, BytesParser
from io import BytesIO

from .mail_config import MailConfig, address

_HEAD = 32 * 1024
_BREAK = re.compile(rb"\r?\n\r?\n")
_MARKERS = {"[": "]", "【": "】", "［": "］"}
ROUTE = re.compile(r"^(?:\[(电脑|手机|协同|Windows|Android)\]|【(电脑|手机|协同|Windows|Android)】)\s*", re.I)
_BOUNCE = {
    "x-autoreply", "x-autorespond", "x-auto-reply", "x-auto-response-suppress",
    "x-failed-recipients", "x-loop", "mailing-list", "x-mailing-list",
}
_SINGLE = {"return-path", "auto-submitted", "precedence", "content-disposition"}


@dataclass(frozen=True)
class Letter:
    sender: str
    message_id: str
    subject: str
    _digest: bytes = field(default=b"", repr=False, compare=False)

    @property
    def needs_body(self):
        return not self.subject or bool(ROUTE.fullmatch(self.subject))


def _mailbox(value) -> str:
    # Raw UTF-8 display names are common. The actual mailbox must still be ASCII.
    if (
        not value or len(value.groups) != 1
        or value.groups[0].display_name is not None
        or len(value.addresses) != 1 or not value.addresses[0].addr_spec.isascii()
        or any(not isinstance(d, UndecodableBytesDefect) for d in value.defects)
    ):
        raise ValueError
    return address(value.addresses[0].addr_spec)


def _failed_auth(message, domain: str) -> bool:
    # These headers are negative signals, never credentials or additional senders.
    failed = any(
        re.match(r"\s*(?:soft)?fail\b", line, re.I)
        for line in message.get_all("Received-SPF", ())
    )
    aligned = False
    for line in message.get_all("Authentication-Results", ()):
        for result in re.sub(r"\([^()]*\)", " ", line.lower()).split(";"):
            method = re.match(r"\s*(dmarc|spf|dkim)\s*=\s*(\w+)", result)
            if not method:
                continue
            name, outcome = method.groups()
            if outcome in ("fail", "softfail"):
                if name == "dmarc":
                    return True
                failed = True
            if outcome != "pass":
                continue
            prop = {"dmarc": r"header\.from", "dkim": r"header\.[di]", "spf": r"smtp\.mailfrom"}[name]
            for identity in re.findall(rf'\s{prop}\s*=\s*"?([^" \t]+)', result):
                if identity.rsplit("@", 1)[-1].rstrip(".") == domain:
                    aligned = True
    return failed and not aligned


def _subject(value, code: str) -> str:
    if not value or value.defects or re.search(r"[\x00-\x08\x0a-\x1f\x7f\ufffd]", value):
        raise ValueError
    text = value.strip()
    if text == "任务" and not code:
        return ""
    if not text or text[0] not in _MARKERS:
        raise ValueError
    marker, close, command = text[1:].partition(_MARKERS[text[0]])
    match = re.fullmatch(r"任务(?:[:：]([a-zA-Z0-9_-]{8,64}))?", marker)
    if not close or not match or not hmac.compare_digest(match[1] or "", code):
        raise ValueError
    return command.strip()


def _check_headers(message: EmailMessage):
    seen = set()
    size = 0
    for key, value in message.raw_items():
        name = key.lower()
        size += len(key) + len(value)
        if size > _HEAD or "\x00" in value:
            raise ValueError
        if name in {"from", "sender"} and value.rstrip().endswith(","):
            raise ValueError
        if name in seen and (name in _SINGLE or policy.default.header_max_count(name) == 1):
            raise ValueError
        seen.add(name)
    if message.defects or len(seen) > 256:
        raise ValueError
    for key in seen & {"content-type", "content-disposition", "content-transfer-encoding", "message-id"}:
        if any(not isinstance(d, UndecodableBytesDefect) for d in message[key].defects):
            raise ValueError
    return seen


def header(raw: bytes, cfg: MailConfig) -> Letter | None:
    """Ignore unrelated or ambiguous messages without surfacing untrusted header text."""
    try:
        if not raw or len(raw) > cfg.message_limit:
            return None
        separator = _BREAK.search(raw, 0, _HEAD + 4)
        head = raw[:separator.start()] if separator else raw
        if len(head) > _HEAD or re.search(rb"\r(?!\n)", head):
            return None
        message = BytesHeaderParser(policy=policy.default).parsebytes(head + b"\r\n\r\n")
        keys = _check_headers(message)
        if (
            keys & _BOUNCE or any(k.startswith(("list-", "resent-")) for k in keys)
            or message.get("Auto-Submitted", "no").strip().lower() != "no"
            or re.match(r"\s*(bulk|list|junk|auto[_-]?reply)\b", message.get("Precedence", ""), re.I)
            or re.match(r"\s*<\s*>", message.get("Return-Path", ""))
            or message.get_content_type() in {"multipart/report", "message/delivery-status"}
        ):
            return None
        sender = _mailbox(message["From"])
        local, domain = sender.split("@")
        if (
            sender not in cfg.senders or local in {"mailer-daemon", "postmaster"}
            or ("sender" in keys and _mailbox(message["Sender"]) != sender)
            or _failed_auth(message, domain)
        ):
            return None
        subject = _subject(message["Subject"], cfg.code)
        mid = str(message.get("Message-ID", "")).strip()
        if "message-id" in keys and (
            len(mid) > 512 or not re.fullmatch(r"<[!-;=?A-~]+@[!-;=?A-~]+>", mid)
        ):
            return None
        if any(secret and (secret in mid or secret in subject) for secret in (cfg.code, cfg.password)):
            return None
        return Letter(sender, mid, subject, hashlib.sha256(head.replace(b"\r\n", b"\n")).digest())
    except Exception:  # noqa: BLE001 - malformed third-party headers must not stop the poller.
        return None


def _inline(part: EmailMessage) -> bool:
    return (
        part.get_content_disposition() in (None, "inline") and part.get_filename() is None
        and part.get_param("filename") is None
    )


def _plain(part: EmailMessage) -> str:
    # Only the primary body may be a command. Never walk into an attached message
    # or fall back from an HTML body to a text attachment elsewhere in a mixed tree.
    while True:
        if not _inline(part):
            raise ValueError
        mime = part.get_content_type()
        if mime == "text/plain":
            break
        if mime == "multipart/alternative":
            part, = (p for p in part.iter_parts() if p.get_content_type() == "text/plain" and _inline(p))
        elif mime == "multipart/related" and (start := part.get_param("start")):
            part, = (p for p in part.iter_parts() if p.get("Content-ID") == start)
        elif mime in {"multipart/mixed", "multipart/signed", "multipart/related"}:
            part = next(part.iter_parts())
        else:
            raise ValueError
    transfer = part.get("Content-Transfer-Encoding", "7bit").strip().lower()
    if transfer not in {"7bit", "8bit", "quoted-printable", "base64"} or len(part.get_payload()) > 65536:
        raise ValueError
    data = part.get_payload(decode=True)
    if part.defects:
        raise ValueError
    return data.decode(part.get_content_charset() or "utf-8").removeprefix("\ufeff").strip()


def body(raw: bytes, letter: Letter, cfg: MailConfig) -> tuple[str, EmailMessage]:
    """Return the verified instruction and its MIME tree. Never echo parsing failures."""
    count = 0

    def bounded_message(**kwargs):
        nonlocal count
        count += 1
        if count > 128:
            raise ValueError
        return EmailMessage(**kwargs)

    try:
        current = header(raw, cfg)
        if not current or current != letter or current._digest != letter._digest:
            raise ValueError
        # Feed the parser in chunks rather than first copying the entire message into a string.
        with BytesIO(raw) as stream:
            message = BytesParser(_class=bounded_message, policy=policy.default).parse(stream)
        for part in message.walk():
            _check_headers(part)
        command = current.subject
        if current.needs_body:
            command = (command + " " + _plain(message)).strip()
        if (
            not command or len(command) > 2000
            or re.search(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f\ufffd]", command)
            or any(secret and secret in command for secret in (cfg.code, cfg.password))
        ):
            raise ValueError
        return command, message
    except Exception:  # noqa: BLE001 - codec and parser errors may include secrets or raw body bytes.
        pass
    raise ValueError("邮件格式异常或缺少有效的纯文本任务，已跳过。")
