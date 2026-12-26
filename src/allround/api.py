"""Local workstation and optional authenticated remote task console."""

import asyncio
import json
import re
import subprocess
import time
from collections.abc import Callable
from contextlib import asynccontextmanager
from dataclasses import asdict, replace

from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse, Response, StreamingResponse
from starlette.routing import Route, WebSocketRoute

from . import __version__
from .config import HOST, PORT, ModelConfig, ModelProfiles, Settings
from .engine import LOCAL_TASKS, SAFE_APPS, VISION_CHECK, WindowsEngine, test_model_connection
from .mail_imap import MailError
from .mail_service import MailService
from .mirror import serve_mirror
from .phone_power import PhonePanel
from .phone_registry import PhoneRegistry
from .remote import WEB, RemoteAccess
from .scheduler import Scheduler
from .tasks import ConversationsBusy, TaskStore
from .wechat_client import WeChatError
from .wechat_service import WeChatService
from .worker import Worker
from .workstation import BarPreference, PreviewPreference

ALLOWED_HOSTS = {f"{HOST}:{PORT}", f"localhost:{PORT}"}
MAX_BODY = 24 * 1024
MAX_UPLOAD_BODY = 23 * 1024 * 1024  # 16 MiB of files in base64, plus JSON.


def problem(message: str, status: int) -> JSONResponse:
    return JSONResponse({"error": message}, status_code=status)


def console_error(request: Request, mode: str) -> JSONResponse | None:
    if request.headers.get("x-allround") != "1":
        return problem("缺少控制台请求标记。", 403)
    if request.headers.get("x-allround-mode") != mode:
        return problem("工作站已变化，请刷新后再试。", 409)
    return None


class ConsoleBoundary:
    """Check the listener, origin and session before reading a request body."""

    def __init__(self, app, mode: str):
        self.app, self.mode = app, mode

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)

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

        await self.dispatch(scope, receive, protected_send)

    async def dispatch(self, scope, receive, send):
        request = Request(scope, receive)
        headers = request.headers
        host = headers.get("host")
        gate = scope.get("allround.remote")
        # A bookmark or a link from another site may open the public shell.
        # Only the same-origin page itself may fetch or submit task data.
        home = (
            request.method == "GET"
            and scope["path"] == "/"
            and headers.get("sec-fetch-mode") == "navigate"
        )
        if gate:
            if response := gate.check(request):
                return await response(scope, receive, send)
        elif host not in ALLOWED_HOSTS or any(
            name in headers for name in ("forwarded", "x-forwarded-for", "x-forwarded-proto", "cf-connecting-ip")
        ) or (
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
            limit = MAX_UPLOAD_BODY if scope["path"] == "/api/tasks" else MAX_BODY
            data = bytearray()
            async for part in request.stream():
                if len(data) + len(part) > limit:
                    return await problem("请求过大。", 413)(scope, receive, send)
                data.extend(part)
            try:
                body = json.loads(data.decode("utf-8"))
            except (ValueError, UnicodeError, RecursionError):
                body = None
            if not isinstance(body, dict):
                return await problem("请发送有效的 JSON 对象。", 400)(scope, receive, send)
            if len(data) > MAX_BODY:
                files = body.get("attachments")
                encoded = sum(
                    len(item["data"]) for item in files
                    if isinstance(item, dict) and isinstance(item.get("data"), str)
                ) if isinstance(files, list) else 0
                if len(data) - encoded > MAX_BODY:
                    return await problem("请求过大。", 413)(scope, receive, send)
            del data
            request.state.payload = body
            if gate:
                # The owner may have stopped the tunnel or rotated the code during an upload.
                if response := gate.check(request):
                    return await response(scope, receive, send)
                if scope["path"] in ("/api/login", "/api/logout"):
                    return await gate.authenticate(request)(scope, receive, send)

        await self.app(scope, receive, send)


def create_app(
    settings: Settings,
    shutdown: Callable[[], None] | None = None,
    engine: WindowsEngine | None = None,
    show_bar: Callable[[], None] | None = None,
) -> Starlette:
    model_test = asyncio.Lock()
    bar_change = asyncio.Lock()
    bar = BarPreference.load(settings.data_root)
    preview = PreviewPreference.load(settings.data_root)
    registry = PhoneRegistry(settings.data_root)
    engine = engine or WindowsEngine(
        live=settings.live,
        data_dir=settings.data_dir,
        base_url=settings.base_url,
        model=settings.model,
        token=settings.token,
        record_reasoning=settings.record_reasoning,
    )

    def start_services(state):
        # Queue recovery, timers and inboxes must all wait for the first valid profile.
        state.worker.start()
        state.scheduler.start()
        state.mail.start()
        if state.wechat:
            state.wechat.start()
        if settings.live:
            state.remote.restore()

    @asynccontextmanager
    async def lifespan(app):
        store = TaskStore(settings.data_dir / "tasks.sqlite3")
        worker = Worker(
            store, engine, settings.timeout_s,
            preview_enabled=bool(settings.model) and settings.live and settings.record_reasoning,
            desktop_only=not settings.live,
        )
        app.state.worker = worker
        app.state.phone_panel = PhonePanel()
        app.state.mirrors = set()
        app.state.remote = RemoteAccess(app, settings.data_root)
        scheduler = app.state.scheduler = Scheduler(worker, live=settings.live)
        app.state.started = time.monotonic()
        mail = app.state.mail = MailService(settings, worker)
        wechat = app.state.wechat = WeChatService(settings, worker) if settings.live else None
        try:
            if not settings.needs_setup:
                start_services(app.state)
            yield
        finally:
            try:
                await app.state.remote.stop()
                await app.state.remote.installer.close()
                await scheduler.close()
                if wechat:
                    await wechat.close()
                await mail.close()
                await worker.close()
                await asyncio.to_thread(app.state.phone_panel.close)
            finally:
                store.close()

    async def status(request):
        selected_id = request.query_params.get("conversation_id")
        if selected_id is not None and not re.fullmatch("[0-9a-f]{32}", selected_id):
            return problem("无效的会话编号。", 400)
        worker = request.app.state.worker
        active = worker.store.active_task()
        if active:
            active["events"] = worker.store.events(active["id"])
            active["stopping"] = worker.stopping_id == active["id"]
        recent = worker.store.list_recent(1)
        latest = recent[0] if recent else None
        finished = worker.store.last_finished_task()
        # Share metadata lookups across status cards and the bar's current selection.
        ids = {task["conversation_id"] for task in (active, latest, finished) if task}
        if selected_id:
            ids.add(selected_id)
        info = {cid: worker.store.conversation_info(cid) for cid in ids}
        for task in (active, latest, finished):
            if task and (meta := info[task["conversation_id"]]):
                task["archived"] = meta["archived"]
                task["title"] = meta["title"]
        selected = None
        if selected_id:
            meta = info[selected_id]
            selected = (
                {"id": selected_id, "title": meta["title"], "archived": meta["archived"]}
                if meta else {"id": selected_id, "missing": True}
            )
        ready = worker.ready
        needs_setup = settings.needs_setup and not worker.closing
        detail = "可选择 Windows、手机或协同" if ready else "任务服务未就绪，请重启。"
        return JSONResponse(
            {
                "app": "AllRound",
                "app_version": __version__,
                "mode": settings.mode,
                "remote": "allround.remote" in request.scope,
                "web_attachments": settings.live,
                "tunnel_running": request.app.state.remote.running,
                "bar_enabled": bar.bar_enabled,
                "preview_enabled": preview.preview_enabled,
                "preview_available": worker.preview is not None,
                "device": active["target"] if active else "windows",
                "engine": "MiniSkydive",
                "version": engine.version,
                "model": settings.model or None,
                "ready": ready,
                "needs_setup": needs_setup,
                "detail": "请先保存模型配置。" if needs_setup else detail,
                "screen": engine.screen_size(),
                "uptime_s": int(time.monotonic() - request.app.state.started),
                "queue": worker.store.counts(),
                "active_task": active,
                "stopping_id": worker.stopping_id,
                "latest_task": latest,
                "last_finished_task": finished,
                "selected_conversation": selected,
            }
        )

    async def tunnel_settings(request: Request):
        if error := console_error(request, settings.mode):
            return error
        remote = request.app.state.remote
        action = ""
        try:
            if request.method == "POST":
                data = request.state.payload
                action = data.get("action")
                if action == "stop":
                    await remote.stop(manual=True)
                elif not settings.live or not request.app.state.worker.ready:
                    return problem("请先在本机配置模型并启动工作站。", 409)
                elif action in ("save", "clear"):
                    remote.configure(data)
                elif action == "install":
                    if remote.running or data.keys() != {"action"}:
                        return problem("请关闭远程访问后使用本机安装按钮。", 409)
                    remote.installer.start()
                elif action == "start":
                    remote.start(data.get("kind"))
                elif action not in ("rotate", "reveal"):
                    return problem("不支持的远程访问操作。", 400)
            return JSONResponse({"mode": settings.mode, **remote.status(action)})
        except ValueError as exc:
            return problem(str(exc), 409)

    async def model_settings(request: Request):
        nonlocal settings
        if error := console_error(request, settings.mode):
            return error
        worker = request.app.state.worker
        if worker.closing or (not worker.ready and not settings.needs_setup):
            return problem("服务正在停止。", 503)
        try:
            multi = request.query_params.get("profiles") == "1"
            profiles = ModelProfiles.load(settings.data_root)
            if settings.live and not settings.needs_setup and not profiles.items:
                current = ModelConfig(settings.base_url, settings.model, settings.token, settings.record_reasoning)
                profiles.activate("default", current)

            def response():
                return JSONResponse(profiles.public(settings.mode) if multi else profiles.active.public(settings.mode))

            if request.method in ("GET", "HEAD"):
                return response()
            data = request.state.payload
            key = data.get("profile_id") if multi else profiles.active_id
            if not isinstance(key, str) or (key and key not in profiles.items):
                return problem("配置不存在，请重新打开模型配置。", 409)
            testing = request.url.path.endswith("/test")
            if multi and data.get("delete") is True:
                if testing or not key or key == profiles.active_id:
                    return problem("请先启用其他模型，再删除这套配置。", 400)
                del profiles.items[key]
                profiles.save(settings.data_root)
                return response()
            edited = profiles.items.get(key, ModelConfig()).edit(data)
            if testing:
                if model_test.locked():
                    return problem("已有模型连接测试正在进行。", 409)
                async with model_test:
                    message = await test_model_connection(
                        base_url=edited.base_url, model=edited.model, token=edited.token
                    )
                return JSONResponse({"message": message})
            # No await between the busy check and applying the profile to the next job.
            if settings.live and not settings.needs_setup and worker.busy:
                return problem("仍有运行或排队中的任务，请等待队列空闲后再保存模型配置。", 409)
            profiles.activate(key, edited)
            if multi:
                profiles.save(settings.data_root)
            else:
                edited.save(settings.data_root)
            if settings.live:
                first_save = settings.needs_setup
                engine.configure_model(**asdict(edited))
                settings = replace(settings, **asdict(edited))
                worker.set_preview(edited.record_reasoning)
                if first_save:
                    start_services(request.app.state)
            return response()
        except ValueError as exc:
            return problem(str(exc), 400)
        except OSError:
            return problem("无法读写模型配置，请检查 Windows 用户和数据目录。", 500)

    async def mail_settings(request: Request):
        if error := console_error(request, settings.mode):
            return error
        mail = request.app.state.mail
        if request.method in ("GET", "HEAD"):
            return JSONResponse(mail.public())
        if not request.app.state.worker.ready:
            return problem("服务正在停止。", 503)
        try:
            payload = request.state.payload
            if request.url.path.endswith("/test"):
                return JSONResponse(await mail.test(payload))
            return JSONResponse(mail.save(payload))
        except ValueError as exc:
            return problem(str(exc), 400)
        except MailError as exc:
            return problem(str(exc), 502)
        except OSError:
            return problem("无法读写邮件配置，请检查 Windows 用户和数据目录。", 500)

    async def wechat_settings(request: Request):
        if error := console_error(request, settings.mode):
            return error
        wechat = request.app.state.wechat
        if not wechat:
            return problem("当前工作站不支持微信任务。", 403)
        if request.method in ("GET", "HEAD"):
            return JSONResponse(wechat.public())
        if not request.app.state.worker.ready:
            return problem("服务正在停止。", 503)
        try:
            return JSONResponse(await wechat.edit(request.state.payload))
        except ValueError as exc:
            return problem(str(exc), 400)
        except WeChatError as exc:
            return problem(str(exc), 502)
        except OSError:
            return problem("无法保存微信设置，请检查 Windows 用户和数据目录。", 500)

    async def schedules(request: Request):
        if error := console_error(request, settings.mode):
            return error
        if not request.app.state.worker.ready:
            return problem("任务服务未就绪，请稍后再试。", 503)
        data = request.state.payload if request.method == "POST" else None
        try:
            # Scheduler.handle may wake the asyncio queue, so run it on the worker's event loop.
            result = request.app.state.scheduler.handle(data)
        except ValueError as exc:
            return problem(str(exc), 400)
        except RuntimeError as exc:
            return problem(str(exc), 503)
        return JSONResponse({**result, "mode": settings.mode})

    async def workstation(request: Request):
        nonlocal bar, preview
        if error := console_error(request, settings.mode):
            return error
        if request.method == "POST":
            if not request.app.state.worker.ready:
                return problem("服务正在停止。", 503)
            async with bar_change:
                changes = request.state.payload
                if not changes or changes.keys() - {"bar_enabled", "preview_enabled"}:
                    return problem("请指定悬浮条或思考预览开关。", 400)
                try:
                    edited = BarPreference(changes.get("bar_enabled", bar.bar_enabled))
                    display = PreviewPreference(changes.get("preview_enabled", preview.preview_enabled))
                except ValueError as exc:
                    return problem(str(exc), 400)
                try:
                    if "preview_enabled" in changes:
                        display.save(settings.data_root)
                    if "bar_enabled" in changes:
                        try:
                            edited.save(settings.data_root)
                        except OSError:
                            if display != preview:
                                preview.save(settings.data_root)
                            raise
                except OSError:
                    preview = PreviewPreference.load(settings.data_root)
                    return problem("无法保存工作站设置，请检查数据目录的写入权限。", 500)
                bar, preview = edited, display
                if "bar_enabled" in changes and bar.bar_enabled and show_bar:
                    # The bar reads /api/status on startup. Leave the event loop free to respond.
                    try:
                        await asyncio.to_thread(show_bar)
                    except (OSError, RuntimeError):
                        return problem("设置已保存，但悬浮条未能打开，请检查 data/bar.log。", 500)
        return JSONResponse({
            "mode": settings.mode, "bar_enabled": bar.bar_enabled, "preview_enabled": preview.preview_enabled,
        })

    async def mirror(ws):
        host = ws.headers.get("host")
        if (
            not settings.live or not ws.app.state.worker.ready or "allround.remote" in ws.scope
            or host not in ALLOWED_HOSTS or ws.headers.get("origin") != f"http://{host}"
            or any(k in ws.headers for k in ("forwarded", "x-forwarded-for", "x-forwarded-proto", "cf-connecting-ip"))
        ):
            await ws.close(code=1008)
            return
        await serve_mirror(ws, ws.app.state.mirrors)

    async def phone_panel(request: Request):
        if "allround.remote" in request.scope or not settings.live:
            return problem("手机投屏仅供本机实机控制台使用。", 403)
        data = request.state.payload
        worker = request.app.state.worker
        if not worker.ready or (worker.busy and data.get("action") in ("start", "stop")):
            return problem("请在工作站空闲时切换值守。", 409)
        try:
            result = await asyncio.to_thread(
                request.app.state.phone_panel.handle, data.get("serial"), data.get("action"),
            )
        except RuntimeError as exc:
            return problem(str(exc), 409)
        except (OSError, subprocess.TimeoutExpired):
            return problem("投屏服务异常，请检查 scrcpy 和手机连接。", 503)
        return JSONResponse({**result, "mode": settings.mode})

    async def phones(request: Request):
        if error := console_error(request, settings.mode):
            return error
        if request.method == "POST" and not request.app.state.worker.ready:
            return problem("服务正在停止。", 503)
        data = request.state.payload if request.method == "POST" else None
        if data and data.get("action") == "disconnect" and request.app.state.worker.busy:
            return problem("请在任务队列空闲时断开设备。", 409)
        try:
            result = await asyncio.to_thread(registry.handle, data)
        except ValueError as exc:
            return problem(str(exc), 400)
        return JSONResponse({**result, "mode": settings.mode})

    async def devices(request: Request):
        if error := console_error(request, settings.mode):
            return error
        if not settings.live:
            return problem("当前工作站不支持手机控制。", 403)
        from .android import list_devices

        try:
            items = await asyncio.to_thread(list_devices)
        except RuntimeError as exc:
            return JSONResponse({"devices": [], "error": str(exc)})
        response = {"devices": items, "error": None}
        try:
            default = registry.default_serial()
        except ValueError:
            default = ""  # A damaged preferences file must not block explicit device selection.
        if default:
            response["default_serial"] = default
        return JSONResponse(response)

    async def companion_stream(request: Request):
        if error := console_error(request, settings.mode):
            return error
        worker = request.app.state.worker
        if worker.preview is None:
            return problem("未启用模型实时预览。", 403)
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
        archived = request.query_params.get("archived", "false")
        if archived not in ("true", "false", "1", "0"):
            return problem("无效的归档筛选条件。", 400)
        page = int(raw)
        items = request.app.state.worker.store.conversations(
            limit=41, offset=(page - 1) * 40, query=query, archived=archived in ("true", "1")
        )
        return JSONResponse({"conversations": items[:40], "page": page, "has_more": len(items) > 40})

    async def batch_conversations(request: Request):
        payload = request.state.payload
        ids, action = payload.get("ids"), payload.get("action")
        fields = {"ids", "action"}
        if action == "delete":
            if payload.get("confirm") is not True:
                return problem("请先确认删除所选会话及全部任务记录。", 400)
            fields.add("confirm")
        if payload.keys() - fields:
            return problem("批量会话操作包含不支持的字段。", 400)
        try:
            count = request.app.state.worker.store.batch_conversations(ids, action)
        except ValueError as exc:
            return problem(str(exc), 400)
        except LookupError as exc:
            return problem(str(exc), 404)
        except ConversationsBusy as exc:
            return problem(str(exc), 409)
        return JSONResponse({"ids": ids, "action": action, "count": count})

    async def conversation(request: Request):
        cid = request.path_params["conversation_id"]
        store = request.app.state.worker.store
        info = store.conversation_info(cid)
        if info is None:
            return problem("未找到该会话。", 404)
        before = request.query_params.get("before")
        turns = store.conversation(cid, before=before, limit=31)
        return JSONResponse(
            {"id": cid, **info, "tasks": turns[-30:], "has_more": len(turns) > 30}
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

    async def archive_conversation(request: Request):
        cid = request.path_params["conversation_id"]
        if not re.fullmatch("[0-9a-f]{32}", cid):
            return problem("无效的会话编号。", 400)
        archived = request.state.payload.get("archived")
        if not isinstance(archived, bool):
            return problem("请指定是否归档该会话。", 400)
        if not request.app.state.worker.store.archive_conversation(cid, archived):
            return problem("未找到该会话。", 404)
        return JSONResponse({"id": cid, "archived": archived})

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
        attachments = payload.get("attachments", [])
        if not isinstance(attachments, list):
            return problem("请以列表提交附件。", 400)
        return await enqueue(
            request,
            payload.get("text"),
            payload.get("conversation_id"),
            payload.get("target", "windows"),
            payload.get("serial", ""),
            attachments=attachments,
        )

    async def enqueue(request: Request, text, conversation_id, target, serial, *, attachments=None, retry_id=""):
        worker = request.app.state.worker
        if not isinstance(text, str) or not text.strip():
            return problem("请输入任务内容。", 400)
        text = text.strip()
        if len(text) > 2000 or any(0xD800 <= ord(ch) <= 0xDFFF for ch in text) or "\x00" in text:
            return problem("请提交 2000 字以内的有效文本。", 400)
        if settings.needs_setup:
            return problem("请先保存模型配置。", 503)
        if attachments or retry_id:
            builtin = text in LOCAL_TASKS or text in SAFE_APPS or text == VISION_CHECK
            if not settings.live or target != "windows" or serial != "" or builtin:
                return problem("附件仅支持 Windows 自由文字模型任务。", 422)
        if not settings.live and target in ("android", "cooperative"):
            return problem("当前工作站不支持手机或协同控制。", 422)
        if not settings.live and text not in LOCAL_TASKS and text not in SAFE_APPS:
            return problem("当前工作站未连接模型。", 422)
        if not worker.ready:
            return problem("服务正在停止，暂时不能提交任务。", 503)
        if worker.store.counts()["queued"] >= 50:
            return problem("排队任务已满，请稍后再试。", 429)
        try:
            # Resolve a default only once, before storing a brand new phone conversation.
            if conversation_id is None and target in ("android", "cooperative") and serial == "":
                serial = registry.default_serial()
            if attachments or retry_id:
                gate = request.scope.get("allround.remote")
                task = await worker.submit_web_files(
                    text, conversation_id, attachments or [], retry_id,
                    authorized=(lambda: gate.check(request) is None) if gate else None,
                )
            else:
                task = worker.submit(text, conversation_id, target=target, serial=serial)
        except PermissionError:
            return problem("登录已失效，请重新登录。", 401)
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
        return await enqueue(
            request, task["text"], task["conversation_id"], task["target"], task["serial"],
            retry_id=task_id if task.get("attachments") else "",
        )

    async def event_detail(request: Request):
        if error := console_error(request, settings.mode):
            return error
        task_id = request.path_params["task_id"]
        raw = request.path_params["event_id"]
        if re.fullmatch("[1-9][0-9]{0,18}", raw):
            store = request.app.state.worker.store
            field = "detail" if request.url.path.endswith("/detail") else "reasoning"
            try:
                if request.url.path.endswith("/screenshot"):
                    image = store.detail(task_id, int(raw), screenshot_only=True)
                    if image and image.startswith("data:image/jpeg;base64,"):
                        return JSONResponse({"screenshot": image})
                    return problem("未找到手机截图。", 404)
                reader = store.detail if field == "detail" else store.reasoning
                value = reader(task_id, int(raw))
            except (OSError, UnicodeError):
                return problem("无法在当前 Windows 用户下解密该条操作详情。", 500)
            if value is not None:
                return JSONResponse({field: value})
        return problem("未找到该任务对应的记录。", 404)

    async def stop(request):
        if not shutdown:
            return problem("当前运行环境不支持远程停止。", 409)
        worker = request.app.state.worker
        if request.state.payload.get("only_if_idle") and worker.busy:
            return problem("请等待队列完成，或先手动停止服务。", 409)
        worker.request_stop()
        await request.app.state.remote.stop()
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
            Route("/api/tunnel", tunnel_settings, methods=["GET", "POST"]),
            Route("/api/model", model_settings, methods=["GET", "POST"]),
            Route("/api/model/test", model_settings, methods=["POST"]),
            Route("/api/mail", mail_settings, methods=["GET", "POST"]),
            Route("/api/mail/test", mail_settings, methods=["POST"]),
            Route("/api/wechat", wechat_settings, methods=["GET", "POST"]),
            Route("/api/schedules", schedules, methods=["GET", "POST"]),
            Route("/api/workstation", workstation, methods=["GET", "POST"]),
            Route("/api/phones", phones, methods=["GET", "POST"]),
            Route("/api/phone-panel", phone_panel, methods=["POST"]),
            WebSocketRoute("/api/mirror", mirror),
            Route("/api/devices", devices),
            Route("/api/companion/stream", companion_stream),
            Route("/api/conversations", conversations),
            Route("/api/conversations/batch", batch_conversations, methods=["POST"]),
            Route("/api/conversations/{conversation_id}", conversation),
            Route("/api/conversations/{conversation_id}/rename", rename_conversation, methods=["POST"]),
            Route("/api/conversations/{conversation_id}/archive", archive_conversation, methods=["POST"]),
            Route("/api/conversations/{conversation_id}/delete", delete_conversation, methods=["POST"]),
            Route("/api/tasks", tasks, methods=["GET", "POST"]),
            Route("/api/tasks/{task_id}", task_action),
            Route("/api/tasks/{task_id}/events/{event_id}/reasoning", event_detail),
            Route("/api/tasks/{task_id}/events/{event_id}/detail", event_detail),
            Route("/api/tasks/{task_id}/events/{event_id}/screenshot", event_detail),
            Route("/api/tasks/{task_id}/cancel", task_action, methods=["POST"]),
            Route("/api/tasks/{task_id}/retry", task_action, methods=["POST"]),
            Route("/api/shutdown", stop, methods=["POST"]),
        ],
    )
