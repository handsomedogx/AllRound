"""WeChat typing and native ClawBot tool events, scoped to one local task."""

import asyncio
import time
from contextlib import suppress
from uuid import UUID, uuid4

_TARGETS = {"windows": "电脑任务", "android": "手机任务", "cooperative": "协同任务"}
_OPERATIONS = (
    "双击", "右键点击", "点击", "滑动", "滚动", "移动鼠标", "拖动", "按键", "快捷键",
    "输入文字", "写入", "打开应用", "打开网页", "打开", "等待", "绘制",
)
_REFRESH = 5


class Progress:
    """Worker callbacks never wait for network I/O or expose task text to the status channel."""

    def __init__(self, task_id, target):
        self.run_id = str(UUID(task_id))
        self.target = _TARGETS[target]
        self.events = asyncio.Queue()
        self.finished = asyncio.Event()
        self.ended_at = None
        self.action = False
        self.failures = 0

    def update(self, kind, message):
        if self.finished.is_set():
            return
        if kind == "finish":
            status = {"completed": "completed", "failed": "failed"}.get(message, "blocked")
            self.events.put_nowait(("finish", status))
            self.ended_at = time.monotonic()
            self.finished.set()
        elif kind == "action":
            # Summaries may include coordinates. Only forward constant labels.
            label = next((name for name in _OPERATIONS if name in message), "设备操作")
            self.events.put_nowait(("start", label))
            self.action = True
        elif self.action and kind in ("success", "warning"):
            status = "completed" if kind == "success" else "failed"
            if kind == "warning" and ("已停止" in message or "中断" in message):
                status = "blocked"
            self.events.put_nowait(("end", status))
            self.action = False

    async def _typing(self, client, account, context):
        ticket = ""
        try:
            ticket = await client.ticket(*account, context)
            if not ticket:
                return
            while True:
                await client.typing(*account, ticket, True)
                try:
                    await asyncio.wait_for(self.finished.wait(), timeout=_REFRESH)
                    return
                except TimeoutError:
                    continue
        except Exception:  # noqa: BLE001 - typing is optional, the final reply is independent
            return
        finally:
            if ticket:
                with suppress(Exception):
                    await client.typing(*account, ticket, False)

    async def display(self, client, cfg, context):
        account = (cfg.base_url, cfg.token, cfg.owner)
        typing = asyncio.create_task(self._typing(client, account, context), name="wechat-typing")
        task = (uuid4().hex, self.target)
        action = None

        async def publish(call, status=None):
            if self.failures >= 3:
                return
            try:
                await client.progress(*account, context, self.run_id, *call, status)
                self.failures = 0
            except Exception:  # noqa: BLE001 - some WeChat clients only support text
                self.failures += 1

        try:
            await publish(task)
            while True:
                kind, value = await self.events.get()
                if action:
                    await publish(action, "unknown" if kind == "start" else value)
                    action = None
                if kind == "start":
                    # Slow links must not replay an entire backlog after the task finishes.
                    if self.ended_at and time.monotonic() - self.ended_at > 2:
                        continue
                    action = (uuid4().hex, value)
                    await publish(action)
                elif kind == "finish":
                    await publish(task, value)
                    return
        finally:
            if not self.finished.is_set():
                typing.cancel()
            await asyncio.gather(typing, return_exceptions=True)
