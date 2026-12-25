"""Opt-in model configuration. Local mode never reads provider credentials."""

import os
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

from dotenv import dotenv_values

ROOT = Path(__file__).resolve().parents[2]
HOST = "127.0.0.1"
PORT = 18790
BASE_URL = f"http://{HOST}:{PORT}"


@dataclass(frozen=True)
class Settings:
    live: bool = False
    data_root: Path = ROOT / "data"
    base_url: str = ""
    model: str = ""
    token: str = field(default="", repr=False)
    record_reasoning: bool = True
    timeout_s: float = 300

    @property
    def mode(self) -> str:
        return "live" if self.live else "local"

    @property
    def data_dir(self) -> Path:
        return self.data_root / self.mode

    @classmethod
    def load(cls, live: bool, root: Path = ROOT) -> "Settings":
        if not live:
            return cls(data_root=root / "data")

        fields = dotenv_values(root / ".env", encoding="utf-8-sig", interpolate=False)

        def value(key: str) -> str:
            return (os.environ.get(key, fields.get(key)) or "").strip()

        url = value("SKYDIVE_API_BASE_URL").rstrip("/")
        model, token = value("SKYDIVE_MODEL"), value("SKYDIVE_API_TOKEN")
        if not url or not model:
            raise ValueError("请运行 configure.bat 填写模型地址和模型名称，再启动模型模式。")
        try:
            target = urlsplit(url)
            _ = target.port
        except ValueError:
            raise ValueError("模型地址格式不正确，请检查 .env。") from None
        if (
            target.scheme not in {"http", "https"}
            or not target.hostname
            or target.username is not None
            or target.query
            or target.fragment
            or any(ch.isspace() for ch in url)
            or url.endswith("/chat/completions")
        ):
            raise ValueError(
                "请填写 HTTP(S) 基础地址，例如 https://example.com/v1，不要带密钥或接口名。"
            )
        if not token and target.hostname not in {"localhost", "127.0.0.1", "::1"}:
            raise ValueError("远程模型需要在 .env 填写 SKYDIVE_API_TOKEN。")
        capture = value("ALLROUND_RECORD_REASONING").lower() in {"", "true", "1", "yes", "on"}
        return cls(
            live=True,
            data_root=root / "data",
            base_url=url,
            model=model,
            token=token,
            record_reasoning=capture,
        )
