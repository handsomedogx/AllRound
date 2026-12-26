"""Bounded per-task file storage for incoming and outgoing attachments."""

import io
import os
import re
import shutil
import stat
import time
import unicodedata
from contextlib import suppress
from functools import wraps
from pathlib import Path, PureWindowsPath
from typing import Protocol

from PIL import Image, ImageOps
from skydive_agent.types import ScreenFrame

MIB = 1024 * 1024
DEFAULT_ATTACHMENT_MB = 16
MAX_ATTACHMENT_MB = 100
DEFAULT_ATTACHMENT_COUNT = 5
MAX_ATTACHMENT_COUNT = 50

_OFFICE = "application/vnd.openxmlformats-officedocument."
TYPES = {
    ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
    ".webp": "image/webp", ".gif": "image/gif", ".bmp": "image/bmp",
    ".pdf": "application/pdf", ".txt": "text/plain", ".md": "text/markdown",
    ".csv": "text/csv", ".json": "application/json", ".zip": "application/zip",
    ".docx": _OFFICE + "wordprocessingml.document",
    ".xlsx": _OFFICE + "spreadsheetml.sheet",
    ".pptx": _OFFICE + "presentationml.presentation",
}
_UNSAFE = "任务目录或附件路径无效。"
_OVERSIZE = "附件总大小超出本次任务限制。"
_FORMAT = "不支持该附件格式，请检查文件名和类型。"
_FORMATS = {"JPEG": "jpg", "PNG": "png", "GIF": "gif", "WEBP": "webp", "BMP": "bmp"}


class AttachmentLimits(Protocol):
    @property
    def attachment_mb(self) -> int: ...

    @property
    def attachment_count(self) -> int: ...

    @property
    def attachment_limit(self) -> int: ...


def _marker(path: Path) -> Path:
    # Existing incoming mail jobs, including queued ones, keep their original ownership marker.
    name = {"wechat-files": ".allround-wechat", "web-files": ".allround-web"}.get(
        path.parent.name.casefold(), ".allround-mail"
    )
    return path / name


class AttachmentError(ValueError):
    pass


def image(data: bytes, seq: int = 0) -> str | ScreenFrame:
    """Validate an uploaded image or prepare a bounded, oriented model reference."""
    try:
        with Image.open(io.BytesIO(data), formats=list(_FORMATS)) as source:
            if source.width * source.height > 32_000_000:
                raise AttachmentError("图片超过 3200 万像素，请缩小后重发。")
            if not seq:
                suffix = _FORMATS[source.format]
                source.verify()
                return suffix
            source.thumbnail((1280, 1280))
            preview = ImageOps.exif_transpose(source).convert("RGB")
            buf = io.BytesIO()
            preview.save(buf, "JPEG", quality=88)
            return ScreenFrame(buf.getvalue(), preview.width, preview.height, seq)
    except AttachmentError:
        raise
    except Exception:  # noqa: BLE001 - malformed image errors can include arbitrary metadata
        raise AttachmentError("图片损坏或格式不支持，请重新发送。") from None


def sanitize_errors(action):
    """Attachment parser and filesystem errors can include private data."""

    @wraps(action)
    def checked(*args, **kwargs):
        try:
            return action(*args, **kwargs)
        except AttachmentError:
            raise
        except Exception:  # noqa: BLE001 - never display raw paths or message content
            raise ValueError("附件处理失败，请确认文件格式及目录访问权限。") from None

    return checked


def validate_name(name: str, seen: set[str], cfg: AttachmentLimits) -> str:
    if len(seen) >= cfg.attachment_count:
        raise AttachmentError(f"每次最多允许 {cfg.attachment_count} 个附件。")
    if (
        not isinstance(name, str) or not name or len(name) > 140
        or name != name.strip() or name.startswith(".")
        or any(c in '<>:"/\\|?*' or not c.isprintable() for c in name)
        or PureWindowsPath(name).is_reserved()
    ):
        raise AttachmentError(_UNSAFE)
    suffix = PureWindowsPath(name).suffix.lower()
    if suffix not in TYPES:
        raise AttachmentError(_FORMAT)
    key = unicodedata.normalize("NFC", name).casefold()
    if key in seen:
        raise AttachmentError("附件名称重复，请先重命名。")
    seen.add(key)
    return TYPES[suffix]


def _link(info: os.stat_result) -> bool:
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


def _directory(path: Path) -> None:
    info = path.lstat()
    if _link(info) or not stat.S_ISDIR(info.st_mode):
        raise AttachmentError(_UNSAFE)


def _task(root: Path, task_id: str) -> Path:
    if not re.fullmatch("[0-9a-f]{32}", task_id) or ".." in root.parts:
        raise AttachmentError(_UNSAFE)
    root = root.absolute()
    for directory in (*reversed(root.parents), root, root / task_id):
        try:
            _directory(directory)
        except FileNotFoundError:
            break
    return root / task_id


def _read(path: Path, limit: int) -> bytes:
    before = path.lstat()
    if _link(before) or not stat.S_ISREG(before.st_mode) or before.st_nlink != 1:
        raise AttachmentError(_UNSAFE)
    if before.st_size > limit:
        raise AttachmentError(_OVERSIZE)
    with path.open("rb") as handle:
        opened = os.fstat(handle.fileno())
        if not os.path.samestat(before, opened) or opened.st_nlink != 1:
            raise AttachmentError(_UNSAFE)
        content = handle.read(limit + 1)
    if len(content) > limit:
        raise AttachmentError(_OVERSIZE)
    return content


def _owned(path: Path) -> None:
    if path.resolve(strict=True) != path.parent.resolve(strict=True) / path.name:
        raise AttachmentError(_UNSAFE)
    if _read(_marker(path), 32) != path.name.encode("ascii"):
        raise AttachmentError(_UNSAFE)


@sanitize_errors
def prepare(
    root: Path, task_id: str, files: list[tuple[str, bytes]], cfg: AttachmentLimits,
) -> None:
    path = _task(root, task_id)
    seen, total = set(), 0
    for name, content in files:
        validate_name(name, seen, cfg)
        if not isinstance(content, bytes):
            raise AttachmentError(_FORMAT)
        total += len(content)
        if total > cfg.attachment_limit:
            raise AttachmentError(_OVERSIZE)
    # Do not overwrite a previous job even when the caller reuses its id.
    path.mkdir(parents=True)
    try:
        with _marker(path).open("xb") as marker:
            marker.write(task_id.encode("ascii"))
        (path / "input").mkdir()
        (path / "output").mkdir()
        for name, content in files:
            with (path / "input" / name).open("xb") as handle:
                handle.write(content)
    except Exception:
        cleanup(root, task_id)
        raise


@sanitize_errors
def _read_files(
    root: Path, task_id: str, cfg: AttachmentLimits, folder: str,
) -> list[tuple[str, bytes]]:
    path = _task(root, task_id)
    _owned(path)
    directory = path / folder
    _directory(directory)
    files, seen, remaining = [], set(), cfg.attachment_limit
    for item in directory.iterdir():
        validate_name(item.name, seen, cfg)
        content = _read(item, remaining)
        remaining -= len(content)
        files.append((item.name, content))
    return sorted(files)


def read_input(root: Path, task_id: str, cfg: AttachmentLimits) -> list[tuple[str, bytes]]:
    return _read_files(root, task_id, cfg, "input")


def collect(root: Path, task_id: str, cfg: AttachmentLimits) -> list[tuple[str, bytes]]:
    return _read_files(root, task_id, cfg, "output")


@sanitize_errors
def cleanup(root: Path, task_id: str) -> None:
    path = _task(root, task_id)
    if not path.exists():
        return
    _owned(path)
    # On the supported Python version rmtree doesn't descend into Windows junctions.
    shutil.rmtree(path)


def prune(root: Path, keep: set[str]) -> None:
    """Retain output for local review for at least 24 hours; never expire queued jobs."""
    if not root.is_dir() or root.is_symlink() or root.is_junction():
        return
    cutoff = time.time() - 86400
    for entry in root.iterdir():
        if entry.name in keep or not re.fullmatch("[a-f0-9]{32}", entry.name):
            continue
        with suppress(ValueError, OSError):
            if entry.lstat().st_mtime < cutoff:
                cleanup(root, entry.name)
