"""Run one task at a time, limited to the devices selected at submission."""

import asyncio
import logging
from collections.abc import Awaitable, Callable, Sequence
from contextlib import suppress
from typing import Protocol
from uuid import uuid4

from skydive_agent.types import ScreenFrame

from . import task_files, web_files
from .model_calls import ModelCallback
from .operation import DetailReporter
from .preview import ModelPreview, ModelPreviewCallback
from .tasks import TaskStore, validate_target

log = logging.getLogger(__name__)
_TIMEOUT = "任务超时，请核对实际执行结果。"
_INTERRUPTED = "服务已停止，请核对结果后再重试。"
FOLLOWUP = "已收到微信补充要求，将结合本轮进度继续。"


class Engine(Protocol):
    async def run(
        self,
        text: str,
        *,
        history: list[dict],
        report: Callable[[str, str], None],
        on_model_call: ModelCallback,
        on_model_preview: ModelPreviewCallback | None = None,
        target: str = "windows",
        serial: str = "",
        attachment_images: Sequence[ScreenFrame] = (),
    ) -> str: ...
    async def close(self) -> None: ...


class Worker:
    def __init__(
        self, store: TaskStore, engine: Engine, timeout_s: float, *,
        preview_enabled: bool = True, desktop_only: bool = False,
    ):
        self.store, self.engine, self.timeout_s = store, engine, timeout_s
        self._desktop_only = desktop_only
        self.preview = ModelPreview() if preview_enabled else None
        self._event = asyncio.Event()
        self._runner: asyncio.Task | None = None
        self._pruner: asyncio.Task | None = None
        self._active: asyncio.Task | None = None
        self._current: str | None = None
        self._requested_end: tuple[str, str | None] | None = None
        self._closing = False
        self.prepare_text: Callable[[dict], str] | None = None
        self.prepare_attachments: Callable[[dict], Awaitable[tuple[str, list[ScreenFrame]]]] | None = None
        self.check_task: Callable[[dict], None] | None = None
        self.on_progress: Callable[[str, str, str], None] | None = None

    def _progress(self, task_id: str, kind: str, summary: str) -> None:
        if self.on_progress is not None:
            try:
                self.on_progress(task_id, kind, summary)
            except Exception:  # noqa: BLE001 - progress is never required to run or complete a task
                log.warning("Could not report task status")

    def start(self) -> None:
        self.store.recover()
        self._event.set()
        self._runner = asyncio.create_task(self._loop(), name="desktop-queue")
        if not self._desktop_only:
            self._pruner = asyncio.create_task(self._prune_web_files(), name="web-cleanup")

    async def _prune_web_files(self) -> None:
        while True:
            with suppress(OSError, ValueError):
                await asyncio.to_thread(task_files.prune, self.store.web_root, self.store.active_web_files())
            await asyncio.sleep(3600)

    def set_preview(self, enabled: bool) -> None:
        if enabled and self.preview is None:
            self.preview = ModelPreview()
        elif not enabled and self.preview is not None:
            self.preview.close()
            self.preview = None

    @property
    def closing(self) -> bool:
        return self._closing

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

    def submit(
        self, text: str, conversation_id: str | None = None, *, target: str = "windows", serial: str = ""
    ) -> dict:
        if not self.ready:
            raise RuntimeError("任务服务未就绪")
        task = self.store.enqueue(text, conversation_id, target=target, serial=serial)
        self.wake()
        return task

    async def submit_web_files(
        self, text: str, conversation_id: str | None, attachments: list, retry_id: str = "",
        *, authorized: Callable[[], bool] | None = None,
    ) -> dict:
        """Publish a job only once its complete, private input directory is ready."""
        root, task_id = self.store.web_root, uuid4().hex
        original = self.store.web_manifest(retry_id) if retry_id else []
        staging = asyncio.create_task(
            asyncio.to_thread(web_files.stage, root, task_id, attachments, retry_id, original)
        )
        try:
            manifest = await asyncio.shield(staging)
        except asyncio.CancelledError:
            # Filesystem writes in a background thread can outlive the request.
            with suppress(ValueError):
                await staging
                await asyncio.to_thread(task_files.cleanup, root, task_id)
            raise
        try:
            if authorized is not None and not authorized():
                raise PermissionError("登录已失效，请重新登录。")
            if not self.ready:
                raise ValueError("服务正在停止，暂时不能提交任务。")
            if self.store.counts()["queued"] >= 50:
                raise ValueError("排队任务已满，请稍后再试。")
            task = self.store.enqueue(text, conversation_id, _id=task_id, web_attachments=manifest)
        except BaseException:
            with suppress(ValueError):
                await asyncio.to_thread(task_files.cleanup, root, task_id)
            raise
        self.wake()
        return task

    def wake(self) -> None:
        """Notify the single consumer after a durable task submission."""
        self._event.set()

    def cancel(self, task_id: str) -> bool:
        if task_id == self._current:
            return self._stop_active("cancelled")
        item = self.store.get(task_id)
        return bool(item and item["status"] == "queued" and self.store.cancel(task_id))

    def follow_up(self, epoch: str, task_id: str) -> None:
        """Only steer the current WeChat turn when the same thread has new instructions."""
        if not self._current or self.store.wechat_epoch(self._current) != epoch:
            return
        item = self.store.get(self._current)
        queued = self.store.get(task_id)
        if queued and queued["status"] == "queued" and item["conversation_id"] == queued["conversation_id"]:
            self._stop_active("interrupted", FOLLOWUP)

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
        if self.check_task:
            self.check_task(item)
        target, serial = item["target"], item["serial"]
        try:
            validate_target(target, serial)
        except ValueError as exc:
            raise RuntimeError(str(exc)) from exc
        # Recovery can claim persisted work without going through the live-only HTTP checks.
        if self._desktop_only and target != "windows":
            raise RuntimeError("本地模式下无法执行手机或协同任务，请切换到模型模式。")
        # The persisted route also applies to restarts. Never let a stale or
        # invalid phone selection silently become a desktop action.
        route = {} if target == "windows" else {"target": target, "serial": serial}
        wechat = self.store.wechat_epoch(task_id) is not None
        history = self.store.conversation(
            item["conversation_id"], before=task_id, limit=8, skip_media_receipts=wechat
        )
        text = self.prepare_text(item) if self.prepare_text else item["text"]
        if item.get("attachments"):
            if self._desktop_only or target != "windows":
                raise RuntimeError("网页附件仅支持 Windows 模型任务。")
            try:
                note, images = await asyncio.to_thread(
                    web_files.references, self.store.web_root, task_id, self.store.web_manifest(task_id)
                )
            except ValueError as exc:
                raise RuntimeError("网页附件不可用，请重新上传。") from exc
            text += note
            if images:
                route["attachment_images"] = images
        elif wechat and self.prepare_attachments and self.store.wechat_files(task_id):
            note, images = await self.prepare_attachments(item)
            text += note
            if images:
                route["attachment_images"] = images
        if wechat and history and history[-1]["error"] == FOLLOWUP:
            # Retain the original request across consecutive interruptions, including its tail.
            previous = []
            for turn in reversed(history):
                if turn["status"] != "interrupted" or turn["error"] != FOLLOWUP:
                    break
                previous.append(turn["text"])
            text = (
                "用户在执行中补充了要求。请结合下列原请求和已确认的操作，先检查当前进度，"
                "避免重做。新消息优先，若要求停止、改做其他任务或仅询问进度，按新消息处理。\n"
                + "\n".join(reversed(previous)) + "\n用户最新消息\n" + text
            )

        def report(kind: str, message: str, *, detail=None) -> None:
            self.store.add_event(task_id, kind, message, detail=detail)
            self._progress(task_id, kind, message)

        def record_model(summary: str, reasoning: str | None, *, detail=None) -> None:
            self.store.add_event(task_id, "model", summary, reasoning=reasoning, detail=detail)

        def screenshot(frame):
            if not self.store.add_event(task_id, "screenshot", "手机截图已添加到对话", detail=frame):
                raise RuntimeError("手机截图保存失败。")
            self._progress(task_id, "screenshot", "手机截图已添加到对话")

        return await self.engine.run(
            text,
            history=history,
            report=DetailReporter(report, screenshot=screenshot),
            on_model_call=DetailReporter(record_model),
            on_model_preview=on_preview,
            **route,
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
                self._progress(item["id"], "finish", status)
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
            if self._pruner:
                self._pruner.cancel()
                await asyncio.gather(self._pruner, return_exceptions=True)
            if self._runner:
                await self._runner
        finally:
            await self.engine.close()
