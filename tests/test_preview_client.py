"""Synthetic SSE frames only. No endpoint, Tk window or provider is used."""

import http.client
import io
import json
import socket
import threading
from unittest.mock import Mock

import pytest

from allround import preview_client as preview


def _line(state="delta", text="标记", call=1):
    record = {"state": state, "task_id": "test", "call_id": call, "text": text, "stage": "测试"}
    return b"data: " + json.dumps(record, ensure_ascii=False).encode("utf-8") + b"\r\n"


class _Stream:
    def __init__(self, *records, status=200, mime="text/event-stream; charset=utf-8"):
        self.status, self.mime = status, mime
        self.records = iter(records)
        self.waiting = threading.Event()
        self.release = threading.Event()
        self.conn = Mock()
        self.conn.getresponse.return_value = self
        self.conn.sock.shutdown.side_effect = lambda _: self.release.set()

    def __enter__(self):
        return self

    def __exit__(self, *args):
        pass

    def getheader(self, key, default):
        return self.mime if key == "Content-Type" else default

    def readline(self, limit):
        record = next(self.records, None)
        if isinstance(record, Exception):
            raise record
        if record is None:
            self.waiting.set()
            self.release.wait(5)
            return b""
        return record[:limit]


@pytest.fixture
def client(monkeypatch):
    result = preview.PreviewClient("live")
    monkeypatch.setattr(http.client, "HTTPConnection", Mock())
    monkeypatch.setattr(preview, "_RECONNECT_DELAY", 0.01)
    yield result
    result.close()
    if result._thread:
        result._thread.join(timeout=1)
        assert not result._thread.is_alive()


def test_daemon_loopback_headers_and_interrupt_blocked_read(client):
    stream = _Stream(b": heartbeat\n", b"\n", b'data: {"state":"start","task_id":"test","call_id":0}\n')
    http.client.HTTPConnection.return_value = stream.conn
    assert client.drain() == []
    client.start()
    client.start()
    assert stream.waiting.wait(2)
    assert client._thread.daemon
    http.client.HTTPConnection.assert_called_once_with(preview.HOST, preview.PORT, timeout=6)
    stream.conn.request.assert_called_once_with(
        "GET",
        "/api/companion/stream",
        headers={"Accept": "text/event-stream", "X-AllRound": "1", "X-AllRound-Mode": "live"},
    )
    assert client.drain() == [
        {"state": "start", "task_id": "test", "call_id": 0, "stage": "", "text": ""}
    ]
    client.close()
    client.close()
    client._thread.join(timeout=1)
    stream.conn.sock.shutdown.assert_called_once_with(socket.SHUT_RDWR)
    stream.conn.close.assert_called_once()
    assert client.drain() == []


def test_regular_chunked_eof_renews_without_clearing(client):
    # Split the UTF-8 marker across HTTP chunks, as well as testing CRLF and keepalives.
    record = _line("start", "") + b"\r\n" + _line(text="甲") + _line(text="甲乙") + b"\r\n"
    i = record.index("甲".encode()) + 1
    chunks = b"".join(b"%x\r\n" % len(part) + part + b"\r\n" for part in [record[:i], record[i:]])
    sock = Mock()
    sock.makefile.return_value = io.BufferedReader(
        io.BytesIO(
            b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n"
            b"Content-Type: text/event-stream\r\n\r\n" + chunks + b"0\r\n\r\n"
        )
    )
    response = http.client.HTTPResponse(sock)
    response.begin()
    first, next_stream = _Stream(), _Stream(_line("done", "甲乙"))
    first.conn.getresponse.return_value = response
    http.client.HTTPConnection.side_effect = [first.conn, next_stream.conn]
    client.start()
    assert next_stream.waiting.wait(2)
    assert [(s["state"], s["text"]) for s in client.drain()] == [
        ("start", ""),
        ("delta", "甲乙"),
        ("done", "甲乙"),
    ]
    assert client.drain() == []
    first.conn.close.assert_called_once()


@pytest.mark.parametrize("failure", ["403", "wrong-mime", "timeout", "truncated", "oversize"])
def test_errors_clear_pending_and_retry_without_logging(client, failure, capsys):
    previous = _Stream(_line(), b"")
    bad = {
        "403": _Stream(status=403),
        "wrong-mime": _Stream(mime="text/html"),
        "timeout": _Stream(TimeoutError("test-marker")),
        "truncated": _Stream(http.client.IncompleteRead(b"test-marker")),
        "oversize": _Stream(b"data: " + b"x" * preview._MAX_LINE + b"\n"),
    }[failure]
    clean = _Stream()
    http.client.HTTPConnection.side_effect = [previous.conn, bad.conn, clean.conn]
    client.start()
    assert clean.waiting.wait(2)
    assert client.drain() == [{"state": "clear", "task_id": ""}]
    assert capsys.readouterr() == ("", "")


def test_malformed_frames_and_untrusted_extra_fields(client):
    stream = _Stream(
        b"data: [1]\n",
        b"no data\n",
        b"data: \xff\n",
        b"data: {\n",
        b'data: {"state":"delta","task_id":"test","stage":"test","call_id":1,"text":"\\ud800"}\n',
        _line(text={}),
        _line(call=True),
        _line(call=0),
        _line("bogus"),
        _line(call=-1),
        b'data: {"state":"done","task_id":"test","stage":"test","call_id":2,"extra":true}\n',
    )
    http.client.HTTPConnection.return_value = stream.conn
    client.start()
    assert stream.waiting.wait(2)
    assert client.drain() == [
        {"state": "done", "task_id": "test", "call_id": 2, "stage": "test", "text": ""}
    ]


def test_backlog_is_bounded_and_only_recent_suffix_is_kept(client):
    stream = _Stream(*(_line(call=n) for n in range(1, 100)), _line(text="甲" * 4100 + "尾", call=100))
    http.client.HTTPConnection.return_value = stream.conn
    client.start()
    assert stream.waiting.wait(2)
    frames = client.drain()
    assert len(frames) == preview._MAX_PENDING
    assert frames[-1]["text"] == "甲" * 4095 + "尾"
    assert frames[-2]["call_id"] == 99


def test_clear_drops_undrained_text_and_close_prevents_restart(client):
    stream = _Stream(_line(), b'data: {"state":"clear","task_id":"test"}\n')
    http.client.HTTPConnection.return_value = stream.conn
    client.start()
    assert stream.waiting.wait(2)
    assert client.drain() == [{"state": "clear", "task_id": "test"}]
    client.close()
    client.start()
    assert http.client.HTTPConnection.call_count == 1


def test_short_consecutive_tasks_do_not_lose_the_first_clear(client):
    stream = _Stream(
        b'data: {"state":"clear","task_id":"earlier"}\n',
        _line(),
        b'data: {"state":"clear","task_id":"test"}\n',
    )
    http.client.HTTPConnection.return_value = stream.conn
    client.start()
    assert stream.waiting.wait(2)
    assert client.drain() == [
        {"state": "clear", "task_id": "earlier"},
        {"state": "clear", "task_id": "test"},
    ]
