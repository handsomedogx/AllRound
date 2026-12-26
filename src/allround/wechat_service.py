"""One owner-bound WeChat ClawBot endpoint for the live Windows queue."""

import asyncio
import re
import time
from contextlib import suppress
from dataclasses import asdict, dataclass, field, replace
from uuid import UUID, uuid4

import httpx
import segno

from . import task_files, wechat_files
from .engine import LOCAL_TASKS, SAFE_APPS, VISION_CHECK
from .secure_store import load_config, save_config
from .tasks import validate_target
from .wechat_client import BASE_URL, SessionExpired, WeChatClient, WeChatError
from .wechat_progress import Progress
from .worker import FOLLOWUP

_PURPOSE = "wechat v1 live"
_ROUTES = {"手机": "android", "协同": "cooperative", "电脑": "windows", "windows": "windows"}


@dataclass(frozen=True)
class Binding:
    owner: str = ""
    bot: str = ""
    token: str = field(default="", repr=False)
    base_url: str = BASE_URL
    enabled: bool = False
    serial: str = ""
    epoch: str = ""
    since: int = 0
    progress: bool = True
    attachments: bool = False
    attachment_mb: int = task_files.DEFAULT_ATTACHMENT_MB
    attachment_count: int = task_files.DEFAULT_ATTACHMENT_COUNT

    @property
    def attachment_limit(self):
        return self.attachment_mb * task_files.MIB

    @classmethod
    def confirmed(cls, data):
        owner, bot, token = (data.get(key) for key in ("ilink_user_id", "ilink_bot_id", "bot_token"))
        if not all(isinstance(s, str) and s.strip() and s.isprintable() for s in (owner, bot, token)):
            raise WeChatError("未收到完整的绑定凭据或本人微信标识，请重新扫码。")
        if not re.fullmatch(r"[!-~]{1,8192}", token) or max(len(owner), len(bot)) > 256:
            raise WeChatError("微信绑定信息格式异常，请重新扫码。")
        return cls(owner, bot, token, data.get("baseurl") or BASE_URL)


def _job(cfg: Binding, msg: dict) -> dict | None:
    """Read only fresh, finished, top-level items from the bound owner's private chat."""
    if (
        not isinstance(msg, dict) or msg.get("from_user_id") != cfg.owner
        or msg.get("group_id") or msg.get("delete_time_ms")
        or type(msg.get("message_type")) is not int or msg["message_type"] != 1
        or type(msg.get("message_state", 2)) is not int or msg.get("message_state", 2) != 2
        or (msg.get("to_user_id") and msg["to_user_id"] != cfg.bot)
    ):
        return None
    sent = msg.get("create_time_ms")
    if type(sent) is not int or sent < cfg.since:
        return None
    key = msg.get("message_id") or msg.get("client_id")
    context = msg.get("context_token") or ""
    if (type(key) not in (str, int) or not str(key).strip() or len(str(key)) > 256
            or not isinstance(context, str) or len(context) > 16384):
        return None
    items = msg.get("item_list")
    if not isinstance(items, list) or not items:
        return None
    lines, media = [], []
    for item in items:
        if (
            not isinstance(item, dict) or type(item.get("type")) is not int
            or item.get("is_completed", True) is not True
        ):
            return None
        if cfg.attachments and item["type"] in (2, 4):
            media.append(item)
            continue
        if item["type"] != 1:
            return None
        value = item.get("text_item")
        if not isinstance(value, dict) or not isinstance(value.get("text"), str):
            return None
        lines.append(value["text"])
    text = "\n".join(lines).strip()
    if any(ch == "\x00" or 0xD800 <= ord(ch) <= 0xDFFF for ch in text + context + str(key)):
        return None
    target, serial = "windows", ""
    match = re.match(r"^(手机|协同|电脑|windows)\s*[:：]\s*", text, re.I)
    if match:
        target = _ROUTES[match[1].lower()]
        text = text[match.end():].strip()
        if target != "windows":
            if not cfg.serial:
                raise ValueError("未设置手机序列号，已跳过手机或协同任务。")
            serial = cfg.serial
    if len(text) > 2000 or (not text and not media):
        raise ValueError("已跳过空任务或超过 2000 字的微信任务。")
    job = dict(message_id=str(key), context=context, text=text, target=target, serial=serial)
    builtin = text in LOCAL_TASKS or text in SAFE_APPS or text == VISION_CHECK
    reset = text.lower() in ("/new", "/新会话")
    if media and (target != "windows" or builtin or reset):
        job.update(text="微信附件", receipt="请将附件发到电脑会话，再发具体处理要求。")
    elif reset:
        job.update(new_chat=True, receipt="已新建微信会话。")
    elif cfg.attachments and target == "windows" and not builtin:
        job.update(files=bool(text), media=media)
    return job


def _result(job):
    status = job["status"]
    if status == "interrupted" and job["error"] == FOLLOWUP:
        return FOLLOWUP
    if status == "completed":
        text = job["result"] or "任务已完成。"
    else:
        label = {"cancelled": "已取消", "interrupted": "已中断"}.get(status, "失败")
        text = f"任务{label}。" + (job["error"] or "")
    # One text reply. Keep a complete local copy in case the result is long.
    if len(text.encode()) > 3800:
        text = text.encode()[:3700].decode(errors="ignore") + "\n…完整结果请在本机会话记录中查看。"
    return text


class WeChatService:
    def __init__(self, settings, worker):
        self.path = settings.data_dir / "wechat.dpapi"
        self.root = settings.data_dir / "wechat-files"
        self.worker, self.store = worker, worker.store
        self._http = None
        self._lock = asyncio.Lock()
        self._binding = None
        self._loops = []
        self._runs = {}
        self._wake = asyncio.Event()
        self._progress_ready = asyncio.Event()
        self._pin = asyncio.Queue(maxsize=1)
        self.last_result = self.qr = ""
        self.login = "idle"
        self.status = "微信任务已关闭"
        try:
            self.cfg = Binding(**load_config(self.path, _PURPOSE))
        except FileNotFoundError:
            self.cfg = Binding()
        except (OSError, ValueError, TypeError):
            self.cfg = Binding()
            self.status = "微信绑定信息无法读取，请重新扫码。"

    def public(self):
        cfg = self.cfg
        return {
            "mode": "live", "enabled": cfg.enabled, "bound": bool(cfg.token), "owner": cfg.owner,
            "progress": cfg.progress,
            "attachments": cfg.attachments, "attachment_mb": cfg.attachment_mb,
            "attachment_count": cfg.attachment_count,
            "status": self.status, "last_result": self.last_result, "serial": cfg.serial,
            "login": self.login, "qr": self.qr if self.login == "wait" else "",
        }

    def check_task(self, item):
        epoch = self.store.wechat_epoch(item["id"])
        if epoch is None:
            return
        if not self.cfg.enabled or epoch != self.cfg.epoch:
            raise RuntimeError("微信任务已停用或绑定已变更。")
        if item["target"] != "windows" and item["serial"] != self.cfg.serial:
            raise RuntimeError("微信任务指定的手机已变更。")
        if self.store.wechat_files(item["id"]) and not self.cfg.attachments:
            raise RuntimeError("微信附件功能已关闭。")
        if self.cfg.progress and self._loops and not self._loops[0].done():
            self._runs[item["id"]] = Progress(item["id"], item["target"])
            self._progress_ready.set()

    async def prepare_attachments(self, item):
        cfg = self.cfg
        task_id = item["id"]
        try:
            result = await asyncio.to_thread(
                wechat_files.references, self.root, task_id, self.store.wechat_inputs(task_id), cfg,
            )
        except ValueError as exc:
            raise RuntimeError("本轮微信附件不可用，请检查文件或重新发送。") from exc
        if self.cfg is not cfg:
            raise RuntimeError("准备附件时微信设置已更改，请重新发送。")
        return result

    def _update(self, task_id, kind, summary):
        run = self._runs.get(task_id)
        if run:
            run.update(kind, summary)
        if kind == "finish":
            self._wake.set()

    async def _client(self):
        if self._http is None:
            self._http = await asyncio.to_thread(httpx.AsyncClient, trust_env=False)
        return WeChatClient(self._http)

    def start(self):
        self.worker.check_task = self.check_task
        self.worker.prepare_attachments = self.prepare_attachments
        self.worker.on_progress = self._update
        if self.cfg.enabled:
            self.status = "正在连接微信…"
            self._loops = [asyncio.create_task(self._monitor(self.cfg), name="wechat-receiver")]
        if self.cfg.enabled or self.root.is_dir():
            self._loops.append(asyncio.create_task(self._prune(), name="wechat-cleanup"))

    async def _prune(self):
        while True:
            with suppress(OSError, ValueError):
                protected = self.store.active_wechat_files(self.cfg.epoch)
                await asyncio.to_thread(task_files.prune, self.root, protected)
            await asyncio.sleep(3600)

    async def _stop(self):
        for task in self._loops:
            task.cancel()
        await asyncio.gather(*self._loops, return_exceptions=True)
        self._loops.clear()
        self._runs.clear()

    async def close(self):
        await self._cancel_login()
        await self._stop()
        if self._http is not None:
            await self._http.aclose()

    async def _apply(self, cfg):
        if cfg.token:
            save_config(self.path, asdict(cfg), _PURPOSE)
        else:
            self.path.unlink(missing_ok=True)
        self.cfg = cfg
        await self._stop()
        self.status = "微信任务已关闭" if cfg.token else "已解除本机微信绑定"
        self.last_result = ""
        self.start()

    async def _cancel_login(self):
        if self._binding:
            self._binding.cancel()
            await asyncio.gather(self._binding, return_exceptions=True)
            self._binding = None
        self.login, self.qr = "idle", ""

    async def edit(self, data):
        async with self._lock:
            action = data.get("action")
            if action == "login":
                await self._cancel_login()
                client = await self._client()
                info = await client.qr()
                try:
                    code = segno.make_qr(info["qrcode_img_content"], error="m")
                    self.qr = code.png_data_uri(scale=6)
                except ValueError:
                    raise WeChatError("无法显示微信二维码，请重新获取。") from None
                self.login, self.last_result = "wait", ""
                self._pin = asyncio.Queue(maxsize=1)
                self._binding = asyncio.create_task(self._scan(client, info["qrcode"]), name="wechat-login")
            elif action == "pin":
                pin = data.get("pin")
                if self.login != "pin" or not isinstance(pin, str) or not re.fullmatch("[0-9]{1,32}", pin):
                    raise ValueError("请在微信要求验证时填写手机显示的数字验证码。")
                self.login = "scanned"
                self._pin.put_nowait(pin)
            elif action in ("cancel", "unbind"):
                await self._cancel_login()
                if action == "unbind":
                    await self._apply(Binding())
            elif action == "save":
                cfg = self.cfg
                if not cfg.token or self.login in ("wait", "scanned", "pin"):
                    raise ValueError("请先完成微信绑定。")
                enabled, serial = data.get("enabled"), data.get("serial", "")
                progress = data.get("progress", cfg.progress)
                attachments = data.get("attachments", cfg.attachments)
                mb = data.get("attachment_mb", cfg.attachment_mb)
                count = data.get("attachment_count", cfg.attachment_count)
                if not all(type(v) is bool for v in (enabled, progress, attachments)) or not isinstance(serial, str):
                    raise ValueError("微信设置无效。")
                if type(mb) is not int or not 1 <= mb <= task_files.MAX_ATTACHMENT_MB:
                    raise ValueError(f"附件总大小应为 1 到 {task_files.MAX_ATTACHMENT_MB} MiB。")
                if type(count) is not int or not 1 <= count <= task_files.MAX_ATTACHMENT_COUNT:
                    raise ValueError(f"附件数量应为 1 到 {task_files.MAX_ATTACHMENT_COUNT} 个。")
                serial = serial.strip()
                if serial:
                    validate_target("android", serial)
                if enabled and not cfg.enabled:
                    cfg = replace(cfg, epoch=uuid4().hex, since=int(time.time() * 1000))
                edited = replace(
                    cfg, enabled=enabled, serial=serial, progress=progress, attachments=attachments,
                    attachment_mb=mb, attachment_count=count,
                )
                if edited != self.cfg:
                    await self._apply(edited)
            else:
                raise ValueError("未知的微信设置操作。")
            return self.public()

    async def _scan(self, client, code):
        url, pin = BASE_URL, ""
        try:
            async with asyncio.timeout(480):
                while True:
                    data = await client.poll(code, url, pin)
                    state = data["status"]
                    if state == "confirmed":
                        cfg = Binding.confirmed(data)
                        await self._apply(cfg)
                        self.status = "已绑定微信。启用并保存后开始接收任务。"
                        self.login = "idle"
                        return
                    if "need_verifycode" in state:
                        self.login = "pin"
                        self.last_result = "验证码未通过，请重新输入。" if pin else ""
                        pin = await self._pin.get()
                        continue
                    if state in ("scaned", "scaned_but_redirect"):
                        self.login, pin = "scanned", ""
                        if state == "scaned_but_redirect":
                            url = data["redirect_host"]
                    elif state != "wait":
                        raise WeChatError("本次绑定未完成，请重新扫码。")
                    await asyncio.sleep(0.6)
        except TimeoutError:
            self.last_result = "二维码已超时，请重新扫码。"
        except WeChatError as exc:
            self.last_result = str(exc)
        except OSError:
            self.last_result = "微信绑定信息保存失败，请检查数据目录。"
        finally:
            self.qr = ""
            if self.login != "idle":
                self.login = "expired"

    async def _monitor(self, cfg):
        client = await self._client()
        outbox = asyncio.create_task(self._outbox(client, cfg), name="wechat-replies")
        display = asyncio.create_task(self._display(client, cfg), name="wechat-progress")
        delay, timeout = 2, 40
        try:
            if cfg.progress:
                with suppress(WeChatError):
                    await client.lifecycle(cfg.base_url, cfg.token, True)
            while self.cfg is cfg:
                try:
                    if self.store.counts()["queued"] >= 50:
                        self.status = "队列已满，等待空位后继续接收微信任务。"
                        await asyncio.sleep(3)
                        continue
                    cursor = self.store.wechat_cursor(cfg.epoch)
                    batch = await client.updates(cfg.base_url, cfg.token, cursor, timeout)
                    if self.cfg is not cfg or not self.worker.ready:
                        return
                    await self._record(cfg, batch, client)
                    ms = batch.get("longpolling_timeout_ms")
                    if type(ms) is int:
                        timeout = min(90, max(10, ms / 1000 + 5))
                    delay = 2
                    self.status = "微信收信正常 · " + time.strftime("%H:%M:%S")
                    await asyncio.sleep(0.5)
                except SessionExpired as exc:
                    self.status = str(exc)
                    break
                except Exception:  # noqa: BLE001 - isolate untrusted messages and transient network faults
                    self.status = f"微信收信异常，{delay} 秒后重试。"
                    await asyncio.sleep(delay)
                    delay = min(delay * 2, 120)
        finally:
            outbox.cancel()
            display.cancel()
            await asyncio.gather(outbox, display, return_exceptions=True)
            self._runs.clear()
            if cfg.progress:
                with suppress(WeChatError):
                    await client.lifecycle(cfg.base_url, cfg.token, False)

    async def _record(self, cfg, batch, client):
        """Commit in arrival order. Replayed prefixes must never download or execute twice."""
        added, notified = 0, False
        for msg in batch["msgs"]:
            try:
                job = _job(cfg, msg)
            except ValueError as exc:
                self.last_result = str(exc)
                continue
            if not job or self.store.wechat_seen(cfg.epoch, job["message_id"]):
                continue
            task_id = job["id"] = uuid4().hex
            staged = accepted = False
            try:
                if "media" in job:
                    try:
                        notified = False
                        await wechat_files.stage(client, self.root, job, cfg)
                        staged = True
                    except SessionExpired:
                        raise
                    except (WeChatError, ValueError) as exc:
                        reason = str(exc) if isinstance(exc, task_files.AttachmentError) else "请检查文件并重发。"
                        job.update(files=False, text="微信附件接收失败", receipt="附件未接收，本次未执行。" + reason)
                if self.cfg is not cfg or (self._loops and not self.worker.ready):
                    return
                accepted = bool(self.store.record_wechat(cfg.epoch, "", [job]))
                if not accepted:
                    break  # Queue filled during a transfer. Keep the old cursor for replay.
                if job.get("receipt"):
                    self._wake.set()
                else:
                    added += 1
                    self.worker.follow_up(cfg.epoch, task_id)
                    if not notified:
                        self.worker.wake()
                        notified = True
            finally:
                if staged and not accepted:
                    with suppress(ValueError):
                        await asyncio.to_thread(task_files.cleanup, self.root, task_id)
        else:
            self.store.record_wechat(cfg.epoch, batch["get_updates_buf"], [])
        if added:
            self.last_result = f"已接收 {added} 条微信任务。"

    async def _display(self, client, cfg):
        """A long-running typing indicator must not block a new attachment receipt."""
        while self.cfg is cfg:
            self._progress_ready.clear()
            if not self._runs:
                await self._progress_ready.wait()
                continue
            task_id = next(iter(self._runs))
            try:
                context = self.store.wechat_context(task_id, cfg.epoch)
                if context is not None:
                    await self._runs[task_id].display(client, cfg, context)
            except Exception:  # noqa: BLE001 - optional status updates never block delivery
                self.last_result = "微信进度显示异常。"
            finally:
                self._runs.pop(task_id, None)
                self._wake.set()

    async def _send(self, client, cfg, job):
        task_id = job["task_id"]
        run_id = str(UUID(task_id))
        destination = (cfg.base_url, cfg.token, cfg.owner, job["context"])
        warning = ""
        if job.get("files") and job["status"] == "completed":
            if not cfg.attachments:
                warning = "微信附件已停用，未回传文件。"
            else:
                try:
                    files = await asyncio.to_thread(task_files.collect, self.root, task_id, cfg)
                    for name, content in files:
                        if self.cfg is not cfg or self.store.wechat_epoch(task_id) != cfg.epoch:
                            return
                        await client.send_file(*destination, name, content, run_id)
                except SessionExpired:
                    raise
                except (WeChatError, ValueError):
                    warning = "部分或全部附件未能确认送达，请查看本机输出目录。"
        if self.cfg is not cfg or self.store.wechat_epoch(task_id) != cfg.epoch:
            return
        text = _result(job)
        if warning:
            text = warning + "\n" + text
        await client.send(*destination, text, "allround-" + task_id, run_id=run_id)
        self.last_result = warning or "任务结果已回复到微信。"

    async def _outbox(self, client, cfg):
        while self.cfg is cfg:
            self._wake.clear()
            try:
                job = self.store.wechat_reply(cfg.epoch)
                if job and job["task_id"] not in self._runs and self.store.wechat_reply_state(
                    job["task_id"], "sending"
                ):
                    state = "unknown"
                    try:
                        await self._send(client, cfg, job)
                        state = "sent"
                    finally:
                        self.store.wechat_reply_state(job["task_id"], state)
                    continue
            except SessionExpired as exc:
                self.last_result = str(exc)
                return
            except Exception:  # noqa: BLE001 - never retry an uncertain send or expose its payload
                self.last_result = "未能确认微信回信，结果保留在会话记录中。"
            try:
                await asyncio.wait_for(self._wake.wait(), timeout=1)
            except TimeoutError:
                pass
