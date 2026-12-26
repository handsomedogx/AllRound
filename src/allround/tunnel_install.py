"""Install the user-scoped Cloudflare connector on explicit local request."""

import asyncio
import os
import subprocess
from contextlib import suppress
from pathlib import Path

from .cloudflared import find_cloudflared

_INSTALL_TIMEOUT = 300


def _winget() -> str | None:
    # Use the Windows App Installer execution alias, never a command from PATH or the project.
    local = os.environ.get("LOCALAPPDATA")
    if not local:
        return None
    alias = Path(local) / "Microsoft" / "WindowsApps" / "winget.exe"
    return str(alias) if alias.is_absolute() and alias.is_file() else None


class TunnelInstaller:
    def __init__(self):
        self._task: asyncio.Task | None = None
        self.error = ""

    @property
    def available(self) -> bool:
        return _winget() is not None

    @property
    def running(self) -> bool:
        return self._task is not None and not self._task.done()

    def start(self) -> None:
        if self.running:
            raise ValueError("正在安装 cloudflared，请稍候。")
        if find_cloudflared():
            raise ValueError("已找到 cloudflared，无需重复安装。")
        exe = _winget()
        if not exe:
            raise ValueError("未找到 WinGet，请安装 Windows 应用安装程序或手动安装 cloudflared。")
        self.error = ""
        self._task = asyncio.create_task(self._install(exe))

    async def _install(self, exe: str) -> None:
        try:
            proc = await asyncio.create_subprocess_exec(
                exe, "install", "--id", "Cloudflare.cloudflared", "--exact", "--source", "winget",
                "--scope", "user", "--silent", "--disable-interactivity",
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            try:
                async with asyncio.timeout(_INSTALL_TIMEOUT):
                    await proc.wait()
            finally:
                if proc.returncode is None:
                    with suppress(ProcessLookupError):
                        proc.kill()
                    await proc.wait()
        except TimeoutError:
            self.error = "WinGet 安装超时，请检查网络后重试。"
        except (OSError, NotImplementedError):
            self.error = "无法运行 WinGet，请检查应用安装程序和运行权限。"
        else:
            # A successful exit does not guarantee discovery from the running workstation.
            if not find_cloudflared():
                self.error = "未检测到 cloudflared，请检查网络或在终端手动安装后重试。"

    async def close(self) -> None:
        task = self._task
        if task and not task.done():
            if not task.cancelling():
                task.cancel()
            with suppress(asyncio.CancelledError):
                await asyncio.shield(task)
