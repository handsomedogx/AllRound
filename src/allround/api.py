"""Loopback-only console for one Windows desktop and one durable queue."""

import json
import re
import time
from collections.abc import Callable
from contextlib import asynccontextmanager
from pathlib import Path

from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse, Response, StreamingResponse
from starlette.routing import Route

from . import __version__
from .config import HOST, PORT, Settings
from .engine import LOCAL_TASKS, SAFE_APPS, WindowsEngine
from .tasks import TaskStore
from .worker import Worker

WEB = Path(__file__).with_name("dashboard")
ALLOWED_HOSTS = {f"{HOST}:{PORT}", f"localhost:{PORT}"}
MAX_BODY = 24 * 1024


def problem(message: str, status: int) -> JSONResponse:
    return JSONResponse({"error": message}, status_code=status)


def console_error(request: Request, mode: str) -> JSONResponse | None:
    if request.headers.get("x-allround") != "1":
        return problem("缺少控制台请求标记。", 403)
    if request.headers.get("x-allround-mode") != mode:
        return problem("运行模式已变化，请刷新后再试。", 409)
    return None


class ConsoleBoundary:
    """Block cross-origin writes and non-local Host names. Never enable CORS."""

    def __init__(self, app, mode: str):
        self.app, self.mode = app, mode

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        request = Request(scope, receive)
        headers = request.headers
        host = headers.get("host")
        # A bookmark or a link from another site may open the public shell.
        # Only the same-origin page itself may fetch or submit task data.
        home = (
            request.method == "GET"
            and scope["path"] == "/"
            and headers.get("sec-fetch-mode") == "navigate"
        )
        if host not in ALLOWED_HOSTS or (
            not home
            and (
                headers.get("origin", f"http://{host}") != f"http://{host}"
                or headers.get("sec-fetch-site", "none") not in ("none", "same-origin")
            )
        ):
            return await problem("仅允许本机控制台访问。", 403)(scope, receive, send)
        if request.method == "POST":
            if error := console_error(request, self.mode):
                return await error(scope, receive, send)
            if headers.get("content-type", "").split(";")[0].strip().lower() != "application/json":
                return await problem("仅接收 JSON。", 415)(scope, receive, send)
            data = bytearray()
            async for part in request.stream():
                if len(data) + len(part) > MAX_BODY:
                    return await problem("请求过大。", 413)(scope, receive, send)
                data.extend(part)
            try:
                body = json.loads(data.decode("utf-8"))
            except (ValueError, UnicodeError, RecursionError):
                body = None
            if not isinstance(body, dict):
                return await problem("请发送有效的 JSON 对象。", 400)(scope, receive, send)
            request.state.payload = body

        async def protected_send(message):
            if message["type"] == "http.response.start":
                message["headers"].extend(
                    [
                        (b"cache-control", b"no-store"),
                        (b"x-content-type-options", b"nosniff"),
                        (b"referrer-policy", b"no-referrer"),
                        (b"permissions-policy", b"microphone=(), camera=(), geolocation=()"),
                        (
                            b"content-security-policy",
                            (
                                b"default-src 'self'; img-src 'self' data:; "
                                b"base-uri 'none'; object-src 'none'; frame-ancestors 'none'; form-action 'self'"
                            ),
                        ),
                    ]
                )
            await send(message)

        await self.app(scope, receive, protected_send)


def create_app(
    settings: Settings,
    shutdown: Callable[[], None] | None = None,
    engine: WindowsEngine | None = None,
) -> Starlette:
    preview_available = settings.live and settings.record_reasoning
    engine = engine or WindowsEngine(
        live=settings.live,
        data_dir=settings.data_dir,
        base_url=settings.base_url,
        model=settings.model,
        token=settings.token,
        record_reasoning=settings.record_reasoning,
    )

    @asynccontextmanager
    async def lifespan(app):
        store = TaskStore(settings.data_dir / "tasks.sqlite3")
        worker = Worker(store, engine, settings.timeout_s, preview_enabled=preview_available)
        app.state.worker = worker
        app.state.started = time.monotonic()
        try:
            worker.start()
            yield
        finally:
            try:
                await worker.close()
            finally:
                store.close()

    async def status(request):
        worker = request.app.state.worker
        active = worker.store.active_task()
        if active:
            active["events"] = worker.store.events(active["id"])
            active["stopping"] = worker.stopping_id == active["id"]
        latest = worker.store.list_recent(1)
        if latest:
            latest[0]["title"] = worker.store.conversation_title(latest[0]["conversation_id"])
            if active:
                active["title"] = latest[0]["title"]
        ready = worker.ready
        detail = "已启用模型和桌面操作" if settings.live else "内置指令可用"
        return JSONResponse(
            {
                "app": "AllRound",
                "app_version": __version__,
                "mode": settings.mode,
                "preview_available": preview_available,
                "device": "windows",
                "engine": "MiniSkydive",
                "version": engine.version,
                "model": settings.model or None,
                "ready": ready,
                "detail": detail if ready else "任务服务未就绪，请重启。",
                "screen": engine.screen_size(),
                "uptime_s": int(time.monotonic() - request.app.state.started),
                "queue": worker.store.counts(),
                "active_task": active,
                "stopping_id": worker.stopping_id,
                "latest_task": latest[0] if latest else None,
                "last_finished_task": worker.store.last_finished_task(),
            }
        )

    async def companion_stream(request: Request):
        if error := console_error(request, settings.mode):
            return error
        worker = request.app.state.worker
        if worker.preview is None:
            return problem("当前模式未启用模型实时预览。", 403)
        if not worker.ready:
            return problem("任务服务未就绪。", 503)
        if request.method == "HEAD":
            return Response(media_type="text/event-stream")
        return StreamingResponse(
            worker.preview.stream(),
            media_type="text/event-stream",
            headers={"X-Accel-Buffering": "no"},
        )

    async def conversations(request: Request):
        raw = request.query_params.get("page", "1")
        if not (raw.isascii() and raw.isdecimal() and len(raw) <= 9 and int(raw) > 0):
            return problem("无效的会话页码。", 400)
        query = request.query_params.get("q", "").strip()
        if len(query) > 2000:
            return problem("搜索内容过长。", 400)
        page = int(raw)
        items = request.app.state.worker.store.conversations(
            limit=41, offset=(page - 1) * 40, query=query
        )
        return JSONResponse({"conversations": items[:40], "page": page, "has_more": len(items) > 40})

    async def conversation(request: Request):
        cid = request.path_params["conversation_id"]
        store = request.app.state.worker.store
        title = store.conversation_title(cid)
        if title is None:
            return problem("该会话不存在，或属于另一种运行模式。", 404)
        before = request.query_params.get("before")
        turns = store.conversation(cid, before=before, limit=31)
        return JSONResponse(
            {"id": cid, "title": title, "tasks": turns[-30:], "has_more": len(turns) > 30}
        )

    async def rename_conversation(request: Request):
        cid = request.path_params["conversation_id"]
        if not re.fullmatch("[0-9a-f]{32}", cid):
            return problem("无效的会话编号。", 400)
        try:
            title = request.app.state.worker.store.rename_conversation(
                cid, request.state.payload.get("title")
            )
        except ValueError as exc:
            return problem(str(exc), 400)
        if title is None:
            return problem("未找到该会话。", 404)
        return JSONResponse({"id": cid, "title": title})

    async def delete_conversation(request: Request):
        cid = request.path_params["conversation_id"]
        if not re.fullmatch("[0-9a-f]{32}", cid):
            return problem("无效的会话编号。", 400)
        if request.state.payload.get("confirm") is not True:
            return problem("请先确认删除该会话及全部任务记录。", 400)
        store = request.app.state.worker.store
        if not store.delete_conversation(cid):
            if store.conversation_title(cid) is None:
                return problem("未找到该会话。", 404)
            return problem("会话中仍有执行中或排队的任务，请等待结束后再删除。", 409)
        return JSONResponse({"id": cid, "deleted": True})

    async def tasks(request: Request):
        worker = request.app.state.worker
        if request.method in ("GET", "HEAD"):
            page_size = 20
            raw = request.query_params.get("page", "1")
            page = int(raw) if len(raw) <= 19 and raw.isascii() and raw.isdecimal() else 0
            offset = (page - 1) * page_size
            if page < 1 or offset > 2**63 - 1:
                return problem("页码必须是有效的正整数。", 400)
            state = request.query_params.get("status") or None
            counts = worker.store.counts()
            if state is not None and state not in counts:
                return problem("无效的任务状态。", 400)
            total = counts[state] if state else sum(counts.values())
            items = worker.store.list_recent(page_size, status=state, offset=offset)
            return JSONResponse({"tasks": items, "page": page, "page_size": page_size, "total": total})
        payload = request.state.payload
        return enqueue(worker, payload.get("text"), payload.get("conversation_id"))

    def enqueue(worker: Worker, text, conversation_id=None):
        if not isinstance(text, str) or not text.strip():
            return problem("请输入任务内容。", 400)
        text = text.strip()
        if len(text) > 2000 or any(0xD800 <= ord(ch) <= 0xDFFF for ch in text) or "\x00" in text:
            return problem("请提交 2000 字以内的有效文本。", 400)
        if not settings.live and text not in LOCAL_TASKS and text not in SAFE_APPS:
            return problem(
                "本地模式只支持内置指令。自由文字任务请先配置模型并运行 start-live.bat。", 422
            )
        if not worker.ready:
            return problem("服务正在停止，暂时不能提交任务。", 503)
        if worker.store.counts()["queued"] >= 50:
            return problem("排队任务已满，请稍后再试。", 429)
        try:
            task = worker.submit(text, conversation_id)
        except ValueError as exc:
            return problem(str(exc), 400)
        return JSONResponse(task, status_code=202)

    async def task_action(request: Request):
        worker = request.app.state.worker
        task_id = request.path_params["task_id"]
        task = worker.store.get(task_id)
        if not task:
            return problem("未找到该任务。", 404)
        if request.method in ("GET", "HEAD"):
            task["events"] = worker.store.events(task_id)
            task["stopping"] = worker.stopping_id == task_id
            return JSONResponse(task)
        if request.url.path.endswith("/cancel"):
            if not worker.cancel(task_id):
                return problem("该任务已结束。", 409)
            task = worker.store.get(task_id)
            task["stopping"] = worker.stopping_id == task_id
            return JSONResponse(task, status_code=202 if task["stopping"] else 200)
        if task["status"] in ("running", "queued"):
            return problem("请等待当前任务结束。", 409)
        return enqueue(worker, task["text"], task["conversation_id"])

    async def event_reasoning(request: Request):
        if error := console_error(request, settings.mode):
            return error
        task_id = request.path_params["task_id"]
        raw = request.path_params["event_id"]
        if re.fullmatch("[1-9][0-9]{0,18}", raw):
            value = request.app.state.worker.store.reasoning(task_id, int(raw))
            if value is not None:
                return JSONResponse({"reasoning": value})
        return problem("未找到该任务对应的模型记录。", 404)

    async def stop(request):
        if not shutdown:
            return problem("当前运行环境不支持远程停止。", 409)
        worker = request.app.state.worker
        if request.state.payload.get("only_if_idle") and worker.busy:
            return problem("请等待队列完成，或先手动停止服务。", 409)
        worker.request_stop()
        shutdown()
        return JSONResponse({"status": "stopping"})

    async def static(request):
        return FileResponse(WEB / (request.url.path[1:] or "index.html"))

    return Starlette(
        lifespan=lifespan,
        middleware=[Middleware(ConsoleBoundary, mode=settings.mode)],
        routes=[
            Route("/", static),
            Route("/style.css", static),
            Route("/app.js", static),
            Route("/api/status", status),
            Route("/api/companion/stream", companion_stream),
            Route("/api/conversations", conversations),
            Route("/api/conversations/{conversation_id}", conversation),
            Route("/api/conversations/{conversation_id}/rename", rename_conversation, methods=["POST"]),
            Route("/api/conversations/{conversation_id}/delete", delete_conversation, methods=["POST"]),
            Route("/api/tasks", tasks, methods=["GET", "POST"]),
            Route("/api/tasks/{task_id}", task_action),
            Route("/api/tasks/{task_id}/events/{event_id}/reasoning", event_reasoning),
            Route("/api/tasks/{task_id}/cancel", task_action, methods=["POST"]),
            Route("/api/tasks/{task_id}/retry", task_action, methods=["POST"]),
            Route("/api/shutdown", stop, methods=["POST"]),
        ],
    )
