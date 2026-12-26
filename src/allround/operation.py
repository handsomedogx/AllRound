"""Keep private request/response details out of normal two-argument progress callbacks."""

import json
import re

_LIMIT = 32768
_PENDING = object()
_MASK = "[密钥已隐藏]"
_NAME = r"(?:api[_-]?key|password|access[_-]?token|authorization|secret|token|口令|密码)"
_SENSITIVE = re.compile(_NAME + r"\Z", re.I)
_ASSIGNMENT = re.compile(
    rf"""{_NAME}(?:\\*+["'])?\s*+[:=：]\s*+(?:(?:bearer|basic)\s++)?""", re.I
)
_QUOTE = re.compile(r"""(?<!\\)\\*+["']""")
_BARE = re.compile(r"""[^\s"',;&}]++""")
_INLINE = re.compile(rf"""\b(?:bearer\s++|sk-){_BARE.pattern}""", re.I)
_MEDIA = re.compile(r"data:[^,\s:]*;base64,[A-Za-z0-9+/=_-]+", re.I)


class DetailReporter:
    """Explicit opt-in for consumers that store a separate private detail field."""

    def __init__(self, callback, *, screenshot=None):
        self.callback = callback
        self.screenshot = screenshot

    def __call__(self, kind, message, *, detail=None):
        self.callback(kind, message, detail=detail)


def _mask_assignments(text):
    """Scan once, including quoted values inside a JSON-escaped command string."""
    output = []
    pos = 0
    while match := _ASSIGNMENT.search(text, pos):
        start = match.end()
        if opening := _QUOTE.match(text, start):
            # A normal quote closes after an even number of backslashes. Inside
            # an escaped string, \" closes but \\\" belongs to the secret itself.
            delimiter = opening[0]
            output.extend((text[pos:opening.end()], _MASK))
            for closing in _QUOTE.finditer(text, opening.end()):
                same_level = len(closing[0]) % (2 * len(delimiter)) == len(delimiter)
                if closing[0][-1] == delimiter[-1] and same_level:
                    output.append(delimiter)
                    pos = closing.end()
                    break
            else:
                return "".join(output)  # An incomplete quoted value may be a truncated response.
        else:
            output.append(text[pos:start])
            pos = start
            if value := _BARE.match(text, start):
                output.append(_MASK)
                pos = value.end()
    output.append(text[pos:])
    return "".join(output)


def _clean(value, token):
    if isinstance(value, dict):
        return {
            _clean(key, token): _MASK if _SENSITIVE.search(str(key).strip()) else _clean(item, token)
            for key, item in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [_clean(item, token) for item in value]
    if not isinstance(value, str):
        return value
    text = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", value)
    if token:
        text = text.replace(token, _MASK).replace(json.dumps(token)[1:-1], _MASK)
    text = _MEDIA.sub("[附件已省略]", text)
    return _INLINE.sub(_MASK, _mask_assignments(text))


def _format(value, token):
    if value is None:
        return "无返回值"
    safe = _clean(value, token)
    text = safe if isinstance(safe, str) else json.dumps(safe, ensure_ascii=False, indent=2)
    if len(text) > _LIMIT:
        text = text[:_LIMIT//2] + "\n[内容过长，已省略中间部分]\n" + text[-_LIMIT//2:]
    return text.encode("utf-8", "replace").decode("utf-8")


def exchange(sent, returned=_PENDING, *, token=""):
    try:
        text = "发送内容\n" + _format(sent, token)
        if returned is not _PENDING:
            text += "\n\n返回内容\n" + _format(returned, token)
        return text
    except (TypeError, ValueError, RecursionError):
        return None  # Logging should never interfere with device control.


def operation(emit, kind, message, sent, returned=_PENDING):
    if isinstance(emit, DetailReporter):
        emit(kind, message, detail=exchange(sent, returned))
    else:
        emit(kind, message)
