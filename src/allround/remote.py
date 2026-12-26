"""An opt-in, separately bound entry point for the task console."""

import asyncio
import re
import secrets
import socket
import time
from collections import deque
from contextlib import nullcontext, suppress
from dataclasses import replace
from pathlib import Path

import segno
import uvicorn
from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse, Response

from .cloudflared import NamedTunnel, QuickTunnel, find_cloudflared
from .config import HOST
from .tunnel_config import NAMED_PORT, TunnelProfile, new_code
from .tunnel_install import TunnelInstaller

WEB = Path(__file__).with_name("dashboard")
COOKIE = "__Host-AllRound"
SESSION_SECONDS = 8 * 3600
_RECONNECT_DELAY = 15
_READ = re.compile(
    r"/(?:app\.js|api/(?:status|phones|(?:tasks|conversations)(?:/[a-f0-9]{32})?"
    r"|tasks/[a-f0-9]{32}/events/[1-9][0-9]{0,18}/screenshot))?"
)
_WRITE = re.compile(r"/api/(?:logout|tasks(?:/[a-f0-9]{32}/(?:cancel|retry))?)")


def _denied() -> JSONResponse:
    return JSONResponse({"error": "此操作仅限本机控制台。"}, 403)


class RemoteGate:
    """One gate per listener. Never determine the listener from a request header."""

    def __init__(self, app):
        self.app = app
        self.url = ""
        self.qr = ""
        self.code = ""
        self._tokens: dict[str, float] = {}
        self._failures: deque[float] = deque()

    async def __call__(self, scope, receive, send):
        scope["allround.remote"] = self
        await self.app(scope, receive, send)

    def activate(self, url: str, code: str = ""):
        self.qr = segno.make_qr(url, error="m").png_data_uri(scale=5)
        self.rotate(code)
        self.url = url

    def rotate(self, code: str = ""):
        self._tokens.clear()
        self._failures.clear()
        self.code = code or new_code()

    def disable(self):
        self.url = self.code = self.qr = ""
        self._tokens.clear()

    def _expire(self, now: float):
        self._tokens = {token: end for token, end in self._tokens.items() if end > now}
        while self._failures and self._failures[0] <= now - 60:
            self._failures.popleft()

    def check(self, request: Request) -> Response | None:
        headers = request.headers
        path = request.scope["path"]
        read = request.method in ("GET", "HEAD")
        if (
            not self.url
            or "https://" + headers.get("host", "") != self.url
            or headers.get("x-forwarded-proto") != "https"
            or headers.get("origin", self.url if read else "") != self.url
            or (headers.get("sec-fetch-site", "none") not in ("none", "same-origin")
                and not (read and path == "/" and headers.get("sec-fetch-mode") == "navigate"))
        ):
            return _denied()
        if read and path == "/login.js":
            return FileResponse(WEB / "login.js")
        if (read and path == "/style.css") or (request.method == "POST" and path == "/api/login"):
            return None
        self._expire(time.monotonic())
        if request.cookies.get(COOKIE) not in self._tokens:
            if read and path == "/":
                return FileResponse(WEB / "login.html")
            return JSONResponse({"error": "请先输入访问码登录。"}, 401)
        if (read and _READ.fullmatch(path)) or (request.method == "POST" and _WRITE.fullmatch(path)):
            return None
        return _denied()

    def authenticate(self, request: Request) -> JSONResponse:
        if request.scope["path"] == "/api/logout":
            self._tokens.pop(request.cookies.get(COOKIE), None)
            response = JSONResponse({"ok": True})
            response.delete_cookie(COOKIE, secure=True, httponly=True, samesite="strict")
            return response

        now = time.monotonic()
        self._expire(now)
        # Global for this personal tunnel, independent of spoofable forwarding headers.
        if len(self._failures) >= 8:
            wait = max(1, int(self._failures[0] + 61 - now))
            return JSONResponse({"error": f"尝试次数过多，请 {wait} 秒后再试。"}, 429,
                                headers={"Retry-After": str(wait)})
        code = request.state.payload.get("code")
        candidate = code.strip().upper().replace("-", "").replace(" ", "") if isinstance(code, str) else ""
        if not self.code or not candidate.isascii() or not secrets.compare_digest(candidate, self.code.replace("-", "")):
            self._failures.append(now)
            return JSONResponse({"error": "访问码不正确，请核对后重试。"}, 401)
        self._tokens.pop(request.cookies.get(COOKIE), None)
        if len(self._tokens) >= 8:
            del self._tokens[next(iter(self._tokens))]
        token = secrets.token_urlsafe(32)
        self._tokens[token] = now + SESSION_SECONDS
        response = JSONResponse({"ok": True})
        response.set_cookie(COOKIE, token, max_age=SESSION_SECONDS,
                            secure=True, httponly=True, samesite="strict")
        return response


class _Listener(uvicorn.Server):
    def capture_signals(self):
        # The main server owns process signals and runs the application's lifespan.
        return nullcontext()


class RemoteAccess:
    """One connector and its isolated, authenticated origin per workstation."""

    def __init__(self, app, root: Path):
        self._app = app
        self._root = root
        self.installer = TunnelInstaller()
        self._runner: asyncio.Task | None = None
        self._gate: RemoteGate | None = None
        self._error = ""
        self._stopping = False
        try:
            self._profile = TunnelProfile.load(root)
            self._invalid = False
        except (OSError, ValueError):
            self._profile = TunnelProfile()
            self._invalid = True
            self._error = "无法读取已保存的隧道配置，请使用原 Windows 账号，或清除后重新设置。"

    def _save(self, profile: TunnelProfile):
        try:
            profile.save(self._root)
        except OSError:
            raise ValueError("无法加密保存隧道配置，请检查当前 Windows 账号和数据目录。") from None
        self._profile = profile
        self._invalid = False
        self._error = ""

    def configure(self, data: dict):
        if self.running or self._stopping:
            raise ValueError("请先关闭远程访问再修改配置。")
        if data.get("action") == "clear":
            self._save(TunnelProfile())
        else:
            self._save(self._profile.edit(data))

    def restore(self):
        if self._profile.resume:
            try:
                self.start()
            except ValueError as exc:
                self._error = str(exc)

    @property
    def running(self) -> bool:
        return self._runner is not None and not self._runner.done()

    def status(self, action: str = "") -> dict:
        gate = self._gate
        active = bool(gate and gate.url)
        if action in ("rotate", "reveal"):
            if not active:
                raise ValueError("远程访问尚未开启。")
            if action == "rotate":
                code = new_code()
                if self._profile.kind == "named":
                    self._save(replace(self._profile, code=code))
                gate.rotate(code)
        state = "online" if active else "starting" if self.running else "off"
        available = self.running or bool(find_cloudflared())
        result = {
            **self._profile.public(),
            "origin_url": f"http://{HOST}:{NAMED_PORT}",
            "invalid": self._invalid,
            "state": "stopping" if self._stopping else state,
            "available": available,
            "can_install": self.installer.available,
            "installing": self.installer.running,
            "error": self._error if available else self.installer.error or self._error,
        }
        if active:
            result.update(url=gate.url, qr=gate.qr)
            if action in ("rotate", "reveal"):
                result["code"] = gate.code
        return result

    def start(self, expected_kind: str | None = None):
        if self.running or self._stopping:
            raise ValueError("远程访问已在运行或正在切换。")
        if expected_kind is not None and expected_kind != self._profile.kind:
            raise ValueError("隧道设置已变更，请重新打开设置确认。")
        if self._invalid:
            raise ValueError("请先重新保存或清除无效的隧道配置。")
        if self.installer.running:
            raise ValueError("正在安装 cloudflared，请稍候。")
        if not find_cloudflared():
            raise ValueError("未找到 cloudflared，请先安装再开启。")
        self._error = ""
        self._runner = asyncio.create_task(self._run())

    async def _run(self):
        delay = _RECONNECT_DELAY
        while True:
            await self._session()
            if not self._profile.resume or self._stopping:
                return
            self._error += f" 将在 {delay} 秒后重连。"
            await asyncio.sleep(delay)
            delay = min(300, delay * 2)
            self._error = ""

    async def _session(self):
        profile = self._profile
        named = profile.kind == "named"
        try:
            with socket.socket() as listener:
                try:
                    listener.bind((HOST, NAMED_PORT if named else 0))
                except OSError:
                    if named:
                        raise RuntimeError(f"无法绑定本机端口 {NAMED_PORT}，请检查端口占用。") from None
                    raise
                gate = self._gate = RemoteGate(self._app)
                tunnel = NamedTunnel(profile.hostname, profile.token) if named else QuickTunnel()
                server = _Listener(uvicorn.Config(
                    gate, host=HOST, port=0, access_log=False, log_config=None, ws="none",
                    proxy_headers=False, lifespan="off", timeout_keep_alive=3,
                    timeout_graceful_shutdown=2, limit_concurrency=32,
                ))
                serving = asyncio.create_task(server.serve(sockets=[listener]))
                try:
                    while not server.started and not serving.done():
                        await asyncio.sleep(0.01)
                    if serving.done():
                        raise RuntimeError("无法启动独立的远程访问端口。")
                    url = await tunnel.start(listener.getsockname()[1])
                    if named and url != "https://" + profile.hostname:
                        raise RuntimeError("隧道域名与本机配置不一致，请检查后重试。")
                    if profile.auto_start and not profile.resume:
                        self._save(replace(profile, resume=True))
                    gate.activate(url, profile.code if named else "")
                    async with asyncio.TaskGroup() as group:
                        exited = group.create_task(tunnel.wait())
                        await asyncio.wait((serving, exited), return_when=asyncio.FIRST_COMPLETED)
                        exited.cancel()
                    self._error = "Cloudflare 隧道已断开，请重新开启。"
                finally:
                    gate.disable()
                    server.should_exit = True
                    try:
                        await tunnel.close()
                    finally:
                        await serving
        except (RuntimeError, ValueError) as exc:
            self._error = str(exc)
        except OSError:
            self._error = "无法启动远程访问，请检查 cloudflared 和网络连接。"
        finally:
            self._gate = None

    async def stop(self, *, manual: bool = False):
        if self.running:
            if not self._stopping:
                self._stopping = True
                if self._gate:
                    self._gate.disable()
                self._runner.cancel()
            with suppress(asyncio.CancelledError):
                await asyncio.shield(self._runner)
            self._stopping = False
        if manual and self._profile.resume:
            try:
                self._save(replace(self._profile, resume=False))
            except ValueError:
                self._error = "已断开，但未能保存关闭状态。请检查数据目录权限，避免下次启动时自动连接。"
                raise ValueError(self._error) from None
        self._error = ""
