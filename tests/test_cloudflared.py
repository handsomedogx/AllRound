"""Simulate cloudflared over a real async pipe reader. No public tunnel is opened."""

import asyncio
import os
import subprocess
from unittest.mock import AsyncMock, Mock
from urllib.parse import urlsplit

import pytest

from allround import cloudflared

URL = "https://small-quick-tunnel.trycloudflare.com"
BANNER = f"2026-09-01T05:20:00Z INF |  {URL}/    |\r\n".encode()
CONNECTED = b"INF Registered tunnel connection connIndex=0 protocol=quic\r\n"


class FakeProcess:
    def __init__(self):
        self.stdout = asyncio.StreamReader()
        self.exited = asyncio.Event()
        self.returncode = None
        self.actions = []

    def finish(self):
        self.returncode = 1
        self.stdout.feed_eof()
        self.exited.set()

    def terminate(self):
        self.actions.append("terminate")
        self.finish()

    def kill(self):
        self.actions.append("kill")
        self.finish()

    async def wait(self):
        await self.exited.wait()
        return self.returncode


@pytest.fixture
def launch(monkeypatch):
    monkeypatch.setattr(cloudflared, "find_cloudflared", lambda: "test-cloudflared.exe")
    create = AsyncMock()
    monkeypatch.setattr(asyncio, "create_subprocess_exec", create)
    return create


def test_find_executable_without_implicit_working_directory(tmp_path, monkeypatch):
    monkeypatch.setattr(cloudflared, "ROOT", tmp_path)
    monkeypatch.chdir(tmp_path)
    for key in ("ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA"):
        monkeypatch.delenv(key, raising=False)
    name = "cloudflared.exe" if os.name == "nt" else "cloudflared"
    (tmp_path / name).touch()
    monkeypatch.setenv("PATH", ".")
    assert cloudflared.find_cloudflared() is None
    system = tmp_path / "Program Files" / "cloudflared" / "cloudflared.exe"
    system.parent.mkdir(parents=True)
    system.touch()
    monkeypatch.setenv("ProgramFiles", str(system.parent.parent))
    assert cloudflared.find_cloudflared() == str(system)
    path = tmp_path / "bin" / name
    path.parent.mkdir()
    path.touch()
    monkeypatch.setenv("PATH", str(path.parent))
    assert cloudflared.find_cloudflared() == str(path)
    local = tmp_path / "data" / "tools" / "cloudflared.exe"
    local.parent.mkdir(parents=True)
    local.touch()
    assert cloudflared.find_cloudflared() == str(local)


def test_quick_tunnel_fixed_origin_and_registration(launch, monkeypatch):
    monkeypatch.setenv("TUNNEL_URL", "http://unrelated.invalid")
    monkeypatch.setenv("TUNNEL_NAME", "unrelated")
    monkeypatch.setenv("TUNNEL_TOKEN", "wrong-token")
    monkeypatch.setenv("MY_API_CREDENTIAL", "secret")

    async def check():
        proc = launch.return_value = FakeProcess()
        tunnel = cloudflared.QuickTunnel()
        proc.stdout.feed_data(BANNER)
        startup = asyncio.create_task(tunnel.start(12345))
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert not startup.done()
        proc.stdout.feed_data(CONNECTED)
        assert await startup == URL
        cmd, opts = launch.call_args
        assert cmd[:2] == ("test-cloudflared.exe", "tunnel")
        assert "--config=" in cmd and "--no-autoupdate" in cmd
        assert cmd[cmd.index("--url") + 1] == "http://127.0.0.1:12345"
        assert cmd[cmd.index("--metrics") + 1] == "127.0.0.1:0"
        assert not opts.get("shell") and opts["stdin"] == subprocess.DEVNULL
        assert opts["stderr"] == subprocess.STDOUT and opts["stdout"] == subprocess.PIPE
        assert opts["creationflags"] == getattr(subprocess, "CREATE_NO_WINDOW", 0)
        assert not {"TUNNEL_URL", "TUNNEL_NAME", "TUNNEL_TOKEN", "MY_API_CREDENTIAL"}.intersection(opts["env"])
        with pytest.raises(RuntimeError, match="已启动"):
            await tunnel.start(12345)
        proc.stdout.feed_data(b"x" * 262144)
        watcher = asyncio.create_task(tunnel.wait())
        await asyncio.sleep(0)
        assert not watcher.done()
        await asyncio.gather(tunnel.close(), tunnel.close())
        await watcher
        assert proc.actions == ["terminate"] and proc.stdout.at_eof()

    asyncio.run(check())


def test_named_tunnel_uses_only_configured_token_and_hostname(launch, monkeypatch):
    monkeypatch.setenv("TUNNEL_TOKEN", "unrelated")
    monkeypatch.setenv("TUNNEL_TOKEN_FILE", "unrelated.txt")
    monkeypatch.setenv("TUNNEL_URL", "http://unrelated.invalid")

    async def check():
        proc = launch.return_value = FakeProcess()
        tunnel = cloudflared.NamedTunnel("remote.example.com", "private-token")
        startup = asyncio.create_task(tunnel.start(18791))
        # Ignore any URL in the connector logs. Wait for actual edge registration.
        proc.stdout.feed_data(BANNER)
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert not startup.done()
        proc.stdout.feed_data(b"INF Registered tunnel connection connIndex=0 protocol=http2\r\n")
        assert await startup == "https://remote.example.com"
        cmd, opts = launch.call_args
        assert cmd == (
            "test-cloudflared.exe", "tunnel", "--config=", "--no-autoupdate",
            "--metrics", "127.0.0.1:0", "--protocol", "http2", "run",
        )
        assert "private-token" not in repr(tunnel)
        assert opts["env"]["TUNNEL_TOKEN"] == "private-token"
        assert not {"TUNNEL_TOKEN_FILE", "TUNNEL_URL"}.intersection(opts["env"])
        assert os.environ["TUNNEL_TOKEN"] == "unrelated"
        await tunnel.close()
        assert proc.actions == ["terminate"] and proc.stdout.at_eof()

    asyncio.run(check())


def test_named_tunnel_no_fallback_or_credential_leak(launch, monkeypatch):
    monkeypatch.setattr(cloudflared, "getproxies", Mock(side_effect=AssertionError("unexpected retry")))

    async def check():
        for host, token in [
            ("https://example.com", "secret"), ("example.com", ""), ("example.com", "secret\n"),
            ("example.com", "cloudflared tunnel run --token secret"),
        ]:
            with pytest.raises(RuntimeError) as error:
                await cloudflared.NamedTunnel(host, token).start(18791)
            assert "secret" not in str(error.value)
        launch.assert_not_called()
        proc = launch.return_value = FakeProcess()
        proc.stdout.feed_data(b"failed to request quick Tunnel: test-secret\n")
        proc.finish()
        tunnel = cloudflared.NamedTunnel("remote.example.com", "test-secret")
        with pytest.raises(RuntimeError, match="令牌") as error:
            await tunnel.start(18791)
        assert "test-secret" not in str(error.value)
        launch.assert_awaited_once()

    asyncio.run(check())


def test_ignores_other_hosts_and_handles_unexpected_exit(launch):
    async def check():
        proc = launch.return_value = FakeProcess()
        tunnel = cloudflared.QuickTunnel()
        proc.stdout.feed_data(
            b"http://example.trycloudflare.com\nhttps://api.trycloudflare.com\n"
            b"https://x.trycloudflare.com.evil.example\nhttps://x.trycloudflare.com:4000\n"
            b"https://-invalid.trycloudflare.com\nhttps://x.trycloudflare.com/private\n"
            + CONNECTED + BANNER + CONNECTED
        )
        assert await tunnel.start(20000) == URL
        proc.finish()
        await tunnel.wait()
        await tunnel.close()
        assert not proc.actions

    asyncio.run(check())


def test_fails_without_exposing_subprocess_errors(launch, monkeypatch):
    async def check():
        tunnel = cloudflared.QuickTunnel()
        with pytest.raises(RuntimeError, match="端口"):
            await tunnel.start("456/api")
        launch.assert_not_called()
        proc = launch.return_value = FakeProcess()
        proc.stdout.feed_data(b"failed: secret\n")
        proc.finish()
        with pytest.raises(RuntimeError, match="连接失败") as error:
            await tunnel.start(20000)
        assert "secret" not in str(error.value)
        launch.side_effect = PermissionError("secret")
        with pytest.raises(RuntimeError, match="安装") as error:
            await tunnel.start(20000)
        assert "secret" not in str(error.value)
        monkeypatch.setattr(cloudflared, "find_cloudflared", lambda: None)
        with pytest.raises(RuntimeError, match="未找到"):
            await tunnel.start(20000)

    asyncio.run(check())


def test_start_timeout_and_cancellation_reap_the_child(launch, monkeypatch):
    monkeypatch.setattr(cloudflared, "_START_TIMEOUT", 0.05)
    monkeypatch.setattr(cloudflared, "_STOP_TIMEOUT", 0.01)

    async def check():
        tunnel = cloudflared.QuickTunnel()
        proc = launch.return_value = FakeProcess()
        proc.stdout.feed_data(BANNER)
        proc.terminate = lambda: proc.actions.append("terminate")
        with pytest.raises(RuntimeError, match="超时"):
            await tunnel.start(20000)
        assert proc.actions == ["terminate", "kill"]
        proc = launch.return_value = FakeProcess()
        startup = asyncio.create_task(tunnel.start(20000))
        await asyncio.sleep(0)
        startup.cancel()
        with pytest.raises(asyncio.CancelledError):
            await startup
        assert proc.actions == ["terminate"] and proc.stdout.at_eof()

    asyncio.run(check())


def test_system_proxy_retries_only_issuance_and_does_not_log_credentials(launch, monkeypatch):
    monkeypatch.setattr(cloudflared, "getproxies", lambda: {"https": "http://example.invalid"})
    post = AsyncMock(return_value=Mock(content=b'{"key":"test-only-value"}'))
    monkeypatch.setattr(cloudflared.httpx.AsyncClient, "post", post)

    async def simulate(*args, **kwargs):
        proc = FakeProcess()
        if "--quick-service" not in args:
            proc.stdout.feed_data(b"failed to request quick Tunnel: test\n")
            proc.finish()
            return proc
        assert "test-only-value" not in str(args) + str(kwargs)
        assert args[args.index("--protocol") + 1] == "http2"
        address = urlsplit(args[args.index("--quick-service") + 1])
        assert address.hostname == "127.0.0.1"

        async def request(path):
            reader, writer = await asyncio.open_connection(address.hostname, address.port)
            writer.write(f"POST {path}/tunnel HTTP/1.1\r\nContent-Length: 0\r\n\r\n".encode())
            await writer.drain()
            response = await reader.read()
            writer.close()
            await writer.wait_closed()
            return response

        assert not await request("/wrong")
        assert (await request(address.path)).endswith(post.return_value.content)
        proc.stdout.feed_data(BANNER + CONNECTED)
        return proc

    async def check():
        launch.side_effect = simulate
        tunnel = cloudflared.QuickTunnel()
        assert await tunnel.start(12345) == URL
        assert launch.await_count == 2
        post.assert_awaited_once()
        assert post.await_args.args == ("https://api.trycloudflare.com/tunnel",)
        await tunnel.close()

    asyncio.run(check())
