"""Read bounded INBOX headers, then fetch allowed messages on demand without marking read."""

import imaplib
import re
import ssl
from contextlib import contextmanager
from dataclasses import dataclass

from . import __version__

_HEADER_LIMIT = 32 * 1024
_BATCH_LIMIT = 20
_TIMEOUT = 12
_UID = re.compile(rb"\bUID\s+(\d+)\b", re.I)


class MailError(RuntimeError):
    """A sanitized message suitable for the local console."""


@dataclass(frozen=True)
class Batch:
    validity: int
    high: int
    messages: list[tuple[int, bytes]]


def _number(client, name: str) -> int:
    _, values = client.response(name)
    value = values[-1]
    if not value or not value.isdigit() or not 1 <= int(value) <= 0xFFFFFFFF:
        raise MailError("邮箱未返回有效的收件箱编号，请稍后重试。")
    return int(value)


def _headers(client, start: int, high: int) -> list[tuple[int, bytes]]:
    # Explicit upper bound keeps mail arriving during FETCH for the next poll.
    status, rows = client.uid("SEARCH", None, "UID", f"{start}:{high}")
    if status != "OK" or not rows or any(not isinstance(row, bytes) for row in rows):
        raise MailError("查询新邮件失败，请稍后重试。")
    found = {int(uid) for row in rows for uid in row.split()}
    uids = sorted(uid for uid in found if start <= uid <= high)[:_BATCH_LIMIT]
    if not uids:
        return []

    headers = _fetch(client, uids, "HEADER", _HEADER_LIMIT)
    if len(headers) != len(uids):
        # An expunge between SEARCH and FETCH is resolved by a fresh SEARCH.
        raise MailError("收件箱内容已变化，请稍后重试。")
    # Never parse truncated headers. Keep the UID so oversized mail can be skipped.
    return [(uid, headers[uid] or b"") for uid in uids]


def _fetch(client, uids: list[int], section: str, limit: int) -> dict[int, bytes | None]:
    # Request one extra byte to distinguish a complete literal from a truncated one.
    status, parts = client.uid(
        "FETCH", ",".join(map(str, uids)), f"(UID BODY.PEEK[{section}]<0.{limit + 1}>)"
    )
    if status != "OK":
        raise MailError("读取邮件失败，请稍后重试。")
    fetched = {}
    for index, part in enumerate(parts):
        if not isinstance(part, tuple):
            continue
        prefix, data = part
        # Servers can put the UID either before or after the literal.
        trailer = parts[index + 1] if index + 1 < len(parts) else b""
        match = _UID.search(prefix)
        if not match and isinstance(trailer, bytes):
            match = _UID.search(trailer)
        if not match or not isinstance(data, bytes):
            raise MailError("邮箱返回的邮件格式无效。")
        uid = int(match[1])
        if uid not in uids or uid in fetched:
            raise MailError("邮箱返回的邮件编号异常，请稍后重试。")
        fetched[uid] = data if len(data) <= limit else None
    return fetched


@contextmanager
def _inbox(config):
    error = "无法连接邮箱，请检查网络和 IMAP 服务器设置。"
    try:
        with imaplib.IMAP4_SSL(
            config.host, config.port, ssl_context=ssl.create_default_context(), timeout=_TIMEOUT
        ) as client:
            error = "邮箱登录失败，请检查邮箱地址、授权码及 IMAP 开关。"
            if client.login(config.address, config.password)[0] != "OK":
                raise MailError(error)
            error = "读取收件箱失败，请检查 IMAP 设置或稍后重试。"
            # NetEase requires client identification before EXAMINE on some accounts.
            if config.host.lower().rstrip(".") in {"imap.163.com", "imap.126.com", "imap.yeah.net"}:
                if client.xatom("ID", f'("name" "AllRound" "version" "{__version__}")')[0] != "OK":
                    raise MailError("邮箱未接受客户端标识，请检查 IMAP 设置。")
            if client.select("INBOX", readonly=True)[0] != "OK":
                raise MailError(error)
            yield client
            return
    except MailError:
        raise
    except ssl.SSLCertVerificationError:
        error = "邮箱服务器证书验证失败，请检查服务器地址和系统时间。"
    except TimeoutError:
        error = "连接邮箱超时，请稍后重试。"
    except Exception:  # noqa: BLE001 - server errors can contain credentials or message data.
        pass
    raise MailError(error)


def poll(config, cursor: tuple[int, int] | None) -> Batch:
    """Snapshot UIDNEXT, baselining instead of replaying on a new UID namespace."""
    with _inbox(config) as client:
        validity = _number(client, "UIDVALIDITY")
        high = _number(client, "UIDNEXT") - 1
        if cursor is None or cursor[0] != validity or cursor[1] == high:
            return Batch(validity, high, [])
        if not 0 <= cursor[1] < high:
            raise MailError("收件箱编号异常，请稍后重试。")
        return Batch(validity, high, _headers(client, cursor[1] + 1, high))


def fetch_message(config, validity: int, uid: int) -> bytes | None:
    """Read a previously matched UID. Deleted or oversized mail has no usable body."""
    if type(uid) is not int or not 1 <= uid <= 0xFFFFFFFF:
        raise MailError("待接收的邮件编号无效。")
    with _inbox(config) as client:
        if _number(client, "UIDVALIDITY") != validity:
            raise MailError("收件箱编号已变化，请重新检查新邮件。")
        return _fetch(client, [uid], "", config.message_limit).get(uid)
