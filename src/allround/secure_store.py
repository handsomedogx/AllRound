"""Windows user-scoped protection for local settings and private event details."""

import ctypes
import json
import os
from pathlib import Path
from uuid import uuid4


class _Blob(ctypes.Structure):
    _fields_ = [("size", ctypes.c_uint32), ("data", ctypes.c_void_p)]


def crypt(data: bytes, purpose: str, *, decrypt=False) -> bytes:
    if os.name != "nt":
        raise OSError("需要 Windows 数据保护服务。")
    buf = ctypes.create_string_buffer(data)
    tag = ctypes.create_string_buffer(b"AllRound " + purpose.encode("ascii"))
    source = _Blob(len(data), ctypes.addressof(buf))
    entropy = _Blob(len(tag), ctypes.addressof(tag))
    target = _Blob()
    dll = ctypes.WinDLL("crypt32", use_last_error=True)
    call = dll.CryptUnprotectData if decrypt else dll.CryptProtectData
    if not call(ctypes.byref(source), None, ctypes.byref(entropy), None, None, 1, ctypes.byref(target)):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        return ctypes.string_at(target.data, target.size)
    finally:
        ctypes.windll.kernel32.LocalFree(ctypes.c_void_p(target.data))


def save_config(path: Path, values: dict, purpose: str) -> None:
    content = crypt(json.dumps(values).encode(), purpose)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.stem}-{uuid4().hex}.tmp")
    try:
        tmp.write_bytes(content)
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)


def load_config(path: Path, purpose: str) -> dict:
    return json.loads(crypt(path.read_bytes(), purpose, decrypt=True))
