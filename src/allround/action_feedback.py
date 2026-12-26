"""Decode single-action model replies and report pre-execution validation failures."""

import json
import re


class InvalidCall(Exception):
    """Keep raw calls private to the next model request, never in exception text."""

    def __init__(self, raw, errors):
        super().__init__("操作指令校验失败")
        self.raw = raw
        self.errors = errors

    def retry_state(self, state, attempt):
        return {**state, "上一步未执行": {
            "原始指令": self.raw, "校验错误": self.errors, "重试次数": attempt,
        }}


def _arguments(call, device):
    action = call.get("action")
    if not isinstance(action, str) or not action.strip():
        yield "action 必须是非空字符串" if "action" in call else "缺少必填字段 action"
        return
    if action == "switch" and device is not None:
        target = call.get("device")
        if target not in ("android", "windows"):
            yield "switch.device 必须是 android 或 windows"
        elif target == device:
            yield f"已在 {device}，不能切换到当前设备"
        data = call.get("handoff", "")
        if not isinstance(data, str) or len(data) > 4000:
            yield "switch.handoff 必须是最多 4000 字的字符串"
        return
    if action == "stop":
        return
    if device == "未选择":
        yield "尚未选择设备，首个动作必须是 switch"
        return
    desktop = device == "windows"
    if action == "done":
        if not isinstance(call.get("answer"), str) or not call["answer"].strip():
            yield "done.answer 必须是非空字符串"
        return
    if action == "wait":
        return
    if desktop and action in ("screen", "new_note"):
        return
    if not desktop and action == "screenshot":
        return
    if action == "key":
        keys = (("enter", "tab", "escape", "up", "down", "left", "right", "backspace") if desktop
                else ("back", "home", "recents", "enter", "delete"))
        if call.get("name") not in keys:
            yield "key.name 仅支持 " + ", ".join(keys)
        return
    if action == "open" and not desktop:
        name = call.get("name")
        if not isinstance(name, str) or not name.strip() or len(name) > 200:
            yield "open.name 必须是 1 至 200 字的非空应用名称或包名"
        return
    if action == "type" or (desktop and action == "write_note"):
        text = call.get("text")
        if not isinstance(text, str) or not text:
            yield f"{action}.text 必须是非空字符串"
        elif action == "write_note":
            if not text.strip() or len(text) > 4000 or "\x00" in text:
                yield "write_note.text 需要 1 至 4000 字有效文本，不能含空字符"
        elif desktop:
            if not text.isprintable() or len(text) > 1000:
                yield "type.text 需要 1 至 1000 个可打印字符"
        elif not re.fullmatch(r"[ -~]{1,500}", text) or "%s" in text:
            yield "type.text 需要 1 至 500 个可打印 ASCII 字符，不能含 %s"
        return
    if not desktop and action == "tap" and "label" in call:
        if not isinstance(call["label"], str) or not call["label"].strip():
            yield "tap.label 必须是非空字符串"
        return
    pointer = ("click", "right_click", "double_click", "scroll") if desktop else ("tap", "swipe")
    if action not in pointer:
        yield f"当前设备不支持动作 {action}"
        return
    for key in (("x", "y", "x2", "y2") if action == "swipe" else ("x", "y")):
        if key not in call:
            yield f"缺少必填字段 {key}"
        elif type(call[key]) is not int:
            yield f"{key} 必须是整数，范围 0..1000"
        elif not 0 <= call[key] <= 1000:
            yield f"{key}={call[key]} 越界，范围 0..1000"
    if action == "scroll":
        dy = call.get("dy")
        if type(dy) is not int or not 0 < abs(dy) <= 1500:
            yield "scroll.dy 必须是绝对值 1 至 1500 的整数"


def parse_call(raw, device=None):
    """Report all field errors together. Never execute a repaired or unwrapped call."""
    errors = []

    def fields(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                errors.append(f"字段 {key} 重复出现")
            result[key] = value
        return result

    body = raw.strip()
    if body.startswith("```") and body.endswith("```"):
        body = body[3:-3].removeprefix("json").strip()
    if not body:
        raise InvalidCall(raw, ["模型返回为空，未收到 JSON 对象"])
    if body.startswith("<tool_call>"):
        errors.append("JSON 对象外有多余的 <tool_call> 标记")
        body = body.removeprefix("<tool_call>").removesuffix("</tool_call>").strip()
    try:
        call = json.loads(body, object_pairs_hook=fields)
    except json.JSONDecodeError as exc:
        errors.append(f"JSON 第 {exc.lineno} 行第 {exc.colno} 列解析失败：{exc.msg}")
    except (RecursionError, ValueError):
        errors.append("JSON 嵌套过深或数字超长")
    else:
        if not isinstance(call, dict):
            errors.append("顶层必须是一个动作对象")
        else:
            errors.extend(_arguments(call, device))
    if errors:
        raise InvalidCall(raw, errors)
    return call
