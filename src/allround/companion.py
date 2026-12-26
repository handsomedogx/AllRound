"""MiniSkydive's native Windows bar, backed by the AllRound queue.

Deliberately reuse the existing Tk builder, renderer, cards, and drag handlers
without starting its separate WebSocket desktop or always-on audio loops.
"""

import ctypes
import http.client
import json
import os
import time
import webbrowser
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from urllib.parse import urlencode

from PIL import Image, ImageDraw
from windows import ui_theme
from windows.miniskydive_win import MiniSkydiveWindowsClient
from windows.ui_components import _photo, _set_image

from . import dictation
from .config import BASE_URL, HOST, PORT, ROOT
from .live_preview import LivePreview, PreviewPane
from .status import STATES, Target, local_time, state_of, terminal
from .workstation import MAX_BAR_WIDTH, MIN_BAR_WIDTH, BarPositionPreference, BarWidthPreference

_BAR_DATA = ROOT / "data"

LABELS = {
    "tip_ink": "新建会话  ·  Ctrl+N",
    "tip_api": "切换会话  ·  Ctrl+K",
    "tip_activity": "打开 Web 控制台  ·  Ctrl+H",
    "card_reply_kicker": "AllRound",
    "bar_placeholder_busy": "处理中…",
}


def _glyph(name, size, color):
    """Draw the console and voice keys at the same visual weight as the upstream pen."""
    image = Image.new("RGBA", (96, 96))
    pen = ImageDraw.Draw(image)
    if name == "console":
        pen.rounded_rectangle((6, 12, 90, 72), radius=10, outline=color, width=8)
        pen.line((48, 70, 48, 84), fill=color, width=8)
        pen.line((29, 85, 67, 85), fill=color, width=8)
        pen.line((20, 26, 37, 42, 20, 56), fill=color, width=7, joint="curve")
        pen.line((45, 55, 69, 55), fill=color, width=7)
    else:
        pen.rounded_rectangle((31, 6, 65, 58), radius=17, outline=color, width=8)
        pen.arc((18, 14, 78, 74), 0, 180, fill=color, width=8)
        pen.line((48, 72, 48, 87), fill=color, width=8)
        pen.line((32, 88, 64, 88), fill=color, width=8)
    return image.resize((size, size), Image.Resampling.LANCZOS)


def _short(text, limit=38):
    line = " ".join((text or "").split())
    return line if len(line) <= limit else line[: limit - 1] + "…"


class _RequestError(RuntimeError):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


def request(path, *, mode=None, data=None):
    """Do not use a system proxy or follow redirects for control traffic."""
    timeout = {"/api/devices": 10, "/api/mail/test": 45, "/api/model/test": 60}.get(path, 2)
    conn = http.client.HTTPConnection(HOST, PORT, timeout=timeout)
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
            raise _RequestError(response.status, payload.get("error", "请求失败。"))
        return payload
    except TimeoutError:
        if path == "/api/model/test":
            raise RuntimeError("模型测试超时，请检查接口地址和网络后重试。") from None
        raise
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
    _preview = None
    _preview_win = _preview_pane = None
    _dismissed = None
    mail_window = None
    model_window = None
    target = Target()
    _target_window = None
    _voice_pending = False
    _shown_hint = None
    _step_hint = ""
    _archived = False
    _session_change = frozenset()

    def __init__(self, status):
        self.mode = status["mode"]
        self.model = status.get("model")
        self.snapshot = status
        self._outcome_heading = None
        self.active = None
        self.conversation = None
        self.title = ""
        self.last_seen = None
        self._poll_id = 0
        self._initialized = False
        self._closed = False
        self._sending = False
        self._drafts = {}
        self._offline_since = None
        self._return_to = None
        self._pool = ThreadPoolExecutor(max_workers=3, thread_name_prefix="allround-ui")
        super().__init__(BASE_URL, owns_backend=False)
        self.root.title("AllRound Windows")
        self.root.protocol("WM_DELETE_WINDOW", self._quit_app)
        self.root.bind("<Map>", self._mapped, add="+")
        self.root.bind("<Control-n>", lambda _: self._new_chat())
        self.root.bind("<Control-k>", self._switch_shortcut)
        self.entry.bind("<Control-k>", self._switch_shortcut)
        self.entry.bind("<Control-space>", lambda _: self._toggle_mic())
        self.root.bind("<Control-h>", self._console_shortcut)
        self.entry.bind("<Control-h>", self._console_shortcut)
        self.root.bind("<Control-d>", self._target_shortcut)
        self.entry.bind("<Control-d>", self._target_shortcut)
        self.root.bind("<Escape>", self._escape)
        self.root.bind("<Button-3>", self._console_shortcut)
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
        self._tools.pop("settings")[0].destroy()
        for key, icon in (("api", "list"), ("activity", "console")):
            button, _ = self._tools[key]
            button.glyph_color = None
            self._tools[key] = (button, icon)
        left, _, right, _ = self._area
        width = BarWidthPreference.load(_BAR_DATA).width
        self._bar_w = min(self._sp(width), right - left - self._sp(16))
        position = BarPositionPreference.load(_BAR_DATA)
        if position is None:
            self._bar_xy = ((right + left - self._bar_w) // 2, self._bar_xy[1])
        else:
            self._bar_xy = position.to_pixels(self._area, (self._bar_w, self._bar_h))
        self.root.geometry(f"{self._bar_w}x{self._bar_h}+{self._bar_xy[0]}+{self._bar_xy[1]}")
        self._target_slot = self.tk.Frame(self.root, bg=self.p["bar_bg"])
        self._shown_target = None
        self._resize_drag = self._resize_timer = None
        self.bar_canvas.bind("<Motion>", self._bar_cursor)
        self.bar_canvas.bind("<ButtonRelease-1>", self._finish_drag)
        # Keep the native click handler first so dragging the mic never starts dictation.
        self._mic.bind("<ButtonRelease-1>", self._finish_drag, add="+")
        self._redraw()

    def _resize_edge(self, event):
        # Only the uncovered ends of the canvas are handles. Keep the mic draggable.
        if event.widget is self.bar_canvas:
            if event.x < self._sp(9):
                return -1
            if event.x >= self._bar_w - self._sp(10):
                return 1
        return 0

    def _bar_cursor(self, event):
        cursor = "sb_h_double_arrow" if self._resize_edge(event) else ""
        if self.bar_canvas.cget("cursor") != cursor:
            self.bar_canvas.configure(cursor=cursor)

    def _on_drag_start(self, event):
        edge = self._resize_edge(event)
        if not edge:
            return super()._on_drag_start(event)
        fixed = self._bar_xy[0] + (self._bar_w if edge < 0 else 0)
        self._resize_drag = edge, fixed, event.x_root, self._bar_w
        self._resize_material = self._bar_material

    def _on_drag_move(self, event):
        if self._resize_drag is None:
            return super()._on_drag_move(event)
        # Coalesce motion events so glass rendering doesn't lag behind the pointer.
        self._resize_x = event.x_root
        if self._resize_timer is None:
            self._resize_timer = self.root.after(16, self._apply_resize)

    def _apply_resize(self, *, final=False):
        self._resize_timer = None
        edge, fixed, origin, initial = self._resize_drag
        left, _, right, _ = self._area
        available = fixed - left if edge < 0 else right - fixed
        limit = min(right - left - self._sp(16), self._sp(MAX_BAR_WIDTH))
        requested = initial + edge * (self._resize_x - origin)
        width = min(available, limit, max(self._sp(MIN_BAR_WIDTH), requested))
        if final and width != initial:
            # Match the integer logical width restored at startup. A one-pixel
            # rounding difference at fractional DPI would also shift the saved position.
            width = min(limit, self._sp(round(width / self.dpi_scale)))
        if width == self._bar_w:
            return
        x = max(left, min(right - width, fixed - width if edge < 0 else fixed))
        y = self._bar_xy[1]
        self._bar_xy = x, y
        self._bar_w = width
        self.root.geometry(f"{width}x{self._bar_h}+{x}+{y}")
        # Stretch only the flat middle while dragging. Rebuilding the glass,
        # microphone and every icon on each mouse move stalls Tk at high DPI.
        src = self._resize_material
        cap = min(src.height, min(src.width, width) // 3)
        middle = src.crop((cap, 0, src.width - cap, src.height))
        bar = Image.new(src.mode, (width, src.height))
        bar.paste(src.crop((0, 0, cap, src.height)))
        bar.paste(middle.resize((width - cap * 2, src.height)), (cap, 0))
        bar.paste(src.crop((src.width - cap, 0, src.width, src.height)), (width - cap, 0))
        self._bar_material = bar
        self.bar_canvas.photo = _photo(bar, keyed=True)
        self.bar_canvas.itemconfigure(self._bar_image_id, image=self.bar_canvas.photo)
        self._layout_controls()
        self._position_cards()

    def _finish_drag(self, event):
        if self._resize_drag is None:
            if self._dragging:
                self._dragging = False
                self._save_bar_geometry()
            return
        if self._resize_timer is not None:
            self.root.after_cancel(self._resize_timer)
        self._resize_x = event.x_root
        self._apply_resize(final=True)
        _, _, _, initial = self._resize_drag
        changed = self._bar_material is not self._resize_material
        self._resize_drag = self._resize_material = None
        self._bar_cursor(event)
        if changed:
            self._redraw()
        if self._bar_w != initial:
            self._save_bar_geometry(resized=True)

    def _save_bar_geometry(self, *, resized=False):
        # Both edges affect the available travel, even when the left corner stays put.
        try:
            if resized:
                width = max(MIN_BAR_WIDTH, round(self._bar_w / self.dpi_scale))
                BarWidthPreference(width).save(_BAR_DATA)
            position = BarPositionPreference.from_pixels(
                self._bar_xy, self._area, (self._bar_w, self._bar_h)
            )
            position.save(_BAR_DATA)
        except OSError:
            self._warn("悬浮条已调整，但未能保存布局。")

    def _paint_tools(self):
        # Supply our own monitor symbol to the same hover/focus animation as the other tools.
        if "activity" in self._tools and self._tools["activity"][1] == "console":
            button = self._tools["activity"][0]
            color = self.p["fg" if self._hover_tool == "activity" else "secondary"]
            if button.glyph_color != color:
                button.glyph = _glyph("console", self._sp(18), color)
                button.glyph_color = color
        super()._paint_tools()

    def _paint_microphone(self):
        size = self._sp(36)
        x, y = self._sp(9), (self._bar_h - size) // 2
        fill = self._bar_material.crop((x, y, x + size, y + size))
        accent = self.p["action"]
        color = ui_theme.blend_hex(accent, self.p["bar_bg"], .20 if self.root.focus_get() == self._mic else .10)
        fill.alpha_composite(ui_theme.rounded(size, size, size // 2, color))
        mic = _glyph("mic", self._sp(18), accent)
        gap = (size - mic.width) // 2
        fill.alpha_composite(mic, (gap, gap))
        self._mic.configure(width=size, height=size)
        self._mic.delete("all")
        self._mic.photo = _photo(fill)
        self._mic.create_image(0, 0, anchor="nw", image=self._mic.photo)

    def _redraw_rich_bar(self):
        previous = self._last_bar
        super()._redraw_rich_bar()
        if previous == self._last_bar or not hasattr(self, "_target_slot"):
            return
        self._layout_controls()
        self._paint_tools()
        self._paint_microphone()
        self._refresh_preview()

    def _layout_controls(self):
        # The original strip reserves four tools. Anchor our three to the right
        # edge and give the spare slot back to the entry. The pen already has
        # about 9 px of padding inside its 32 px hit target.
        self._tool_left = self._bar_w - self._sp(10) - len(self._tools) * self._sp(32)
        divider = self._tool_left - self._sp(1)
        canvas = self.bar_canvas
        line = next(item for item in canvas.find_all() if canvas.type(item) == "line")
        gained = divider - int(canvas.coords(line)[0])
        canvas.move(line, gained, 0)
        if self._action.place_info():
            self._action.place_configure(x=divider - self._sp(10))
        for i, (button, _) in enumerate(self._tools.values()):
            button.place_configure(x=self._tool_left + i * self._sp(32))
        # Preserve the action gap from the current entry rectangle, including
        # when resizing without a full redraw.
        pos = self.entry.place_info()
        x = self._sp(56)
        width = int(pos["x"]) + int(pos["width"]) + gained - x
        if self._shown_target != self.target:
            for child in self._target_slot.winfo_children():
                child.destroy()
            phone = self.target.kind in {"android", "cooperative"}
            suffix = self.target.serial.partition("._adb-")[0][-5:]
            caption = f"{self.target.label} · {suffix}" if phone else self.target.label
            self._target_button = self._button(
                self._target_slot, caption + " ▼", self._toggle_targets,
                kind="primary" if phone else "secondary",
            )
            self._target_button.pack()
            self._shown_target = self.target
        self._target_slot.place(x=x, y=self._bar_h // 2, anchor="w")
        offset = self._target_button.winfo_reqwidth() + self._sp(10)
        for widget in (self.entry, self._placeholder):
            if widget.place_info():
                widget.place_configure(x=x + offset, width=max(1, width - offset))
        self._shown_hint = None
        if self.active:
            self._refresh_hint()
        elif self.title and self._placeholder.place_info():
            self._fit_continue_hint(width - offset)

    def _fit_continue_hint(self, width):
        # Shorten just the title so the trailing verb survives a narrow input.
        label = self._placeholder
        if label.photo.width() <= width or not label.cget("text").startswith("从 "):
            return
        low, high = 1, 15
        while low < high:
            mid = (low + high + 1) // 2
            text = f"从 {_short(self.title, mid)} 继续"
            if self._type(text, 14, self.p["muted"]).width <= width:
                low = mid
            else:
                high = mid - 1
        text = f"从 {_short(self.title, low)} 继续"
        label.configure(text=text)
        _set_image(label, self._type(text, 14, self.p["muted"]))

    def _refresh_hint(self):
        if not self._placeholder.place_info() or self._draft.get() or self.root.focus_get() is self.entry:
            self._shown_hint = None
            return
        hint = self._step_hint or LABELS["bar_placeholder_busy"]
        if self._offline_since:
            hint = "工作站未连接，正在重试…"
        elif self.active.get("stopping"):
            hint = "正在停止…"
        if hint != self._shown_hint:
            self._placeholder.configure(image="", text=hint, font=self._font(14), fg=self.p["muted"])
            self._shown_hint = hint

    def _hide_preview(self):
        if self._preview_win is not None:
            win = self._preview_win
            self._preview_win = self._preview_pane = None
            win.destroy()

    def _dismiss_preview(self):
        if self.active:
            self._dismissed = self.active["id"]
        self._preview.close()

    def _refresh_preview(self):
        frame = self._preview.visible_frame if self._preview else None
        if (
            not frame or getattr(self, "_closed", False) or self._offline_since
            or self._drawer_win or self._reply_win or self._draft.get()
            or self.root.focus_get() is self.entry
        ):
            self._hide_preview()
            return
        if self._preview_pane and self._preview_pane.last["task_id"] != frame["task_id"]:
            self._hide_preview()
        if self._preview_win is None:
            win = self._preview_win = self._floating_window()
            win.bind("<Escape>", lambda _: self._dismiss_preview())
            card = self._panel(win, 16, surface="bar_bg", inset=15, top=7)
            self._preview_pane = PreviewPane(self, card, self._dismiss_preview)
            self._preview_pane.show(frame)
            self._show_card(win)
        else:
            self._preview_pane.show(frame)

    def _position_cards(self):
        super()._position_cards()
        win = self._preview_win
        if win is None:
            return
        if self._drawer_win or self._reply_win:
            self._hide_preview()
            return
        # Follow the bar on drag. Flip below it near the top of the work area.
        x, y = self._bar_xy
        left, top, right, bottom = self._area
        gap = self._sp(8)
        above = y - gap - top
        below = bottom - y - self._bar_h - gap
        height = min(win.winfo_reqheight(), max(1, above, below))
        x = max(left, min(x, right - self._bar_w))
        y = y - gap - height if above >= height else y + self._bar_h + gap
        win.geometry(f"{self._bar_w}x{height}+{x}+{y}")

    def _t(self, key, **fmt):
        if key == "bar_placeholder_busy" and getattr(self, "_step_hint", ""):
            return self._step_hint
        if key in {"card_reply_kicker", "card_warning"} and self._outcome_heading:
            return self._outcome_heading
        if key in {"bar_placeholder", "bar_placeholder_paused"}:
            if self._offline_since:
                return "工作站未连接，正在重试…"
            if self.snapshot.get("needs_setup"):
                return "按 Ctrl+H 打开模型配置"
            if self._archived:
                return "发送将恢复 · " + _short(self.title, 10)
            if state_of(self.snapshot) == "queued":
                return "任务排队中，回车可继续排队"
            if self.title:
                return f"从 {_short(self.title, 15)} 继续"
            if self.target.kind == "cooperative":
                return "描述需要电脑和手机协同完成的任务…"
            if self.target.kind == "android":
                return "输入要在手机上完成的任务…"
            return "向 AllRound 发送任务…"
        return LABELS[key] if key in LABELS else super()._t(key, **fmt)

    def _status_visual(self, raw_status):
        state = "offline" if self._offline_since else state_of(self.snapshot)
        return "", self.p[STATES[state][1]], bool(self.active), False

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

        path = "/api/status"
        if self.conversation:
            path += "?" + urlencode({"conversation_id": self.conversation})
        self._async(partial(request, path), done, disconnected)

    def _disconnected(self, _message):
        if not self._offline_since:
            self._offline_since = time.monotonic()
            if self._preview:
                self._preview.close()
            self._redraw()
        if time.monotonic() - self._offline_since > 6:
            self._quit_app()
            return
        self._schedule(600)

    def _schedule(self, delay):
        current = self._poll_id
        self.root.after(delay, lambda: self._poll() if current == self._poll_id else None)

    def _polled(self, data):
        if data.get("bar_enabled") is False:
            self._quit_app()
            return
        self._offline_since = None
        self._apply_snapshot(data)
        self._schedule(220 if self.active else 700)

    def _apply_snapshot(self, data):
        if self.mode != data["mode"]:
            if self.mail_window:
                self.mail_window.close()
            if self.model_window:
                self.model_window.close()
            self.mode = data["mode"]
            self._initialized = False
            self._drafts.clear()
            self._draft.set("")
            self._clear_reply()
            self._close_drawer()
            self.conversation = self.last_seen = None
            self.title = ""
            self._archived = False
            self._session_change = frozenset()
            self.target = Target()
            self._last_bar = None
        self.snapshot = data
        self.model = data.get("model")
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
        # Only restore on startup. A queued task starting on a different
        # device must not redirect the user's next message.
        if latest and not self._initialized and not latest.get("archived"):
            self._select_chat(
                latest["conversation_id"], latest.get("title") or latest["text"],
                Target.from_record(latest),
            )
        elif self._initialized:
            self._sync_selection(data.get("selected_conversation"))
        self._initialized = True
        if self.active:
            self._show_progress(self.active)
        if self._preview:
            self._preview.sync()
        self._redraw_rich_bar()

    def _show_outcome(self, task):
        state = task["status"]
        if state in ("queued", "running"):
            return
        text = (
            task["result"] or task["error"] or ("已停止任务" if state == "cancelled" else "任务已结束")
        )
        target = Target.from_record(task).label
        stamp = local_time(task.get("finished_at"))
        self._outcome_heading = f"{target}  ·  任务{STATES[state][0]}  ·  {stamp}"
        try:
            self._show_reply_card(_short(text, 96), is_warning=state in ("failed", "interrupted"))
        finally:
            self._outcome_heading = None

    def _show_progress(self, task):
        # Keep routine capture, setup and token accounting in the console only.
        events = task.get("events") or ()
        latest = events[-1] if events else {}
        self._step_hint = (
            _short(latest.get("message"), 19)
            if latest.get("kind") in ("warning", "action") else ""
        )
        if self.active and hasattr(self, "_placeholder"):
            self._refresh_hint()

    def _sync_selection(self, selected):
        # A status request can return after a switch or before a local mutation is acknowledged.
        if (not selected or not self.conversation or selected.get("id") != self.conversation
                or self._sending or self.conversation in self._session_change):
            return
        if selected.get("missing"):
            self._detach_deleted_chat()
            self._warn("当前会话已删除。输入内容已保留，再次发送将新建会话。")
            return
        title = selected.get("title") or self.title
        archived = bool(selected.get("archived"))
        if (self.title, self._archived) != (title, archived):
            self._select_chat(self.conversation, title, archived=archived)

    def _select_chat(self, cid, title, target=None, *, archived=False):
        if target is not None:
            self.target = target
        self.conversation, self.title = cid, title
        self._archived = archived
        self._redraw()

    def _target_shortcut(self, _event):
        self._toggle_targets()
        return "break"

    def _choose_target(self, serial, *, cooperative=False):
        if cooperative and not serial:
            self._warn("请先选择协同控制的手机。")
            return
        if serial and self.snapshot.get("needs_setup"):
            self._warn("请先保存模型配置。")
            return
        kind = "cooperative" if cooperative else "android"
        target = Target(kind, serial) if serial else Target()
        self._close_drawer()
        if self.target != target:
            self._select_chat(None, "", target)
        self.entry.focus_force()

    def _toggle_targets(self):
        same = self._drawer_win is not None and self._drawer_win is self._target_window
        self._close_drawer()
        if same:
            return
        win = self._drawer_win = self._target_window = self._floating_window()
        win.bind("<Escape>", lambda _: self._close_drawer())
        card = self._panel(win, 20, surface="bar_bg", inset=16, top=12)
        head = self._card_header(card, "控制设备  ·  Ctrl+D", self._close_drawer, "action")

        def add_device(parent, caption, target):
            selected = self.target == target
            self._button(
                parent, ("●  " if selected else "") + caption,
                partial(self._choose_target, target.serial, cooperative=target.kind == "cooperative"),
                kind="link" if selected else "quiet", size=14,
            ).pack(anchor="w", pady=self._sp(2))

        add_device(card, "Windows  ·  主屏幕", Target())
        self._button(head, "手机管理", self._open_settings_dialog, kind="link").pack(side="right")
        self._rule(card, pad=self._sp(5))
        if self.snapshot.get("needs_setup"):
            self._label(card, "请先保存模型配置，再选择手机。", 13, color="amber").pack(
                anchor="w", pady=self._sp(5)
            )
            self._show_card(win)
            return
        body = self._frame(card)
        body.pack(fill="x")
        self._label(
            card, "切换设备将新建会话。模型会接收所选设备的画面。协同模式允许模型在电脑和手机间自动切换并操作两端。",
            12, color="amber", wraplength=self._bar_w - self._sp(60),
        ).pack(anchor="w", pady=self._sp(5))

        def refresh():
            for child in body.winfo_children():
                child.destroy()
            loading = self._label(body, "正在查找 ADB 设备…", 13, color="secondary")
            loading.pack(anchor="w")
            self._show_card(win)

            def received(data):
                if not loading.winfo_exists():
                    return
                loading.destroy()
                phones = data.get("devices", [])
                online = set()
                for phone in phones:
                    serial = phone["serial"]
                    name = f"{phone.get('model') or 'Android'}  ·  {serial}"
                    if serial and serial == data.get("default_serial"):
                        name = "默认  ·  " + name
                    title = f"手机  ·  {name}"
                    if phone["state"] == "device" and serial:
                        online.add(serial)
                        add_device(body, _short(title, 60), Target("android", serial))
                        add_device(
                            body, _short("协同  ·  Windows + " + name, 60), Target("cooperative", serial)
                        )
                    else:
                        state = "待授权" if phone["state"] == "unauthorized" else "离线"
                        text = _short(title, 54) + "  ·  " + state
                        self._label(body, text, 13, color="secondary").pack(anchor="w")
                note = data.get("error")
                if not note and self.target.serial and self.target.serial not in online:
                    note = "所选手机已断开，请重新连接或选择其他设备。"
                if not note and not online:
                    note = "未发现可用手机。请打开 USB 或无线调试并授权连接，然后刷新。"
                if note:
                    self._label(
                        body, note, 13, color="secondary", wraplength=self._bar_w - self._sp(60)
                    ).pack(anchor="w", pady=self._sp(4))
                self._show_card(win)

            self._async(
                partial(request, "/api/devices", mode=self.mode), received,
                lambda message: received({"error": message}),
            )

        self._button(head, "刷新设备", refresh, kind="link").pack(side="right")
        refresh()

    def _switch_shortcut(self, _event):
        self._toggle_drawer("api")
        return "break"

    def _change_selection(self, cid, title, target, *, archived=False):
        if (cid, target) != (self.conversation, self.target):
            old = (self.conversation, self.target)
            if draft := self._draft.get():
                self._drafts[old] = draft
            self._draft.set(self._drafts.pop((cid, target), ""))
        self._select_chat(cid, title, target, archived=archived)

    def _detach_deleted_chat(self):
        if self._draft.get():
            self._select_chat(None, "")  # Keep the text, selection and caret in the entry.
        else:
            self._change_selection(None, "", self.target)

    def _switch_chat(self, cid, title, target, *, archived=False):
        if self._sending or cid in self._session_change:
            self._warn("正在处理请求，请稍后切换会话。")
            return
        self._close_drawer()
        self._clear_reply()
        self._change_selection(cid, title, target, archived=archived)
        self.entry.focus_force()
        self.entry.icursor("end")

    def _new_chat(self):
        self._switch_chat(None, "", self.target)

    def _toggle_sessions(self):
        same = self._active_drawer == "api"
        self._close_drawer()
        if same:
            return
        self._active_drawer = "api"
        _SessionMenu(self)
        self._redraw()

    def load_reasoning(self, task_id, event_id, success, error):
        self._load_event(task_id, event_id, "reasoning", success, error)

    def load_detail(self, task_id, event_id, success, error):
        self._load_event(task_id, event_id, "detail", success, error)

    def _load_event(self, task_id, event_id, field, success, error):
        """Fetch only the excerpt explicitly opened in this history window."""
        url = f"/api/tasks/{task_id}/events/{event_id}/{field}"
        mode = self.mode

        def read():
            return request(url, mode=mode)[field]

        self._async(read, success, error)

    def _console_shortcut(self, _event):
        self._open_console()
        return "break"

    def _open_console(self, section=None):
        self._close_drawer()
        current = self.active["conversation_id"] if self.active else self.conversation
        page = "model" if self.snapshot.get("needs_setup") else section or current
        url = BASE_URL + "/" + ("#" + page if page else "")
        if not webbrowser.open(url):
            self._warn("请在本机浏览器打开 " + url)

    def _open_settings_dialog(self):
        self._open_console("settings")

    def _open_model_window(self):
        from .model_dialog import ModelDialog

        self._close_drawer()
        if self.model_window is None:
            self.model_window = ModelDialog(self, request, _exclude_capture)
        self.model_window.show()

    def _model_saved(self, data):
        if self.mode == data["mode"] == "live":
            self.model = data["model"]
            self.snapshot = {
                **self.snapshot, "model": self.model, "needs_setup": not data["configured"],
                "preview_available": data["configured"] and data["record_reasoning"],
            }
            if self._preview:
                self._preview.sync()
        self._poll()

    def _open_mail_window(self):
        from .mail_dialog import MailDialog

        self._close_drawer()
        if self.mail_window is None:
            self.mail_window = MailDialog(self, request, _exclude_capture)
        self.mail_window.show()

    def _open_wechat(self):
        self._close_drawer()
        if not webbrowser.open(BASE_URL + "/#wechat"):
            self._warn("无法打开浏览器，请在本机访问 " + BASE_URL + "/#wechat")

    def _toggle_drawer(self, kind):
        self._tool_hover(kind, False)
        if kind == "ink":
            self._new_chat()
        elif kind == "api":
            self._toggle_sessions()
        else:
            self._open_console()

    def _send_task(self, text):
        if self._sending:
            return False
        if self.snapshot.get("needs_setup"):
            self._open_console("model")
            return False
        if self.conversation in self._session_change:
            self._warn("正在处理会话，请稍后再发送。")
            return False
        if getattr(self, "_active_drawer", None) == "api":
            self._warn("请先选择会话，或关闭会话列表后再发送。")
            return False
        if self._target_window is not None and self._drawer_win is self._target_window:
            self._warn("请先选择控制设备，或关闭设备列表后再发送。")
            return False
        self._sending = True
        cid, target, mode = self.conversation, self.target, self.mode
        payload = target.submission(text, cid)

        def failed(msg):
            self._sending = False
            self._warn(msg)
            if cid and self.conversation == cid:
                self._poll()

        def sent(task):
            self._sending = False
            if (self.conversation, self.target, self.mode) == (cid, target, mode):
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

    def _escape(self, _event):
        if self._drawer_win is not None:
            self._close_drawer()
        else:
            self._on_stop_clicked()
        return "break"

    def _toggle_mic(self):
        """Give the Windows text service a live caret, after releasing shortcut modifiers."""
        if self._sending or self._voice_pending:
            return "break"
        self._close_drawer()
        self.entry.focus_force()
        self._voice_pending = True
        deadline = time.monotonic() + 1.5
        origin = (self.conversation, self.target, self.mode)

        def invoke():
            self._voice_pending = False
            if self._closed or self._sending or self.root.focus_get() is not self.entry:
                return
            if origin != (self.conversation, self.target, self.mode):
                return
            try:
                if dictation.modifiers_pressed():
                    if time.monotonic() >= deadline:
                        self._warn("请松开快捷键，或在输入框中直接按 Win+H。")
                        return
                    self._voice_pending = True
                    self.root.after(40, invoke)
                    return
                dictation.start_voice_typing()
            except RuntimeError as exc:
                self._warn(str(exc))

        self.root.after(60, invoke)
        return "break"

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
        self.root.after(100, self._remember_focus)

    def _restore_focus(self):
        if self._return_to and os.name == "nt":
            user = ctypes.windll.user32
            if user.IsWindow(self._return_to):
                user.SetForegroundWindow(self._return_to)

    def _quit_app(self):
        self._closed = True
        if self.mail_window:
            self.mail_window.close()
        if self.model_window:
            self.model_window.close()
        if self._preview:
            self._preview.close()
        self._pool.shutdown(wait=False, cancel_futures=True)
        super()._quit_app()

    def run(self):
        self._preview = LivePreview(self, on_update=self._refresh_preview)
        self._preview.sync()
        self._poll()
        self._remember_focus()
        self.root.mainloop()


class _SessionMenu:
    """Five choices per view. Batch selection belongs only to this open menu and tab."""

    _LIMIT = 500

    def __init__(self, bar):
        self.bar, self.mode = bar, bar.mode
        self.archived = False
        self.updating = False
        self.selection = None
        self.win = bar._drawer_win = bar._floating_window()
        self.win.bind("<Escape>", lambda _: bar._close_drawer())
        card = bar._panel(self.win, 18, surface="bar_bg", inset=14, top=10)
        head = bar._card_header(card, "切换会话  ·  Ctrl+K", bar._close_drawer, "action")
        self.tabs = bar._frame(head)
        self.tabs.pack(side="right", padx=bar._sp(6))
        self.picker = bar._frame(head)
        self.picker.pack(side="right")
        self.body = bar._frame(card)
        self.body.pack(fill="x")
        self._tab(False)

    def _visible(self):
        return self.bar._drawer_win is self.win and self.bar.mode == self.mode

    def _tab(self, archived):
        if self.updating:
            return
        self.selection = None
        self.archived = archived
        for child in self.tabs.winfo_children():
            child.destroy()
        for value, caption in ((False, "最近"), (True, "已归档")):
            self.bar._button(
                self.tabs, caption, partial(self._tab, value), kind="primary" if value == archived else "quiet",
            ).pack(side="left", padx=self.bar._sp(2))
        self._load(1)

    def _reset(self):
        for container in (self.body, self.picker):
            for child in container.winfo_children():
                child.destroy()

    def _notice(self, text):
        self._reset()
        label = self.bar._label(self.body, text, 13, color="secondary")
        label.pack(anchor="w", pady=self.bar._sp(4))
        self.bar._show_card(self.win)
        return label

    def _load(self, page, index=0, notice=""):
        marker = self._notice("正在读取会话…")
        path = f"/api/conversations?page={page}" + ("&archived=true" if self.archived else "")

        def received(data):
            if not self._visible() or not marker.winfo_exists():
                return
            if page > 1 and not data["conversations"]:
                # Removing the only conversation on a server page can leave it empty.
                self._load(page - 1, 35, notice)
                return
            self.data = data
            self._draw(index, notice=notice)

        def failed(message):
            if self._visible() and marker.winfo_exists():
                self._notice(_short(message, 24))

        self.bar._async(partial(request, path, mode=self.mode), received, failed)

    def _toggle_multi(self):
        self.selection = {} if self.selection is None else None
        self._draw(self.index)

    def _pick(self, item=None, *, clear=False):
        if clear:
            self.selection.clear()
        elif item is not None and item["id"] in self.selection:
            del self.selection[item["id"]]
        else:
            rows = [item] if item is not None else self.data["conversations"][self.index:self.index + 5]
            additions = {row["id"]: row for row in rows}
            if len(self.selection.keys() | additions.keys()) > self._LIMIT:
                self._draw(self.index, notice=f"每次最多选择 {self._LIMIT} 条会话。")
                return
            self.selection.update(additions)
        self._draw(self.index)

    def _batch_tools(self):
        bar = self.bar
        row = bar._frame(self.body)
        row.pack(fill="x", pady=(0, bar._sp(3)))
        bar._label(row, f"已选 {len(self.selection)} 条", 12, color="action", bold=True).pack(side="left")
        bar._button(row, "本页全选", self._pick, kind="link").pack(side="left", padx=bar._sp(4))
        if self.selection:
            bar._button(row, "清空", partial(self._pick, clear=True), kind="quiet").pack(side="left")
            bar._button(row, "批量删除", self._confirm, kind="danger").pack(side="right")
            bar._button(
                row, "批量恢复" if self.archived else "批量归档", self._change, kind="link",
            ).pack(side="right")
        bar._rule(self.body, pad=bar._sp(2))

    def _draw(self, index, managing=None, *, notice=""):
        bar = self.bar
        self._reset()
        chats = self.data["conversations"]
        self.index = index = min(index, max(0, (len(chats) - 1) // 5 * 5))
        multi = self.selection is not None
        if chats or multi:
            bar._button(self.picker, "取消多选" if multi else "多选", self._toggle_multi, kind="link").pack()
        if notice:
            bar._label(
                self.body, notice, 12, color="amber", justify="left", wraplength=bar._bar_w - bar._sp(54),
            ).pack(anchor="w", pady=bar._sp(4))
        if multi:
            self._batch_tools()
        for item in chats[index:index + 5]:
            row = bar._frame(self.body)
            row.pack(fill="x", pady=bar._sp(2))
            cid = item["id"]
            target = Target.from_record(item)
            device = target.label + (" · " + target.serial[-5:] if target.serial else "")
            if multi:
                selected = cid in self.selection
                text = ("●  " if selected else "○  ") + device + "   " + _short(item["title"], 17)
                choose = bar._button(
                    row, text, partial(self._pick, item), kind="link" if selected else "quiet", size=14,
                )
                choose.configure(anchor="w")
                choose.pack(fill="x")
            elif managing == cid:
                bar._button(row, "取消", partial(self._draw, index), kind="quiet").pack(side="right")
                if item.get("status") in ("queued", "running"):
                    bar._label(row, STATES[item["status"]][0], 12, color="secondary").pack(side="right")
                else:
                    bar._button(row, "删除", partial(self._confirm, item), kind="danger").pack(side="right")
                bar._button(
                    row, "恢复" if self.archived else "归档", partial(self._change, item), kind="link",
                ).pack(side="right")
                bar._label(row, _short(item["title"], 15), 13, bold=True).pack(side="left")
            else:
                bar._button(row, "…", partial(self._draw, index, cid), kind="quiet", size=16).pack(side="right")
                current = cid == bar.conversation
                text = ("●  " if current else "") + device + "   " + _short(item["title"], 17)
                bar._button(
                    row, text, partial(bar._switch_chat, cid, item["title"], target, archived=self.archived),
                    kind="link" if current else "quiet", size=14,
                ).pack(side="left")
        if not chats:
            text = "暂无已归档会话。" if self.archived else "还没有会话，输入任务即可开始。"
            bar._label(self.body, text, 13, color="secondary").pack(anchor="w")
        page = self.data.get("page", 1)
        if index or page > 1 or len(chats) > index + 5 or self.data.get("has_more"):
            nav = bar._frame(self.body)
            nav.pack(fill="x", pady=(bar._sp(4), 0))
            if index or page > 1:
                back = partial(self._draw, index - 5) if index else partial(self._load, page - 1, 35)
                bar._button(nav, "上一页", back, kind="link").pack(side="left")
            if len(chats) > index + 5 or self.data.get("has_more"):
                more = partial(self._draw, index + 5) if len(chats) > index + 5 else partial(self._load, page + 1)
                bar._button(nav, "下一页", more, kind="link").pack(side="right")
        bar._show_card(self.win)

    def _confirm(self, item=None):
        bar = self.bar
        self._reset()
        width = bar._bar_w - bar._sp(54)
        items = [item] if item else list(self.selection.values())
        title = (f"删除「{_short(items[0]['title'], 80)}」？" if len(items) == 1
                 else f"删除选中的 {len(items)} 条会话？")
        bar._label(
            self.body, title, 14, bold=True, wraplength=width, justify="left",
        ).pack(anchor="w")
        if len(items) > 1:
            names = "、".join(_short(entry["title"], 12) for entry in items[:3])
            bar._label(
                self.body, names + (" 等" if len(items) > 3 else ""), 12,
                color="secondary", wraplength=width, justify="left",
            ).pack(anchor="w", pady=(bar._sp(4), 0))
        message = "会话和全部任务记录将永久删除，无法恢复。\n待发送的回信可能取消，发送中的回信无法撤回。"
        if any((entry["id"], Target.from_record(entry)) in bar._drafts for entry in items):
            message += "\n所选会话中暂存的草稿也会删除。"
        bar._label(self.body, message, 13, color="secondary", wraplength=width, justify="left").pack(
            anchor="w", pady=bar._sp(8),
        )
        buttons = bar._frame(self.body)
        buttons.pack(fill="x")
        bar._button(
            buttons, "确认删除", partial(self._change, item, delete=True), kind="danger",
        ).pack(side="right")
        bar._button(buttons, "取消", partial(self._draw, self.index), kind="quiet").pack(side="right")
        bar._show_card(self.win)

    def _change(self, item=None, *, delete=False):
        bar = self.bar
        if bar._session_change or bar._sending:
            self._draw(self.index, notice="正在处理请求，请稍后再试。")
            return
        items = {item["id"]: item} if item else self.selection.copy()
        key = bar._session_change = frozenset(items)
        self.updating = True
        archived = not self.archived
        if item is None:
            path = "/api/conversations/batch"
            action = "delete" if delete else ("archive" if archived else "restore")
            payload = {"ids": list(items), "action": action}
            if delete:
                payload["confirm"] = True
        else:
            action = "delete" if delete else "archive"
            path = f"/api/conversations/{item['id']}/{action}"
            payload = {"confirm": True} if delete else {"archived": archived}
        self._notice("正在更新会话…")

        def submit():
            try:
                return request(path, mode=self.mode, data=payload)
            except _RequestError as exc:
                return {"error": str(exc), "status": exc.status}

        def finished(result):
            # The menu may have closed while the request was in flight. Still reconcile the
            # selected conversation, but never reopen a drawer or disturb another selection.
            if bar._session_change is not key or bar.mode != self.mode:
                return
            bar._session_change = frozenset()
            self.updating = False
            bar._poll()
            if error := result.get("error"):
                if self._visible():
                    if result.get("status") == 404:
                        self.selection = None
                        self._load(self.data.get("page", 1), self.index, notice=error)
                    else:
                        # A conflict (including queued/running tasks) rejects the whole batch.
                        # Leave the selection intact so the user can deselect and try again.
                        self._draw(self.index, notice=error)
                return
            if delete:
                for cid, entry in items.items():
                    bar._drafts.pop((cid, Target.from_record(entry)), None)
                if bar.conversation in items:
                    bar._detach_deleted_chat()
            elif bar.conversation in items:
                if archived:
                    bar._change_selection(None, "", bar.target)
                else:
                    bar._select_chat(bar.conversation, items[bar.conversation]["title"])
            self.selection = None
            if self._visible():
                self._load(self.data.get("page", 1), self.index)

        bar._async(submit, finished, lambda error: finished({"error": error}))
