"""Tencent iLink self-bind, messaging and live status. The caller owns the HTTP client.

Wire reference: https://github.com/Tencent/openclaw-weixin/blob/main/docs/protocol.md
"""

import asyncio
import base64
import json
import re
import secrets
import time

import httpx

from . import __version__

BASE_URL = "https://ilinkai.weixin.qq.com"
_VERSION = (3, 0, 0)
_BASE_INFO = {
    "channel_version": ".".join(map(str, _VERSION)) + f"/allround-{__version__}",
    "bot_agent": f"AllRound/{__version__}",
}
_HEADERS = {
    "iLink-App-Id": "bot",
    "iLink-App-ClientVersion": str(int.from_bytes(bytes(_VERSION), "big")),
}
_ORIGIN = re.compile(
    r"https://((?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+weixin\.qq\.com)(?::443)?/?",
    re.ASCII | re.IGNORECASE,
)
_LIMIT = 4 * 1024 * 1024
_STATUS_TIMEOUT = 3
_INVALID = "微信返回的数据格式不正确，请稍后重试。"


class WeChatError(RuntimeError):
    """Only local, sanitized descriptions may be shown to the operator."""


class SessionExpired(WeChatError):
    """The stored iLink session needs a new bind."""


def _origin(value: str, *, allow_host=False) -> str:
    if isinstance(value, str) and len(value) <= 270:
        if allow_host and "://" not in value:
            value = "https://" + value
        match = _ORIGIN.fullmatch(value)
        if match and len(match[1]) <= 253:
            return "https://" + match[1].lower()
    raise WeChatError("微信服务地址不受信任，已停止连接。")


class _PollURL(httpx.URL):
    """Hide the QR value and PIN in HTTPX logs. The transport uses raw_path."""

    def __str__(self):
        return f"https://{self.host}{self.path}"

    __repr__ = __str__


def _check(data) -> dict:
    if not isinstance(data, dict):
        raise WeChatError(_INVALID)
    codes = (data.get("ret", 0), data.get("errcode", 0))
    if any(code in (-14, "-14") for code in codes):
        raise SessionExpired("微信登录已失效，请重新扫码连接。")
    if any(code not in (0, "0") or isinstance(code, bool) for code in codes):
        raise WeChatError("微信未接受请求，请检查登录状态或稍后重试。")
    return data


class WeChatClient:
    def __init__(self, client: httpx.AsyncClient):
        # Supply a dedicated AsyncClient(trust_env=False) with standard TLS verification.
        self._client = client

    async def _request(
        self, base_url, path, *, payload=None, params=None, token=None, timeout=15, on_timeout=None,
    ) -> dict:
        url = _origin(base_url) + "/ilink/bot/" + path
        headers = _HEADERS.copy()
        if payload is not None:
            uin = str(secrets.randbits(32)).encode("ascii")
            headers["AuthorizationType"] = "ilink_bot_token"
            headers["X-WECHAT-UIN"] = base64.b64encode(uin).decode("ascii")
        if path in {
            "getupdates", "sendmessage", "getconfig", "sendtyping", "msg/notifystart",
            "msg/notifystop", "getuploadurl",
        }:
            if not isinstance(token, str) or not re.fullmatch(r"[!-~]{1,8192}", token):
                raise WeChatError("微信登录凭据无效，请重新扫码。")
            headers["Authorization"] = "Bearer " + token
            payload = {**payload, "base_info": _BASE_INFO}
        error = "微信连接失败，请检查网络后重试。"
        try:
            # Build a fresh request so client defaults cannot add unrelated cookies,
            # query parameters, or a second Authorization header to the QR flow.
            request = httpx.Request(
                "GET" if payload is None else "POST", url, headers=headers, params=params, json=payload,
                extensions={"timeout": httpx.Timeout(timeout, connect=min(timeout, 10)).as_dict()},
            )
            if payload is None:
                request.url = _PollURL(request.url)
            async with asyncio.timeout(timeout):
                response = await self._client.send(request, stream=True, auth=None, follow_redirects=False)
                try:
                    if not response.is_success:
                        raise WeChatError("微信服务暂时不可用，请稍后重试。")
                    raw = bytearray()
                    async for chunk in response.aiter_bytes():
                        if len(raw) + len(chunk) > _LIMIT:
                            raise WeChatError("微信返回的数据过大，已停止读取。")
                        raw.extend(chunk)
                finally:
                    await response.aclose()
            error = _INVALID
            # sendtyping needs only HTTP success. sendmessage (including progress)
            # must return JSON, as unsupported item types may give an empty 200.
            if path == "sendtyping" and not raw.strip():
                return {}
            return _check(json.loads(raw))
        except WeChatError:
            raise
        except (httpx.ReadTimeout, TimeoutError):
            if on_timeout is not None:
                return on_timeout
            error = "微信请求超时，请稍后重试。"
        except Exception:  # noqa: BLE001 - never expose request URLs, credentials or response bodies.
            pass
        raise WeChatError(error)

    async def qr(self) -> dict:
        data = await self._request(
            BASE_URL, "get_bot_qrcode", params={"bot_type": "3"}, payload={"local_token_list": []}
        )
        keys = ("qrcode", "qrcode_img_content")
        if not all(isinstance(data.get(key), str) and data[key].strip() for key in keys):
            raise WeChatError(_INVALID)
        return {key: data[key] for key in keys}

    async def poll(self, qrcode: str, base_url: str, pin: str = "") -> dict:
        if not isinstance(qrcode, str) or not qrcode.strip():
            raise WeChatError("微信二维码无效，请重新获取。")
        params = {"qrcode": qrcode}
        if pin:
            if not isinstance(pin, str) or not re.fullmatch(r"[0-9]{1,32}", pin):
                raise WeChatError("请填写微信显示的数字验证码。")
            params["verify_code"] = pin
        data = await self._request(
            base_url, "get_qrcode_status", params=params, timeout=35, on_timeout={"status": "wait"}
        )
        status = data.get("status")
        if not isinstance(status, str) or not status:
            raise WeChatError(_INVALID)
        if status == "scaned_but_redirect":
            data["redirect_host"] = _origin(data.get("redirect_host"), allow_host=True)
        elif status == "confirmed":
            data["baseurl"] = _origin(data.get("baseurl") or BASE_URL, allow_host=True)
        return data

    async def updates(self, base_url: str, token: str, cursor: str, timeout: float = 40) -> dict:
        data = await self._request(
            base_url, "getupdates", token=token, payload={"get_updates_buf": cursor}, timeout=timeout,
            on_timeout={"ret": 0, "msgs": [], "get_updates_buf": cursor},
        )
        messages = data.setdefault("msgs", [])
        if not isinstance(messages, list) or not all(isinstance(item, dict) for item in messages):
            raise WeChatError(_INVALID)
        if not isinstance(data.get("get_updates_buf", ""), str):
            raise WeChatError(_INVALID)
        data["get_updates_buf"] = data.get("get_updates_buf") or cursor
        return data

    async def lifecycle(self, base_url: str, token: str, online: bool) -> None:
        path = "msg/notifystart" if online else "msg/notifystop"
        await self._request(base_url, path, token=token, payload={}, timeout=_STATUS_TIMEOUT)

    async def ticket(self, base_url: str, token: str, to: str, context: str) -> str:
        payload = {"ilink_user_id": to}
        if context:
            payload["context_token"] = context
        data = await self._request(
            base_url, "getconfig", token=token, payload=payload, timeout=_STATUS_TIMEOUT,
        )
        ticket = data.get("typing_ticket")
        return ticket.strip() if isinstance(ticket, str) else ""

    async def typing(self, base_url: str, token: str, to: str, ticket: str, active: bool) -> None:
        await self._request(
            base_url, "sendtyping", token=token, timeout=_STATUS_TIMEOUT,
            payload={"ilink_user_id": to, "typing_ticket": ticket, "status": 1 if active else 2},
        )

    async def _send_item(
        self, base_url: str, token: str, to: str, context: str, item: dict,
        client_id: str, run_id: str, *, timeout: float,
    ) -> None:
        msg = {
            "from_user_id": "", "to_user_id": to, "client_id": client_id,
            "message_type": 2, "message_state": 2, "item_list": [item],
        }
        if context:
            msg["context_token"] = context
        if run_id:
            msg["run_id"] = run_id
        await self._request(base_url, "sendmessage", token=token, payload={"msg": msg}, timeout=timeout)

    async def progress(
        self, base_url: str, token: str, to: str, context: str, run_id: str, call_id: str,
        name: str, status: str | None = None,
    ) -> None:
        completed = status is not None
        tool = {"tool_name": name.strip() or "tool"}
        if call_id.strip():
            tool["tool_call_id"] = call_id.strip()
        if completed:
            tool["status"] = status if status in ("completed", "failed", "blocked") else "unknown"
        item = {
            "type": 12 if completed else 11,
            "create_time_ms": time.time_ns() // 1_000_000,
            "is_completed": completed,
            ("tool_call_result_item" if completed else "tool_call_start_item"): tool,
        }
        await self._send_item(
            base_url, token, to, context, item, "allround-" + secrets.token_hex(16), run_id,
            timeout=_STATUS_TIMEOUT,
        )

    async def send(
        self, base_url: str, token: str, to: str, context: str, text: str, client_id: str, run_id: str = "",
    ) -> None:
        item = {"type": 1, "text_item": {"text": text}}
        await self._send_item(base_url, token, to, context, item, client_id, run_id, timeout=15)

    async def download(self, item: dict, limit: int) -> bytes:
        from .wechat_media import download

        return await download(self._client, item, limit)

    async def send_file(
        self, base_url: str, token: str, to: str, context: str, name: str, content: bytes, run_id: str,
    ) -> None:
        from .wechat_media import prepare_upload, upload

        params = await asyncio.to_thread(prepare_upload, to, name, content)
        target = await self._request(base_url, "getuploadurl", token=token, payload=params)
        item = await upload(self._client, params, target, name, content)
        # CDN retries use the same ciphertext. Never retry the user-visible message here.
        await self._send_item(
            base_url, token, to, context, item, "allround-" + secrets.token_hex(16), run_id, timeout=15,
        )
