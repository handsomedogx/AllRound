"""Bounded iLink media transfers. Only the iLink API, never the CDN, receives credentials.

Wire format: https://github.com/Tencent/openclaw-weixin/blob/main/docs/protocol.md#cdn-media-flow
"""

import asyncio
import base64
import hashlib
import io
import re
import secrets
from urllib.parse import quote

import httpx
from cryptography.hazmat.primitives import padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from .wechat_client import WeChatError

_CDN = "https://novac2c.cdn.weixin.qq.com/c2c"
_CDN_URL = re.compile(
    r"https://(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)*cdn\.weixin\.qq\.com(?::443)?/[!-~]*",
    re.ASCII | re.IGNORECASE,
)
_INVALID = "微信附件信息不完整或格式不正确。"
_CORRUPT = "微信附件校验失败，请重新发送。"
_TOO_LARGE = "微信附件超过剩余大小上限。"
_FAILED = "微信附件传输失败，请稍后重试。"


class _PrivateURL(httpx.URL):
    """HTTPX logs str(url). Signed CDN URLs may contain secrets in either path or query."""

    def __str__(self):
        return f"https://{self.host}/..."

    __repr__ = __str__


def _url(full, param, filekey: str = "") -> str:
    if full in (None, ""):
        if not isinstance(param, str) or not re.fullmatch(r"[!-~]{1,16384}", param):
            raise WeChatError(_INVALID)
        method = "upload" if filekey else "download"
        full = f"{_CDN}/{method}?encrypted_query_param={quote(param, safe='')}"
        if filekey:
            full += "&filekey=" + filekey
    if (not isinstance(full, str) or len(full) > 65535 or "\\" in full or "#" in full
            or not _CDN_URL.fullmatch(full)):
        raise WeChatError("微信附件地址不受信任，已停止传输。")
    return full


def _key(value) -> bytes:
    # image_item.aeskey is hex. CDNMedia.aes_key encodes either raw bytes or ASCII hex.
    if isinstance(value, str) and len(value) <= 48:
        if re.fullmatch(r"[0-9a-fA-F]{32}", value):
            return bytes.fromhex(value)
        try:
            raw = base64.b64decode(value + "=" * (-len(value) % 4), altchars=b"-_", validate=True)
            if len(raw) == 16:
                return raw
            if re.fullmatch(rb"[0-9a-fA-F]{32}", raw):
                return bytes.fromhex(raw.decode("ascii"))
        except ValueError:
            pass
    raise WeChatError(_INVALID)


def _padded(size: int) -> int:
    return (size // 16 + 1) * 16


def _size(value) -> int | None:
    if value in (None, ""):
        return None
    if type(value) is int and value >= 0:
        return value
    if isinstance(value, str) and re.fullmatch(r"[0-9]{1,20}", value):
        return int(value)
    raise WeChatError(_INVALID)


def _md5(content: bytes) -> str:
    # iLink wire checksum, not an authentication mechanism.
    return hashlib.md5(content, usedforsecurity=False).hexdigest()


def _encrypt(key: bytes, content: bytes) -> bytes:
    # iLink requires AES-128-ECB and a full padding block for block-aligned inputs.
    cipher = Cipher(algorithms.AES128(key), modes.ECB()).encryptor()
    pad = padding.PKCS7(128).padder()
    output = io.BytesIO()
    for offset in range(0, len(content), 1024 * 1024):
        output.write(cipher.update(pad.update(content[offset:offset + 1024 * 1024])))
    output.write(cipher.update(pad.finalize()) + cipher.finalize())
    return output.getvalue()


async def _receive(response: httpx.Response, key: bytes | None, limit: int) -> bytes:
    cap = _padded(limit) if key else limit
    length = _size(response.headers.get("content-length"))
    if length is not None and length > cap:
        raise WeChatError(_TOO_LARGE)
    # Avoid transparent decompression of unbounded server data.
    if response.headers.get("content-encoding", "identity").lower() != "identity":
        raise WeChatError(_INVALID)
    if key:
        cipher = Cipher(algorithms.AES128(key), modes.ECB()).decryptor()
        unpad = padding.PKCS7(128).unpadder()
    output = io.BytesIO()
    received = 0
    async for chunk in response.aiter_bytes():
        received += len(chunk)
        if received > cap:
            raise WeChatError(_TOO_LARGE)
        output.write(unpad.update(cipher.update(chunk)) if key else chunk)
    if length is not None and received != length:
        raise WeChatError(_CORRUPT)
    if key:
        try:
            output.write(unpad.update(cipher.finalize()) + unpad.finalize())
        except ValueError:
            raise WeChatError(_CORRUPT) from None
    if output.tell() > limit:
        raise WeChatError(_TOO_LARGE)
    return output.getvalue()


async def _transfer(
    client: httpx.AsyncClient, url: str, *, content: bytes | None = None,
    key: bytes | None = None, limit: int = 0,
) -> bytes | str:
    """Download plaintext or upload ciphertext and return the opaque download parameter."""
    headers = {"Accept-Encoding": "identity"}
    if content is not None:
        headers["Content-Type"] = "application/octet-stream"
    try:
        async with asyncio.timeout(90):
            for attempt in range(3):
                if attempt:
                    await asyncio.sleep(0.15 * attempt)
                request = httpx.Request(
                    "GET" if content is None else "POST", url, headers=headers, content=content,
                    extensions={"timeout": httpx.Timeout(20, connect=8).as_dict()},
                )
                request.url = _PrivateURL(request.url)
                try:
                    response = await client.send(request, auth=None, follow_redirects=False, stream=True)
                    try:
                        if response.status_code == 200:
                            if content is None:
                                return await _receive(response, key, limit)
                            param = response.headers.get("x-encrypted-param", "")
                            if re.fullmatch(r"[!-~]{1,16384}", param):
                                return param
                        elif response.status_code < 500:
                            raise WeChatError(_FAILED)
                    finally:
                        await response.aclose()
                except (httpx.NetworkError, httpx.RemoteProtocolError):
                    continue
    except WeChatError:
        raise
    except (TimeoutError, httpx.TimeoutException):
        raise WeChatError("微信附件传输超时，请稍后重试。") from None
    except Exception:  # noqa: BLE001 - URLs, response data and credentials must never leave the transport.
        pass
    raise WeChatError(_FAILED)


async def download(client: httpx.AsyncClient, item: dict, limit: int) -> bytes:
    if type(limit) is not int or limit <= 0:
        raise WeChatError(_TOO_LARGE)
    kind = item.get("type") if isinstance(item, dict) else None
    if type(kind) is not int or kind not in (2, 4):
        raise WeChatError(_INVALID)
    info = item.get("image_item" if kind == 2 else "file_item")
    if not isinstance(info, dict) or not isinstance(info.get("media"), dict):
        raise WeChatError(_INVALID)
    media = info["media"]
    key_data = info.get("aeskey") or media.get("aes_key")
    key = None if kind == 2 and key_data in (None, "") else _key(key_data)
    size = _size(info.get("len"))
    if size is not None and size > limit:
        raise WeChatError(_TOO_LARGE)
    mid_size = _size(info.get("mid_size")) if kind == 2 else None
    if mid_size and mid_size > (_padded(limit) if key else limit):
        raise WeChatError(_TOO_LARGE)
    url = _url(media.get("full_url"), media.get("encrypt_query_param"))
    data = await _transfer(client, url, key=key, limit=limit)
    if size is not None and len(data) != size:
        raise WeChatError(_CORRUPT)
    if mid_size and mid_size != (_padded(len(data)) if key else len(data)):
        raise WeChatError(_CORRUPT)
    md5 = info.get("md5")
    if md5 not in (None, "") and (
        not isinstance(md5, str) or not re.fullmatch(r"[a-fA-F0-9]{32}", md5)
        or md5.lower() != await asyncio.to_thread(_md5, data)
    ):
        raise WeChatError(_CORRUPT)
    return data


def prepare_upload(to: str, name: str, content: bytes) -> dict:
    if not isinstance(name, str) or not name.strip() or not isinstance(content, bytes):
        raise WeChatError(_INVALID)
    image = name.lower().endswith((".jpg", ".jpeg", ".png", ".gif"))
    return {
        "filekey": secrets.token_hex(16), "media_type": 1 if image else 3, "to_user_id": to,
        "rawsize": len(content), "rawfilemd5": _md5(content), "filesize": _padded(len(content)),
        "no_need_thumb": True, "aeskey": secrets.token_hex(16),
    }


async def upload(
    client: httpx.AsyncClient, params: dict, target: dict, name: str, content: bytes,
) -> dict:
    url = _url(target.get("upload_full_url"), target.get("upload_param"), params["filekey"])
    ciphertext = await asyncio.to_thread(_encrypt, bytes.fromhex(params["aeskey"]), content)
    param = await _transfer(client, url, content=ciphertext)
    media = {
        "encrypt_query_param": param,
        "aes_key": base64.b64encode(params["aeskey"].encode("ascii")).decode("ascii"),
        "encrypt_type": 1,
    }
    if params["media_type"] == 1:
        return {"type": 2, "image_item": {"media": media, "mid_size": len(ciphertext)}}
    return {"type": 4, "file_item": {"media": media, "file_name": name, "len": str(len(content))}}
