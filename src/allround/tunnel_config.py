"""Encrypted personal tunnel preferences. Never persist an authenticated browser session."""

import re
import secrets
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path

from .secure_store import load_config, save_config

NAMED_PORT = 18791
_PURPOSE = "tunnel v1"
_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")


def new_code() -> str:
    return "-".join("".join(secrets.choice(_ALPHABET) for _ in range(4)) for _ in range(4))


def _hostname(value: str) -> str:
    message = "请输入公开域名，例如 pc.example.com，不要包含端口、路径或通配符。"
    if not isinstance(value, str) or not value.isprintable() or len(value) > 512:
        raise ValueError(message)
    value = value.strip().lower().removeprefix("https://").removesuffix("/")
    try:
        name = value.encode("idna").decode("ascii")
    except UnicodeError:
        raise ValueError(message) from None
    labels = name.split(".")
    if (
        len(name) > 253 or len(labels) < 2 or not any(c.isalpha() for c in labels[-1])
        or not all(_LABEL.fullmatch(label) for label in labels)
        or labels[-1] in {"localhost", "local", "internal", "lan"}
        or name == "trycloudflare.com" or name.endswith(".trycloudflare.com")
    ):
        raise ValueError(message)
    return name


@dataclass(frozen=True)
class TunnelProfile:
    kind: str = "quick"
    hostname: str = ""
    token: str = field(default="", repr=False)
    code: str = field(default="", repr=False)
    auto_start: bool = False
    resume: bool = False

    def __post_init__(self):
        if self.kind not in ("quick", "named") or type(self.auto_start) is not bool or type(self.resume) is not bool:
            raise ValueError("请检查隧道类型和启动选项。")
        if self.kind == "quick" and (self.auto_start or self.resume):
            raise ValueError("临时隧道不支持自动恢复。")
        if self.resume and not self.auto_start:
            raise ValueError("自动恢复设置无效。")
        if self.kind == "quick" and not (self.hostname or self.token or self.code):
            return
        if _hostname(self.hostname) != self.hostname:
            raise ValueError("固定域名无效。")
        if not isinstance(self.token, str) or not re.fullmatch(r"[a-zA-Z0-9+/=_-]{40,8192}", self.token):
            raise ValueError("请粘贴完整的 Tunnel Token，只需令牌本身。")
        if not isinstance(self.code, str) or not re.fullmatch(rf"(?:[{_ALPHABET}]{{4}}-){{3}}[{_ALPHABET}]{{4}}", self.code):
            raise ValueError("保存的访问码无效，请重新配置。")

    def edit(self, data: dict) -> "TunnelProfile":
        kind = data.get("kind")
        if kind == "quick":
            return replace(self, kind="quick", auto_start=False, resume=False)
        if kind != "named":
            raise ValueError("请选择临时网址或固定域名。")
        hostname = _hostname(data.get("hostname"))
        token = data.get("token", "")
        if not isinstance(token, str):
            raise ValueError("请检查 Tunnel Token。")
        token = token.strip()
        if hostname == self.hostname and not token:
            token = self.token
        if not token:
            raise ValueError("首次设置或更换域名时需填写 Tunnel Token。")
        same = hostname == self.hostname and token == self.token
        return TunnelProfile(
            kind, hostname, token, self.code if same else new_code(), auto_start=data.get("auto_start", False),
        )

    def public(self) -> dict:
        return {
            "kind": self.kind, "hostname": self.hostname, "has_token": bool(self.token),
            "auto_start": self.auto_start, "resume": self.resume,
        }

    def save(self, root: Path):
        save_config(root / "tunnel.dpapi", asdict(self), _PURPOSE)

    @classmethod
    def load(cls, root: Path) -> "TunnelProfile":
        try:
            raw = load_config(root / "tunnel.dpapi", _PURPOSE)
        except FileNotFoundError:
            return cls()
        try:
            return cls(**raw)
        except (TypeError, ValueError):
            raise ValueError("无法读取远程访问配置。") from None
