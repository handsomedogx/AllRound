"""Exercise the iLink protocol entirely on HTTPX MockTransport."""

import asyncio
import base64
import json
import logging
import time

import httpx
import pytest

from allround.wechat_client import BASE_URL, SessionExpired, WeChatClient, WeChatError


def request_json(request):
    assert request.method == "POST" and request.headers["Content-Type"] == "application/json"
    assert request.headers["AuthorizationType"] == "ilink_bot_token"
    raw = base64.b64decode(request.headers["X-WECHAT-UIN"], validate=True)
    assert raw.isdigit() and 0 <= int(raw) <= 0xFFFFFFFF
    return json.loads(request.content)


def test_qr_and_pin_redirect_without_forwarding_credentials(caplog):
    caplog.set_level(logging.INFO, logger="httpx")
    calls = []
    results = [
        {"qrcode": "private-qr+&=", "qrcode_img_content": "scan-this"},
        {"status": "confirmed_but_need_verifycode"},
        {"status": "scaned"},
        {"status": "scaned_but_redirect", "redirect_host": "HK.weixin.qq.com"},
        {"status": "confirmed", "bot_token": "token", "ilink_bot_id": "bot", "ilink_user_id": "u",
         "baseurl": "https://HK.weixin.qq.com/"},
        {"status": "confirmed"},
    ]

    def handle(request):
        calls.append(request)
        return httpx.Response(200, json=results[len(calls) - 1])

    async def run():
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(handle), trust_env=False,
            headers={"Authorization": "Bearer must-not-leak"}, cookies={"test": "unsafe"},
            params={"wrong": "unsafe"}, auth=("someone", "unsafe"),
        ) as client:
            wx = WeChatClient(client)
            qr = await wx.qr()
            assert qr == results[0]
            code = qr["qrcode"]
            assert await wx.poll(code, BASE_URL) == results[1]
            assert await wx.poll(code, BASE_URL, "008600") == results[2]
            redirect = await wx.poll(code, BASE_URL)
            assert redirect["redirect_host"] == "https://hk.weixin.qq.com"
            confirmed = await wx.poll(code, redirect["redirect_host"])
            assert confirmed["baseurl"] == "https://hk.weixin.qq.com"
            assert confirmed["bot_token"] == "token"
            assert (await wx.poll(code, BASE_URL))["baseurl"] == BASE_URL

    asyncio.run(run())
    assert str(calls[0].url) == BASE_URL + "/ilink/bot/get_bot_qrcode?bot_type=3"
    assert request_json(calls[0]) == {"local_token_list": []}
    for request in calls:
        assert request.headers["iLink-App-Id"] == "bot"
        assert int(request.headers["iLink-App-ClientVersion"]) == 3 << 16
        assert "Authorization" not in request.headers and "Cookie" not in request.headers
    for index, request in enumerate(calls[1:], 1):
        assert request.url.path == "/ilink/bot/get_qrcode_status"
        assert request.method == "GET" and not request.content
        assert "X-WECHAT-UIN" not in request.headers and "AuthorizationType" not in request.headers
        assert request.extensions["timeout"]["read"] == 35
        expected = {"qrcode": results[0]["qrcode"]}
        if index == 2:
            expected["verify_code"] = "008600"
        assert dict(request.url.params) == expected
        assert b"qrcode=private-qr%2B%26%3D" in request.url.raw_path
    assert calls[4].url.host == "hk.weixin.qq.com"
    assert "private-qr" not in caplog.text and "008600" not in caplog.text


def test_message_cursor_version_context_and_lossless_ids():
    calls = []
    result = {
        "ret": 0, "get_updates_buf": "next", "longpolling_timeout_ms": 35000,
        "msgs": [{"message_id": 18446744073709551615, "from_user_id": "alice"}],
    }

    def handle(request):
        calls.append(request)
        return httpx.Response(200, json=result if len(calls) == 1 else {"ret": 0})

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handle), trust_env=False) as client:
            wx = WeChatClient(client)
            assert await wx.updates(BASE_URL, "token", "cursor", timeout=42) == result
            assert await wx.send(BASE_URL, "token", "alice", "context", "完成", "id-1") is None
            await wx.send(BASE_URL, "token", "alice", "", "消息", "id-2")
            assert (await wx.updates(BASE_URL, "token", "next"))["get_updates_buf"] == "next"

    asyncio.run(run())
    for request in calls:
        assert request.headers["Authorization"] == "Bearer token"
        meta = request_json(request)["base_info"]
        assert meta["channel_version"].startswith("3.0.0/allround-")
        assert meta["bot_agent"].startswith("AllRound/")
    assert calls[0].url.path == "/ilink/bot/getupdates"
    assert calls[0].extensions["timeout"]["read"] == 42
    assert request_json(calls[0])["get_updates_buf"] == "cursor"
    assert calls[1].url.path == "/ilink/bot/sendmessage"
    assert calls[1].extensions["timeout"]["read"] == 15
    assert request_json(calls[1])["msg"] == {
        "from_user_id": "", "to_user_id": "alice", "client_id": "id-1", "context_token": "context",
        "message_type": 2, "message_state": 2, "item_list": [{"type": 1, "text_item": {"text": "完成"}}],
    }
    assert "context_token" not in request_json(calls[2])["msg"]


def test_lifecycle_notifies_start_and_stop_with_credentials_and_only_base_info():
    calls = []

    def handle(request):
        calls.append(request)
        return httpx.Response(200, json={"ret": 0 if len(calls) <= 2 else -14})

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handle), trust_env=False) as client:
            wx = WeChatClient(client)
            for online in (True, False):
                await wx.lifecycle(BASE_URL, "token", online)
            with pytest.raises(SessionExpired):
                await wx.lifecycle(BASE_URL, "token", True)

    asyncio.run(run())
    assert [request.url.path for request in calls] == [
        "/ilink/bot/msg/notifystart", "/ilink/bot/msg/notifystop", "/ilink/bot/msg/notifystart",
    ]
    for request in calls:
        data = request_json(request)
        assert data.keys() == {"base_info"}
        assert data["base_info"]["bot_agent"].startswith("AllRound/")
        assert request.headers["Authorization"] == "Bearer token"
        assert request.extensions["timeout"]["read"] == 3


def test_typing_ticket_and_start_stop_use_short_authenticated_requests():
    calls = []
    responses = [
        httpx.Response(200, json={"ret": 0, "typing_ticket": "abc+/123="}),
        httpx.Response(200, json={"ret": 0}), httpx.Response(200),
        httpx.Response(200, json={}), httpx.Response(200, json={"typing_ticket": " "}),
        httpx.Response(200, json={"typing_ticket": 123}),
    ]

    def handle(request):
        calls.append(request)
        return responses.pop(0)

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handle), trust_env=False) as client:
            wx = WeChatClient(client)
            ticket = await wx.ticket(BASE_URL, "token", "alice", "ctx")
            assert ticket == "abc+/123="
            await wx.typing(BASE_URL, "token", "alice", ticket, True)
            await wx.typing(BASE_URL, "token", "alice", ticket, False)
            for _ in range(3):
                assert await wx.ticket(BASE_URL, "token", "alice", "") == ""

    asyncio.run(run())
    for index, request in enumerate(calls):
        data = request_json(request)
        assert request.headers["Authorization"] == "Bearer token"
        assert request.extensions["timeout"]["read"] == 3
        assert data.pop("base_info")["bot_agent"].startswith("AllRound/")
        if index in (1, 2):
            assert request.url.path == "/ilink/bot/sendtyping"
            assert data == {"ilink_user_id": "alice", "typing_ticket": "abc+/123=", "status": index}
        else:
            assert request.url.path == "/ilink/bot/getconfig"
            expected = {"ilink_user_id": "alice"}
            if index == 0:
                expected["context_token"] = "ctx"
            assert data == expected


@pytest.mark.parametrize("status, expected", [
    ("completed", "completed"), ("failed", "failed"), ("blocked", "blocked"), ("cancelled", "unknown"),
])
def test_progress_and_reply_share_run_and_call_but_have_unique_client_ids(status, expected):
    calls = []

    def handle(request):
        calls.append(request)
        return httpx.Response(200, json={"ret": 0})

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handle), trust_env=False) as client:
            wx = WeChatClient(client)
            args = (BASE_URL, "token", "alice", "ctx", "run", " call ", " 查找文件 ")
            await wx.progress(*args)
            await wx.progress(*args, status=status)
            await wx.send(BASE_URL, "token", "alice", "ctx", "任务结果", "reply-id", run_id="run")

    before = time.time_ns() // 1_000_000
    asyncio.run(run())
    after = time.time_ns() // 1_000_000
    client_ids = []
    for index, request in enumerate(calls):
        assert request.url.path == "/ilink/bot/sendmessage"
        assert request.headers["Authorization"] == "Bearer token"
        assert request.extensions["timeout"]["read"] == (15 if index == 2 else 3)
        data = request_json(request)
        assert data["base_info"]["bot_agent"].startswith("AllRound/")
        msg = data["msg"]
        client_ids.append(msg.pop("client_id"))
        item, = msg.pop("item_list")
        assert msg == {
            "message_type": 2, "message_state": 2, "context_token": "ctx",
            "from_user_id": "", "to_user_id": "alice", "run_id": "run",
        }
        if index == 2:
            assert item == {"type": 1, "text_item": {"text": "任务结果"}}
            continue
        assert before <= item.pop("create_time_ms") <= after
        assert item.pop("is_completed") is bool(index)
        tool = {"tool_name": "查找文件", "tool_call_id": "call"}
        if index == 0:
            assert item == {"type": 11, "tool_call_start_item": tool}
        else:
            assert item == {"type": 12, "tool_call_result_item": {**tool, "status": expected}}
    assert all(client_ids) and len(set(client_ids)) == 3 and client_ids[-1] == "reply-id"


def test_status_errors_are_sanitized_and_unsupported_empty_progress_is_detected():
    responses = [
        httpx.Response(200, json={"errcode": -14, "errmsg": "secret"}),
        httpx.Response(200, json={"ret": 1, "errmsg": "secret"}),
        httpx.Response(200),
    ]

    def handle(_request):
        return responses.pop(0)

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handle), trust_env=False) as client:
            wx = WeChatClient(client)
            with pytest.raises(SessionExpired) as expired:
                await wx.ticket(BASE_URL, "secret", "alice", "ctx")
            with pytest.raises(WeChatError) as rejected:
                await wx.typing(BASE_URL, "secret", "alice", "ticket", True)
            with pytest.raises(WeChatError, match="数据格式"):
                await wx.progress(BASE_URL, "secret", "alice", "ctx", "run", "call", "step")
            assert "secret" not in str(expired.value) + str(rejected.value)

    asyncio.run(run())


@pytest.mark.parametrize("bad", [
    "http://ilinkai.weixin.qq.com", "https://weixin.qq.com.evil.test", "https://badweixin.qq.com",
    "ilinkai.weixin.qq.com@evil.test", "https://evil.test@hk.weixin.qq.com", "https://host.qq.com",
    "https://hk.weixin.qq.com:8080", "https://hk.weixin.qq.com/api", "https://hk.weixin.qq.com?query",
    "https://hk.weixin.qq.com\\@evil.test", "https://hk.weixin.qq.com#tag", "https://127.0.0.1",
    "https://hk.weixin.qq.com\n", "https://%68k.weixin.qq.com", "//hk.weixin.qq.com",
])
def test_only_bounded_https_origins_for_login_and_authenticated_calls(bad):
    responses = [
        {"status": "scaned_but_redirect", "redirect_host": bad},
        {"status": "confirmed", "baseurl": bad},
    ]

    def handle(request):
        assert request.url.host == "ilinkai.weixin.qq.com" and "Authorization" not in request.headers
        return httpx.Response(200, json=responses.pop(0))

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handle), trust_env=False) as client:
            wx = WeChatClient(client)
            for _ in range(2):
                with pytest.raises(WeChatError, match="不受信任"):
                    await wx.poll("qr", BASE_URL)
            with pytest.raises(WeChatError, match="不受信任"):
                await wx.updates(bad, "token", "")
            with pytest.raises(WeChatError, match="不受信任"):
                await wx.send(bad, "token", "alice", "context", "hello", "cid")
            with pytest.raises(WeChatError, match="不受信任"):
                await wx.ticket(bad, "token", "alice", "ctx")
            with pytest.raises(WeChatError, match="不受信任"):
                await wx.typing(bad, "token", "alice", "ticket", True)
            with pytest.raises(WeChatError, match="不受信任"):
                await wx.progress(bad, "token", "alice", "ctx", "run", "call", "name")
            with pytest.raises(WeChatError, match="不受信任"):
                await wx.lifecycle(bad, "token", True)

    asyncio.run(run())
    assert not responses


def test_redirects_are_not_followed_even_with_redirecting_client():
    calls = []

    def handle(request):
        calls.append(request)
        return httpx.Response(307, headers={"location": "https://elsewhere.example.test/unsafe"})

    async def run():
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(handle), follow_redirects=True, trust_env=False,
        ) as client:
            with pytest.raises(WeChatError):
                await WeChatClient(client).send(BASE_URL, "secret", "to", "ctx", "hello", "id")

    asyncio.run(run())
    assert len(calls) == 1


def test_business_errors_and_invalid_responses_are_sanitized():
    responses = [
        httpx.Response(200, json={"ret": -1, "errcode": -14, "errmsg": "secret"}),
        httpx.Response(200, json={"ret": "-14", "errmsg": "secret"}),
        httpx.Response(200, json={"ret": 1, "errmsg": "secret"}),
        httpx.Response(200, json={"ret": 0, "errcode": 3, "errmsg": "secret"}),
        httpx.Response(200, json={"msgs": "secret"}), httpx.Response(200, text="secret"),
        httpx.Response(403, text="secret"), httpx.Response(200, json=[]),
        httpx.Response(200, json={"get_updates_buf": 1}),
        httpx.Response(200, content=b"x" * (4 * 1024 * 1024 + 1)),
    ]

    def handle(_request):
        if responses:
            return responses.pop(0)
        raise httpx.ConnectError("secret")

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handle), trust_env=False) as client:
            wx = WeChatClient(client)
            for index in range(len(responses) + 1):
                with pytest.raises(WeChatError) as exc:
                    await wx.updates(BASE_URL, "secret", "private")
                assert isinstance(exc.value, SessionExpired) is (index < 2)
                assert "secret" not in str(exc.value) and exc.value.__context__ is None

    asyncio.run(run())


def test_long_poll_timeouts_keep_cursor_and_cancellation_propagates():
    def handle(request):
        if request.url.params.get("qrcode") == "stop":
            raise asyncio.CancelledError
        raise httpx.ReadTimeout("private")

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handle), trust_env=False) as client:
            wx = WeChatClient(client)
            assert await wx.poll("qr", BASE_URL) == {"status": "wait"}
            assert await wx.updates(BASE_URL, "token", "cursor") == {
                "ret": 0, "msgs": [], "get_updates_buf": "cursor",
            }
            with pytest.raises(WeChatError, match="超时"):
                await wx.qr()
            with pytest.raises(WeChatError, match="超时"):
                await wx.send(BASE_URL, "token", "to", "ctx", "hello", "id")
            with pytest.raises(WeChatError, match="超时"):
                await wx.ticket(BASE_URL, "token", "to", "ctx")
            with pytest.raises(WeChatError, match="超时"):
                await wx.typing(BASE_URL, "token", "to", "ticket", False)
            with pytest.raises(WeChatError, match="超时"):
                await wx.progress(BASE_URL, "token", "to", "ctx", "run", "call", "name")
            with pytest.raises(WeChatError, match="超时"):
                await wx.lifecycle(BASE_URL, "token", False)
            with pytest.raises(WeChatError, match="数字"):
                await wx.poll("qr", BASE_URL, "not-a-pin")
            with pytest.raises(WeChatError, match="凭据"):
                await wx.updates(BASE_URL, "secret\r\nX-Test: invalid", "")
            with pytest.raises(asyncio.CancelledError):
                await wx.poll("stop", BASE_URL)

    asyncio.run(run())
