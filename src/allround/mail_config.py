"""Per-mode mailbox settings protected by Windows DPAPI for the current user."""

import re
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from uuid import uuid4

from .secure_store import load_config, save_config
from .task_files import (
    DEFAULT_ATTACHMENT_COUNT,
    DEFAULT_ATTACHMENT_MB,
    MAX_ATTACHMENT_COUNT,
    MAX_ATTACHMENT_MB,
    MIB,
)
from .tasks import validate_target


def _host(value: str) -> str:
    if not 3 <= len(value) <= 253 or "." not in value or not all(
        re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label)
        for label in value.split(".")
    ) or value.split(".")[-1].isdigit():
        raise ValueError("请填写有效的邮件服务器域名，不含协议或端口。")
    return value


def address(value: str) -> str:
    value = value.strip().lower() if isinstance(value, str) else ""
    local, _, domain = value.partition("@")
    if (
        len(value) > 254 or not re.fullmatch(r"[a-z0-9_+%.-]{1,64}", local)
        or local.startswith(".") or local.endswith(".") or ".." in local
    ):
        raise ValueError("请输入完整邮箱地址，不支持昵称或通配符。")
    try:
        _host(domain)
    except ValueError:
        raise ValueError("请检查邮箱地址的域名。") from None
    return value


def _server(account: str, protocol: str) -> str:
    if not account:
        return ""
    domain = account.split("@")[1]
    suffix = {"foxmail.com": "qq.com", "googlemail.com": "gmail.com",
              "icloud.com": "mail.me.com"}.get(domain, domain)
    return f"{protocol}.{suffix}"


@dataclass(frozen=True)
class MailConfig:
    enabled: bool = False
    address: str = ""
    host: str = ""
    port: int = 993
    password: str = field(default="", repr=False)
    code: str = field(default="", repr=False)
    senders: tuple[str, ...] = ()
    reply: bool = False
    smtp_host: str = ""
    smtp_port: int = 465
    allow_model: bool = False
    serial: str = ""
    attachments: bool = False
    attachment_mb: int = DEFAULT_ATTACHMENT_MB
    attachment_count: int = DEFAULT_ATTACHMENT_COUNT
    epoch: str = field(default="", repr=False)

    @property
    def attachment_limit(self) -> int:
        return self.attachment_mb * MIB

    @property
    def message_limit(self) -> int:
        # A MIME message also contains base64 line breaks, body text and headers.
        # Keep the old download budget when attachments are turned off.
        return max(12 * MIB, self.attachment_limit * 3 // 2) if self.attachments else 12 * MIB

    def public(self) -> dict:
        data = asdict(self)
        data.pop("epoch")
        data["has_password"] = bool(data.pop("password"))
        data["has_code"] = bool(data.pop("code"))
        return data

    def edit(self, data: dict, mode: str, *, test=False) -> "MailConfig":
        def string(key):
            value = data.get(key, "")
            if not isinstance(value, str) or any(ord(c) < 32 or 0xD800 <= ord(c) <= 0xDFFF for c in value):
                raise ValueError("邮件设置中有无效字符。")
            return value.strip()

        def switch(key):
            value = data.get(key, False)
            if type(value) is not bool:
                raise ValueError("邮件开关无效。")
            return value

        def port(key, default):
            value = data.get(key, default)
            if type(value) is not int or not 1 <= value <= 65535:
                raise ValueError("端口应为 1 至 65535 的整数。")
            return value

        enabled, reply = switch("enabled"), switch("reply")
        account = address(string("address")) if string("address") else ""
        host = string("host").lower() or _server(account, "imap")
        smtp = string("smtp_host").lower() or _server(account, "smtp")
        for value in (host, smtp):
            if value:
                _host(value)
        imap_port, smtp_port = port("port", 993), port("smtp_port", 465)
        supplied = string("password")
        same = (account, host, imap_port, smtp, smtp_port) == (
            self.address, self.host, self.port, self.smtp_host, self.smtp_port
        )
        if not same and self.password and not supplied and account:
            raise ValueError("更换账号、服务器或端口时请重新输入授权码。")
        password = supplied or (self.password if same else "")
        if len(password) > 512 or not password.isascii():
            raise ValueError("请检查邮箱授权码。")
        if (enabled or test) and not (account and password):
            raise ValueError("请填写收件邮箱和邮箱授权码。")
        raw = data.get("senders", [])
        if not isinstance(raw, list) or len(raw) > 100:
            raise ValueError("发件人白名单最多 100 项。")
        senders = tuple(dict.fromkeys(address(v) for v in raw))
        if enabled and not test and not senders:
            raise ValueError("启用收信前至少添加一个白名单邮箱。")
        code = string("code") or (self.code if account == self.address else "")
        if code == "-":
            code = ""
        if code and not re.fullmatch(r"[A-Za-z0-9_-]{8,64}", code):
            raise ValueError("任务口令须为 8 至 64 位字母、数字、下划线或连接符。")
        model, attachments, serial = switch("allow_model"), switch("attachments"), string("serial")
        attachment_mb = data.get("attachment_mb", self.attachment_mb)
        attachment_count = data.get("attachment_count", self.attachment_count)
        if type(attachment_mb) is not int or not 1 <= attachment_mb <= MAX_ATTACHMENT_MB:
            raise ValueError(f"每封附件总大小应为 1 至 {MAX_ATTACHMENT_MB} MiB 的整数。")
        if type(attachment_count) is not int or not 1 <= attachment_count <= MAX_ATTACHMENT_COUNT:
            raise ValueError(f"每封附件数量应为 1 至 {MAX_ATTACHMENT_COUNT} 的整数。")
        if model and mode != "live":
            raise ValueError("请在模型模式中启用自由文字邮件任务。")
        if code and code == password:
            raise ValueError("请使用与邮箱授权码不同的任务口令。")
        if serial:
            validate_target("android", serial)
        cfg = MailConfig(
            enabled=enabled, address=account, host=host, port=imap_port, password=password,
            senders=senders, reply=reply, smtp_host=smtp, smtp_port=smtp_port, code=code,
            allow_model=model, serial=serial if model else "", attachments=attachments and model,
            attachment_mb=attachment_mb, attachment_count=attachment_count,
        )
        # Re-enabling or changing the account starts a new subscription, never import old mail.
        epoch = self.epoch if (same and enabled and self.enabled) else uuid4().hex
        return replace(cfg, epoch=epoch)

    def save(self, directory: Path):
        save_config(directory / "mail.dpapi", asdict(self), "mail v1 " + directory.name)

    @classmethod
    def load(cls, directory: Path):
        path = directory / "mail.dpapi"
        if not path.exists():
            return cls()
        values = load_config(path, "mail v1 " + directory.name)
        cfg = cls().edit(values, directory.name)
        return replace(cfg, epoch=values["epoch"])
