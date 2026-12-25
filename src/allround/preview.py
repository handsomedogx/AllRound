"""An ephemeral, latest-only preview shared by the worker and native companion."""

import asyncio
import json
from collections.abc import AsyncIterator, Callable

ModelPreviewCallback = Callable[[int, str, str, str], None]

_TAIL = 4096
_INTERVAL = 0.032
_HEARTBEAT = 1.0
# Uvicorn waits for HTTP streams before invoking lifespan shutdown on Ctrl+C.
# Rotate connections periodically. A new reader gets the current snapshot immediately.
_LIFETIME = 4.0


def _frame(task_id: str, call_id: int, stage: str, state: str, text: str) -> bytes:
    data = dict(task_id=task_id, call_id=call_id, stage=stage, state=state, text=text)
    return ("data: " + json.dumps(data, ensure_ascii=False) + "\n\n").encode("utf-8", "replace")


class ModelPreview:
    """All updates happen on the worker event loop. No token queue or replay log."""

    def __init__(self):
        self._wake = asyncio.Event()
        self._closed = False
        self._revision = 0
        self._task_id = ""
        self._current = (0, "", "clear", "")

    def start(self, task_id: str) -> ModelPreviewCallback:
        self._task_id = task_id
        self._current = (0, "", "start", "")
        self._revision += 1
        self._wake.set()

        def update(call_id: int, stage: str, state: str, text: str) -> None:
            if self._closed or task_id != self._task_id or state not in ("start", "delta", "done"):
                return
            previous, _, prior_state, prior_text = self._current
            if call_id < previous or (call_id == previous and prior_state == "done"):
                return
            self._current = (call_id, stage[:64], state, text[-_TAIL:])
            self._revision += 1
            # Wake immediately on boundaries and the first text of even a very short call.
            # Further deltas are sampled by the consumer, so slow readers never stall inference.
            if state != "delta" or previous != call_id or (text and not prior_text):
                self._wake.set()

        return update

    def clear(self) -> None:
        if not self._task_id:
            return
        self._task_id = ""
        self._current = (0, "", "clear", "")
        self._revision += 1
        self._wake.set()

    def close(self) -> None:
        self._closed = True
        self.clear()
        self._wake.set()

    async def stream(self) -> AsyncIterator[bytes]:
        clock = asyncio.get_running_loop().time
        expires = clock() + _LIFETIME
        heartbeat = clock() + _HEARTBEAT
        seen = -1
        previous_task = ""
        while clock() < expires:
            if previous_task and self._task_id != previous_task:
                # Two queued jobs may switch without yielding control to this reader.
                ended, previous_task = previous_task, ""
                if not self._task_id:
                    seen = self._revision
                yield _frame(ended, 0, "", "clear", "")
                continue
            if seen != self._revision:
                previous_task = self._task_id
                seen = self._revision
                heartbeat = clock() + _HEARTBEAT
                yield _frame(previous_task, *self._current)
                continue
            if self._closed:
                return
            if clock() >= heartbeat:
                heartbeat = clock() + _HEARTBEAT
                yield b": heartbeat\n\n"
                continue
            self._wake.clear()
            wake_at = min(expires, heartbeat)
            if self._task_id:
                wake_at = min(wake_at, clock() + _INTERVAL)
            try:
                async with asyncio.timeout_at(wake_at):
                    await self._wake.wait()
            except TimeoutError:
                pass
