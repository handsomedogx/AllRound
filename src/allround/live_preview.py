"""Render a bounded view of the current provider stream inside the native task card."""

import json
from pathlib import Path

from windows import ui_theme
from windows.ui_components import _bind_click, _set_image

from .config import ROOT
from .preview_client import PreviewClient

_PREFS = ROOT / "data" / "preview.json"


def _enabled(path: Path) -> bool:
    try:
        return json.loads(path.read_text(encoding="utf-8")).get("show") is True
    except FileNotFoundError:
        return True
    except (OSError, ValueError, AttributeError):
        return False


class PreviewPane:
    """One small, scrollable area. Appending text never moves the floating bar."""

    def __init__(self, owner, parent):
        self.owner = owner
        self.last = None
        self.folded = False
        self.following = True
        self.frame = owner._frame(parent)
        sp, p = owner._sp, owner.p
        owner._rule(self.frame, pad=sp(5))
        head = owner._frame(self.frame)
        head.pack(fill="x")
        self.caption = owner._label(head, size=12, color="action", bold=True, anchor="w")
        self.caption.pack(side="left")
        self.fold = owner._button(head, "收起思考", self.toggle, kind="quiet")
        self.unfold = owner._button(head, "展开思考", self.toggle, kind="quiet")
        self.fold.pack(side="right")
        self.latest = owner._button(head, "回到最新", self.bottom, kind="link")
        self.body = owner.tk.Text(
            self.frame,
            height=4,
            width=1,
            bd=0,
            relief="flat",
            highlightthickness=0,
            wrap="char",
            state="disabled",
            takefocus=False,
            cursor="arrow",
            font=owner._font(13),
            fg=p["secondary"],
            bg=self.frame["bg"],
            spacing1=sp(1),
            spacing2=sp(2),
            spacing3=sp(1),
            padx=0,
            pady=sp(3),
        )
        self.body.pack(fill="x")
        self.body.bind("<MouseWheel>", self.wheel)

    def _fit(self):
        # Keep the previous size and position while tokens arrive; only relayout
        # when opening/closing the section or switching to a compact view.
        self.frame.update_idletasks()
        self.owner._position_cards()

    def _replace(self, text):
        self.body.configure(state="normal")
        self.body.delete("1.0", "end")
        if text:
            self.body.insert("1.0", text)
        self.body.configure(state="disabled")

    def _follow(self, value):
        self.following = value
        if value:
            self.latest.pack_forget()
        elif not self.latest.winfo_manager():
            self.latest.pack(side="right")

    def bottom(self):
        self._follow(True)
        self.body.yview_moveto(1)

    def wheel(self, event):
        if not self.folded:
            self.body.yview_scroll(-2 if event.delta > 0 else 2, "units")
            self._follow(self.body.yview()[1] >= 0.995)
        return "break"

    def toggle(self):
        self.folded = not self.folded
        self._follow(True)
        if self.folded:
            self.fold.pack_forget()
            self.unfold.pack(side="right")
            self.body.pack_forget()
            self._replace("")
        else:
            self.unfold.pack_forget()
            self.fold.pack(side="right")
            self.body.pack(fill="x")
            if self.last:
                self._replace(self.last["text"])
        self._fit()
        self.bottom()

    def clear(self):
        if self.last is None:
            return
        self.last = None
        self._replace("")
        self.frame.pack_forget()
        self._fit()

    def show(self, frame):
        if not frame or not frame["text"]:
            self.clear()
            return
        if frame == self.last:
            return
        previous, self.last = self.last, frame
        fresh = not previous or previous["call_id"] != frame["call_id"]
        if fresh:
            self._follow(True)
        phase = "思考中" if frame["state"] == "delta" else "本次思考"
        self.caption.configure(text=f"{phase}  ·  {frame['stage']}  ·  第 {frame['call_id']} 次")
        if not previous:
            self.frame.pack(fill="x", pady=(self.owner._sp(3), 0))
            self._fit()
        if self.folded:
            return
        text = frame["text"]
        prior = previous["text"] if previous and not fresh else ""
        if prior and text.startswith(prior):
            self.body.configure(state="normal")
            self.body.insert("end", text[len(prior) :])
            self.body.configure(state="disabled")
        else:
            position = self.body.yview()[0]
            self._replace(text)
            if not self.following:
                self.body.yview_moveto(position)
        if self.following:
            self.body.yview_moveto(1)


class LivePreview:
    """Scope snapshots to the confirmed active task; the queue owns task status."""

    def __init__(self, owner, path=_PREFS):
        self.owner = owner
        self.path = path
        self.enabled = _enabled(path)
        self.client = None
        self.frame = None
        self.pane = None
        self.timer = None

    def sync(self):
        bar = self.owner
        available = bar.mode == "live" and bar.snapshot.get("preview_available", False)
        if not available or not self.enabled or bar._offline_since:
            self.close()
            return
        if not self.client:
            self.client = PreviewClient(bar.mode)
            self.client.start()
            self.timer = bar.root.after(30, self._pump)
        if self.frame and (
            not bar.active or bar.active.get("stopping") or self.frame["task_id"] != bar.active["id"]
        ):
            self.frame = None
        self._display()

    def close(self):
        if self.timer is not None:
            self.owner.root.after_cancel(self.timer)
            self.timer = None
        if self.client:
            self.client.close()
            self.client = None
        self.frame = None
        self._display()

    def attach(self, parent):
        self.pane = PreviewPane(self.owner, parent)
        self._display()

    def _display(self):
        if not self.pane:
            return
        bar = self.owner
        current = bar.active
        if (
            not self.frame
            or not current
            or current.get("stopping")
            or current["id"] != self.frame["task_id"]
            or bar._dismissed == current["id"]
        ):
            self.pane.clear()
        else:
            self.pane.show(self.frame)

    def _pump(self):
        self.timer = None
        if not self.client:
            return
        try:
            for frame in self.client.drain():
                self._accept(frame)
        finally:
            if self.client:
                self.timer = self.owner.root.after(32 if self.owner.active else 80, self._pump)

    def _accept(self, frame):
        target = frame["task_id"]
        if frame["state"] == "clear":
            if not target or (self.frame and self.frame["task_id"] == target):
                self.frame = None
                self._display()
            return
        if self.frame and self.frame["task_id"] == target and self.frame["call_id"] > frame["call_id"]:
            return
        bar = self.owner
        if not bar.active or bar.active["id"] != target:
            # A start notification can beat the slower normal task-status poll.
            if not self.frame or self.frame["task_id"] != target:
                bar._poll()
        elif bar.active.get("stopping") or bar._dismissed == target:
            return
        self.frame = frame
        self._display()

    def settings(self, card):
        bar = self.owner
        sp, p = bar._sp, bar.p
        if not bar.snapshot.get("preview_available"):
            return
        row = bar._frame(card)
        row.pack(fill="x", pady=sp(5))
        bar._label(row, "实时显示模型思考", 13, bold=True).pack(side="left")
        switch = bar._label(row)
        switch.pack(side="right")

        def draw():
            _set_image(
                switch,
                ui_theme.render_switch(
                    sp(39),
                    sp(23),
                    is_on=self.enabled,
                    accent_hex=p["green"],
                    off_hex=p["switch_off"],
                    bg_hex=row["bg"],
                ),
            )

        def toggle():
            self.enabled = not self.enabled
            self.sync()
            draw()
            try:
                self.path.write_text(json.dumps({"show": self.enabled}), encoding="utf-8")
            except OSError:
                bar._warn("本次设置已生效，但未能保存到本机。")

        _bind_click(switch, toggle)
        draw()
