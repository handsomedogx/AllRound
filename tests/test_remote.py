"""Use a real loopback listener with a fake Cloudflare connector, never a public URL."""

import asyncio
import http.client
import json
import socket
import time
from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pytest
from test_console import TestDesktop, client_for, wait_for
from test_web_attachments import Desktop, upload

from allround import remote, web_files
from allround.config import HOST, PORT

DOMAIN = "sample-private-test.trycloudflare.com"
ORIGIN = f"https://{DOMAIN}"
CONTROL = "/api/tunnel"


class Connector:
    def __init__(self):
        self.port = None
        self.done = Event()
        self.closed = Event()
        self.block = False

    async def start(self, port):
        self.port = port
        if self.block:
            await asyncio.Event().wait()
        return ORIGIN

    async def wait(self):
        while not self.done.is_set():
            await asyncio.sleep(0.01)

    async def close(self):
        self.closed.set()

    def call(self, path, body=None, *, cookie="", headers=None):
        defaults = {"Host": DOMAIN, "X-Forwarded-Proto": "https", "Cookie": cookie}
        if body is not None:
            defaults.update({
                "Content-Type": "application/json", "X-AllRound": "1",
                "X-AllRound-Mode": "live", "Origin": ORIGIN,
            })
        conn = http.client.HTTPConnection(HOST, self.port, timeout=3)
        try:
            conn.request("GET" if body is None else "POST", path,
                         None if body is None else json.dumps(body), defaults | (headers or {}))
            res = conn.getresponse()
            data = res.read().decode("utf-8")
            res.data = json.loads(data) if res.getheader("Content-Type") == "application/json" else data
            return res
        finally:
            conn.close()

    def login(self, code):
        res = self.call("/api/login", {"code": code})
        assert res.status == 200 and res.data == {"ok": True}
        cookie = res.getheader("Set-Cookie")
        assert all(flag in cookie for flag in ("__Host-", "Secure", "HttpOnly", "SameSite=strict", "Path=/"))
        assert "Domain=" not in cookie and code not in cookie
        return cookie.split(";")[0]


@pytest.fixture
def tunnel(monkeypatch):
    connector = Connector()
    monkeypatch.setattr(remote, "QuickTunnel", lambda: connector)
    monkeypatch.setattr(remote, "find_cloudflared", lambda: "fake")
    return connector


def await_state(client, state):
    for _ in range(200):
        info = client.get(CONTROL).json()
        if info["state"] == state:
            return info
        time.sleep(0.01)
    pytest.fail(f"Could not reach {state}: {info}")


def start(client):
    assert client.post(CONTROL, json={"action": "start"}).json()["state"] == "starting"
    status = await_state(client, "online")
    assert status["url"] == ORIGIN and status["qr"].startswith("data:image/png;base64,")
    assert "code" not in status
    return client.post(CONTROL, json={"action": "reveal"}).json()["code"]


def test_login_boundaries_and_attachment_delivery(tmp_path, tunnel):
    desktop = Desktop()
    with client_for(tmp_path, desktop, live=True) as client:
        assert client.get(CONTROL).json()["state"] == "off" and tunnel.port is None
        assert client.get(CONTROL, headers={"X-AllRound": ""}).status_code == 403
        assert client.post(CONTROL, json={"action": "reveal"}).status_code == 409
        assert client.post(CONTROL, json={"action": "start"}, headers={"Origin": ORIGIN}).status_code == 403
        assert client.get("/api/status", headers={"X-Forwarded-Proto": "https"}).status_code == 403
        code = start(client)
        assert tunnel.port != PORT and code not in client.get("/api/status").text
        assert client.post(CONTROL, json={"action": "start"}).status_code == 409
        assert client.get("/api/status", headers={"Host": DOMAIN}).status_code == 403
        assert client.get("/api/status").json()["remote"] is False
        assert client.get("/api/status").json()["tunnel_running"]
        req = tunnel.call
        page = req("/")
        assert page.status == 200 and "login-form" in page.data and code not in page.data
        assert page.getheader("cache-control") == "no-store" and "frame-ancestors" in page.getheader(
            "content-security-policy"
        )
        assert req("/style.css").status == req("/login.js").status == 200
        for path in ("/app.js", "/api/status", "/api/tasks", "/api/conversations", CONTROL):
            assert req(path).status == 401
        assert req("/api/tasks", {"text": "a"}).status == 401
        for header in (
            {"Host": f"{HOST}:{PORT}"}, {"Host": "other.trycloudflare.com"}, {"Origin": "https://example.org"},
            {"Origin": ""}, {"Sec-Fetch-Site": "cross-site"}, {"X-Forwarded-Proto": "http"}, {"X-AllRound": ""},
        ):
            assert req("/api/login", {"code": code}, headers=header).status == 403
        assert req("/api/login", {"code": "错"}).status == 401
        cookie = tunnel.login(code.lower().replace("-", ""))
        assert "composer" in req("/", cookie=cookie).data
        assert req("/api/status", cookie=cookie).data["remote"]
        assert req("/api/tasks", {"text": "b"}, cookie=cookie, headers={"Origin": "null"}).status == 403
        assert not desktop.executed
        for path in (
            CONTROL, "/api/model", "/api/mail", "/api/wechat", "/api/workstation", "/api/schedules",
            "/api/companion/stream", "/api/shutdown", "/api/conversations/batch",
            "/api/tasks/" + "1" * 32 + "/events/1/detail",
        ):
            assert req(path, cookie=cookie).status == 403
            assert req(path, {"action": "reveal"}, cookie=cookie).status == 403
        assert req("/api/phones", {"action": "pair"}, cookie=cookie).status == 403
        body = {"text": "查看文档", "attachments": [upload(data=b"hello" * 10000)]}
        response = req("/api/tasks", body, cookie=cookie)
        assert response.status == 202
        turn = response.data
        link = "/api/tasks/" + turn["id"]
        wait_for(client, link, "completed")
        assert "文档.txt" in desktop.executed[0]
        assert req(link, cookie=cookie).data["attachments"] == [{"name": "文档.txt", "size": 50000}]
        path = "/api/conversations/" + turn["conversation_id"]
        assert req(path, cookie=cookie).data["tasks"][0]["text"] == body["text"]
        assert req(path + "/delete", {"confirm": True}, cookie=cookie).status == 403
        assert req("/api/logout", {}, cookie=cookie).status == 200
        assert req("/api/status", cookie=cookie).status == 401
    assert tunnel.closed.is_set()


def test_rotation_expiry_throttling_and_stop(tmp_path, tunnel, monkeypatch):
    with client_for(tmp_path, TestDesktop(), live=True) as client:
        code = start(client)
        req = tunnel.call
        cookie = tunnel.login(code)
        new_code = client.post(CONTROL, json={"action": "rotate"}).json()["code"]
        assert code != new_code and req("/api/status", cookie=cookie).status == 401
        for _ in range(8):
            assert req("/api/login", {"code": code}).status == 401
        limited = req("/api/login", {"code": new_code})
        assert limited.status == 429 and int(limited.getheader("Retry-After")) > 0
        new_code = client.post(CONTROL, json={"action": "rotate"}).json()["code"]
        monkeypatch.setattr(remote, "SESSION_SECONDS", 0)
        assert req("/api/status", cookie=tunnel.login(new_code)).status == 401
        assert client.post(CONTROL, json={"action": "stop"}).json()["state"] == "off"
        assert tunnel.closed.is_set()
        with socket.socket() as probe:
            probe.bind((HOST, tunnel.port))
        assert not client.get("/api/status").json()["tunnel_running"]


def test_rotate_while_staging_aborts_upload(tmp_path, tunnel, monkeypatch):
    staged, release = Event(), Event()
    original = web_files.stage

    def pause(*args):
        result = original(*args)
        staged.set()
        assert release.wait(3)
        return result

    monkeypatch.setattr(web_files, "stage", pause)
    desktop = Desktop()
    with client_for(tmp_path, desktop, live=True) as client, ThreadPoolExecutor(max_workers=1) as pool:
        cookie = tunnel.login(start(client))
        body = {"text": "检查文件", "attachments": [upload()]}
        sent = pool.submit(tunnel.call, "/api/tasks", body, cookie=cookie)
        try:
            assert staged.wait(2)
            assert client.post(CONTROL, json={"action": "rotate"}).is_success
        finally:
            release.set()
        assert sent.result().status == 401
        assert not client.get("/api/tasks").json()["tasks"] and not desktop.executed
        assert not list((tmp_path / "live/web-files").iterdir())


def test_stop_during_startup_and_unexpected_exit(tmp_path, tunnel):
    with client_for(tmp_path, TestDesktop(), live=True) as client:
        tunnel.block = True
        client.post(CONTROL, json={"action": "start"})
        for _ in range(100):
            if tunnel.port:
                break
            time.sleep(0.01)
        assert tunnel.call("/").status == 403
        assert client.post(CONTROL, json={"action": "stop"}).json()["state"] == "off"
        assert tunnel.closed.is_set()
        tunnel.block = False
        start(client)
        tunnel.done.set()
        assert "断开" in await_state(client, "off")["error"]
        assert client.get("/api/status").json()["ready"]


def test_missing_connector_and_local_mode(tmp_path, tunnel, monkeypatch):
    with client_for(tmp_path, TestDesktop()) as client:
        assert client.post(CONTROL, json={"action": "start"}).status_code == 409
    monkeypatch.setattr(remote, "find_cloudflared", lambda: None)
    with client_for(tmp_path, TestDesktop(), live=True) as client:
        assert not client.get(CONTROL).json()["available"]
        assert client.post(CONTROL, json={"action": "start"}).status_code == 409
        assert tunnel.port is None
