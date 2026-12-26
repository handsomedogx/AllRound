"""MIME attachment decoding and the existing mail-specific default limits."""

from email.message import EmailMessage
from pathlib import Path

from . import task_files
from .mail_config import MailConfig
from .task_files import TYPES, AttachmentError, sanitize_errors, validate_name
from .task_files import cleanup as cleanup

_DEFAULTS = MailConfig()
_FORMAT = "不支持该附件格式，请检查文件名、类型和邮件编码。"


@sanitize_errors
def read_files(message: EmailMessage, cfg: MailConfig = _DEFAULTS) -> list[tuple[str, bytes]]:
    """Read explicit attachments and embedded images, including images without a filename."""
    files, seen, total = [], set(), 0
    for part in message.walk():
        mime = part.get_content_type()
        name = part.get_filename()
        if part.get_content_maintype() == "message":
            raise AttachmentError(_FORMAT)
        if not name and not part.is_attachment() and (
            part.is_multipart() or mime in ("text/plain", "text/html")
        ):
            continue
        if not name:
            suffix = next((ext for ext, kind in TYPES.items() if kind == mime), None)
            if not suffix:
                raise AttachmentError(_FORMAT)
            name = f"attachment-{len(files) + 1}{suffix}"
        expected = validate_name(name, seen, cfg)
        transfer = part.get("Content-Transfer-Encoding", "7bit").strip().lower()
        if transfer not in {"7bit", "8bit", "binary", "base64", "quoted-printable"}:
            raise AttachmentError(_FORMAT)
        if mime not in (expected, "application/octet-stream") and not (
            mime == "text/plain" and expected in {"text/markdown", "text/csv", "application/json"}
        ):
            raise AttachmentError(_FORMAT)
        content = part.get_payload(decode=True)
        if not isinstance(content, bytes) or part.defects:
            raise AttachmentError(_FORMAT)
        total += len(content)
        if total > cfg.attachment_limit:
            raise AttachmentError(f"附件总大小超过 {cfg.attachment_mb} MiB。")
        files.append((name, content))
    return files


def prepare(root: Path, task_id: str, files: list[tuple[str, bytes]], cfg: MailConfig = _DEFAULTS) -> None:
    task_files.prepare(root, task_id, files, cfg)


def collect(root: Path, task_id: str, cfg: MailConfig = _DEFAULTS) -> list[tuple[str, bytes]]:
    return task_files.collect(root, task_id, cfg)
