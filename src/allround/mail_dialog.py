"""Local mail intake settings. Only the service talks to the mail provider."""

import re
from functools import partial

from windows import ui_theme
from windows.ui_components import _bind_click, _set_image

from .mail_config import (
    DEFAULT_ATTACHMENT_COUNT,
    DEFAULT_ATTACHMENT_MB,
    MAX_ATTACHMENT_COUNT,
    MAX_ATTACHMENT_MB,
)

_LIMITS = (
    ("attachment_mb", "总大小 (MiB)", DEFAULT_ATTACHMENT_MB, MAX_ATTACHMENT_MB),
    ("attachment_count", "文件数量", DEFAULT_ATTACHMENT_COUNT, MAX_ATTACHMENT_COUNT),
)


def _port(value):
    if not re.fullmatch(r"[0-9]{1,5}", value) or not 1 <= int(value) <= 65535:
        raise ValueError("请在高级设置中填写 1 至 65535 之间的端口号。")
    return int(value)


class MailDialog:
    def __init__(self, owner, request, exclude_capture):
        self.owner, self.request, self.mode = owner, request, owner.mode
        self.fields, self.options = {}, {}
        self.closed = self.sending = self.scanning = False
        self.refreshing = None
        self.timer = None
        sp = owner._sp
        win = self.win = owner._window("AllRound   ·   邮件任务", 570, 665)
        win.attributes("-topmost", False)
        left, top, right, bottom = owner._area
        w = min(right - left - sp(16), sp(570))
        h = min(bottom - top - sp(125), sp(665))
        win.minsize(min(w, sp(410)), min(h, sp(360)))
        y = max(top + sp(12), (top + bottom - h - sp(68)) // 2)
        win.geometry(f"{w}x{h}+{(left + right - w) // 2}+{y}")
        win.bind("<Map>", lambda e: exclude_capture(win) if e.widget is win else None, add="+")
        win.protocol("WM_DELETE_WINDOW", self.close)
        win.bind("<Escape>", lambda _: self.close())
        win.bind("<Control-s>", lambda _: self.submit())

        head = owner._frame(win)
        head.pack(fill="x", padx=sp(20), pady=(sp(15), sp(10)))
        line = owner._frame(head)
        line.pack(fill="x")
        owner._label(line, "邮件任务", 19, bold=True).pack(side="left")
        mode = "模型模式" if self.mode == "live" else "本地模式"
        owner._label(line, mode + "  ·  Windows", 12, color="secondary").pack(side="left", padx=sp(10))
        owner._button(line, "刷新状态", self.refresh, kind="link").pack(side="right")
        self.status = owner._label(head, color="action", bold=True, anchor="w", width=1)
        self.status.pack(fill="x", pady=(sp(7), sp(2)))
        self.result = owner._label(head, size=12, color="secondary", anchor="w", width=1)
        self.result.pack(fill="x")

        footer = owner._frame(win)
        footer.pack(side="bottom", fill="x", padx=sp(20), pady=(sp(5), sp(14)))
        self.message = self._hint(footer, "")
        actions = owner._frame(footer)
        actions.pack(fill="x", pady=(sp(5), 0))
        owner._button(actions, "测试连接", partial(self.submit, test=True)).pack(side="left")
        owner._button(actions, "保存设置", self.submit, kind="primary", size=13).pack(side="right")
        owner._button(actions, "关闭", self.close, kind="quiet").pack(side="right", padx=sp(10))
        self.body = owner._scroll_body(win)
        win.bind("<FocusIn>", self._reveal_field, add="+")

    def _reveal_field(self, event):
        # Keyboard navigation should also reach fields below the fold.
        if event.widget not in self.fields.values():
            return
        canvas = self.body.master
        offset = event.widget.winfo_rooty() - canvas.winfo_rooty()
        if offset < 0 or offset + event.widget.winfo_height() > canvas.winfo_height():
            y = canvas.canvasy(offset) - canvas.winfo_height() / 2
            canvas.yview_moveto(y / max(1, self.body.winfo_height()))

    def show(self):
        self.win.deiconify()
        self.win.lift()
        self.win.focus_force()
        self.refresh()

    def close(self):
        self.closed = True
        if self.timer is not None:
            self.win.after_cancel(self.timer)
        self.owner.mail_window = None
        self.win.destroy()

    def _hint(self, parent, text, color="secondary"):
        label = self.owner._label(
            parent, text, 12, color=color, anchor="w", justify="left", compound="none"
        )
        label.pack(fill="x", pady=self.owner._sp(2))
        label.bind("<Configure>", lambda e: label.configure(wraplength=max(1, e.width)))
        return label

    def _switch(self, parent, key, caption, default):
        o, sp, p = self.owner, self.owner._sp, self.owner.p
        row = o._frame(parent)
        row.pack(fill="x", pady=sp(5))
        o._label(row, caption, 14, bold=True).pack(side="left")
        switch = o._label(row)
        switch.pack(side="right")
        self.options[key] = default

        def draw():
            _set_image(switch, ui_theme.render_switch(
                sp(39), sp(23), is_on=self.options[key], accent_hex=p["green"],
                off_hex=p["switch_off"], bg_hex=row["bg"],
            ))

        def toggle():
            if not self.sending:
                self.options[key] = not self.options[key]
                draw()
                if key == "allow_model":
                    self._show_model_options()
                elif key == "attachments":
                    self._show_attachment_options()

        _bind_click(switch, toggle)
        draw()

    def _field(self, parent, key, title, value="", *, secret=False, port=None):
        o, sp, p = self.owner, self.owner._sp, self.owner.p
        row = o._frame(parent)
        row.pack(fill="x", pady=sp(4))
        label = o._frame(row, width=sp(96), height=sp(26))
        label.pack(side="left")
        label.pack_propagate(False)
        o._label(label, title).pack(side="left")

        def entry(container, name, initial):
            field = o._panel(container, 10, surface="field", inset=10, top=7)
            widget = o.tk.Entry(
                field, font=o._font(14), width=1, show="•" if secret else "", exportselection=False,
                bd=0, highlightthickness=0, bg=p["field"], fg=p["fg"], insertbackground=p["action"],
                selectbackground=p["blue"], disabledbackground=p["field"], disabledforeground=p["muted"],
            )
            widget.pack(fill="x")
            widget.insert(0, initial)
            self.fields[name] = widget

        host_box = o._frame(row)
        if port:
            tail = o._frame(row, width=sp(72), height=sp(36))
            tail.pack(side="right")
            tail.pack_propagate(False)
            o._label(row, "端口", 12, color="secondary").pack(side="right", padx=sp(7))
        host_box.pack(side="left", fill="x", expand=True)
        entry(host_box, key, value)
        if port:
            entry(tail, *port)

    def _form(self, data):
        o, sp = self.owner, self.owner._sp
        group = o._panel(self.body, top=8)
        self._switch(group, "enabled", "启用邮件任务", data["enabled"])
        self._hint(group, "主题示例    [任务] 检查运行环境    或    [任务:口令] 检查运行环境", "action")
        self._hint(
            group, "主题只有标记时读取纯文本正文。未设口令也可用「任务」作主题，正文写指令。"
            "两个模式的设置互相独立。",
        )
        o._frame(group, height=sp(6)).pack()
        o._rule(group)
        self._field(group, "address", "收件邮箱", data["address"])
        self._field(group, "password", "邮箱授权码", secret=True)
        self.password_hint = self._hint(group, "")
        self._field(group, "senders", "允许的发件人", ", ".join(data["senders"]))
        self._hint(group, "填写你和他人的完整邮箱地址，用逗号分隔。留空将拒绝所有来信。")
        self._field(group, "code", "任务口令", secret=True)
        self.code_hint = self._hint(group, "")
        self._hint(group, "口令为 8–64 位英文字母、数字、下划线或连字符。请勿使用邮箱授权码。")
        o._frame(self.body, height=sp(10)).pack()
        choices = o._panel(self.body, top=8)
        self._switch(choices, "reply", "邮件回复执行结果", data["reply"])
        self._hint(choices, "将状态和最终文本发回给发件人，可能包含隐私信息。建议设置任务口令。", "amber")
        if self.mode == "live":
            o._frame(choices, height=sp(6)).pack()
            o._rule(choices)
            self._switch(choices, "allow_model", "允许模型执行自由文字", data["allow_model"])
            self._hint(choices, "模型会接收截图并操作当前 Windows 桌面、所选手机及已登录的应用。", "amber")
            self.model_options = extra = o._frame(choices)
            self._field(extra, "serial", "手机序列号", data["serial"])
            controls = o._frame(extra)
            controls.pack(fill="x")
            o._button(controls, "刷新设备", self._scan, kind="link").pack(side="left")
            if o.target.serial:
                o._button(
                    controls, "使用悬浮条的手机", partial(self._choose, o.target.serial), kind="link"
                ).pack(side="left")
            o._button(controls, "清空", partial(self._choose, ""), kind="quiet").pack(side="right")
            self.devices = o._frame(extra)
            self.devices.pack(fill="x")
            self._hint(
                extra, "默认操作 Windows。选定手机后，可发送 [任务:口令] [手机] 指令，"
                "或用 [协同] 让两端协作。未设口令时用 [任务] 即可。",
            )
            self._switch(extra, "attachments", "接收附件，回信附带任务输出文件", data["attachments"])
            self._hint(extra, "仅限 Windows 模型任务的本次任务目录。回信可能包含敏感信息。", "amber")
            self.attachment_options = limits = o._frame(extra)
            row = o._frame(limits)
            row.pack(fill="x")
            for column, (key, title, default, _) in enumerate(_LIMITS):
                cell = o._frame(row)
                row.columnconfigure(column, weight=1, uniform="limits")
                cell.grid(row=0, column=column, sticky="ew", padx=(sp(12) if column else 0, 0))
                self._field(cell, key, title, data.get(key, default))
            self._hint(
                limits,
                f"收件和回信共用同一上限，每封可设 1–{MAX_ATTACHMENT_MB} MiB、1–{MAX_ATTACHMENT_COUNT} 个文件。"
                "邮箱服务商限制整封邮件大小，附件编码后约为原大小的 1.37 倍。",
            )
            self._show_attachment_options()
            self._show_model_options()
        else:
            self._hint(choices, "本地模式仅执行内置指令。")
        o._frame(self.body, height=sp(10)).pack()
        advanced = o._panel(self.body, top=8)
        title = o._frame(advanced)
        title.pack(fill="x")
        details = o._frame(advanced)

        def expand():
            if details.winfo_manager():
                details.pack_forget()
                hide.pack_forget()
                show.pack(side="left")
            else:
                show.pack_forget()
                hide.pack(side="left")
                details.pack(fill="x")
                self.body.update_idletasks()
                self.body.master.yview_moveto(1)

        show = o._button(title, "展开高级设置", expand, kind="link")
        hide = o._button(title, "收起高级设置", expand, kind="link")
        show.pack(side="left")
        o._label(title, "IMAP  /  SMTP  ·  SSL", 12, color="secondary").pack(side="right")
        self._field(details, "host", "IMAP 服务器", data["host"], port=("port", data["port"]))
        self._field(
            details, "smtp_host", "SMTP 服务器", data["smtp_host"], port=("smtp_port", data["smtp_port"])
        )
        self._hint(details, "常用邮箱的服务器可留空自动识别。切换邮箱域名时自动清除旧服务器。"
                            "收发共用授权码，更换邮箱、服务器或端口需重填。")
        o._frame(self.body, height=sp(8)).pack()
        self._credentials(data)

    def _show_model_options(self):
        if self.options["allow_model"]:
            self.model_options.pack(fill="x")
        else:
            self.model_options.pack_forget()

    def _show_attachment_options(self):
        if self.options["attachments"]:
            self.attachment_options.pack(fill="x")
        else:
            self.attachment_options.pack_forget()

    def _choose(self, serial):
        if not self.sending:
            self.fields["serial"].delete(0, "end")
            self.fields["serial"].insert(0, serial)

    def _scan(self):
        if self.scanning or self.sending:
            return
        self.scanning = True
        for child in self.devices.winfo_children():
            child.destroy()
        loading = self._hint(self.devices, "正在查找 ADB 设备…")

        def received(data):
            if self.closed:
                return
            self.scanning = False
            loading.destroy()
            for item in data.get("devices", []):
                if item["state"] == "device" and item["serial"]:
                    caption = (item.get("model") or "Android") + "  ·  " + item["serial"]
                    self.owner._button(
                        self.devices, caption, partial(self._choose, item["serial"]), kind="link"
                    ).pack(anchor="w")
            if not self.devices.winfo_children():
                self._hint(self.devices, data.get("error") or "未发现已授权的 ADB 手机。", "amber")

        self.owner._async(
            partial(self.request, "/api/devices", mode=self.mode),
            received, lambda msg: received({"error": msg}),
        )

    def _credentials(self, data):
        self.saved = {key: data[key] for key in ("address", "host", "smtp_host")}
        for key, _, default, _ in _LIMITS:
            self.saved[key] = data.get(key, default)
        self.password_hint.configure(text=(
            "已保存授权码，留空保留。更换邮箱或服务器时请重填。"
            if data["has_password"] else "在邮箱设置中开启 IMAP 服务，生成并填写客户端授权码。"
        ))
        self.code_hint.configure(text=(
            "已保存口令，同一邮箱留空保留。输入 - 并保存可清除。"
            if data["has_code"] else "仅凭发件地址可能被冒用，建议设口令。"
        ))

    def _reset_servers(self):
        # Don't transmit a new provider's credentials to a stale, collapsed host.
        address = self.fields["address"].get().strip().lower()
        if "@" not in address or address.partition("@")[2] == self.saved["address"].partition("@")[2]:
            return
        for key in ("host", "smtp_host"):
            field = self.fields[key]
            if field.get().strip().lower() == self.saved[key]:
                field.delete(0, "end")

    def _payload(self, test=False):
        form = {key: field.get().strip() for key, field in self.fields.items()}
        form.update(self.options)
        form["allow_model"] = self.options.get("allow_model", False)
        if not form["allow_model"]:
            form.update(attachments=False, serial="")
        for key, title, default, maximum in _LIMITS:
            value = form.get(key, "")
            if re.fullmatch(r"[0-9]{1,3}", value) and 1 <= int(value) <= maximum:
                form[key] = int(value)
            elif form["attachments"]:
                raise ValueError(f"附件{title}须为 1 至 {maximum} 的整数。")
            else:
                # A hidden, unfinished edit must not prevent turning attachments off.
                form[key] = self.saved.get(key, default)
        form["port"], form["smtp_port"] = _port(form["port"]), _port(form["smtp_port"])
        form["senders"] = re.findall(r"[^,，;；\s]+", form["senders"])
        if not test and form["enabled"] and not form["senders"]:
            raise ValueError("启用前请至少填写一个允许的发件人邮箱。")
        if form["code"] not in ("", "-") and not re.fullmatch(r"[a-zA-Z0-9_-]{8,64}", form["code"]):
            raise ValueError("任务口令须为 8–64 位英文字母、数字、下划线或连字符。")
        return form

    def _notice(self, text, color="secondary"):
        self.message.configure(text=text, fg=self.owner.p[color])

    def _status(self, data):
        self.status.configure(text=data["status"])
        self.result.configure(text=data["last_result"] or "暂无收件记录")

    def refresh(self):
        if self.closed or self.sending or self.refreshing:
            return
        if self.timer is not None:
            self.win.after_cancel(self.timer)
            self.timer = None
        current = self.refreshing = object()
        if not self.fields:
            self.status.configure(text="正在读取邮件设置…")

        def received(data):
            if self.closed or self.refreshing is not current:
                return
            self.refreshing = None
            self.timer = self.win.after(5000, self.refresh)
            if not data:
                self.status.configure(text="暂时无法读取邮件设置，请刷新重试。")
                return
            self._status(data)
            if not self.fields:
                self._form(data)
                self._notice("测试连接不会保存设置。更改后请点击「保存设置」。")

        self.owner._async(
            partial(self.request, "/api/mail", mode=self.mode), received, lambda _: received(None)
        )

    def submit(self, test=False):
        if self.closed or self.sending or not self.fields:
            return
        self._reset_servers()
        try:
            payload = self._payload(test)
        except ValueError as error:
            self._notice(str(error), "rose")
            return
        self.sending = True
        self.refreshing = None
        for field in self.fields.values():
            field.configure(state="disabled")
        self._notice("正在测试连接…" if test else "正在保存设置…", "action")
        path = "/api/mail/test" if test else "/api/mail"

        def finish(data=None, error=None):
            if self.closed:
                return
            self.sending = False
            for field in self.fields.values():
                field.configure(state="normal")
            if error or test:
                text = error or data["message"]
                for key in ("password", "code"):
                    if payload[key] not in ("", "-"):
                        text = text.replace(payload[key], "••••")
                self._notice(text, "rose" if error else "emerald")
            else:
                for key in ("password", "code"):
                    self.fields[key].delete(0, "end")
                for key in ("address", "host", "smtp_host"):
                    self.fields[key].delete(0, "end")
                    self.fields[key].insert(0, data[key])
                self._credentials(data)
                self._status(data)
                self._notice("设置已保存。", "emerald")
            self.refresh()

        self.owner._async(
            partial(self.request, path, mode=self.mode, data=payload),
            finish, lambda msg: finish(error=msg),
        )
