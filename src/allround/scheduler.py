"""Local wall-clock schedules for the existing workstation queue."""

import asyncio
import logging
import re
import sqlite3
from datetime import date, datetime, time, timedelta

from .engine import LOCAL_TASKS, SAFE_APPS
from .tasks import ScheduleQueueFull, validate_target
from .worker import Worker

log = logging.getLogger(__name__)


def _now() -> datetime:
    # Store wall times without a fixed UTC offset. Calendar jobs track the workstation clock.
    return datetime.now().replace(microsecond=0)


def _config(data: dict, live: bool) -> dict:
    name, text = data.get("name"), data.get("text")
    if not isinstance(name, str) or not name.isprintable() or not 1 <= len(name.strip()) <= 80:
        raise ValueError("请输入 1 到 80 个字的定时任务名称。")
    if (not isinstance(text, str) or not 1 <= len(text.strip()) <= 2000
            or any(ch == "\x00" or 0xD800 <= ord(ch) <= 0xDFFF for ch in text)):
        raise ValueError("请输入 1 到 2000 个字的有效任务内容。")
    text = text.strip()
    target, serial = data.get("target", "windows"), data.get("serial", "")
    validate_target(target, serial)
    if not live and (target != "windows" or (text not in LOCAL_TASKS and text not in SAFE_APPS)):
        raise ValueError("本地模式只支持电脑内置指令，请先启动模型模式。")

    frequency = data.get("frequency")
    if frequency not in ("once", "daily", "weekly", "interval"):
        raise ValueError("请选择有效的执行频率。")
    day, clock = data.get("date", ""), data.get("time", "")
    weekdays, minutes = data.get("weekdays", []), data.get("interval_minutes", 0)
    if (not isinstance(weekdays, list) or len(weekdays) > 7
            or any(type(value) is not int or not 1 <= value <= 7 for value in weekdays)
            or len(set(weekdays)) != len(weekdays) or bool(weekdays) != (frequency == "weekly")):
        raise ValueError("每周任务需要选择至少一个有效的星期，不能重复。")
    if frequency == "interval" and (type(minutes) is not int or not 1 <= minutes <= 525600):
        raise ValueError("间隔任务需要填写 1 到 525600 之间的整数分钟。")
    if frequency != "interval" and (type(minutes) is not int or minutes != 0):
        raise ValueError("只有间隔任务可以指定重复间隔。")
    if frequency == "once":
        try:
            if not isinstance(day, str) or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", day):
                raise ValueError
            date.fromisoformat(day)
        except ValueError:
            raise ValueError("请选择有效的执行日期。") from None
    elif day != "":
        raise ValueError("只有单次任务可以指定日期。")
    if frequency != "interval":
        if not isinstance(clock, str) or not re.fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", clock):
            raise ValueError("请按 24 小时制填写执行时间，例如 09:30。")
    elif clock != "":
        raise ValueError("间隔任务不需要填写时间。")
    return {
        "name": name.strip(), "text": text, "target": target, "serial": serial, "frequency": frequency,
        "date": day, "time": clock, "weekdays": sorted(weekdays), "interval_minutes": minutes,
    }


def _next(config: dict, now: datetime, *, due: str = "") -> str:
    """Find the first future occurrence, skipping all but one missed execution."""
    frequency = config["frequency"]
    if frequency == "once":
        if due:
            return ""
        candidate = datetime.fromisoformat(config["date"] + "T" + config["time"])
        if candidate <= now:
            raise ValueError("单次任务的执行时间已过，请选择未来的时间。")
    elif frequency == "interval":
        period = timedelta(minutes=config["interval_minutes"])
        anchor = datetime.fromisoformat(due) if due else now
        candidate = anchor + ((now - anchor) // period + 1) * period
    else:
        candidate = datetime.combine(now.date(), time.fromisoformat(config["time"]))
        if candidate <= now:
            candidate += timedelta(days=1)
        if frequency == "weekly":
            offset = min((day - candidate.isoweekday()) % 7 for day in config["weekdays"])
            candidate += timedelta(days=offset)
    return candidate.isoformat(timespec="seconds")


class Scheduler:
    def __init__(self, worker: Worker, live: bool):
        self.worker = worker
        self.store = worker.store
        self.live = live
        self._runner: asyncio.Task | None = None

    def start(self) -> None:
        if self._runner is None or self._runner.done():
            self._runner = asyncio.create_task(self._loop(), name="scheduled-tasks")

    async def close(self) -> None:
        if self._runner is not None:
            self._runner.cancel()
            await asyncio.gather(self._runner, return_exceptions=True)
            self._runner = None

    async def _loop(self) -> None:
        while True:
            try:
                self.tick()
            except sqlite3.Error:
                log.warning("定时任务数据库暂时不可用，将稍后重试。")
            # Recheck wall time after sleep/clock changes, even with no UI connected.
            await asyncio.sleep(1)

    def tick(self) -> None:
        if not self.worker.ready:
            return
        now = _now()
        timestamp = now.isoformat(timespec="seconds")
        for entry in self.store.schedules(due=timestamp):
            try:
                config = _config(entry["config"], self.live)
                following = _next(config, now, due=entry["next_run"])
            except ValueError:
                # A stale or incompatible persisted target must never fall back to the desktop.
                self.store.advance_schedule(entry, "")
                continue
            try:
                if self.store.advance_schedule(entry, following, run_at=timestamp):
                    self.worker.wake()
            except ScheduleQueueFull:
                # The bounded queue is full. Leave the original due time intact for the next poll.
                return

    def _edit(self, data: dict) -> None:
        action = data.get("action")
        if action not in ("save", "delete", "pause", "resume", "run"):
            raise ValueError("未知的定时任务操作。")
        key = data.get("id", "")
        creating = action == "save" and key == ""
        if not creating and (not isinstance(key, str) or not re.fullmatch("[a-f0-9]{32}", key)):
            raise ValueError("定时任务编号无效。")
        now = _now()
        if action == "save":
            enabled = data.get("enabled", True)
            if type(enabled) is not bool:
                raise ValueError("请检查定时任务的启用开关。")
            config = _config(data, self.live)
            self.store.save_schedule(key, config, _next(config, now) if enabled else "")
            return
        if action == "delete":
            self.store.delete_schedule(key)
            return
        entries = self.store.schedules(schedule_id=key)
        if not entries:
            raise ValueError("定时任务不存在，请刷新列表。")
        entry = entries[0]
        next_run = entry["next_run"]
        run_at = ""
        if action == "pause":
            next_run = ""
        elif action == "resume":
            config = _config(entry["config"], self.live)
            next_run = next_run or _next(config, now)
        else:
            if not self.worker.ready:
                raise RuntimeError("任务服务未就绪。")
            _config(entry["config"], self.live)
            # Explicit runs are independent of the recurring schedule, including when paused.
            run_at = now.isoformat(timespec="seconds")
        if not self.store.advance_schedule(entry, next_run, run_at=run_at):
            raise ValueError("定时任务已变更，请刷新列表。")
        if run_at:
            self.worker.wake()

    def handle(self, data: dict | None = None) -> dict:
        try:
            if data is not None:
                if not isinstance(data, dict):
                    raise ValueError("定时任务参数无效。")
                self._edit(data)
            schedules = []
            for entry in self.store.schedules():
                history = entry["history"]
                last = history[0] if history else {}
                schedules.append({
                    **entry["config"], "id": entry["id"], "enabled": bool(entry["next_run"]),
                    "next_run": entry["next_run"], "history": history,
                    "last_task_id": last.get("task_id", ""), "last_status": last.get("status", ""),
                    "last_run": last.get("run", ""),
                })
            return {"schedules": schedules}
        except sqlite3.Error:
            raise RuntimeError("无法读写定时任务，请稍后重试。") from None
