"""Model settings shared by both editors. Local tasks never receive provider credentials."""

from dataclasses import asdict, dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

from .secure_store import load_config, save_config

ROOT = Path(__file__).resolve().parents[2]
HOST = "127.0.0.1"
PORT = 18790
BASE_URL = f"http://{HOST}:{PORT}"


class ModelNotConfigured(ValueError):
    pass


@dataclass(frozen=True)
class ModelConfig:
    base_url: str = ""
    model: str = ""
    token: str = field(default="", repr=False)
    record_reasoning: bool = True

    def public(self, mode: str) -> dict:
        return {
            "mode": mode, "base_url": self.base_url, "model": self.model,
            "record_reasoning": self.record_reasoning, "has_token": bool(self.token),
            "configured": bool(self.base_url and self.model),
        }

    def edit(self, data: dict) -> "ModelConfig":
        def value(key: str, limit: int) -> str:
            text = data.get(key, "")
            if not isinstance(text, str) or not text.isprintable() or len(text) > limit:
                raise ValueError("模型配置中有无效字符或内容过长。")
            return text.strip()

        url = value("base_url", 2048).rstrip("/")
        model = value("model", 256)
        token = value("token", 8192)
        clear = data.get("clear_token", False)
        capture = data.get("record_reasoning", self.record_reasoning)
        if type(capture) is not bool or type(clear) is not bool or (clear and token):
            raise ValueError("请检查模型设置开关和密钥。")
        if not url or not model:
            raise ValueError("请填写模型基础地址和模型名称。")
        try:
            target = urlsplit(url)
            port = target.port
        except ValueError:
            raise ValueError("模型基础地址或端口格式不正确。") from None
        if (
            target.scheme not in {"http", "https"}
            or not target.hostname
            or not url.isascii()
            or port == 0
            or target.username is not None
            or any(ch in url for ch in "?#\\")
            or any(ch.isspace() for ch in url)
            or target.path.lower().endswith("/chat/completions")
        ):
            raise ValueError(
                "请填写 HTTP(S) 基础地址，例如 https://example.com/v1，不要带密钥或接口名。"
            )
        if not token and not clear and url == self.base_url:
            token = self.token
        if not token and target.hostname not in {"localhost", "127.0.0.1", "::1"}:
            if self.token and url != self.base_url:
                raise ValueError("更换模型地址时请重新输入 API 密钥。")
            raise ValueError("远程模型需要填写 API 密钥。")
        exposed = token in (url, model) or (len(token) >= 8 and (token in url or token in model))
        if token and (not token.isascii() or " " in token or exposed):
            raise ValueError("请检查 API 密钥，请勿将密钥填入地址或模型名称。")
        return ModelConfig(url, model, token, capture)

    def save(self, data_root: Path) -> None:
        save_config(data_root / "model.dpapi", asdict(self), "model v1")

    @classmethod
    def load(cls, data_root: Path) -> "ModelConfig":
        try:
            values = load_config(data_root / "model.dpapi", "model v1")
        except FileNotFoundError:
            return cls()
        return cls().edit(values)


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
        data_root = root / "data"
        if not live:
            return cls(data_root=data_root)
        profile = ModelConfig.load(data_root)
        if not profile.model:
            raise ModelNotConfigured("请运行 configure.bat 在图形界面保存模型配置后再启动模型模式。")
        return cls(live=True, data_root=data_root, **asdict(profile))
