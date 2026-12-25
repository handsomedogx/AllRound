"""Human-readable desktop state shared by the bar and the history window."""

from datetime import UTC, datetime

STATES = {
    "queued": ("排队中", "amber"),
    "running": ("执行中", "cyan_text"),
    "stopping": ("停止中", "amber"),
    "completed": ("已完成", "emerald"),
    "failed": ("已失败", "rose"),
    "cancelled": ("已取消", "secondary"),
    "interrupted": ("已中断", "amber"),
    "idle": ("待命", "emerald"),
    "offline": ("未连接", "rose"),
}


def terminal(snapshot):
    # A finished task can be older in submission order than the one cancelled
    # behind it. Never use a successful action event as a terminal signal.
    if "last_finished_task" in snapshot:
        return snapshot["last_finished_task"]
    latest = snapshot.get("latest_task")
    return latest if latest and latest["status"] not in ("queued", "running") else None


def state_of(snapshot):
    if not snapshot.get("ready", True):
        return "offline"
    active = snapshot.get("active_task")
    if active:
        return "stopping" if active.get("stopping") or snapshot.get("stopping_id") else "running"
    if snapshot.get("queue", {}).get("queued"):
        return "queued"
    finished = terminal(snapshot)
    return finished["status"] if finished else "idle"


def local_time(iso: str | None, fmt="%H:%M:%S") -> str:
    return datetime.fromisoformat(iso).astimezone().strftime(fmt) if iso else ""


def duration(start: str | None) -> str:
    if not start:
        return ""
    seconds = max(0, int((datetime.now(UTC) - datetime.fromisoformat(start)).total_seconds()))
    return f"{seconds // 60:02d}:{seconds % 60:02d}"


def progress_message(active: dict) -> str:
    if active.get("stopping"):
        return "正在停止，等待当前操作结束"
    events = active.get("events", [])
    if not events:
        return "正在启动任务"
    if events[-1]["kind"] == "success":
        return "操作已执行，等待任务确认"
    return events[-1]["message"]
