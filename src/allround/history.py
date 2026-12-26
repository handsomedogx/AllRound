"""Native Windows conversation browser. All reads and writes go through AllRound."""

import time
from datetime import date, datetime
from functools import partial
from tkinter import font, messagebox
from urllib.parse import urlencode

from windows import ui_theme
from windows.ui_components import _photo

from .status import STATES, Target, duration, local_time, progress_message, state_of, terminal
from .transcript import Transcript


def _single(text):
    return " ".join(text.split())


def _clip(text, measure, available):
    text = _single(text)
    if measure(text) <= available:
        return text
    low, high = 0, len(text)
    while low < high:
        mid = (low + high + 1) // 2
        if measure(text[:mid] + "…") <= available:
            low = mid
        else:
            high = mid - 1
    return text[:low] + "…"


def _time_label(iso):
    when = datetime.fromisoformat(iso).astimezone()
    age = (date.today() - when.date()).days
    if age == 0:
        return when.strftime("%H:%M")
    if age == 1:
        return "昨天"
    return when.strftime("%m/%d" if when.year == date.today().year else "%Y/%m/%d")


def _merge_history(old, fresh):
    """Keep loaded older turns, replacing the overlapping tail with live data."""
    if not fresh:
        return []
    pos = next((n for n, t in enumerate(old) if t["id"] == fresh[0]["id"]), 0)
    return old[:pos] + fresh


class ConversationList:
    """Virtual-size sidebar with a single focus target and keyboard navigation."""

    def __init__(self, parent, owner, select):
        self.owner, self.select = owner, select
        self.p, self.sp = owner.p, owner._sp
        self.rows = []
        self.cursor = self.selected = None
        self.height = self.sp(64)
        self.title_font = font.Font(root=parent, font=owner._font(14, bold=True))
        self.meta_font = font.Font(root=parent, font=owner._font(12))
        self.canvas = c = owner.tk.Canvas(
            parent,
            bg=self.p["sidebar_bg"],
            highlightthickness=0,
            bd=0,
            takefocus=True,
            width=1,
            height=1,
        )
        c.pack(fill="both", expand=True, padx=self.sp(9))
        c.bind("<Configure>", lambda _: self.draw())
        c.bind("<Motion>", lambda e: self.hover(self.index(e)))
        c.bind("<Leave>", lambda _: self.hover(None))
        c.bind("<Button-1>", self.click)
        for key, direction in (("Up", -1), ("Down", 1)):
            c.bind("<" + key + ">", lambda _, d=direction: self.move(d))
        self.images = {}

    def wheel(self, event):
        c = self.canvas
        if c.winfo_containing(event.x_root, event.y_root) != c:
            return
        if self.height * len(self.rows) > c.winfo_height():
            c.yview_scroll(-1 if event.delta > 0 else 1, "units")
            self.hover(self.index(event))
        return "break"

    def index(self, e):
        n = int(self.canvas.canvasy(e.y_root - self.canvas.winfo_rooty()) // self.height)
        return n if 0 <= n < len(self.rows) else None

    def click(self, e):
        self.canvas.focus_set()
        idx = self.index(e)
        if idx is not None:
            self.select(self.rows[idx]["id"])

    def move(self, direction):
        if self.rows:
            pos = next((i for i, t in enumerate(self.rows) if t["id"] == self.selected), -1)
            n = max(0, min(len(self.rows) - 1, pos + direction))
            self.select(self.rows[n]["id"])
            self.reveal()
        return "break"

    def reveal(self):
        n = next((i for i, t in enumerate(self.rows) if t["id"] == self.selected), -1)
        if n < 0 or not self.rows:
            return
        top, bottom = self.canvas.yview()
        if n / len(self.rows) < top:
            self.canvas.yview_moveto(n / len(self.rows))
        elif (n + 1) / len(self.rows) > bottom:
            self.canvas.yview_moveto((n + 1) / len(self.rows) - (bottom - top))

    def hover(self, n):
        if n == self.cursor:
            return
        was, self.cursor = self.cursor, n
        self.canvas.configure(cursor="hand2" if n is not None else "")
        for i in (was, n):
            if i is not None and i < len(self.rows):
                self._row(i)

    def update(self, rows, selected, reset=False):
        if not reset and self.rows == rows and self.selected == selected:
            return
        self.rows, self.selected = rows, selected
        self.cursor = None
        self.draw()
        if reset:
            self.canvas.yview_moveto(0)
            self.reveal()

    def draw(self):
        c = self.canvas
        c.delete("all")
        self.images.clear()
        w = c.winfo_width()
        c.configure(scrollregion=(0, 0, w, max(c.winfo_height(), len(self.rows) * self.height)))
        if w <= 1:
            return
        if not self.rows:
            c.create_text(
                w // 2, self.sp(44), text="没有匹配的会话", font=self.meta_font, fill=self.p["secondary"]
            )
        for i in range(len(self.rows)):
            self._row(i)

    def _row(self, i):
        c, sp, p = self.canvas, self.sp, self.p
        tag = f"item{i}"
        c.delete(tag)
        row = self.rows[i]
        selected = row["id"] == self.selected
        w, y = c.winfo_width(), self.height * i
        if selected or i == self.cursor:
            if selected not in self.images:
                color = ui_theme.blend_hex(p["blue"], p["sidebar_bg"], 0.18) if selected else p["hover"]
                self.images[selected] = _photo(ui_theme.rounded(w, self.height - sp(4), sp(12), color))
            c.create_image(0, y + sp(2), anchor="nw", image=self.images[selected], tags=tag)
        x = sp(13)
        title = f"{Target.from_record(row).label}  ·  {row['title']}"
        text = _clip(title, self.title_font.measure, w - 2 * x)
        c.create_text(
            x,
            y + sp(20),
            anchor="w",
            text=text,
            font=self.title_font,
            fill=p["action" if selected else "fg"],
            tags=tag,
        )
        label, key = STATES[row["status"]]
        cy = y + sp(44)
        r = sp(3)
        c.create_oval(x, cy - r, x + 2 * r, cy + r, fill=p[key], outline="", tags=tag)
        c.create_text(
            x + sp(11),
            cy,
            anchor="w",
            text=f"{label}  ·  {row['task_count']} 轮",
            fill=p["secondary"],
            font=self.meta_font,
            tags=tag,
        )
        c.create_text(
            w - x,
            cy,
            anchor="e",
            text=_time_label(row["updated_at"]),
            fill=p["secondary"],
            font=self.meta_font,
            tags=tag,
        )


class HistoryWindow:
    def __init__(self, owner, request):
        self.owner, self.request = owner, request
        self.mode = owner.mode
        self.p, self.sp, self.tk = owner.p, owner._sp, owner.tk
        self.snapshot = owner.snapshot
        self.selected = None
        self.target = owner.target
        self.drafts = {}
        self.turns = []
        self.title = ""
        self.query = ""
        self.page = 1
        self.has_more = False
        self.closed = False
        self.pending = False
        self._sidebar_seq = 0
        self._turn_seq = 0
        self._state_key = None
        self._last_refresh = 0.0
        self._search_timer = None
        self._last_thread = None
        self._action_id = None

        sp, p = self.sp, self.p
        win = self.win = owner._window("AllRound   ·   会话与执行记录", 1020, 722)
        # Keep the bar topmost, but never pin a large history window over target apps.
        win.attributes("-topmost", False)
        left, top, right, bottom = owner._area
        w, h = min(right - left - sp(16), sp(1020)), min(bottom - top - sp(134), sp(722))
        h = max(h, min(sp(462), bottom - top - sp(55)))
        win.minsize(min(w, sp(750)), min(h, sp(475)))
        win.geometry(
            f"{w}x{h}+{(left + right - w) // 2}+{max(top + sp(38), (top + bottom - h - sp(54)) // 2)}"
        )
        win.protocol("WM_DELETE_WINDOW", self.close)
        win.bind("<Escape>", lambda _: self.close())
        win.bind("<Control-n>", lambda _: self.new_chat())
        win.bind("<Control-f>", lambda _: self.search.focus_set())
        win.bind("<Map>", lambda e: self.refresh() if e.widget is win else None, add="+")
        side = self.tk.Frame(win, bg=p["sidebar_bg"], width=sp(246))
        side.pack(side="left", fill="y")
        side.pack_propagate(False)
        self.tk.Frame(win, bg=p["line"], width=1).pack(side="left", fill="y")
        body = owner._frame(win)
        body.pack(side="left", fill="both", expand=True)
        self._sidebar(side)
        self._top(body)
        self._bottom(body)
        pane = owner._frame(body)
        pane.pack(fill="both", expand=True)
        self.thread = Transcript(
            pane, owner, on_cancel=self._cancel, on_retry=self._retry, on_earlier=self.earlier
        )
        win.bind("<MouseWheel>", self.list.wheel, add="+")

    def _sidebar(self, side):
        o, sp, p = self.owner, self.sp, self.p
        row = o._frame(side)
        row.pack(fill="x", padx=sp(17), pady=(sp(19), sp(15)))
        o._label(row, "历史会话", 18, bold=True).pack(side="left")
        o._button(row, "+ 新会话", self.new_chat, kind="primary").pack(side="right")
        inset = o._frame(side)
        inset.pack(fill="x", padx=sp(13), pady=(0, sp(12)))
        field = o._panel(inset, radius=12, surface="control", inset=12, top=8)
        self.filter = self.tk.StringVar(master=side)
        self.search = self.tk.Entry(
            field,
            textvariable=self.filter,
            bg=field["bg"],
            fg=p["fg"],
            insertbackground=p["action"],
            selectbackground=p["blue"],
            bd=0,
            highlightthickness=0,
            font=o._font(13),
            width=1,
        )
        self.search.pack(fill="x")
        hint = o._label(field, "搜索会话或执行结果", 13, color="secondary")
        hint.bind("<Button-1>", lambda _: self.search.focus_set())

        def placeholder(*_):
            if self.filter.get() or self.search.focus_get() == self.search:
                hint.place_forget()
            else:
                hint.place(x=0, rely=0.5, anchor="w")

        self.search.bind("<FocusIn>", placeholder)
        self.search.bind("<FocusOut>", placeholder)
        self.filter.trace_add("write", placeholder)
        self.filter.trace_add("write", self._search)
        placeholder()
        self.search.bind("<Escape>", lambda _: self._clear_filter())
        footer = o._frame(side)
        footer.pack(side="bottom", fill="x", padx=sp(16), pady=(sp(8), sp(15)))
        o._rule(footer)
        o._label(footer, "AllRound 工作站", 13, bold=True).pack(anchor="w", pady=(sp(12), sp(4)))
        o._label(footer, _single(o.model or "内置指令")[:27], 12, color="secondary", anchor="w").pack(
            fill="x"
        )
        self.pages = o._frame(side)
        self.list = ConversationList(side, o, self.select)

    def _top(self, body):
        o, sp = self.owner, self.sp
        head = o._frame(body)
        head.pack(fill="x", padx=sp(22), pady=(sp(17), sp(12)))
        self.actions = o._frame(head)
        self.actions.pack(side="right")
        o._button(self.actions, "重命名", lambda: self._manage(False), kind="quiet").pack(
            side="left", padx=sp(4)
        )
        o._button(self.actions, "删除", lambda: self._manage(True), kind="danger").pack(side="left")
        self.heading = o._label(head, size=18, bold=True, anchor="w", width=1)
        self.heading.pack(side="left", fill="x", expand=True)
        self.heading_font = font.Font(root=head, font=o._font(18, bold=True))
        self.heading.bind("<Configure>", lambda _: self._set_heading())
        band = o._frame(body)
        band.pack(fill="x", padx=sp(20), pady=(0, sp(7)))
        area = o._panel(band, radius=13, inset=14, top=9)
        self.status_label = o._label(area, size=13, bold=True)
        self.status_label.pack(side="left", padx=(0, sp(11)))
        self.goto = o._button(area, "查看", self._locate, kind="link")
        self.stop = o._button(area, "停止", self.stop_active, kind="danger")
        self.info = o._label(area, size=12, color="secondary", anchor="w", width=1)
        self.info.pack(side="left", fill="x", expand=True)
        self.meta_font = font.Font(root=area, font=o._font(12))
        self.info.bind("<Configure>", lambda _: self._status())

    def _bottom(self, body):
        o, sp, p = self.owner, self.sp, self.p
        base = o._frame(body)
        base.pack(side="bottom", fill="x", padx=sp(20), pady=(sp(4), sp(14)))
        panel = o._panel(base, radius=16, inset=14, top=11)
        self.entry = self.tk.Text(
            panel,
            height=2,
            bd=0,
            highlightthickness=0,
            wrap="word",
            undo=True,
            font=o._font(14),
            bg=panel["bg"],
            fg=p["fg"],
            insertbackground=p["action"],
            selectbackground=p["blue"],
            width=1,
        )
        self.entry.pack(fill="x", pady=(0, sp(7)))
        self._hint = o._label(panel, size=14, color="secondary", anchor="w", cursor="xterm")
        self._hint.bind("<Button-1>", lambda _: self.entry.focus_set())
        self.entry.bind("<FocusIn>", self._placeholder)
        self.entry.bind("<FocusOut>", self._placeholder)
        self.entry.bind("<<Modified>>", self._placeholder)
        self.entry.bind("<Control-Return>", lambda _: self.send())
        self.entry.bind("<Control-KP_Enter>", lambda _: self.send())
        tools = o._frame(panel)
        tools.pack(fill="x")
        self.send_button = o._button(tools, "发送任务", self.send, kind="primary", size=13)
        self.send_button.pack(side="right")
        o._label(tools, "Ctrl + Enter", 11, color="secondary").pack(side="right", padx=sp(10))
        o._button(tools, "在悬浮条继续", self.continue_on_bar, kind="link", size=13).pack(side="left")
        self.note = o._label(base, size=12, color="secondary", anchor="w", width=1)
        self.note.pack(fill="x", pady=(sp(7), 0))
        self._notice()

    def _placeholder(self, _event=None):
        if self.entry.edit_modified():
            self.entry.edit_modified(False)
        if self.entry.focus_get() == self.entry or self.entry.compare("end-1c", ">", "1.0"):
            self._hint.place_forget()
        else:
            self._hint.configure(text="继续这段会话…" if self.selected else "输入要完成的任务…")
            self._hint.place(x=self.sp(2), y=self.sp(1))

    def _notice(self, text=""):
        help_text = (
            (self.target or Target()).notice + "按 Esc 可停止。"
            if self.mode == "live"
            else "本地模式支持内置指令。"
        )
        self.note.configure(text=text or help_text, fg=self.p["rose" if text else "secondary"])

    def _set_heading(self):
        title = self.title or ("正在读取…" if self.selected else "新会话")
        if self.target:
            title = f"{self.target.description}  ·  {title}"
        self.heading.configure(text=_clip(title, self.heading_font.measure, self.heading.winfo_width()))

    def _status(self):
        data = self.snapshot
        state = state_of(data)
        active = data.get("active_task")
        finished = terminal(data)
        target = active or finished
        self._action_id = target["conversation_id"] if target else None
        waiting = data.get("queue", {}).get("queued", 0)
        title, color = STATES[state]
        detail = "等待新任务"
        if state == "offline":
            detail = "等待服务重新连接"
        elif active:
            detail = duration(active.get("started_at")) + "  ·  " + progress_message(active)
        elif state == "queued":
            detail = "正在等待设备可用"
        elif finished:
            title = "最近任务 · " + title
            detail = local_time(finished["finished_at"]) + "  ·  " + finished["text"]
        if target and state not in ("offline", "queued"):
            detail = Target.from_record(target).label + "  ·  " + detail
        if waiting:
            title += f" · {waiting} 排队"
        self.status_label.configure(text="●  " + title, fg=self.p[color])
        self.info.configure(text=_clip(detail, self.meta_font.measure, self.info.winfo_width()))
        for widget, visible in ((self.stop, state == "running"), (self.goto, bool(target))):
            if visible and not widget.winfo_manager():
                widget.pack(side="right", before=self.info)
            elif not visible and widget.winfo_manager():
                widget.pack_forget()

    def _locate(self):
        if self._action_id:
            self.select(self._action_id, force=True)

    def show(self, conversation_id):
        self.win.deiconify()
        self.win.lift()
        self.win.focus_force()
        self._status()
        self.select(conversation_id, force=True)

    def close(self):
        self.closed = True
        self.owner.history_window = None
        self.win.destroy()

    def _clear_filter(self):
        self.filter.set("")
        return "break"

    def _search(self, *_):
        self.query = self.filter.get().strip()
        self.page = 1
        if self._search_timer:
            self.win.after_cancel(self._search_timer)
        self._search_timer = self.win.after(200, lambda: self._load_list(True))

    def _page(self, direction):
        self.page += direction
        self._load_list(True)

    def _load_list(self, reset=False):
        self._sidebar_seq += 1
        seq = self._sidebar_seq
        url = "/api/conversations?" + urlencode({"q": self.query, "page": self.page})

        def received(data):
            if self.closed or seq != self._sidebar_seq:
                return
            self.list.update(data["conversations"], self.selected, reset)
            for child in self.pages.winfo_children():
                child.destroy()
            if self.page == 1 and not data["has_more"]:
                self.pages.pack_forget()
            else:
                self.pages.pack(side="bottom", fill="x", before=self.list.canvas, pady=self.sp(5))
                self.owner._label(self.pages, f"第 {self.page} 页", 12).pack(side="left", expand=True)
                for direction, label, enabled in (
                    (-1, "上一页", self.page > 1),
                    (1, "下一页", data["has_more"]),
                ):
                    if enabled:
                        self.owner._button(
                            self.pages, label, partial(self._page, direction), kind="link"
                        ).pack(side="left", expand=True)

        self.owner._async(partial(self.request, url), received, self._error)

    def _error(self, message):
        if not self.closed:
            self._notice(message)

    def new_chat(self):
        self._clear_filter()
        self.select(None, force=True)
        self.entry.focus_set()

    def select(self, cid, *, force=False):
        if self.selected == cid and not force:
            return
        self._turn_seq += 1
        self.drafts[self.selected or self.target] = self.entry.get("1.0", "end-1c")
        self.selected = cid
        row = next((r for r in self.list.rows if r["id"] == cid), None)
        self.title = row["title"] if row else ""
        self.target = Target.from_record(row) if row else None
        if not cid:
            self.target = self.owner.target
        self.entry.delete("1.0", "end")
        self.entry.insert("1.0", self.drafts.get(cid or self.target, ""))
        self.entry.edit_reset()
        self._placeholder()
        self.turns = []
        self._last_thread = None
        self.has_more = False
        self._notice()
        self._set_heading()
        self.list.update(self.list.rows, cid)
        if cid:
            self.actions.pack(side="right")
        else:
            self.actions.pack_forget()
        self.thread.render([], reset=True)
        self.refresh()

    def receive(self, data):
        self.snapshot = data
        if self.closed or self.win.state() in ("withdrawn", "iconic"):
            return
        self._status()
        active = data.get("active_task")
        finished = terminal(data)
        fingerprint = (
            data.get("queue"),
            data.get("stopping_id"),
            active and (active["id"], len(active["events"])),
            finished and finished["id"],
        )
        if data.get("ready") and (
            fingerprint != self._state_key or time.monotonic() - self._last_refresh > 8
        ):
            self._state_key = fingerprint
            self.refresh()

    def refresh(self):
        if self.closed:
            return
        self._last_refresh = time.monotonic()
        self._load_list()
        if self.selected:
            self._load_thread()

    def _load_thread(self, earlier=False):
        cid = self.selected
        if not cid:
            return
        self._turn_seq += 1
        seq = self._turn_seq
        url = "/api/conversations/" + cid
        if earlier:
            url += "?" + urlencode({"before": self.turns[0]["id"]})

        def received(data):
            if self.closed or seq != self._turn_seq:
                return
            fresh = data["tasks"]
            if earlier:
                self.turns = fresh + self.turns
                self.has_more = data["has_more"]
            else:
                if not self.turns or not data["has_more"]:
                    self.has_more = data["has_more"]
                    self.turns = fresh
                else:
                    self.turns = _merge_history(self.turns, fresh)
            for turn in self.turns:
                turn["stopping"] = self.snapshot.get("stopping_id") == turn["id"]
            if self.turns and self.target != Target.from_record(self.turns[-1]):
                self.target = Target.from_record(self.turns[-1])
                self._notice()
            self.title = data.get("title") or self.title or (self.turns[0]["text"] if self.turns else "")
            if cid == self.owner.conversation and self.title and self.title != self.owner.title:
                self.owner._select_chat(cid, self.title)
            self._set_heading()
            if self.turns != self._last_thread or earlier:
                self.thread.render(self.turns, has_more=self.has_more, reset=self._last_thread is None)
                self._last_thread = list(self.turns)

        self.owner._async(partial(self.request, url), received, self._error)

    def earlier(self):
        if self.has_more and self.turns:
            self._load_thread(True)

    def _post(self, path, body, callback):
        if self.pending or self.closed:
            return
        self.pending = True
        self._notice()

        def finish(value):
            self.pending = False
            if not self.closed:
                callback(value)
                self.owner._poll()

        def failed(message):
            self.pending = False
            self._error(message)

        self.owner._async(partial(self.request, path, mode=self.mode, data=body), finish, failed)

    def send(self):
        text = self.entry.get("1.0", "end-1c").strip()
        if not text or len(text) > 2000:
            self._notice("请输入 1 至 2000 字的任务。")
            return "break"
        cid, target = self.selected, self.target
        if not target:
            self._notice("正在读取会话的控制设备，请稍后再试。")
            return "break"

        def sent(task):
            if self.selected != cid or self.target != target:
                return
            if self.entry.get("1.0", "end-1c").strip() == text:
                self.entry.delete("1.0", "end")
            if self.owner.target == target and not self.owner._draft.get().strip():
                self.owner._select_chat(task["conversation_id"], self.title or text, target)
            if cid:
                self.refresh()
            else:
                self._clear_filter()
                self.select(task["conversation_id"])

        self._post("/api/tasks", target.submission(text, cid), sent)
        return "break"

    def continue_on_bar(self):
        draft = self.entry.get("1.0", "end-1c")
        if not self.target:
            self._notice("正在读取会话的控制设备，请稍后再试。")
            return
        if self.owner._draft.get().strip() and (
            self.target != self.owner.target or (draft and self.owner._draft.get() != draft)
        ):
            self._notice("悬浮条已有草稿，请先处理后再转移输入。")
            return
        self.owner._select_chat(self.selected, self.title, self.target)
        if draft:
            self.owner._draft.set(draft)
            self.entry.delete("1.0", "end")
            self.drafts.pop(self.selected or self.target, None)
        self.thread.clear_details()
        self.win.withdraw()
        self.owner.entry.focus_force()

    def _cancel(self, task_id):
        self._post(f"/api/tasks/{task_id}/cancel", {}, lambda _: self.refresh())

    def stop_active(self):
        if active := self.snapshot.get("active_task"):
            self._cancel(active["id"])

    def _retry(self, task_id):
        self._post(f"/api/tasks/{task_id}/retry", {}, lambda _: self.refresh())

    def _manage(self, delete):
        if not self.selected or self.pending:
            return
        cid = self.selected
        if delete:
            if not messagebox.askyesno(
                "删除会话",
                f"删除「{_single(self.title)[:50]}」的全部对话和执行记录？此操作无法撤销。",
                default=messagebox.NO,
                icon="warning",
                parent=self.win,
            ):
                return

            def removed(_):
                if self.owner.conversation == cid:
                    self.owner._select_chat(None, "")
                if self.selected == cid:
                    self.entry.delete("1.0", "end")
                    self.select(None, force=True)
                self.drafts.pop(cid, None)

            self._post(f"/api/conversations/{cid}/delete", {"confirm": True}, removed)
        else:
            self._rename(cid)

    def _rename(self, cid):
        o, sp = self.owner, self.sp
        dialog = o._window("重命名会话", 400, 136)
        dialog.transient(self.win)
        dialog.resizable(False, False)
        parent = o._frame(dialog)
        parent.pack(fill="both", expand=True, padx=sp(18), pady=sp(14))
        body = o._panel(parent, surface="field", radius=10, inset=12, top=10)
        field = self.tk.Entry(
            body,
            font=o._font(14),
            bg=body["bg"],
            fg=self.p["fg"],
            bd=0,
            insertbackground=self.p["action"],
            selectbackground=self.p["blue"],
        )
        field.pack(fill="x")
        field.insert("end", self.title)
        field.selection_range(0, "end")

        def apply():
            title = field.get().strip()
            if not 1 <= len(title) <= 80:
                messagebox.showinfo("重命名会话", "请填写 1 至 80 字的标题。", parent=dialog)
                return

            def changed(data):
                if self.owner.conversation == cid:
                    self.owner._select_chat(cid, data["title"])
                self.refresh()

            self._post(f"/api/conversations/{cid}/rename", {"title": title}, changed)
            dialog.destroy()

        buttons = o._frame(parent)
        buttons.pack(side="bottom", fill="x")
        o._button(buttons, "确定", apply, kind="primary").pack(side="right")
        o._button(buttons, "取消", dialog.destroy, kind="quiet").pack(side="right", padx=sp(12))
        dialog.bind("<Return>", lambda _: apply())
        dialog.bind("<Escape>", lambda _: dialog.destroy())
        dialog.deiconify()
        dialog.grab_set()
        field.focus_force()
