"""Private operation receipts across the real queue, API and a mock model transport."""

import asyncio
import json
import os
import sqlite3
import time
from contextlib import closing
from functools import partial
from unittest.mock import Mock

import httpx
import pytest
from starlette.testclient import TestClient

from allround import engine, tasks
from allround.api import create_app
from allround.config import BASE_URL, Settings
from allround.model_calls import ObservedHTTP
from allround.operation import DetailReporter, exchange

_WINDOWS = pytest.mark.skipif(os.name != "nt", reason="Windows DPAPI")
_TOKEN = "private-fixture-key"


@pytest.fixture(autouse=True)
def isolated(monkeypatch):
    def deny(*args, **kwargs):
        pytest.fail("real provider, screen capture or OS input attempted")

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", deny)
    monkeypatch.setattr(engine.WindowsExecutor, "execute", deny)
    monkeypatch.setattr(engine, "capture_windows_screen", deny)
    monkeypatch.setattr(engine, "GlobalEscMonitor", deny)
    monkeypatch.setattr(engine.WindowsEngine, "screen_size", lambda _: {"width": 800, "height": 600})


def _client(root, *, live=False, **options):
    config = Settings(data_root=root, live=live, **options)
    return TestClient(
        create_app(config), base_url=BASE_URL,
        headers={"X-AllRound": "1", "X-AllRound-Mode": config.mode},
    )


def _run(client, text):
    response = client.post("/api/tasks", json={"text": text})
    assert response.status_code == 202, response.text
    path = "/api/tasks/" + response.json()["id"]
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        task = client.get(path).json()
        if task["status"] not in {"running", "queued"}:
            assert task["status"] == "completed", task["error"]
            return path, task
        time.sleep(0.01)
    pytest.fail("synthetic task timed out")


@_WINDOWS
def test_simulated_click_is_private_scoped_and_deleted_with_history(tmp_path, monkeypatch):
    with _client(tmp_path) as client:
        store = client.app.state.worker.store
        reader = Mock(wraps=store.detail)
        monkeypatch.setattr(store, "detail", reader)
        path, task = _run(client, "测试任务链路")
        other, _ = _run(client, "查看屏幕尺寸")
        thread = "/api/conversations/" + task["conversation_id"]
        for url in ("/api/status", "/api/tasks", path, "/api/conversations", thread):
            response = client.get(url)
            assert response.is_success and "click 48 32" not in response.text
            assert "发送内容" not in response.text and "返回内容" not in response.text
        events = task["events"]
        action = next(e for e in events if e["kind"] == "action")
        success = next(e for e in events if e["kind"] == "success" and "已模拟点击" in e["message"])
        assert action["has_detail"] is success["has_detail"] is True
        assert all("detail" not in e for e in events)
        suffix = f"/events/{success['id']}/detail"
        detail = path + suffix
        for headers, status in (
            ({"X-AllRound": ""}, 403), ({"X-AllRound-Mode": ""}, 409),
            ({"X-AllRound-Mode": "live"}, 409), ({"Origin": "https://untrusted.test"}, 403),
            ({"Sec-Fetch-Site": "cross-site"}, 403), ({"Host": "other.test"}, 403),
        ):
            response = client.get(detail, headers=headers)
            assert response.status_code == status and "click 48 32" not in response.text
        reader.assert_not_called()
        assert client.get(other + suffix).status_code == 404
        for event_id in ("0", "bad", "-5", "9" * 19, "1" * 100):
            assert client.get(f"{path}/events/{event_id}/detail").status_code == 404
        plain = next(e for e in events if not e.get("has_detail"))
        assert client.get(f"{path}/events/{plain['id']}/detail").status_code == 404
        assert client.get(f"{path}/events/{success['id']}/reasoning").status_code == 404
        pending = client.get(f"{path}/events/{action['id']}/detail").json()["detail"]
        assert pending.startswith("发送内容\n") and "返回内容" not in pending
        response = client.get(detail)
        assert response.headers["cache-control"] == "no-store"
        reader.assert_called_with(task["id"], success["id"])
        stored = response.json()["detail"]
        sent, result = stored.removeprefix("发送内容\n").split("\n\n返回内容\n")
        assert json.loads(sent) == json.loads(pending.removeprefix("发送内容\n"))
        assert json.loads(sent)["verb"] == "click" and json.loads(sent)["args"] == {"x": 48, "y": 32}
        receipt = json.loads(result)
        assert receipt["ok"] is receipt["simulated"] is True and receipt["elapsed_ms"] >= 0

    database = tmp_path / "local" / "tasks.sqlite3"
    with closing(sqlite3.connect(database)) as db:
        blob, = db.execute("SELECT detail FROM task_events WHERE id=?", (success["id"],)).fetchone()
        assert isinstance(blob, bytes) and b"click 48 32" not in blob
    with _client(tmp_path, live=True) as client:
        assert client.get(detail).status_code == 404
    with _client(tmp_path) as client:
        assert client.get(detail).json() == {"detail": stored}
        with monkeypatch.context() as patch:
            patch.setattr(tasks, "crypt", Mock(side_effect=OSError("private-decrypt-error")))
            failure = client.get(detail)
            assert failure.status_code == 500 and "private-decrypt-error" not in failure.text
        assert client.post(thread + "/delete", json={"confirm": True}).is_success
        assert client.get(detail).status_code == 404
    with closing(sqlite3.connect(database)) as db:
        assert not db.execute("SELECT 1 FROM task_events WHERE task_id=?", (task["id"],)).fetchone()


def test_legacy_events_keep_summaries_without_inventing_detail(tmp_path):
    database = tmp_path / "old.sqlite3"
    with closing(tasks.TaskStore(database)) as store:
        task_id = store.enqueue("原有任务")["id"]
        store.claim()
        assert store.add_event(task_id, "action", "旧操作")
        assert store.add_event(task_id, "model", "旧摘要", reasoning="旧思考")
        store.finish(task_id, "completed")
    with closing(sqlite3.connect(database)) as db:
        db.execute("ALTER TABLE task_events DROP COLUMN detail")
    with closing(tasks.TaskStore(database)) as store:
        action, model = store.events(task_id)
        assert action["message"] == "旧操作" and "has_detail" not in action
        assert store.detail(task_id, model["id"]) is None
        assert store.reasoning(task_id, model["id"]) == "旧思考"
        assert store.delete_conversation(task_id)
        assert not store.events(task_id)


def test_protection_failure_retains_only_public_summary(tmp_path, monkeypatch, caplog):
    monkeypatch.setattr(tasks, "crypt", Mock(side_effect=OSError("private-error")))
    with closing(tasks.TaskStore(tmp_path / "tasks.sqlite3")) as store:
        task_id = store.enqueue("模拟")["id"]
        store.claim()
        assert store.add_event(task_id, "action", "公开摘要", detail="private-value")
        event, = store.events(task_id)
        assert event["message"] == "公开摘要" and "has_detail" not in event
        assert store.detail(task_id, event["id"]) is None
        assert "private-error" not in caplog.text and "private-value" not in caplog.text


def _sse(**delta):
    return "data: " + json.dumps({"choices": [{"delta": delta}]}) + "\n\n"


@_WINDOWS
@pytest.mark.parametrize("capture", [True, False])
def test_synthetic_vision_model_sse_separates_text_thinking_and_image(tmp_path, monkeypatch, capture):
    calls = []

    def respond(request):
        if request.method != "POST":
            return httpx.Response(404)
        calls.append(request)
        packets = _sse(thinking="PRIVATE_TRACE " + _TOKEN[:7])
        packets += _sse(thinking=_TOKEN[7:] + " end.", content='say "Red"\n')
        packets += _sse(content='done "RESPONSE_MARKER"\n') + "data: [DONE]\n\n"
        return httpx.Response(200, text=packets, headers={"Content-Type": "text/event-stream"})

    factory = partial(httpx.AsyncClient, transport=httpx.MockTransport(respond))
    monkeypatch.setattr(httpx, "AsyncClient", factory)
    with _client(
        tmp_path, live=True, base_url="https://example.invalid/v1", model="test-vision",
        token=_TOKEN, record_reasoning=capture,
    ) as client:
        path, task = _run(client, engine.VISION_CHECK)
        assert any(b"data:image/" in request.content for request in calls)
        assert any(request.headers.get("Authorization") == "Bearer " + _TOKEN for request in calls)
        model = next(e for e in task["events"] if e["kind"] == "model")
        assert model["has_detail"] and model["has_reasoning"] is capture
        prefix = f"{path}/events/{model['id']}"
        detail = client.get(prefix + "/detail").json()["detail"]
        sent, output = detail.split("\n\n返回内容\n")
        assert "test-vision" in sent and "[图片或附件已省略]" in sent
        assert "data:image/" not in detail and "PRIVATE_TRACE" not in detail and _TOKEN not in detail
        assert 'say "Red"\ndone "RESPONSE_MARKER"' in output
        thinking = client.get(prefix + "/reasoning")
        if capture:
            assert "PRIVATE_TRACE" in thinking.text and "RESPONSE_MARKER" not in thinking.text
            assert _TOKEN not in thinking.text
        else:
            assert thinking.status_code == 404
        for url in (path, "/api/status", "/api/conversations/" + task["conversation_id"]):
            public = client.get(url).text
            assert all(value not in public for value in ("PRIVATE_TRACE", "RESPONSE_MARKER", _TOKEN))


def test_reflection_details_omit_headers_images_secrets_and_prior_reasoning():
    records = []
    body = {
        "model": "mock",
        "response_format": {"type": "json_object"},
        "messages": [
            {"role": "assistant", "content": "前一步", "reasoning_content": "PRIOR_THINKING"},
            {"role": "user", "content": [
                {"type": "text", "text": f"本轮问题 {_TOKEN} password=PASSWORD_VALUE"},
                {"type": "image_url", "image_url": {"url": "data:image/png;base64,IMAGE_DATA"}},
            ]},
        ],
    }

    def respond(request):
        assert request.headers["Authorization"] == "Bearer private-header"
        assert json.loads(request.content)["stream"]
        data = _sse(reasoning_content="TRACE_ONLY", content='{"result":')
        data += _sse(content='"ok"}') + "data: [DONE]\n\n"
        return httpx.Response(200, text=data, headers={"Content-Type": "text/event-stream"})

    async def run():
        record = DetailReporter(lambda *args, detail: records.append((*args, detail)))
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond), trust_env=False) as client:
            api = ObservedHTTP(client, record, _TOKEN, True, lambda *_: None)
            response = await api.post(
                "https://example.invalid/fixture", json=body,
                headers={"Authorization": "Bearer private-header"},
            )
            assert response.json()["choices"][0]["message"]["content"] == '{"result":"ok"}'

    asyncio.run(run())
    (summary, thinking, detail), = records
    assert "结果复核" in summary and thinking == "TRACE_ONLY"
    assert "前一步" in detail and "本轮问题" in detail and '{"result":"ok"}' in detail
    for secret in ("private-header", "IMAGE_DATA", _TOKEN, "PASSWORD_VALUE", "PRIOR_THINKING", thinking):
        assert secret not in detail and secret not in summary


def test_exchange_masks_secrets_and_bounds_oversized_text():
    sent = {"password": "fixture-password", "text": "prefix " + _TOKEN, "field": "本轮参数"}
    result = "Bearer fixture-auth \n密码：fixture-pass\ndata:image/png;base64,PRIVATE_IMAGE"
    detail = exchange(sent, result, token=_TOKEN)
    for secret in ("fixture-password", "fixture-auth", "fixture-pass", _TOKEN, "PRIVATE_IMAGE"):
        assert secret not in detail
    assert "本轮参数" in detail and "已隐藏" in detail and "附件已省略" in detail
    assert "返回内容" not in exchange("请求")
    assert "无返回值" in exchange("请求", None)
    clipped = exchange("开头" + "字" * 90000 + "结尾")
    assert "开头" in clipped and "结尾" in clipped and len(clipped) < 33000


def test_structured_credentials_are_fully_replaced_before_json_serialization():
    sent = {
        "headers": {"Authorization": "Basic PRIVATE_BASIC==", "X-Api-Key": "PRIVATE_KEY"},
        "args": [
            {"password": "PRIVATE  word  and spaces", "value": "保留参数"},
            {"access_token": {"nested": "PRIVATE_NESTED"}},
            {"密码": ["PRIVATE_LIST", "second"], "label": "操作"},
            {"text": 'type "password=\\"PRIVATE_PASS one two\\"" 再继续'},
        ],
        "counts": {"max_tokens": 1984, "token_count": 48},
    }
    original = json.dumps(sent)
    detail = exchange(sent, {"ok": True, "result": "可读回执"})
    assert original == json.dumps(sent)
    assert "PRIVATE" not in detail and "word" not in detail.replace("password", "")
    request, response = detail.removeprefix("发送内容\n").split("\n\n返回内容\n")
    clean = json.loads(request)
    assert clean["headers"] == {"Authorization": "[密钥已隐藏]", "X-Api-Key": "[密钥已隐藏]"}
    assert clean["args"][0] == {"password": "[密钥已隐藏]", "value": "保留参数"}
    assert clean["args"][1]["access_token"] == clean["args"][2]["密码"] == "[密钥已隐藏]"
    assert clean["args"][3]["text"] == 'type "password=\\"[密钥已隐藏]\\"" 再继续'
    assert clean["counts"] == sent["counts"]
    assert json.loads(response) == {"ok": True, "result": "可读回执"}


@pytest.mark.parametrize("fragment", [
    'password="PRIVATE full value"',
    "api_key='PRIVATE with spaces'",
    r'password="escaped \" quote PRIVATE with spaces"',
    r'password=\"escaped \\\" quote PRIVATE with spaces\"',
    r'{\"Authorization\":\"Basic PRIVATE_BASIC==\", \"ok\":true}',
    "Authorization: Basic PRIVATE_BASIC==",
    "aUtHoRiZaTiOn: BEARER PRIVATE_BEARER",
    "密码：'PRIVATE 中文口令'",
    '口令 = "PRIVATE 含有, 逗号; 和空格"',
    "https://example.test/?token=PRIVATE&ok=1",
])
def test_inline_credentials_keep_adjacent_content(fragment):
    detail = exchange("开始 " + fragment + " 结束")
    assert "PRIVATE" not in detail and "已隐藏" in detail
    assert "开始" in detail and detail.endswith("结束")


def test_secret_scanning_handles_long_unclosed_values_and_repeated_media_prefixes():
    text = "data:" * 25000 + ' password="PRIVATE' + r' \"' * 25000 + "PRIVATE_TAIL"
    result = exchange(text, "完整回执")
    assert "PRIVATE" not in result and "已隐藏" in result and result.endswith("完整回执")
    assert len(result) < 33000
