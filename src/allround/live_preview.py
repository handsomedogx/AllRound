"""Scope the provider's explicit preview stream to the confirmed foreground task."""

import json
from pathlib import Path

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

    def __init__(self, owner, parent, dismiss):
        self.owner = owner
        self.last = None
        self.expanded = False
        self.following = True
        self.frame = owner._frame(parent)
        self.frame.pack(fill="x")
        sp, p = owner._sp, owner.p
        head = owner._frame(self.frame)
        head.pack(fill="x")
        self.caption = owner._label(head, size=12, color="action", bold=True, anchor="w")
        self.dismiss = owner._button(head, "", dismiss, kind="quiet", icon="close")
        self.dismiss.pack(side="right")
        self.fold = owner._button(head, "收起", self.toggle, kind="link")
        self.unfold = owner._button(head, "展开", self.toggle, kind="link")
        self.unfold.pack(side="right", padx=sp(4))
        self.latest = owner._button(head, "回到最新", self.bottom, kind="link")
        self.caption.pack(side="left", fill="x", expand=True)
        self.body = owner.tk.Text(
            self.frame,
            height=2,
            width=1,
            bd=0,
            relief="flat",
            highlightthickness=0,
            wrap="char",
            state="disabled",
            takefocus=False,
            cursor="xterm",
            font=owner._font(14),
            fg=p["fg"],
            bg=self.frame["bg"],
            spacing1=sp(1),
            spacing2=sp(2),
            spacing3=sp(1),
            padx=0,
            pady=sp(3),
        )
        self.body.pack(fill="x", expand=True)
        self.body.bind("<MouseWheel>", self.wheel)
        # Long first frames can arrive before Tk knows the card's wrapping width.
        self.body.bind("<Configure>", lambda _: self.body.after_idle(self._show_latest))

    def _show_latest(self):
        if self.following:
            # Tk estimates the height of wrapped paragraphs until their end is laid out.
            self.body.see("end-1c")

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
            self.latest.pack(side="right", before=self.caption)

    def bottom(self):
        self._follow(True)
        self._show_latest()

    def wheel(self, event):
        self.body.yview_scroll(-2 if event.delta > 0 else 2, "units")
        self._follow(self.body.yview()[1] >= 0.995)
        return "break"

    def toggle(self):
        self.expanded = not self.expanded
        hide, show = (self.unfold, self.fold) if self.expanded else (self.fold, self.unfold)
        hide.pack_forget()
        show.pack(side="right", padx=self.owner._sp(4), before=self.caption)
        self.body.configure(height=8 if self.expanded else 2)
        self.frame.update_idletasks()
        self.owner._position_cards()
        self.bottom()

    def show(self, frame):
        if frame == self.last:
            return
        previous, self.last = self.last, frame
        fresh = not previous or previous["call_id"] != frame["call_id"]
        if fresh:
            self._follow(True)
        if fresh or frame["state"] != previous["state"]:
            phase = "思考中" if frame["state"] == "delta" else "本次思考"
            stage = frame.get("stage", "")
            self.caption.configure(text=f"{phase}  ·  {stage}" if stage else phase)
        text = frame["text"].strip()
        prior = previous["text"].strip() if not fresh else ""
        if prior and text.startswith(prior):
            self.body.configure(state="normal")
            self.body.insert("end", text[len(prior) :])
            self.body.configure(state="disabled")
        else:
            position = self.body.yview()[0]
            self._replace(text)
            if not self.following:
                self.body.yview_moveto(position)
        self._show_latest()


class LivePreview:
    """Scope snapshots to the confirmed active task; the queue owns task status."""

    def __init__(self, owner, path=_PREFS, *, on_update=None):
        self.owner = owner
        self.on_update = on_update
        self.enabled = _enabled(path)
        self.client = None
        self.frame = None
        self.timer = None

    def sync(self):
        bar = self.owner
        available = bar.mode == "live" and bar.snapshot.get("preview_available", False)
        self.enabled = bar.snapshot.get("preview_enabled", self.enabled)
        if (
            not available or not self.enabled or bar._offline_since or not bar.active
            or bar.active.get("stopping") or getattr(bar, "_dismissed", None) == bar.active["id"]
        ):
            self.close()
            return
        if not self.client:
            self.client = PreviewClient(bar.mode)
            self.client.start()
            self.timer = bar.root.after(30, self._pump)
        if self.frame and self.frame["task_id"] != bar.active["id"]:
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

    @property
    def visible_frame(self):
        current = self.owner.active
        frame = self.frame
        if (
            current and not current.get("stopping") and frame and current["id"] == frame["task_id"]
            and frame["state"] in ("delta", "done") and frame["text"].strip()
            and getattr(self.owner, "_dismissed", None) != current["id"]
        ):
            return frame
        return None

    def _display(self):
        if self.on_update:
            self.on_update()

    def _pump(self):
        self.timer = None
        if not self.client:
            return
        try:
            for frame in self.client.drain():
                self._accept(frame)
        finally:
            if self.client:
                # Coalesce bursts of tokens into one UI update.
                self.timer = self.owner.root.after(100, self._pump)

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
        elif bar.active.get("stopping") or getattr(bar, "_dismissed", None) == target:
            return
        self.frame = frame
        self._display()
