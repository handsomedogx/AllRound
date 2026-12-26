"""Manage one cloudflared process for a Quick Tunnel or a remotely managed tunnel."""

import asyncio
import os
import re
import secrets
import subprocess
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from urllib.request import getproxies

import httpx

from .config import ROOT

_START_TIMEOUT = 55
_STOP_TIMEOUT = 2
_URL = re.compile(
    rb"(?<!\S)https://(?!api\.)[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.trycloudflare\.com(?=/?(?:\s|$))"
)
# In particular, don't inherit TUNNEL_* settings, proxy overrides or API credentials.
_ENV = {
    "SYSTEMROOT", "WINDIR", "TEMP", "TMP", "HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA",
    "PROGRAMFILES", "PROGRAMFILES(X86)", "PROGRAMDATA", "LANG", "TZ",
}


def find_cloudflared() -> str | None:
    """Check the portable install, absolute PATH entries and default Windows installs."""
    name = "cloudflared.exe" if os.name == "nt" else "cloudflared"
    candidates = [ROOT / "data" / "tools" / "cloudflared.exe"]
    candidates.extend(Path(folder.strip('"')) / name for folder in os.get_exec_path())
    for key in ("ProgramFiles", "ProgramFiles(x86)"):
        if folder := os.environ.get(key):
            candidates.append(Path(folder) / "cloudflared" / "cloudflared.exe")
    if local := os.environ.get("LOCALAPPDATA"):
        winget = Path(local) / "Microsoft" / "WinGet"
        candidates.append(winget / "Links" / "cloudflared.exe")
        # WinGet portable installs may update PATH without creating a link. An
        # already-running workstation won't inherit that change until restarted.
        candidates.append(
            winget / "Packages" / "Cloudflare.cloudflared_Microsoft.Winget.Source_8wekyb3d8bbwe"
            / "cloudflared.exe"
        )
    return next((str(path) for path in candidates if path.is_absolute() and path.is_file()), None)


class _ProvisionFailed(RuntimeError):
    pass


@asynccontextmanager
async def _quick_service():
    """Retry issuance through the system HTTPS proxy when the CLI's direct POST failed.

    The CLI has a custom transport for this one request. Pass its response once
    over loopback, without writing tunnel credentials to disk, arguments or logs.
    Actual tunnel traffic still goes through cloudflared.
    """
    path = "/" + secrets.token_urlsafe(24)
    try:
        async with httpx.AsyncClient(timeout=15) as client:
            result = await client.post(
                "https://api.trycloudflare.com/tunnel",
                content=b"", headers={"Content-Type": "application/json"},
            )
            result.raise_for_status()
            if not 0 < len(result.content) <= 1024 * 1024:
                raise _ProvisionFailed
    except (httpx.HTTPError, ImportError, ValueError, OSError):
        raise _ProvisionFailed from None
    used = False

    async def handoff(reader, writer):
        nonlocal used
        try:
            headers = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 3)
            if used or not headers.startswith(f"POST {path}/tunnel HTTP/1.1\r\n".encode()):
                return
            used = True
            relay.close()
            body = result.content
            writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nConnection: close\r\n"
                         + f"Content-Length: {len(body)}\r\n\r\n".encode() + body)
            await writer.drain()
        except (OSError, asyncio.IncompleteReadError, asyncio.LimitOverrunError):
            pass
        finally:
            writer.close()

    async with await asyncio.start_server(handoff, "127.0.0.1", 0) as relay:
        try:
            yield f"http://127.0.0.1:{relay.sockets[0].getsockname()[1]}{path}"
        finally:
            used = True


async def _read_output(
    stream: asyncio.StreamReader, ready: asyncio.Future[str | None], fixed_url: str = "",
) -> None:
    # The URL is printed before cloudflared has connected to the edge. Never forward
    # raw logs to either the workstation log or the browser.
    url = fixed_url
    try:
        while not ready.done() and (line := await stream.readline()):
            if not fixed_url:
                if b"failed to request quick Tunnel" in line:
                    ready.set_exception(_ProvisionFailed())
                    break
                if match := _URL.search(line):
                    url = match.group().decode("ascii")
            if url and b"Registered tunnel connection" in line:
                ready.set_result(url)
    except (OSError, ValueError):
        pass
    if not ready.done():
        ready.set_result(None)
    # Keep draining without accumulating output, even on startup failure.
    with suppress(OSError):
        while await stream.read(65536):
            pass


def _executable(port: int) -> str:
    if type(port) is not int or not 1 <= port <= 65535:
        raise RuntimeError("远程访问端口无效。")
    exe = find_cloudflared()
    if not exe:
        raise RuntimeError("未找到 cloudflared，请先安装或放入 data/tools/cloudflared.exe。")
    return exe


class _TunnelProcess:
    def __init__(self):
        self._process: asyncio.subprocess.Process | None = None
        self._reader: asyncio.Task | None = None
        self._lock = asyncio.Lock()

    async def _connect(self, exe: str, *args: str, fixed_url: str = "", token: str = "") -> str:
        async with self._lock:
            if self._process:
                raise RuntimeError("远程访问已启动。")
            env = {key: value for key, value in os.environ.items() if key.upper() in _ENV}
            if token:
                env["TUNNEL_TOKEN"] = token
            try:
                # An explicitly empty config disables discovery of existing config.yml ingress rules.
                proc = await asyncio.create_subprocess_exec(
                    exe, "tunnel", "--config=", "--no-autoupdate", "--metrics", "127.0.0.1:0", *args,
                    env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
            except (OSError, NotImplementedError):
                raise RuntimeError("无法启动 cloudflared，请检查安装和运行权限。") from None
            self._process = proc
            ready = asyncio.get_running_loop().create_future()
            self._reader = asyncio.create_task(_read_output(proc.stdout, ready, fixed_url))

        try:
            async with asyncio.timeout(_START_TIMEOUT):
                url = await ready
            if not url or proc.returncode is not None:
                if fixed_url:
                    raise RuntimeError("固定域名隧道连接失败，请检查隧道令牌和网络。")
                raise RuntimeError("Cloudflare 隧道连接失败，请检查网络和 cloudflared 版本。")
            return url
        except TimeoutError:
            await self.close()
            raise RuntimeError("连接 Cloudflare 超时，请检查网络是否允许出站连接 7844 端口。") from None
        except (asyncio.CancelledError, RuntimeError):
            await self.close()
            raise

    async def wait(self) -> None:
        if self._process:
            await self._process.wait()

    async def close(self) -> None:
        async with self._lock:
            proc = self._process
            if not proc:
                return
            if proc.returncode is None:
                with suppress(ProcessLookupError):
                    proc.terminate()
            try:
                await asyncio.wait_for(proc.wait(), _STOP_TIMEOUT)
            except TimeoutError:
                with suppress(ProcessLookupError):
                    proc.kill()
                await proc.wait()
            if self._reader:
                await self._reader
            self._reader = self._process = None


class QuickTunnel(_TunnelProcess):
    async def start(self, port: int) -> str:
        exe = _executable(port)
        origin = f"http://127.0.0.1:{port}"
        try:
            try:
                return await self._connect(exe, "--url", origin)
            except _ProvisionFailed:
                if not getproxies().get("https"):
                    raise
                async with _quick_service() as issuer:
                    # Networks requiring a web proxy may also drop QUIC datagrams.
                    return await self._connect(
                        exe, "--url", origin, "--quick-service", issuer, "--protocol", "http2",
                    )
        except _ProvisionFailed:
            raise RuntimeError("无法申请临时网址，请检查到 api.trycloudflare.com 的 HTTPS 连接。") from None


class NamedTunnel(_TunnelProcess):
    """The Cloudflare dashboard owns the public hostname and its origin mapping."""

    def __init__(self, hostname: str, token: str):
        super().__init__()
        self._hostname = hostname
        self._token = token

    async def start(self, port: int) -> str:
        exe = _executable(port)
        if not re.fullmatch(r"[a-zA-Z0-9.-]+", self._hostname):
            raise RuntimeError("请检查隧道域名。")
        if not self._token or not self._token.isascii() or not self._token.isprintable() or " " in self._token:
            raise RuntimeError("请检查隧道令牌。")
        # The token is passed only in the child's environment. The dashboard
        # routes traffic to the listener, so no --url or Quick Tunnel fallback.
        return await self._connect(
            exe, "--protocol", "http2", "run", fixed_url=f"https://{self._hostname}", token=self._token,
        )
