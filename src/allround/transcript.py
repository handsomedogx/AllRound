"""Scrollable, read-only conversation timeline for the native Windows companion."""

import base64
import io
from copy import deepcopy
from dataclasses import dataclass, field
from datetime import datetime
from functools import partial

from PIL import Image, ImageTk
from windows import ui_theme as theme

from .status import STATES, Target, local_time

_ICONS = {
    "queued": "history",
    "running": "rerun",
    "stopping": "stop",
    "completed": "done",
    "failed": "warning",
    "cancelled": "stop",
    "interrupted": "warning",
}
_KINDS = {
    "screenshot": ("截图", "action"),
    "model": ("模型", "action"),
    "observe": ("观察", "secondary"),
    "planning": ("计划", "secondary"),
    "action": ("操作", "action"),
    "success": ("完成", "emerald"),
    "verify": ("复核", "cyan_text"),
    "reply": ("回复", "action"),
    "warning": ("提示", "amber"),
}


def _timing(task):
    start, end = task.get("started_at"), task.get("finished_at")
    if not end:
        return local_time(start, "%H:%M:%S 开始")
    label = local_time(end)
    if start:
        seconds = max(0, (datetime.fromisoformat(end) - datetime.fromisoformat(start)).total_seconds())
        label += "  ·  " + (f"{seconds:.1f} 秒" if seconds >= 0.1 else "不到 0.1 秒")
    return label


@dataclass
class _Detail:
    text: str = "正在读取…"
    failed: bool = False


def _detail_keys(task_id, event):
    if event.get("id") is None:
        return
    if event.get("kind") == "screenshot":
        yield task_id, event["id"], "screenshot"
        return
    if event.get("has_detail") is True:
        yield task_id, event["id"], "detail"
    if event.get("kind") == "model" and event.get("has_reasoning") is True:
        yield task_id, event["id"], "reasoning"


@dataclass
class _Row:
    task: dict
    date: str
    expanded: bool
    top: int
    height: int = 0
    buttons: dict = field(default_factory=dict)
    photos: list = field(default_factory=list)
    dirty: bool = False

    @property
    def tag(self):
        return "turn-" + self.task["id"]


class Transcript:
    """A canvas avoids a native child window for every step in long histories."""

    def __init__(self, parent, owner, *, on_cancel, on_retry, on_earlier):
        self.owner, self.sp = owner, owner._sp
        self.cancel, self.retry = on_cancel, on_retry
        self.turns = []
        self.rows = {}
        self._expanded = {}
        # Explicitly opened text never becomes part of a task or conversation snapshot.
        self._details: dict[tuple[str, int, str], _Detail] = {}
        self._width = self._height = self._extent = 0
        self._pending = None
        self._reset = self._has_more = self._toggle = False
        self._palette = None
        tk, sp = owner.tk, self.sp
        frame = self.frame = owner._frame(parent)
        frame.pack(fill="both", expand=True)
        self.rail = tk.Canvas(frame, width=sp(9), bg=frame["bg"], bd=0, highlightthickness=0)
        self.rail.pack(side="right", fill="y")
        self.canvas = tk.Canvas(
            frame,
            height=1,
            width=1,
            bg=frame["bg"],
            bd=0,
            highlightthickness=0,
            takefocus=True,
            yscrollcommand=self._thumb,
        )
        self.canvas.pack(side="left", fill="both", expand=True)
        self.jump = owner._button(frame, "回到最新", self.bottom)
        self.earlier = owner._button(self.canvas, "加载更早的对话", on_earlier, kind="link")
        self._older = self.canvas.create_window(0, 0, window=self.earlier, anchor="n", state="hidden")
        self.empty = owner._frame(frame)
        owner._label(self.empty, "开始新会话", 17, bold=True).pack()
        owner._label(
            self.empty,
            "在悬浮条或下方输入任务，这里会显示执行过程和回复。",
            13,
            color="secondary",
            wraplength=sp(340),
            justify="center",
        ).pack(pady=sp(8))
        self.menu = tk.Menu(self.canvas, tearoff=False)
        self.canvas.bind("<Button-3>", self._copy_menu)
        self.canvas.bind("<Configure>", lambda _: self._schedule())
        self.canvas.bind("<Destroy>", self._destroy)
        self.canvas.bind("<Button-1>", lambda _: self.canvas.focus_set())
        self.canvas.bind("<Home>", lambda _: self.canvas.yview_moveto(0))
        self.canvas.bind("<End>", lambda _: self.bottom())
        for key, direction in (("Prior", -1), ("Next", 1)):
            self.canvas.bind(f"<{key}>", lambda _, d=direction: self.canvas.yview_scroll(d, "pages"))
        for widget in (self.canvas, self.rail, self.jump, self.earlier):
            widget.bind("<MouseWheel>", self._wheel)
        self.rail.bind("<Button-1>", self._drag)
        self.rail.bind("<B1-Motion>", self._drag)

    def render(self, turns: list[dict], *, has_more: bool = False, reset: bool = False):
        """Reset only on navigation. Polls and prepended pages keep the reader's place."""
        palette = (self.owner.p.copy(), self.sp(100))
        if not reset and turns == self.turns and has_more == self._has_more and palette == self._palette:
            return
        if reset:
            self._expanded.clear()
            self.clear_details()
            self._reset = True
        elif self._details:
            available = {
                key for t in turns for e in t.get("events", ()) for key in _detail_keys(t["id"], e)
            }
            for key in self._details.keys() - available:
                del self._details[key]
        if palette != self._palette:
            self._width = 0
            self._palette = palette
            self._icons = {}
            self._logo = ImageTk.PhotoImage(theme.load_brand_logo(self.sp(23)), master=self.canvas)
        self.turns = deepcopy(turns)
        self._has_more = has_more
        self._schedule()

    def _schedule(self):
        if self._pending is None:
            self._pending = self.canvas.after_idle(self._layout)

    def _destroy(self, _event):
        self._details.clear()
        if self._pending is not None:
            self.canvas.after_cancel(self._pending)

    def bottom(self):
        self.canvas.yview_moveto(1)

    def _wheel(self, event):
        y = self.canvas.canvasy(0) - self.sp(51) * event.delta / 120
        self.canvas.yview_moveto(y / max(1, self._extent))
        return "break"

    def _drag(self, event):
        height = self.rail.winfo_height()
        start, end = self.canvas.yview()
        thumb = max(self.sp(25), height * (end - start))
        pos = min(1, max(0, (event.y - thumb / 2) / max(1, height - thumb)))
        self.canvas.yview_moveto(pos * (1 - end + start))

    def _thumb(self, first, last):
        first, last = float(first), float(last)
        self.rail.delete("all")
        visible = last - first
        if visible < 1:
            h, sp = self.rail.winfo_height(), self.sp
            size = max(sp(25), visible * h)
            y = (h - size) * first / (1 - visible)
            self.rail.create_line(
                sp(4),
                y + sp(3),
                sp(4),
                y + size - sp(3),
                width=sp(4),
                fill=self.owner.p["switch_off"],
                capstyle="round",
            )
        if (1 - last) * self._extent > self.sp(48):
            self.jump.place(relx=0.5, rely=1, y=-self.sp(10), anchor="s")
        else:
            self.jump.place_forget()

    def _copy_menu(self, event):
        tag = next((t for t in self.canvas.gettags("current") if t.startswith("turn-")), "")
        row = self.rows.get(tag.removeprefix("turn-"))
        if not row:
            return
        self.menu.delete(0, "end")
        for key, name in (("result", "复制回复"), ("error", "复制错误信息"), ("text", "复制指令")):
            if row.task.get(key):
                self.menu.add_command(label=name, command=partial(self._copy, row.task[key]))
        self.menu.tk_popup(event.x_root, event.y_root)

    def _copy(self, text):
        self.canvas.clipboard_clear()
        self.canvas.clipboard_append(text)

    def _remove(self, row):
        self.canvas.delete(row.tag)
        for button in row.buttons.values():
            button.destroy()

    def _layout(self):
        self._pending = None
        c, sp = self.canvas, self.sp
        width, height = c.winfo_width(), c.winfo_height()
        if width <= 1 or height <= 1:
            return
        top = c.canvasy(0)
        anchor = next((r for r in self.rows.values() if r.top + r.height > top), None)
        old_top = anchor.top if anchor else 0
        follow = self._reset or (not self._toggle and top + self._height >= self._extent - sp(36))
        self._reset = self._toggle = False
        resize = width != self._width
        rebuild = self._width == 0
        self._width, self._height = width, height
        if self.turns:
            self.empty.place_forget()
        else:
            self.empty.place(relx=0.5, rely=0.45, anchor="center")
        c.itemconfigure(self._older, state="normal" if self._has_more else "hidden")
        c.coords(self._older, width // 2, sp(8))
        y = sp(44 if self._has_more else 16)
        previous_day = ""
        # Retain unchanged Tk items, moving whole turns by tag when older pages arrive.
        old, self.rows = self.rows, {}
        for task in self.turns:
            key = task["id"]
            day = local_time(task.get("created_at"), "%Y 年 %m 月 %d 日")
            date = day if day != previous_day else ""
            previous_day = day
            expanded = self._expanded.get(key, task is self.turns[-1] or task["status"] == "running")
            row = old.pop(key, None)
            if (
                row
                and not row.dirty
                and not rebuild
                and (row.task, row.date, row.expanded) == (task, date, expanded)
            ):
                if resize:
                    # Reflow text, but keep the themed PIL buttons and their callbacks.
                    c.delete(row.tag)
                    row.top = y
                    row.height = self._paint(row) - y
                elif row.top != y:
                    c.move(row.tag, 0, y - row.top)
                    row.top = y
            else:
                if row:
                    self._remove(row)
                row = _Row(task, date, expanded, y)
                row.height = self._paint(row) - y
            self.rows[key] = row
            y += row.height
        for row in old.values():
            self._remove(row)
        self._extent = max(y, height)
        c.configure(scrollregion=(0, 0, width, self._extent))
        if follow:
            self.bottom()
        else:
            if anchor and anchor.task["id"] in self.rows:
                top += self.rows[anchor.task["id"]].top - old_top
            c.yview_moveto(top / self._extent)

    def _fold(self, row):
        self._expanded[row.task["id"]] = not row.expanded
        if row.expanded:
            self.clear_details(row.task["id"])
        self._toggle = True
        self._schedule()

    def clear_details(self, task_id=None):
        """Drop open excerpts and invalidate in-flight requests, including on hide."""
        for key in list(self._details):
            if task_id is None or key[0] == task_id:
                del self._details[key]
                self._refresh_detail(key[0])

    def _refresh_detail(self, task_id):
        if task_id in self.rows:
            self.rows[task_id].dirty = True
            self._toggle = True
            self._schedule()

    def _toggle_detail(self, key):
        task_id, event_id, field = key
        if key in self._details:
            del self._details[key]
            self._refresh_detail(task_id)
            return
        if field != "screenshot":
            self._expanded[task_id] = True
        pending = self._details[key] = _Detail()
        self._refresh_detail(task_id)

        def loaded(value, *, failed=False):
            # A re-open of the same event starts a distinct request.
            if self._details.get(key) is not pending:
                return
            if failed or not isinstance(value, str) or not value.strip():
                self._details[key] = _Detail("无法读取这条记录，请收起后重试。", failed=True)
            else:
                self._details[key] = _Detail(value)
            self._refresh_detail(task_id)

        load = self.owner.load_detail if field != "reasoning" else self.owner.load_reasoning
        load(task_id, event_id, loaded, partial(loaded, failed=True))

    def _button(self, row, x, y, label, command, *, kind="link", anchor="e", key=None):
        key = key if key is not None else label
        button = row.buttons.get(key)
        if button is None:
            button = self.owner._button(self.canvas, label, command, kind=kind, size=12)
            button.bind("<MouseWheel>", self._wheel)
            row.buttons[key] = button
        self.canvas.create_window(x, y, anchor=anchor, window=button, tags=row.tag)
        return button.winfo_reqwidth()

    def _text(self, row, x, y, text, size=13, color="fg", *, bold=False, **kw):
        return self.canvas.create_text(
            x,
            y,
            text=text,
            fill=self.owner.p[color],
            font=self.owner._font(size, bold=bold),
            anchor=kw.pop("anchor", "nw"),
            tags=row.tag,
            **kw,
        )

    def _paint(self, row):
        c, p, sp, task = self.canvas, self.owner.p, self.sp, row.task
        y, left, right = row.top, sp(22), self._width - sp(16)
        if row.date:
            self._text(row, self._width // 2, y, row.date, 11, "muted", anchor="n")
            y += sp(29)
        # Native Tk text wraps at the actual display font's measured width, including CJK.
        text = self._text(
            row,
            right - sp(14),
            y + sp(9),
            task["text"],
            14,
            width=max(sp(80), (right - left) * 0.8 - sp(28)),
            anchor="ne",
        )
        x0, _, _, base = c.bbox(text)
        x, b, r = x0 - sp(14), base + sp(9), sp(13)
        bubble = c.create_polygon(
            (x + r, y, right - r, y, right, y, right, y + r),
            (right, b, right, b, x + r, b, x, b),
            (x, b - r, x, y + r, x, y),
            smooth=True,
            splinesteps=20,
            tags=row.tag,
            fill=theme.blend_hex(p["blue"], c["bg"], 0.14),
        )
        c.tag_lower(bubble, text)
        receipt = Target.from_record(task).label + "  ·  " + local_time(task.get("created_at"))
        self._text(row, right, b + sp(4), receipt, 11, "muted", anchor="ne")
        y = b + sp(39)
        c.create_image(left, y, anchor="w", image=self._logo, tags=row.tag)
        left += sp(31)
        self._text(row, left, y, "AllRound", 13, bold=True, anchor="w")
        self._status(row, y, left + sp(74), right)
        y += sp(18)
        if task.get("events"):
            y = self._trace(row, left, right, y)
            row.photos.clear()
            for event in task["events"]:
                if event["kind"] == "screenshot":
                    y = self._screenshot(row, event, left, right, y)
        for key, color in (("result", "fg"), ("error", "rose")):
            if task.get(key):
                text = self._text(
                    row, left, y + sp(4), task[key], 14, color, width=max(sp(80), right - left)
                )
                y = c.bbox(text)[3] + sp(4)
        return y + sp(22)

    def _screenshot(self, row, event, x, right, y):
        key = (row.task["id"], event["id"], "screenshot")
        if key not in self._details:
            self._toggle_detail(key)
        data = self._details[key].text
        if data.startswith("data:image/jpeg;base64,"):
            try:
                with Image.open(io.BytesIO(base64.b64decode(data.split(",", 1)[1])), formats=["JPEG"]) as image:
                    image.thumbnail((max(1, right - x), self.sp(480)))
                    photo = ImageTk.PhotoImage(image, master=self.canvas)
                row.photos.append(photo)
                self.canvas.create_image(x, y, anchor="nw", image=photo, tags=row.tag)
                return y + photo.height() + self.sp(10)
            except (ValueError, OSError):
                data = "截图读取失败"
        self._text(row, x, y, data, 12, "secondary")
        return y + self.sp(24)

    def _status(self, row, y, x, right):
        task, p, sp = row.task, self.owner.p, self.sp
        state = "stopping" if task.get("stopping") else task["status"]
        label, color = STATES[state]
        if state == "stopping":
            label = "正在停止"
        icon = _ICONS[state]
        if state not in self._icons:
            image = (
                theme.render_status_orb(sp(15), done=True)
                if icon == "done"
                else theme.render_icon(icon, sp(15), p[color])
            )
            self._icons[state] = ImageTk.PhotoImage(image, master=self.canvas)
        self.canvas.create_image(x, y, image=self._icons[state], anchor="w", tags=row.tag)
        self._text(row, x + sp(20), y, label, 12, color, anchor="w")
        if state not in ("completed", "stopping"):
            active = state in ("queued", "running")
            action = ("取消" if state == "queued" else "停止") if active else "重试"
            callback = partial(self.cancel if active else self.retry, task["id"])
            right -= self._button(
                row, right, y, action, callback, kind="danger" if active else "link"
            ) + sp(8)
        self._text(row, right, y, _timing(task), 11, "muted", anchor="e")

    def _trace(self, row, x, right, y):
        c, sp, p = self.canvas, self.sp, self.owner.p
        events = row.task["events"]
        label = ("收起过程" if row.expanded else "展开过程") + f"  ·  {len(events)} 条记录"
        self._button(row, x - sp(5), y, label, partial(self._fold, row), kind="quiet", anchor="nw")
        y += sp(26)
        if row.expanded:
            for i, event in enumerate(events):
                name, color = _KINDS.get(event["kind"], ("记录", "muted"))
                self._text(row, x + sp(20), y, name, 12, color)
                text = self._text(
                    row,
                    x + sp(59),
                    y,
                    event["message"],
                    12,
                    "secondary",
                    width=max(sp(50), right - x - sp(130)),
                )
                self._text(row, right, y, local_time(event.get("created_at")), 11, "muted", anchor="ne")
                bottom = max(y + sp(17), c.bbox(text)[3]) + sp(9)
                keys = [key for key in _detail_keys(row.task["id"], event) if key[2] != "screenshot"]
                if keys:
                    bottom = self._event_details(row, keys, x + sp(59), right, bottom)
                center = x + sp(5)
                if i + 1 < len(events):
                    c.create_line(
                        center, y + sp(13), center, bottom + sp(4), fill=p["border"], tags=row.tag
                    )
                c.create_oval(
                    center - sp(3),
                    y + sp(6),
                    center + sp(3),
                    y + sp(12),
                    fill=p[color],
                    outline="",
                    tags=row.tag,
                )
                y = bottom
        return y

    def _event_details(self, row, keys, x, right, y):
        sp = self.sp
        cursor = x - sp(5)
        for key in keys:
            opened = key in self._details
            if key[2] == "detail":
                label = "收起详情" if opened else "查看详情"
            else:
                label = "收起思考" if opened else "展开思考"
            cursor += self._button(
                row, cursor, y - sp(6), label, partial(self._toggle_detail, key), anchor="nw", key=key
            ) + sp(6)
        y += sp(21)
        for key in keys:
            if key in self._details:
                if len(keys) > 1:
                    title = "操作详情" if key[2] == "detail" else "模型思考"
                    self._text(row, x, y, title, 12, "muted", bold=True)
                    y += sp(20)
                y = self._excerpt(row, self._details[key], x, right, y)
        return y

    def _excerpt(self, row, detail, x, right, y):
        sp, c = self.sp, self.canvas
        text = self._text(
            row,
            x + sp(12),
            y,
            detail.text,
            13,
            "rose" if detail.failed else "secondary",
            width=max(sp(50), right - x - sp(16)),
        )
        bottom = c.bbox(text)[3]
        c.create_line(
            x + sp(1), y, x + sp(1), bottom, fill=self.owner.p["border"], width=sp(2), tags=row.tag
        )
        return bottom + sp(12)
