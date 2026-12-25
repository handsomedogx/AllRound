"""MiniSkydive's native Windows bar, backed by the AllRound queue.

Deliberately reuse the existing Tk builder, renderer, cards, and drag handlers
without starting its separate WebSocket desktop or always-on audio loops.
"""

import asyncio
import ctypes
import http.client
import json
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from tkinter import messagebox

from windows.miniskydive_win import MiniSkydiveWindowsClient

from . import dictation
from .config import BASE_URL, HOST, PORT
from .live_preview import LivePreview
from .status import STATES, duration, local_time, progress_message, state_of, terminal

LABELS = {
    "tip_ink": "新建会话",
    "tip_api": "选择最近会话",
    "tip_activity": "会话与执行记录  ·  Ctrl+H",
    "tip_settings": "工作站与退出",
    "card_reply_kicker": "AllRound",
    "bar_placeholder_busy": "输入下一条任务，回车排队",
}


def _short(text, limit=38):
    line = " ".join((text or "").split())
    return line if len(line) <= limit else line[: limit - 1] + "…"


def request(path, *, mode=None, data=None):
    """Do not use a system proxy or follow redirects for control traffic."""
    conn = http.client.HTTPConnection(HOST, PORT, timeout=2)
    try:
        if data is None:
            headers = {"X-AllRound": "1", "X-AllRound-Mode": mode} if mode else {}
            conn.request("GET", path, headers=headers)
        else:
            conn.request(
                "POST",
                path,
                json.dumps(data),
                {
                    "Content-Type": "application/json",
                    "X-AllRound": "1",
                    "X-AllRound-Mode": mode,
                },
            )
        response = conn.getresponse()
        payload = json.loads(response.read())
        if response.status >= 400:
            raise RuntimeError(payload.get("error", "请求失败。"))
        return payload
    finally:
        conn.close()


def _exclude_capture(window):
    """Keep the bar and its native glass out of screenshots on supported Windows builds."""
    if os.name != "nt" or not window.winfo_ismapped():
        return
    user = ctypes.windll.user32
    hwnd = user.GetParent(window.winfo_id()) or window.winfo_id()
    glass = getattr(window, "glass_surface", None)
    for handle in (
        hwnd,
        getattr(glass, "hwnd", None),
        getattr(getattr(glass, "ink", None), "hwnd", None),
    ):
        if handle:
            user.SetWindowDisplayAffinity(ctypes.c_void_p(handle), 0x11)


class FloatingBar(MiniSkydiveWindowsClient):
    _preview: LivePreview | None = None

    def __init__(self, status):
        self.mode = status["mode"]
        self.model = status.get("model")
        self.snapshot = status
        self.history_window = None
        self._outcome_heading = None
        self.active = None
        self.conversation = None
        self.title = ""
        self.last_seen = None
        self._poll_id = 0
        self._initialized = False
        self._closed = False
        self._sending = False
        self._voice = ""
        self._voice_stop = threading.Event()
        self._offline_since = None
        self._return_to = None
        self._pool = ThreadPoolExecutor(max_workers=3, thread_name_prefix="allround-ui")
        self._progress_id = None
        self._dismissed = None
        super().__init__(BASE_URL, owns_backend=False)
        self.root.title("AllRound Windows")
        self.root.protocol("WM_DELETE_WINDOW", self._quit_app)
        self.root.bind("<Map>", self._mapped, add="+")
        self.root.bind("<Control-n>", lambda _: self._new_chat())
        self.root.bind("<Control-h>", self._history_shortcut)
        self.entry.bind("<Control-h>", self._history_shortcut)
        self.root.bind("<Button-3>", lambda _: self._open_settings_dialog())
        self._apply_snapshot(status)
        self.root.after(150, _exclude_capture, self.root)

    def _mapped(self, event):
        if event.widget is self.root:
            self.root.after_idle(_exclude_capture, self.root)

    def _floating_window(self):
        win = super()._floating_window()
        win.bind(
            "<Map>",
            lambda e: win.after_idle(_exclude_capture, win) if e.widget is win else None,
            add="+",
        )
        return win

    def _build_overlay_window(self):
        # No fullscreen ink plane. The upstream desktop stream is not used.
        self.overlay_win = None

    def _build_rich_floating_bar(self):
        self.ui_language_pref = "zh-CN"
        self.live_on = False
        super()._build_rich_floating_bar()
        # Reuse the four hit targets and their animation/keyboard bindings.
        for name, icon in (("api", "list"), ("activity", "history")):
            button, _ = self._tools[name]
            button.glyph_color = None
            self._tools[name] = (button, icon)
        self._paint_tools()

    def _t(self, key, **fmt):
        if key in {"card_reply_kicker", "card_warning"} and self._outcome_heading:
            return self._outcome_heading
        if key in {"bar_placeholder", "bar_placeholder_paused"}:
            if self._voice:
                return "再点一次结束，识别后回车发送" if self.live_on else self._voice
            if self.title:
                return "继续 · " + _short(self.title, 15)
            return "向 AllRound 发送任务…" if self.mode == "live" else "本地模式 · 输入内置指令"
        return LABELS[key] if key in LABELS else super()._t(key, **fmt)

    def _status_visual(self, raw_status):
        state = "offline" if self._offline_since else state_of(self.snapshot)
        label, color = STATES[state]
        if self._voice and not self.active:
            return self._voice, self.p["action"], False, self.live_on
        return label, self.p[color], bool(self.active), self.live_on

    def _redraw(self):
        self._last_bar = None
        self._redraw_rich_bar()

    def _async(self, work, receive, error=None):
        # Tk widgets must only be touched from the main Tk thread.
        future = self._pool.submit(work)

        def finish():
            if self._closed:
                return
            if not future.done():
                self.root.after(45, finish)
                return
            try:
                value = future.result()
            except Exception as exc:  # noqa: BLE001 - contain worker errors at the UI boundary
                message = (
                    str(exc) if isinstance(exc, RuntimeError) else "连接失败，请核对任务历史后再试。"
                )
                (error or self._warn)(message)
                return
            receive(value)

        self.root.after(20, finish)

    def _warn(self, message):
        if self.active:
            self._dismissed = self.active["id"]
            self._progress_id = None
        self._show_reply_card(message, is_warning=True)

    def _poll(self):
        self._poll_id += 1
        current = self._poll_id

        def done(data):
            if current == self._poll_id:
                self._polled(data)

        def disconnected(message):
            if current == self._poll_id:
                self._disconnected(message)

        self._async(partial(request, "/api/status"), done, disconnected)

    def _disconnected(self, _message):
        if not self._offline_since:
            self._offline_since = time.monotonic()
            if self._preview:
                self._preview.close()
            if self.history_window:
                self.history_window.receive({"ready": False})
            self._redraw()
        if time.monotonic() - self._offline_since > 6:
            self._quit_app()
            return
        self._schedule(600)

    def _schedule(self, delay):
        current = self._poll_id
        self.root.after(delay, lambda: self._poll() if current == self._poll_id else None)

    def _polled(self, data):
        self._offline_since = None
        self._apply_snapshot(data)
        self._schedule(220 if self.active else 700)

    def _apply_snapshot(self, data):
        if self.mode != data["mode"]:
            if self.history_window:
                self.history_window.close()
            self.mode = data["mode"]
            self._initialized = False
            self._draft.set("")
            self._clear_reply()
            self._close_drawer()
            self.conversation = self.last_seen = None
            self.title = ""
        self.snapshot = data
        self.model = data.get("model")
        before = self.active
        self.active = data.get("active_task")
        latest = self.active or data.get("latest_task")
        finished = terminal(data)
        if finished:
            stamp = finished.get("finished_at") or ""
            marker = (stamp, finished["id"])
            if (
                self._initialized
                and self.last_seen != marker
                and not self.active
                and (not self.last_seen or stamp >= self.last_seen[0])
            ):
                self._show_outcome(finished)
            self.last_seen = marker
        if latest and (
            not self._initialized or (self.active and not before and not self._draft.get().strip())
        ):
            self._select_chat(latest["conversation_id"], latest.get("title") or latest["text"])
        self._initialized = True
        if self.active and self._dismissed != self.active["id"]:
            self._show_progress(self.active)
        elif before and self._reply_win and self._progress_id:
            self._clear_reply()
        self._redraw_rich_bar()
        if self.history_window:
            self.history_window.receive(data)
        if self._preview:
            self._preview.sync()

    def _show_outcome(self, task):
        state = task["status"]
        if state in ("queued", "running"):
            return
        self._progress_id = None
        text = (
            task["result"] or task["error"] or ("已停止任务" if state == "cancelled" else "任务已结束")
        )
        self._outcome_heading = f"任务{STATES[state][0]}   ·   {local_time(task.get('finished_at'))}"
        try:
            self._show_reply_card(text, is_warning=state in ("failed", "interrupted"))
        finally:
            self._outcome_heading = None

    def _dismiss_progress(self):
        self._dismissed = self._progress_id
        self._clear_reply()

    def _clear_reply(self):
        if self._preview:
            self._preview.pane = None
        super()._clear_reply()

    def _show_progress(self, task):
        if self._progress_id != task["id"] or self._reply_win is None:
            self._clear_reply()
            self._progress_id = task["id"]
            self._reply_expiry = float("inf")
            self._reply_win = self._floating_window()
            card = self._panel(self._reply_win, 18, surface="bar_bg", inset=16, top=9)
            header = self._card_header(
                card, "AllRound  ·  " + _short(task["text"], 19), self._dismiss_progress, "action"
            )
            self._button(header, "详情", self._open_active_history, kind="link").pack(side="right")
            self._elapsed = self._label(header, size=12, color="secondary", mono=True)
            self._elapsed.pack(side="right", padx=self._sp(4))
            self._step = self._label(card, size=14, bold=True, anchor="w")
            self._step.pack(fill="x")
            self._done = self._label(card, size=12, color="secondary", anchor="w")
            self._done.pack(fill="x", pady=(self._sp(3), 0))
            if self._preview and self.snapshot.get("preview_available"):
                self._preview.attach(card)
            self._show_card(self._reply_win)
        events = task["events"]
        latest = progress_message(task)
        self._elapsed.configure(text=duration(task.get("started_at")))
        done = next((e["message"] for e in reversed(events) if e["kind"] == "success"), "")
        self._step.configure(text=_short(latest, 36))
        self._done.configure(text=_short(done, 40) if done and done != latest else "按 Esc 停止当前任务")

    def _select_chat(self, cid, title):
        self.conversation, self.title = cid, title
        self._redraw()

    def _new_chat(self):
        self._close_drawer()
        self._select_chat(None, "")
        self.entry.focus_force()

    def load_reasoning(self, task_id, event_id, success, error):
        """Only the open history window asks for an individual provider response."""
        url = f"/api/tasks/{task_id}/events/{event_id}/reasoning"

        def read():
            return request(url, mode=mode)["reasoning"]

        mode = self.mode
        self._async(read, success, error)

    def _history_shortcut(self, _event):
        self._open_history_window()
        return "break"

    def _open_active_history(self):
        if self.active:
            self._open_history_window(self.active["conversation_id"])

    def _open_history_window(self, conversation_id=None):
        from .history import HistoryWindow

        self._close_drawer()
        if self.history_window is None:
            self.history_window = HistoryWindow(self, request)
        self.history_window.show(conversation_id or self.conversation)

    def _open_settings_dialog(self):
        self._toggle_drawer("settings")

    def _toggle_drawer(self, kind):
        self._tool_hover(kind, False)
        if kind == "ink":
            self._new_chat()
            return
        if kind == "activity":
            self._open_history_window()
            return
        same = self._active_drawer == kind
        self._close_drawer()
        if same:
            return
        self._active_drawer = kind
        self._drawer_win = self._floating_window()
        self._drawer_win.bind("<Escape>", lambda _: self._close_drawer())
        card = self._panel(self._drawer_win, 20, surface="bar_bg", inset=16, top=12)
        if kind == "settings":
            head = self._card_header(card, "AllRound  ·  Windows", self._close_drawer, "action")
            self._button(head, "退出悬浮条", self._quit_app, kind="danger").pack(side="right")
            control = f"桌面控制  ·  {self.model}" if self.mode == "live" else "仅内置指令"
            self._label(card, control, 14, bold=True).pack(anchor="w")
            if self._preview:
                self._preview.settings(card)
            self._label(
                card, "麦克风默认关闭。点击左侧听写，再点一次结束，回车发送。", 12, color="secondary"
            ).pack(anchor="w", pady=5)
            self._label(
                card,
                "Ctrl+N 新会话    Ctrl+H 查看历史    Esc 停止    拖动空白区域移动",
                12,
                color="secondary",
            ).pack(anchor="w")
            if self.mode == "live":
                self._label(
                    card, "自由文字任务会把桌面截图发给模型并操作电脑。", 12, color="amber"
                ).pack(anchor="w", pady=5)
            self._label(
                card, "关闭悬浮条后任务仍会执行。运行 stop.bat 可停止服务。", 12, color="secondary"
            ).pack(anchor="w")
        else:
            self._card_header(card, "最近会话 · 点击继续", self._close_drawer, "action")
            body = self._frame(card)
            body.pack(fill="x")
            self._label(body, "正在读取会话…", 12, color="secondary").pack(anchor="w")

            def show_chats(data):
                if not body.winfo_exists():
                    return
                for child in body.winfo_children():
                    child.destroy()
                for chat in data["conversations"][:6]:

                    def select(item=chat):
                        self._close_drawer()
                        self._select_chat(item["id"], item["title"])
                        self.entry.focus_force()

                    prefix = "●  " if self.conversation == chat["id"] else ""
                    self._button(
                        body, prefix + _short(chat["title"], 31), select, kind="link", size=13
                    ).pack(anchor="w")
                if not data["conversations"]:
                    self._label(body, "还没有会话，直接输入第一条任务。", 12, color="secondary").pack(
                        anchor="w"
                    )
                self._button(body, "打开全部记录", self._open_history_window).pack(anchor="e")
                self._show_card(self._drawer_win)

            self._async(partial(request, "/api/conversations"), show_chats)
        self._show_card(self._drawer_win)
        self._redraw()

    def _send_task(self, text):
        if self._sending or self._voice:
            return False
        self._sending = True
        cid = self.conversation
        payload = {"text": text, "conversation_id": cid}

        def failed(msg):
            self._sending = False
            self._warn(msg)

        def sent(task):
            self._sending = False
            if self._draft.get().strip() == text:
                self._draft.set("")
            self._select_chat(task["conversation_id"], self.title if cid and self.title else text)
            self._poll()

        self._close_drawer()
        self._clear_reply()
        self._restore_focus()
        self._async(partial(request, "/api/tasks", mode=self.mode, data=payload), sent, failed)
        return False  # Clear only after acknowledgement; preserve the draft on failure.

    def _on_stop_clicked(self):
        if self.active and not self.active.get("stopping"):
            self._async(
                partial(request, "/api/tasks/" + self.active["id"] + "/cancel", mode=self.mode, data={}),
                lambda _: self._poll(),
            )
        else:
            self._clear_reply()
            self._close_drawer()

    def _toggle_mic(self):
        if self.live_on:
            self._voice_stop.set()
            return
        if self._voice or self._sending:
            return

        def reset():
            self.live_on = False
            self._voice = ""
            self._redraw()

        def failed(msg):
            reset()
            self._warn(msg)

        if not dictation.cached():
            if messagebox.askyesno(
                "本机听写",
                "本地听写需要下载约 230 MB 的 SenseVoice 模型。下载后再次点击才开始录音。现在下载吗？",
                parent=self.root,
            ):
                self._voice = "下载中"
                self._redraw()

                def ready(_):
                    reset()
                    self._show_reply_card("语音模型已就绪，点击麦克风可开始听写。")

                self._async(dictation.download, ready, failed)
            return

        def insert(text):
            reset()
            self.entry.insert("end", text)
            self.entry.focus_force()

        self._voice_stop.clear()
        self._voice = "听写中"
        self.live_on = True
        self._redraw()
        self._async(lambda: asyncio.run(dictation.transcribe_once(self._voice_stop)), insert, failed)

    def _remember_focus(self):
        if os.name == "nt":
            user = ctypes.windll.user32
            hwnd = user.GetForegroundWindow()
            pid = ctypes.c_ulong()
            if (
                hwnd
                and user.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
                and pid.value != os.getpid()
            ):
                self._return_to = hwnd
        if self._reply_win and self._reply_expiry < time.monotonic():
            self._clear_reply()
        if self.live_on:
            self._tick_rich_waveform()
        self.root.after(100, self._remember_focus)

    def _restore_focus(self):
        if self._return_to and os.name == "nt":
            user = ctypes.windll.user32
            if user.IsWindow(self._return_to):
                user.SetForegroundWindow(self._return_to)

    def _quit_app(self):
        self._closed = True
        if self._preview:
            self._preview.close()
        self._voice_stop.set()
        self._pool.shutdown(wait=False, cancel_futures=True)
        super()._quit_app()

    def run(self):
        self._preview = LivePreview(self)
        # Rebuild a task card if the bar was opened in the middle of a task.
        if self.active:
            self._progress_id = None
            self._show_progress(self.active)
        self._preview.sync()
        self._poll()
        self._remember_focus()
        self.root.mainloop()
