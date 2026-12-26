"""Exercise iLink media and CDN requests entirely on HTTPX MockTransport."""

import asyncio
import base64
import hashlib
import json
import logging

import httpx
import pytest
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from allround.wechat_client import BASE_URL, SessionExpired, WeChatClient, WeChatError

CDN = "https://novac2c.cdn.weixin.qq.com/c2c"
KEY = bytes.fromhex("fafaababf0f0fffffffffffffffffcfd")
PARAM = "private+/=&"


def encrypted(plain, key=KEY):
    pad = 16 - len(plain) % 16
    cipher = Cipher(algorithms.AES128(key), modes.ECB()).encryptor()
    return cipher.update(plain + bytes([pad]) * pad) + cipher.finalize()


def image(**media):
    return {"type": 2, "image_item": {"media": {"encrypt_query_param": PARAM, **media}}}


def file_item(**info):
    media = {"encrypt_query_param": PARAM, "aes_key": base64.b64encode(KEY).decode()}
    return {"type": 4, "file_item": {"media": media, **info}}


def mock_client(handler):
    # Neither the client's default credentials nor its redirect policy may reach the CDN.
    return httpx.AsyncClient(
        transport=httpx.MockTransport(handler), trust_env=False, follow_redirects=True,
        headers={"Authorization": "Bearer unexpected"}, cookies={"unexpected": "cookie"},
        params={"unexpected": "query"}, auth=("user", "password"),
    )


@pytest.mark.parametrize("name, content, as_image, full_url", [
    ("预览.PNG", b"\x89PNG\r\n\x1a\n" + b"A" * 8, True, False),
    ("photo.jpg", b"\xff\xd8\xff" + b"X" * 17, True, True),
    ("photo.JPEG", b"\xff\xd8\xff" + b"X" * 32, True, False),
    ("动画.gif", b"GIF89a", True, True),
    ("日志.txt", "中文结果".encode(), False, True),
    ("file.jpg.zip", bytes(range(256)) * 4097, False, False),
])
def test_file_or_preview_upload_download_roundtrip(name, content, as_image, full_url, caplog):
    calls = []
    caplog.set_level(logging.INFO, logger="httpx")
    full = CDN + "/private-upload?signature=%2B%3D"

    def handle(request):
        calls.append(request)
        if len(calls) == 1:
            body = {"ret": 0, "upload_param": PARAM}
            if full_url:
                body["upload_full_url"] = full
            return httpx.Response(200, json=body)
        if len(calls) == 2:
            return httpx.Response(200, headers={"X-Encrypted-Param": "private-download+/="})
        if len(calls) == 3:
            return httpx.Response(200, json={"ret": 0})
        return httpx.Response(200, content=calls[1].content)

    async def run():
        async with mock_client(handle) as client:
            wx = WeChatClient(client)
            await wx.send_file(BASE_URL, "token", "alice", "ctx", name, content, "run")
            item, = json.loads(calls[2].content)["msg"]["item_list"]
            assert await wx.download(item, len(content)) == content

    asyncio.run(run())
    prepare, put, send, get = calls
    for request in prepare, send:
        assert request.method == "POST"
        assert request.headers["Authorization"] == "Bearer token"
        assert request.headers["AuthorizationType"] == "ilink_bot_token"
        assert json.loads(request.content)["base_info"]["bot_agent"].startswith("AllRound/")
    assert prepare.url.path == "/ilink/bot/getuploadurl"
    params = json.loads(prepare.content)
    assert params["to_user_id"] == "alice" and params["media_type"] == (1 if as_image else 3)
    assert params["no_need_thumb"] is True
    assert params["rawfilemd5"] == hashlib.md5(content, usedforsecurity=False).hexdigest()
    assert params["rawsize"] == len(content)
    assert len(bytes.fromhex(params["filekey"])) == 16
    key = bytes.fromhex(params["aeskey"])
    assert len(key) == 16 and params["filekey"] != params["aeskey"]
    assert put.content == encrypted(content, key) and params["filesize"] == len(put.content)
    assert put.method == "POST" and put.headers["content-type"] == "application/octet-stream"
    if full_url:
        assert put.url.raw_path == httpx.URL(full).raw_path
    else:
        assert put.url.path == "/c2c/upload"
        assert dict(put.url.params) == {"encrypted_query_param": PARAM, "filekey": params["filekey"]}
    assert send.url.path == "/ilink/bot/sendmessage"
    msg = json.loads(send.content)["msg"]
    assert msg["context_token"] == "ctx" and msg["to_user_id"] == "alice"
    assert msg["run_id"] == "run" and msg["client_id"]
    assert msg["message_type"] == msg["message_state"] == 2
    item, = msg["item_list"]
    media = {
        "encrypt_query_param": "private-download+/=", "encrypt_type": 1,
        "aes_key": base64.b64encode(params["aeskey"].encode()).decode(),
    }
    if as_image:
        assert item == {"type": 2, "image_item": {"media": media, "mid_size": len(put.content)}}
    else:
        assert item == {"type": 4, "file_item": {"media": media, "file_name": name, "len": str(len(content))}}
    assert get.method == "GET"
    assert get.url.raw_path == b"/c2c/download?encrypted_query_param=private-download%2B%2F%3D"
    for request in put, get:
        assert request.url.host == "novac2c.cdn.weixin.qq.com"
        assert request.headers["accept-encoding"] == "identity"
        assert not {"authorization", "authorizationtype", "cookie", "x-wechat-uin"} & set(request.headers)
        assert "private" not in repr(request.url)
    assert "private" not in caplog.text and params["aeskey"] not in caplog.text


@pytest.mark.parametrize("item", [
    image(aes_key=base64.b64encode(KEY).decode()),
    image(aes_key=base64.b64encode(KEY.hex().encode()).decode()),
    image(aes_key=base64.urlsafe_b64encode(KEY).decode().rstrip("=")),
    {"type": 2, "image_item": {"media": {"encrypt_query_param": PARAM, "aes_key": "ignore"},
                               "aeskey": KEY.hex().upper()}},
    file_item(len="16", md5=hashlib.md5(b"a" * 16, usedforsecurity=False).hexdigest().upper()),
])
def test_incoming_key_encodings_and_image_key_precedence(item):
    async def run():
        async with mock_client(lambda req: httpx.Response(200, content=encrypted(b"a" * 16))) as client:
            assert await WeChatClient(client).download(item, 16) == b"a" * 16

    asyncio.run(run())


def test_plain_image_prefers_full_url_without_exposing_it(caplog):
    calls = []
    caplog.set_level(logging.INFO, logger="httpx")
    data = b"\x89PNG\r\n\x1a\n" + b"x" * 33

    def handle(request):
        calls.append(request)
        return httpx.Response(200, content=data)

    async def run():
        async with mock_client(handle) as client:
            item = image(full_url="https://other.cdn.weixin.qq.com/private-path?sig=private-query")
            assert await WeChatClient(client).download(item, len(data)) == data

    asyncio.run(run())
    request, = calls
    assert request.url.host == "other.cdn.weixin.qq.com"
    assert request.url.raw_path == b"/private-path?sig=private-query"
    assert "private" not in caplog.text


@pytest.mark.parametrize("url", [
    "http://novac2c.cdn.weixin.qq.com/c2c/download", "https://cdn.weixin.qq.com.evil.test/",
    "https://evilcdn.weixin.qq.com/", "https://ilinkai.weixin.qq.com/ilink/bot/other",
    "https://127.0.0.1/", "https://user@cdn.weixin.qq.com/", "https://cdn.weixin.qq.com@evil.test/",
    "https://cdn.weixin.qq.com:9000/", "https://cdn.weixin.qq.com\\@evil.test/", "//cdn.weixin.qq.com/",
    "https://cdn.weixin.qq.com/path#fragment", "https://cdn.weixin.qq.com/path\n",
])
def test_reject_untrusted_urls_without_falling_back_or_sending_content(url):
    calls = []

    def handle(request):
        calls.append(request)
        return httpx.Response(200, json={"upload_full_url": url, "upload_param": PARAM})

    async def run():
        async with mock_client(handle) as client:
            wx = WeChatClient(client)
            with pytest.raises(WeChatError, match="不受信任"):
                await wx.download(image(full_url=url), 256)
            with pytest.raises(WeChatError, match="不受信任"):
                await wx.send_file(BASE_URL, "token", "alice", "", "result.txt", b"private", "run")

    asyncio.run(run())
    request, = calls
    assert request.url.path == "/ilink/bot/getuploadurl"


def test_stream_limit_without_content_length_closes_early_and_checks_decrypted_size():
    class Stream(httpx.AsyncByteStream):
        count = 0
        closed = False

        async def __aiter__(self):
            for _ in range(10):
                self.count += 1
                yield b"x" * 4

        async def aclose(self):
            self.closed = True

    stream = Stream()
    declared = Stream()
    replies = [
        httpx.Response(200, stream=stream),
        httpx.Response(200, headers={"Content-Length": "9000"}, stream=declared),
        httpx.Response(200, content=encrypted(b"123456")),
        httpx.Response(200, content=encrypted(b"x" * 16)),
    ]

    async def run():
        async with mock_client(lambda req: replies.pop(0)) as client:
            for item in image(), image(), file_item(), file_item():
                with pytest.raises(WeChatError, match="超过"):
                    await WeChatClient(client).download(item, 5)

    asyncio.run(run())
    assert stream.count == 2 and stream.closed
    assert declared.count == 0 and declared.closed
    assert not replies


def test_invalid_metadata_and_corrupt_content_do_not_trigger_retries():
    data = encrypted(b"hello")
    replies = [
        httpx.Response(200, content=data), httpx.Response(200, content=data),
        httpx.Response(200, content=data[:-1]), httpx.Response(200, content=b"Z" * 16),
        httpx.Response(200, content=b"abc", headers={"Content-Length": "4"}),
    ]

    async def run():
        async with mock_client(lambda req: replies.pop(0)) as client:
            wx = WeChatClient(client)
            for item in (
                {}, {"type": 3}, {"type": 2, "image_item": []}, file_item(media={}),
                file_item(media={"encrypt_query_param": PARAM}), file_item(len="21"),
                image(aes_key="private-invalid"), image(encrypt_query_param=""), file_item(len="-1"),
            ):
                with pytest.raises(WeChatError) as exc:
                    await wx.download(item, 20)
                assert "private" not in str(exc.value)
            assert len(replies) == 5
            for item in file_item(len="4"), file_item(md5="0" * 32), file_item(), file_item(), image():
                with pytest.raises(WeChatError, match="校验"):
                    await wx.download(item, 20)

    asyncio.run(run())
    assert not replies


def test_upload_retries_only_cdn_then_attempts_send_once_even_if_session_expires():
    calls = []
    replies = [
        httpx.Response(200, json={"upload_param": PARAM}), httpx.Response(503, text="private"),
        httpx.Response(200), httpx.Response(200, headers={"x-encrypted-param": PARAM}),
        httpx.Response(200, json={"ret": -14, "errmsg": "private"}),
    ]

    def handle(request):
        calls.append(request)
        return replies.pop(0)

    async def run():
        async with mock_client(handle) as client:
            with pytest.raises(SessionExpired) as exc:
                await WeChatClient(client).send_file(BASE_URL, "token", "alice", "", "f.txt", b"hi", "run")
            assert "private" not in str(exc.value)

    asyncio.run(run())
    assert [req.url.path for req in calls] == [
        "/ilink/bot/getuploadurl", "/c2c/upload", "/c2c/upload", "/c2c/upload", "/ilink/bot/sendmessage",
    ]
    assert calls[1].content == calls[2].content == calls[3].content


@pytest.mark.parametrize("status", [307, 403])
def test_cdn_rejects_redirects_and_client_errors_without_retry(status):
    calls = []

    def handle(request):
        calls.append(request)
        if request.url.path == "/ilink/bot/getuploadurl":
            return httpx.Response(200, json={"upload_param": PARAM})
        return httpx.Response(status, headers={"Location": "https://evil.test/private"}, text="private")

    async def run():
        async with mock_client(handle) as client:
            wx = WeChatClient(client)
            with pytest.raises(WeChatError) as exc:
                await wx.download(image(), 64)
            assert "private" not in str(exc.value)
            with pytest.raises(WeChatError) as exc:
                await wx.send_file(BASE_URL, "token", "alice", "", "f.txt", b"hi", "run")
            assert "private" not in str(exc.value)

    asyncio.run(run())
    assert [req.url.path for req in calls] == [
        "/c2c/download", "/ilink/bot/getuploadurl", "/c2c/upload",
    ]


def test_cdn_timeout_redacted_and_cancellation_propagates():
    errors = [httpx.ReadTimeout("private"), asyncio.CancelledError()]

    def handle(_request):
        raise errors.pop(0)

    async def run():
        async with mock_client(handle) as client:
            wx = WeChatClient(client)
            with pytest.raises(WeChatError, match="超时") as exc:
                await wx.download(image(), 64)
            assert "private" not in str(exc.value)
            with pytest.raises(asyncio.CancelledError):
                await wx.download(image(), 64)

    asyncio.run(run())
