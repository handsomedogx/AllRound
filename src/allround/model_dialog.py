"""Native settings for the model used by the workstation and its devices."""

from functools import partial
from urllib.parse import urlsplit

from windows import ui_theme
from windows.ui_components import _bind_click, _set_image


def _loopback(url):
    try:
        return urlsplit(url).hostname in {"localhost", "127.0.0.1", "::1"}
    except ValueError:
        return False


class ModelDialog:
    def __init__(self, owner, request, exclude_capture):
        self.owner, self.request, self.mode = owner, request, owner.mode
        self.closed = self.sending = False
        self.loading = self.saved = None
        self.fields, self.switches, self.options = {}, {}, {}
        sp = owner._sp
        win = self.win = owner._window("AllRound   ·   模型设置", 560, 532)
        win.attributes("-topmost", False)
        left, top, right, bottom = owner._area
        w = min(sp(560), right - left - sp(16))
        h = min(sp(532), bottom - top - sp(125))
        win.minsize(min(w, sp(410)), min(h, sp(350)))
        y = max(top + sp(12), (top + bottom - h - sp(68)) // 2)
        win.geometry(f"{w}x{h}+{(left + right - w) // 2}+{y}")
        win.bind("<Map>", lambda e: exclude_capture(win) if e.widget is win else None, add="+")
        win.protocol("WM_DELETE_WINDOW", self.close)
        win.bind("<Escape>", lambda _: self.close())
        win.bind("<Control-s>", lambda _: self.submit())

        head = owner._frame(win)
        head.pack(fill="x", padx=sp(20), pady=(sp(16), sp(10)))
        row = owner._frame(head)
        row.pack(fill="x")
        owner._label(row, "模型设置", 19, bold=True).pack(side="left")
        mode = "模型模式" if self.mode == "live" else "本地模式"
        owner._label(row, mode, 12, color="secondary").pack(side="left", padx=sp(10))
        owner._button(row, "刷新状态", self.refresh, kind="link").pack(side="right")
        self.status = owner._label(head, color="action", bold=True, anchor="w", width=1)
        self.status.pack(fill="x", pady=(sp(7), 0))

        footer = owner._frame(win)
        footer.pack(side="bottom", fill="x", padx=sp(20), pady=(sp(5), sp(14)))
        self.message = self._hint(footer, "")
        actions = owner._frame(footer)
        actions.pack(fill="x", pady=(sp(5), 0))
        owner._button(actions, "测试连接", partial(self.submit, test=True)).pack(side="left")
        owner._button(actions, "保存设置", self.submit, kind="primary", size=13).pack(side="right")
        owner._button(actions, "关闭", self.close, kind="quiet").pack(side="right", padx=sp(10))
        self.body = owner._scroll_body(win)
        win.bind("<FocusIn>", self._reveal, add="+")

    def show(self):
        self.win.deiconify()
        self.win.lift()
        self.win.focus_force()
        self.refresh()

    def close(self):
        self.closed = True
        self.owner.model_window = None
        self.win.destroy()

    def _reveal(self, event):
        if event.widget not in (*self.fields.values(), *self.switches.values()):
            return
        canvas = self.body.master
        offset = event.widget.winfo_rooty() - canvas.winfo_rooty()
        if offset < 0 or offset + event.widget.winfo_height() > canvas.winfo_height():
            y = canvas.canvasy(offset) - canvas.winfo_height() / 2
            canvas.yview_moveto(y / max(1, self.body.winfo_height()))

    def _hint(self, parent, text, color="secondary"):
        label = self.owner._label(
            parent, text, 12, color=color, anchor="w", justify="left", compound="none"
        )
        label.pack(fill="x", pady=self.owner._sp(2))
        label.bind("<Configure>", lambda e: label.configure(wraplength=max(1, e.width)))
        return label

    def _entry(self, parent, key, title):
        o, sp, p = self.owner, self.owner._sp, self.owner.p
        row = o._frame(parent)
        row.pack(fill="x", pady=sp(5))
        label = o._frame(row, width=sp(90), height=sp(27))
        label.pack(side="left")
        label.pack_propagate(False)
        o._label(label, title).pack(side="left")
        field = o._panel(row, 10, surface="field", inset=10, top=8)
        entry = self.fields[key] = o.tk.Entry(
            field, font=o._font(14), width=1, show="•" if key == "token" else "", exportselection=False,
            bd=0, highlightthickness=0, bg=p["field"], fg=p["fg"], insertbackground=p["action"],
            selectbackground=p["blue"], disabledbackground=p["field"], disabledforeground=p["muted"],
        )
        entry.pack(fill="x")

    def _switch(self, parent, key, title):
        o, sp = self.owner, self.owner._sp
        row = o._frame(parent)
        row.pack(fill="x", pady=sp(4))
        o._label(row, title, 14, bold=True).pack(side="left")
        button = self.switches[key] = o._label(row)
        button.pack(side="right")

        def toggle():
            if not self.sending:
                self.options[key] = not self.options[key]
                self._draw_switch(key)
                if key == "clear_token":
                    self._token_hint()

        _bind_click(button, toggle)

    def _draw_switch(self, key):
        sp, p = self.owner._sp, self.owner.p
        button = self.switches[key]
        _set_image(button, ui_theme.render_switch(
            sp(39), sp(23), is_on=self.options[key], accent_hex=p["green"],
            off_hex=p["switch_off"], bg_hex=button["bg"],
        ))

    def _form(self):
        o, sp = self.owner, self.owner._sp
        group = o._panel(self.body, top=10)
        self._entry(group, "base_url", "接口地址")
        self._hint(group, "使用兼容 OpenAI 的基础地址，如 https://example.com/v1。请勿在地址中填写密钥。")
        self._entry(group, "model", "模型名称")
        self._hint(group, "填写服务商提供的模型 ID，需支持图片输入和流式输出。")
        self._entry(group, "token", "API 密钥")
        self.token_hint = self._hint(group, "")
        self.clear_row = o._frame(group)
        self._switch(self.clear_row, "clear_token", "保存时删除本机接口的密钥")
        self.url = o.tk.StringVar(master=self.win)
        self.fields["base_url"].configure(textvariable=self.url)
        self.url.trace_add("write", self._address_changed)

        o._frame(self.body, height=sp(10)).pack()
        privacy = o._panel(self.body, top=10)
        self._switch(privacy, "record_reasoning", "记录模型思考")
        self._hint(privacy, "开启后可实时预览并在本机保存模型返回的思考内容。关闭后保留已有记录。")
        self._hint(privacy, "模型执行任务时会收到设备截图，思考内容可能包含隐私信息。", "amber")
        o._frame(self.body, height=sp(6)).pack()
        self._hint(self.body, "测试使用当前填写的设置，仅发送合成示意图和测试指令，不截取桌面，也不保存设置。")

    def _address_changed(self, *_):
        # A draft key typed for one endpoint must never follow an address edit.
        if self.options:
            self.options["clear_token"] = False
            self.fields["token"].configure(state="normal")
            self.fields["token"].delete(0, "end")
            self._token_hint()

    def _token_hint(self):
        url = self.url.get().strip().rstrip("/")
        stored = self.saved["has_token"] and url == self.saved["base_url"].rstrip("/")
        clear = self.options["clear_token"]
        if stored and _loopback(url):
            self._draw_switch("clear_token")
            self.clear_row.pack(fill="x")
        else:
            self.clear_row.pack_forget()
        self.fields["token"].configure(state="disabled" if clear else "normal")
        if clear:
            hint = "测试连接将不使用密钥。保存后删除已存密钥。"
        elif stored:
            hint = "密钥已保存。留空保留原密钥，更换接口地址后请重新填写。"
        elif _loopback(url):
            hint = "本机回环接口可留空，不会使用其他地址的密钥。"
        else:
            hint = "远程接口需要密钥。更换地址后请重新填写。"
        self.token_hint.configure(text=hint)

    def _notice(self, text, color="secondary"):
        self.message.configure(text=text, fg=self.owner.p[color])

    def _load(self, data):
        self.saved = data
        self.options = {}
        self.url.set(data["base_url"])
        self.fields["model"].delete(0, "end")
        self.fields["model"].insert(0, data["model"])
        self.fields["token"].configure(state="normal")
        self.fields["token"].delete(0, "end")
        self.options = {"record_reasoning": data["record_reasoning"], "clear_token": False}
        self._draw_switch("record_reasoning")
        self._token_hint()
        self._status(data)

    def _status(self, data):
        state = "已配置" if data["configured"] else "待配置"
        if self.mode == "live":
            detail = "工作站空闲时可保存，保存后立即生效"
        else:
            detail = "保存后运行 start-live.bat 启用模型"
        self.status.configure(text=f"{state}  ·  {detail}")

    def refresh(self):
        if self.closed or self.sending or self.loading:
            return
        current = self.loading = object()
        if not self.saved:
            self.status.configure(text="正在读取模型设置…")

        def finish(data=None, error=None):
            if self.closed or current is not self.loading:
                return
            self.loading = None
            if error:
                self.status.configure(text="无法读取模型设置，请刷新重试。")
                return
            if not self.saved:
                self._form()
                self._load(data)
                self._notice(data.get("warning") or "请确认服务商和接口地址后再测试或保存。")
            elif self._dirty():
                self._status(data)
                self._notice("状态已刷新，已保留未保存的编辑。")
            else:
                self._load(data)
                self._notice(data.get("warning") or "已加载最新设置。")

        self.owner._async(
            partial(self.request, "/api/model", mode=self.mode), finish, lambda msg: finish(error=msg)
        )

    def _dirty(self):
        return (
            any(self.fields[key].get() != self.saved[key] for key in ("base_url", "model"))
            or bool(self.fields["token"].get()) or self.options["clear_token"]
            or self.options["record_reasoning"] != self.saved["record_reasoning"]
        )

    def _payload(self):
        data = {key: field.get().strip() for key, field in self.fields.items()}
        data.update(self.options)
        url = data["base_url"].rstrip("/")
        if not url or not data["model"]:
            raise ValueError("请填写接口地址和模型名称。")
        if data["clear_token"]:
            data["token"] = ""
        stored = self.saved["has_token"] and url == self.saved["base_url"].rstrip("/")
        if not (_loopback(url) or stored or data["token"]):
            raise ValueError("请为此远程接口填写 API 密钥。")
        return data

    def submit(self, test=False):
        if self.closed or self.sending or not self.saved:
            return
        try:
            data = self._payload()
        except ValueError as exc:
            self._notice(str(exc), "rose")
            return
        self.loading = None
        self.sending = True
        for field in self.fields.values():
            field.configure(state="disabled")
        self._notice("正在测试模型的图片识别能力…" if test else "正在保存模型设置…", "action")
        path = "/api/model/test" if test else "/api/model"

        def finish(result=None, error=None):
            if self.closed:
                return
            self.sending = False
            for field in self.fields.values():
                field.configure(state="normal")
            if error or test:
                self._token_hint()
                text = error or result["message"]
                if data["token"]:
                    text = text.replace(data["token"], "••••")
                self._notice(text, "rose" if error else "emerald")
            else:
                self._load(result)
                self.owner._model_saved(result)
                self._notice(
                    "已保存并生效。" if self.mode == "live" else "已保存。运行 start-live.bat 后生效。",
                    "emerald",
                )

        self.owner._async(
            partial(self.request, path, mode=self.mode, data=data), finish, lambda msg: finish(error=msg)
        )
