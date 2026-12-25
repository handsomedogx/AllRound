"""One-way loopback SSE feed. Tk only drains bounded, server-filtered snapshots."""

import http.client
import json
import socket
import threading
import time
from collections import deque
from contextlib import suppress

from .config import HOST, PORT

_MAX_LINE = 65536  # Includes JSON escapes for up to 4096 supplementary Unicode characters.
_MAX_PENDING = 32
_RECONNECT_DELAY = 1.0


def _snapshot(line: bytes) -> dict | None:
    """Only consume this endpoint's single-line data records, never arbitrary server fields."""
    if not line.startswith(b"data:"):
        return None
    try:
        raw = json.loads(line[5:].decode("utf-8"))
        if not isinstance(raw, dict):
            return None
        state = raw.get("state")
        task_id = raw.get("task_id")
        if not isinstance(task_id, str) or len(task_id) > 128 or not task_id.isprintable():
            return None
        if state == "clear":
            return {"task_id": task_id, "state": "clear"}
        if state not in ("start", "delta", "done") or not task_id.strip():
            return None
        call_id = raw.get("call_id")
        if type(call_id) is not int or not (0 <= call_id < 2**63) or (call_id == 0 and state != "start"):
            return None
        stage = raw.get("stage", "")
        text = raw.get("text", "" if state != "delta" else None)
        if not isinstance(stage, str) or len(stage) > 128 or not stage.isprintable():
            return None
        if (call_id and not stage.strip()) or not isinstance(text, str):
            return None
        text = text[-4096:].replace("\x00", "")
        text.encode("utf-8")  # Reject unpaired surrogate escapes before passing text to Tk.
        return {"task_id": task_id, "call_id": call_id, "stage": stage, "state": state, "text": text}
    except (ValueError, RecursionError):
        return None


class PreviewClient:
    def __init__(self, mode: str):
        self._mode = mode
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._pending = deque(maxlen=_MAX_PENDING)
        self._socket = None
        self._thread = None
        self._active = ""

    def start(self) -> None:
        with self._lock:
            if self._thread is None and not self._stop.is_set():
                self._thread = threading.Thread(target=self._run, name="allround-preview", daemon=True)
                self._thread.start()

    def close(self) -> None:
        with self._lock:
            if self._stop.is_set():
                return
            self._stop.set()
            self._pending.clear()
            sock = self._socket
        # Closing a buffered reader from Tk can wait for readline's internal lock.
        # Wake the blocking read and let the owning thread close both handles.
        if sock is not None:
            with suppress(OSError):
                sock.shutdown(socket.SHUT_RDWR)

    def drain(self) -> list[dict]:
        with self._lock:
            items = list(self._pending)
            self._pending.clear()
        return items

    def _publish(self, frame):
        with self._lock:
            if self._stop.is_set():
                return
            target = frame["task_id"]
            if frame["state"] == "clear" and not target:
                self._pending.clear()
                self._active = ""
            elif frame["state"] == "clear":
                # Preserve prior tasks' clear markers when short jobs run back to back.
                self._pending = deque(
                    (item for item in self._pending if item["task_id"] != target), maxlen=_MAX_PENDING
                )
                if self._active == target:
                    self._active = ""
            else:
                self._active = target
                if self._pending and frame["state"] == "delta":
                    last = self._pending[-1]
                    if (
                        last["state"] == "delta"
                        and last["task_id"] == frame["task_id"]
                        and last["call_id"] == frame["call_id"]
                    ):
                        self._pending.pop()  # Each delta already contains the most recent text.
            self._pending.append(frame)

    def _run(self):
        rapid = False
        while not self._stop.is_set():
            started = time.monotonic()
            try:
                self._read_stream()
            except (http.client.HTTPException, OSError, ValueError):
                if self._active:
                    self._publish({"state": "clear", "task_id": ""})
                rapid = False
                self._stop.wait(_RECONNECT_DELAY)
            else:
                # The server deliberately rolls the stream every four seconds.
                # Only throttle a succession of immediately closed responses.
                short = time.monotonic() - started < 0.1
                if rapid and short:
                    self._stop.wait(0.1)
                rapid = short

    def _read_stream(self):
        conn = http.client.HTTPConnection(HOST, PORT, timeout=6)
        try:
            conn.request(
                "GET",
                "/api/companion/stream",
                headers={
                    "Accept": "text/event-stream",
                    "X-AllRound": "1",
                    "X-AllRound-Mode": self._mode,
                },
            )
            with self._lock:
                if self._stop.is_set():
                    return
                # HTTPConnection can relinquish its socket during getresponse().
                self._socket = conn.sock
            with conn.getresponse() as response:
                mime = response.getheader("Content-Type", "").split(";", 1)[0].strip().lower()
                if response.status != 200 or mime != "text/event-stream":
                    raise http.client.HTTPException()
                while not self._stop.is_set():
                    line = response.readline(_MAX_LINE + 1)
                    if not line:
                        return
                    if not line.endswith(b"\n") or len(line) > _MAX_LINE:
                        raise http.client.HTTPException()
                    if frame := _snapshot(line):
                        self._publish(frame)
        finally:
            with self._lock:
                self._socket = None
            conn.close()
