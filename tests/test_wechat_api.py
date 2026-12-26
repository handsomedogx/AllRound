"""Self-bind and local console lifecycle without a real account or network."""

import asyncio
import os
import time
from unittest.mock import AsyncMock

import pytest
from starlette.testclient import TestClient

from allround.api import create_app
from allround.config import BASE_URL, Settings
from allround.wechat_service import WeChatService

_API = "/api/wechat"
_CONFIRMED = dict(
    status="confirmed", ilink_user_id="scanner", ilink_bot_id="bot-id",
    bot_token="a-secret-bot-token", baseurl="https://ilinkai.weixin.qq.com",
)


def _console(tmp_path, live=True):
    settings = Settings(data_root=tmp_path, live=live, model="test" if live else "")
    return TestClient(create_app(settings), base_url=BASE_URL, headers={
        "X-AllRound": "1", "X-AllRound-Mode": settings.mode,
    })


def _wait(client, state):
    for _ in range(200):
        info = client.get(_API).json()
        if info["login"] == state:
            return info
        time.sleep(0.01)
    pytest.fail(f"login did not reach {state}")


@pytest.fixture
def remote(monkeypatch):
    fake = AsyncMock()
    fake.qr.return_value = {"qrcode": "server-handle", "qrcode_img_content": "weixin://example"}

    async def pending(*args):
        await asyncio.Event().wait()

    fake.poll.side_effect = fake.updates.side_effect = pending
    monkeypatch.setattr(WeChatService, "_client", AsyncMock(return_value=fake))
    return fake


def test_console_boundary_and_idle_state(tmp_path, remote):
    with _console(tmp_path, live=False) as local:
        assert local.post(_API, json={"action": "login"}).status_code == 403
    with _console(tmp_path) as client:
        assert client.get(_API, headers={"X-AllRound": ""}).status_code == 403
        assert client.get(_API, headers={"X-AllRound-Mode": "local"}).status_code == 409
        assert client.post(_API, json={"action": "login"}, headers={"Origin": "https://bad.invalid"}).status_code == 403
        assert client.post(_API, json={"action": "save", "enabled": True}).status_code == 400
        assert client.post(_API, json={"action": "pin", "pin": "345"}).status_code == 400
        assert client.post(_API, json={"action": "invalid"}).status_code == 400
        initial = client.get(_API)
        assert initial.headers["cache-control"] == "no-store"
        assert not initial.json()["bound"] and not initial.json()["enabled"]
        remote.qr.assert_not_called()
        result = client.post(_API, json={"action": "login"})
        assert result.json()["qr"].startswith("data:image/png;base64,")
        assert "server-handle" not in result.text
        cancelled = client.post(_API, json={"action": "cancel"}).json()
        assert cancelled["login"] == "idle" and not cancelled["qr"]
        remote.updates.assert_not_called()
    assert not (tmp_path / "live" / "wechat.dpapi").exists()


@pytest.mark.skipif(os.name != "nt", reason="Windows DPAPI")
def test_redirect_pin_confirm_save_restart_unbind(tmp_path, remote):
    redirected = "https://other.weixin.qq.com"
    remote.poll.side_effect = [
        {"status": "scaned_but_redirect", "redirect_host": redirected},
        {"status": "confirmed_but_need_verifycode"}, {"status": "need_verifycode"}, _CONFIRMED,
    ]
    path = tmp_path / "live" / "wechat.dpapi"
    with _console(tmp_path) as client:
        client.post(_API, json={"action": "login"})
        assert not _wait(client, "pin")["qr"]
        assert client.post(_API, json={"action": "pin", "pin": "abc"}).status_code == 400
        client.post(_API, json={"action": "pin", "pin": "000001"})
        assert "未通过" in _wait(client, "pin")["last_result"]
        client.post(_API, json={"action": "pin", "pin": "000002"})
        info = _wait(client, "idle")
        assert remote.poll.await_args.args == ("server-handle", redirected, "000002")
        assert info["bound"] and not info["enabled"] and info["owner"] == "scanner"
        assert not info["qr"] and _CONFIRMED["bot_token"] not in str(info)
        assert _CONFIRMED["bot_token"].encode() not in path.read_bytes()
        remote.updates.assert_not_called()
        assert client.post(_API, json={"action": "save", "enabled": True, "serial": "bad device"}).status_code == 400
        assert info["progress"]
        assert client.post(_API, json={"action": "save", "enabled": True, "progress": 1}).status_code == 400
        assert not info["attachments"] and info["attachment_mb"] == 16 and info["attachment_count"] == 5
        for bad in ({"attachments": 1}, {"attachment_mb": 101}, {"attachment_mb": True},
                    {"attachment_count": 51}, {"attachment_count": 0}, {"attachment_mb": "50"}):
            assert client.post(_API, json={"action": "save", "enabled": True, **bad}).status_code == 400
        saved = client.post(_API, json={
            "action": "save", "enabled": True, "serial": "serial1", "progress": False,
            "attachments": True, "attachment_mb": 100, "attachment_count": 50,
        })
        assert saved.json()["enabled"] and saved.json()["serial"] == "serial1"
    with _console(tmp_path) as client:
        info = client.get(_API).json()
        assert info["bound"] and info["enabled"] and info["serial"] == "serial1"
        assert not info["progress"]
        assert info["attachments"] and info["attachment_mb"] == 100 and info["attachment_count"] == 50
        assert not client.post(_API, json={"action": "unbind"}).json()["bound"]
        assert not path.exists()
    remote.send.assert_not_called()


@pytest.mark.parametrize("status", [
    {"status": "expired"}, {"status": "binded_redirect"}, {**_CONFIRMED, "ilink_user_id": ""},
])
def test_expired_and_incomplete_logins_never_activate(tmp_path, remote, status):
    remote.poll.side_effect = [status]
    with _console(tmp_path) as client:
        client.post(_API, json={"action": "login"})
        info = _wait(client, "expired")
        assert not info["bound"] and not info["qr"] and info["last_result"]
        remote.updates.assert_not_called()
