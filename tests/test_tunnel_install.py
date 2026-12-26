"""Offline tests for installing cloudflared from the local settings panel."""

import asyncio
import subprocess
from unittest.mock import AsyncMock, Mock

import pytest

from allround import tunnel_install


class FakeProcess:
    def __init__(self):
        self.returncode = None
        self.exited = asyncio.Event()
        self.waiting = asyncio.Event()
        self.killed = False

    async def wait(self):
        self.waiting.set()
        await self.exited.wait()
        return self.returncode

    def finish(self, code=0):
        self.returncode = code
        self.exited.set()

    def kill(self):
        self.killed = True
        self.finish(1)


@pytest.fixture
def setup(tmp_path, monkeypatch):
    local = tmp_path / "User AppData"
    alias = local / "Microsoft" / "WindowsApps" / "winget.exe"
    alias.parent.mkdir(parents=True)
    alias.touch()
    monkeypatch.setenv("LOCALAPPDATA", str(local))
    monkeypatch.setenv("PATH", str(tmp_path))
    (tmp_path / "winget.exe").touch()
    launch = AsyncMock()
    find = Mock(return_value=None)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", launch)
    monkeypatch.setattr(tunnel_install, "find_cloudflared", find)
    return alias, launch, find


def test_install_is_explicit_and_only_uses_windows_alias(setup, monkeypatch):
    alias, launch, find = setup
    installer = tunnel_install.TunnelInstaller()
    assert installer.available and not installer.running and not installer.error
    find.return_value = "cloudflared.exe"
    with pytest.raises(ValueError, match="重复"):
        installer.start()
    find.return_value = None
    alias.unlink()
    assert not installer.available
    with pytest.raises(ValueError, match="WinGet"):
        installer.start()
    monkeypatch.delenv("LOCALAPPDATA")
    assert not installer.available
    launch.assert_not_called()


async def wait_finished(installer):
    async with asyncio.timeout(2):
        while installer.running:
            await asyncio.sleep(0.001)


def test_fixed_package_hidden_user_install_and_retry(setup):
    alias, launch, find = setup

    async def check():
        installer = tunnel_install.TunnelInstaller()
        proc = launch.return_value = FakeProcess()
        installer.start()
        assert installer.running
        with pytest.raises(ValueError, match="正在安装"):
            installer.start()
        await asyncio.wait_for(proc.waiting.wait(), 1)
        cmd, opts = launch.call_args
        assert cmd == (
            str(alias), "install", "--id", "Cloudflare.cloudflared", "--exact", "--source", "winget",
            "--scope", "user", "--silent", "--disable-interactivity",
        )
        assert not opts.get("shell")
        assert opts["stdin"] == opts["stdout"] == opts["stderr"] == subprocess.DEVNULL
        assert opts["creationflags"] == getattr(subprocess, "CREATE_NO_WINDOW", 0)
        proc.finish()
        await wait_finished(installer)
        assert "未检测到" in installer.error
        proc = launch.return_value = FakeProcess()
        installer.start()
        assert not installer.error
        find.return_value = "cloudflared.exe"
        proc.finish(1)  # Installer reports "already installed", but discovery succeeds.
        await wait_finished(installer)
        assert not installer.error and not proc.killed
        await installer.close()
        assert launch.await_count == 2

    asyncio.run(check())


def test_sanitized_launch_failure_timeout_and_shutdown(setup, monkeypatch):
    _, launch, _ = setup
    monkeypatch.setattr(tunnel_install, "_INSTALL_TIMEOUT", 0.05)

    async def check():
        installer = tunnel_install.TunnelInstaller()
        launch.side_effect = PermissionError("private-path")
        installer.start()
        await wait_finished(installer)
        assert "运行" in installer.error and "private-path" not in installer.error
        launch.side_effect = None
        proc = launch.return_value = FakeProcess()
        installer.start()
        await wait_finished(installer)
        assert proc.killed and "超时" in installer.error
        proc = launch.return_value = FakeProcess()
        installer.start()
        await asyncio.wait_for(proc.waiting.wait(), 1)
        await asyncio.gather(installer.close(), installer.close())
        assert proc.killed and not installer.running and not installer.error

    asyncio.run(check())
