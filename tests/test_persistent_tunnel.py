"""Exercise named tunnel persistence with disposable storage and loopback-only connectors."""

import socket
import time

import pytest
import test_remote
from test_console import TestDesktop, client_for
from test_remote import CONTROL, Connector, await_state, start

from allround import remote, secure_store
from allround.config import HOST
from allround.tunnel_config import NAMED_PORT

DOMAIN = "pc.example.com"
TOKEN = "eyJ" + "test" * 16 + "="
SETTINGS = {
    "kind": "named", "hostname": f"https://{DOMAIN.upper()}/", "token": TOKEN, "auto_start": True,
}


@pytest.fixture
def connections(monkeypatch):
    vault = {}

    def crypt(data, purpose, *, decrypt=False):
        # Stand in for Windows DPAPI. Only opaque handles can be read back.
        if decrypt:
            if (data, purpose) not in vault:
                raise OSError("private storage error")
            return vault[data, purpose]
        handle = f"opaque-{len(vault)}".encode()
        vault[handle, purpose] = data
        return handle

    with socket.socket() as probe:
        probe.bind((HOST, 0))
        port = probe.getsockname()[1]
    opened = []

    def connect(hostname, token):
        assert (hostname, token) == (DOMAIN, TOKEN)
        connector = Connector()
        opened.append(connector)
        return connector

    monkeypatch.setattr(secure_store, "crypt", crypt)
    monkeypatch.setattr(test_remote, "DOMAIN", DOMAIN)
    monkeypatch.setattr(test_remote, "ORIGIN", f"https://{DOMAIN}")
    monkeypatch.setattr(remote, "NAMED_PORT", port)
    monkeypatch.setattr(remote, "find_cloudflared", lambda: "fake")
    monkeypatch.setattr(remote, "NamedTunnel", connect)
    monkeypatch.setattr(remote, "QuickTunnel", lambda: pytest.fail("Unexpected Quick Tunnel fallback"))
    monkeypatch.setattr(remote.TunnelInstaller, "start", lambda self: pytest.fail("Unexpected install"))
    return opened


def action(client, name, **fields):
    response = client.post(CONTROL, json={"action": name, **fields})
    assert response.is_success, response.text
    assert TOKEN not in response.text
    if name not in {"rotate", "reveal"}:
        assert "code" not in response.json()
    return response.json()


def test_named_resume_rotation_and_manual_stop(tmp_path, connections):
    assert NAMED_PORT == 18791
    with client_for(tmp_path, TestDesktop(), live=True) as client:
        saved = action(client, "save", **SETTINGS)
        assert saved["state"] == "off" and saved["kind"] == "named"
        assert saved["hostname"] == DOMAIN and saved["has_token"]
        assert saved["auto_start"] and not saved["resume"]
        assert saved["origin_url"] == f"http://{HOST}:{remote.NAMED_PORT}"
        assert not connections

    with client_for(tmp_path, TestDesktop(), live=True) as client:
        # Merely saving the preference must not publish the workstation.
        assert client.get(CONTROL).json()["state"] == "off" and not connections
        code = start(client)
        tunnel, = connections
        assert tunnel.port == remote.NAMED_PORT
        assert tunnel.call("/", headers={"Host": "other.example.com"}).status == 403
        cookie = tunnel.login(code)
        assert tunnel.call(CONTROL, {"action": "clear"}, cookie=cookie).status == 403
        assert tunnel.call(CONTROL, {"action": "install"}, cookie=cookie).status == 403
        assert tunnel.call(CONTROL, cookie=cookie).status == 403
        assert client.post(CONTROL, json={"action": "save", "kind": "quick"}).status_code == 409
        assert client.post(CONTROL, json={"action": "clear"}).status_code == 409
        rotated = action(client, "rotate")["code"]
        assert rotated != code and tunnel.call("/api/status", cookie=cookie).status == 401
        cookie = tunnel.login(rotated)
        report = client.get(CONTROL)
        assert report.json()["resume"] and "code" not in report.json()
        for response in (report, client.get("/api/status")):
            assert TOKEN not in response.text and rotated not in response.text
        stored = (tmp_path / "tunnel.dpapi").read_bytes()
        assert stored.startswith(b"opaque-") and TOKEN.encode() not in stored and rotated.encode() not in stored
    assert tunnel.closed.is_set()

    with client_for(tmp_path, TestDesktop(), live=True) as client:
        assert await_state(client, "online")["url"] == f"https://{DOMAIN}"
        assert len(connections) == 2
        restored = connections[-1]
        assert restored.call("/api/status", cookie=cookie).status == 401
        assert restored.call("/api/login", {"code": code}).status == 401
        assert action(client, "reveal")["code"] == rotated
        restored.login(rotated)
        stopped = action(client, "stop")
        assert stopped["state"] == "off" and not stopped["resume"]
    with client_for(tmp_path, TestDesktop(), live=True) as client:
        assert client.get(CONTROL).json()["state"] == "off"
        assert len(connections) == 2


def test_quick_switch_keeps_credentials_without_enabling_resume(tmp_path, connections):
    with client_for(tmp_path, TestDesktop(), live=True) as client:
        action(client, "save", **SETTINGS)
        quick = action(client, "save", kind="quick")
        assert quick["kind"] == "quick" and quick["has_token"] and not quick["resume"]
    with client_for(tmp_path, TestDesktop(), live=True) as client:
        assert not connections and client.get(CONTROL).json()["kind"] == "quick"
        edited = {**SETTINGS, "token": "", "auto_start": False}
        changed = client.post(CONTROL, json={"action": "save", **edited, "hostname": "other.example.com"})
        assert changed.status_code in (400, 409)
        action(client, "save", **edited)
        code = start(client)
        assert not client.get(CONTROL).json()["resume"]
    with client_for(tmp_path, TestDesktop(), live=True) as client:
        assert client.get(CONTROL).json()["state"] == "off" and len(connections) == 1
        assert start(client) == code
        action(client, "stop")
        cleared = action(client, "clear")
        assert cleared["kind"] == "quick" and not cleared["hostname"] and not cleared["has_token"]
    with client_for(tmp_path, TestDesktop(), live=True) as client:
        assert not client.get(CONTROL).json()["has_token"]
        assert client.post(CONTROL, json={"action": "save", **edited}).status_code in (400, 409)


def test_invalid_named_settings_and_unreadable_storage_fail_closed(tmp_path, connections):
    with client_for(tmp_path, TestDesktop(), live=True) as client:
        invalid_hosts = (
            "localhost", "127.0.0.1", "pc.example.com:18790", "*.example.com", "user@pc.example.com",
            "https://pc.example.com/secret", "http://pc.example.com", "one.trycloudflare.com",
        )
        invalid = [{"hostname": value} for value in invalid_hosts]
        invalid.extend([{"auto_start": 1}, {"token": ""}, {"token": "cloudflared tunnel run --token " + TOKEN}])
        for edit in invalid:
            response = client.post(CONTROL, json={"action": "save", **SETTINGS, **edit})
            assert response.status_code in (400, 409) and TOKEN not in response.text
        assert not client.get(CONTROL).json()["has_token"]
    (tmp_path / "tunnel.dpapi").write_bytes(b"unreadable")
    with client_for(tmp_path, TestDesktop(), live=True) as client:
        status = client.get(CONTROL)
        assert status.json()["invalid"] and status.json()["state"] == "off"
        assert "private storage error" not in status.text
        assert client.post(CONTROL, json={"action": "start"}).status_code == 409
        assert client.get("/api/status").json()["ready"] and not connections
        assert not action(client, "clear")["invalid"]


def test_failed_persistence_does_not_activate_a_different_code(tmp_path, connections, monkeypatch):
    def fail_write(*args):
        raise OSError("private storage error")

    with client_for(tmp_path, TestDesktop(), live=True) as client:
        action(client, "save", **SETTINGS)
        code = start(client)
        with monkeypatch.context() as patch:
            patch.setattr(remote.TunnelProfile, "save", fail_write)
            response = client.post(CONTROL, json={"action": "rotate"})
            assert not response.is_success and "private storage error" not in response.text
        assert action(client, "reveal")["code"] == code
        connections[-1].login(code)
        action(client, "stop")


def test_occupied_origin_refuses_to_publish_or_remember_start(tmp_path, connections):
    with client_for(tmp_path, TestDesktop(), live=True) as client, socket.socket() as other:
        action(client, "save", **SETTINGS)
        other.bind((HOST, remote.NAMED_PORT))
        other.listen()
        action(client, "start")
        offline = await_state(client, "off")
        assert offline["error"] and not offline["resume"]
        assert not connections
    with client_for(tmp_path, TestDesktop(), live=True) as client:
        assert client.get(CONTROL).json()["state"] == "off" and not connections


def test_named_reconnects_and_drops_old_sessions(tmp_path, connections, monkeypatch):
    monkeypatch.setattr(remote, "_RECONNECT_DELAY", 0.02)
    with client_for(tmp_path, TestDesktop(), live=True) as client:
        action(client, "save", **SETTINGS)
        assert client.post(CONTROL, json={"action": "start", "kind": "quick"}).status_code == 409
        code = start(client)
        old = connections[-1]
        cookie = old.login(code)
        old.done.set()
        assert old.closed.wait(2)
        for _ in range(200):
            if len(connections) > 1:
                break
            time.sleep(0.01)
        assert len(connections) == 2
        assert await_state(client, "online")["resume"]
        new = connections[-1]
        assert new.call("/api/status", cookie=cookie).status == 401
        new.login(code)
        action(client, "stop")
        assert new.closed.is_set()


def test_install_api_is_local_and_fixed(tmp_path, monkeypatch):
    attempts = []
    monkeypatch.setattr(remote.TunnelInstaller, "start", lambda self: attempts.append(True))
    monkeypatch.setattr(remote, "find_cloudflared", lambda: None)
    with client_for(tmp_path, TestDesktop(), live=True) as client:
        assert not client.get(CONTROL).json()["available"]
        assert not attempts
        body = {"action": "install"}
        assert client.post(CONTROL, json=body, headers={"X-AllRound": ""}).status_code == 403
        assert client.post(CONTROL, json=body | {"package": "other"}).status_code == 409
        assert not attempts
        action(client, "install")
        assert attempts == [True]
