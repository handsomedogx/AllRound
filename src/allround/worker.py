"""Single-consumer worker. A desktop must never receive two tasks at once."""

import asyncio
import logging
from collections.abc import Callable
from typing import Protocol

from .model_calls import ModelCallback
from .preview import ModelPreview, ModelPreviewCallback
from .tasks import TaskStore

log = logging.getLogger(__name__)
_TIMEOUT = "任务超时，请核对实际执行结果。"
_INTERRUPTED = "服务已停止，请核对结果后再重试。"


class Engine(Protocol):
    async def run(
        self,
        text: str,
        *,
        history: list[dict],
        report: Callable[[str, str], None],
        on_model_call: ModelCallback,
        on_model_preview: ModelPreviewCallback | None = None,
    ) -> str: ...
    async def close(self) -> None: ...


class Worker:
    def __init__(
        self, store: TaskStore, engine: Engine, timeout_s: float, *, preview_enabled: bool = True
    ):
        self.store, self.engine, self.timeout_s = store, engine, timeout_s
        self.preview = ModelPreview() if preview_enabled else None
        self._event = asyncio.Event()
        self._runner: asyncio.Task | None = None
        self._active: asyncio.Task | None = None
        self._current: str | None = None
        self._requested_end: tuple[str, str | None] | None = None
        self._closing = False

    def start(self) -> None:
        self.store.recover()
        self._event.set()
        self._runner = asyncio.create_task(self._loop(), name="desktop-queue")

    @property
    def ready(self) -> bool:
        return not self._closing and self._runner is not None and not self._runner.done()

    @property
    def busy(self) -> bool:
        return self._active is not None or self.store.counts()["queued"] > 0

    @property
    def stopping_id(self) -> str | None:
        """The desktop remains occupied until the engine drains its last native action."""
        return self._current if self._requested_end is not None else None

    def submit(self, text: str, conversation_id: str | None = None) -> dict:
        if not self.ready:
            raise RuntimeError("任务服务未就绪")
        task = self.store.enqueue(text, conversation_id)
        self._event.set()
        return task

    def cancel(self, task_id: str) -> bool:
        if task_id == self._current:
            return self._stop_active("cancelled")
        item = self.store.get(task_id)
        return bool(item and item["status"] == "queued" and self.store.cancel(task_id))

    def _stop_active(self, status: str, error: str | None = None) -> bool:
        # Cancellation, shutdown, and the deadline can coincide. Only the first
        # request cancels the coroutine and determines the eventual outcome.
        if self._requested_end is not None:
            return True
        if self._active is None or self._active.done():
            return False
        self._requested_end = (status, error)
        if self.preview:
            self.preview.clear()
        if not self._active.cancelling():
            self._active.cancel()
        return True

    async def _execute(self, item: dict, on_preview: ModelPreviewCallback | None) -> str:
        # Fetch history on claim, not when enqueued. Earlier queued turns may
        # only just have finished. Bind the callback to this immutable id.
        task_id = item["id"]
        history = self.store.conversation(item["conversation_id"], before=task_id, limit=8)

        def report(kind: str, message: str) -> None:
            self.store.add_event(task_id, kind, message)

        def record_model(summary: str, detail: str | None) -> None:
            self.store.add_event(task_id, "model", summary, reasoning=detail)

        return await self.engine.run(
            item["text"],
            history=history,
            report=report,
            on_model_call=record_model,
            on_model_preview=on_preview,
        )

    async def _loop(self) -> None:
        while not self._closing:
            self._event.clear()
            item = self.store.claim()
            if not item:
                await self._event.wait()
                continue
            self._current = item["id"]
            on_preview = self.preview.start(self._current) if self.preview else None
            self._active = asyncio.create_task(self._execute(item, on_preview))
            # A timeout around the worker itself would re-cancel an engine that
            # was already draining after the user pressed Stop.
            deadline = asyncio.get_running_loop().call_later(
                self.timeout_s, self._stop_active, "failed", _TIMEOUT
            )
            result = error = None
            status = "failed"
            try:
                result = await self._active
                status = "completed"
            except asyncio.CancelledError:
                if asyncio.current_task().cancelling():
                    status, error = "interrupted", _INTERRUPTED
                    raise
                status = "cancelled"  # The engine can also stop itself on Esc.
            except TimeoutError:
                error = _TIMEOUT
            except RuntimeError as exc:
                # The adapter only raises sanitized, user-facing RuntimeErrors.
                error = str(exc)[:500]
            except Exception as exc:  # noqa: BLE001 - isolate failed tasks in the long-running worker
                log.error("Task %s failed (%s)", item["id"], type(exc).__name__)
                error = "任务执行异常，请检查运行环境。"
            finally:
                deadline.cancel()
                if self.preview:
                    self.preview.clear()
                if self._requested_end is not None:
                    status, error = self._requested_end
                    result = None
                self.store.finish(item["id"], status, result=result, error=error)
                self._requested_end = None
                self._current = None
                self._active = None

    def request_stop(self) -> None:
        if self._closing:
            return
        self._closing = True
        if self.preview:
            self.preview.close()
        self._event.set()
        self._stop_active("interrupted", _INTERRUPTED)

    async def close(self) -> None:
        self.request_stop()
        try:
            if self._runner:
                await self._runner
        finally:
            await self.engine.close()
