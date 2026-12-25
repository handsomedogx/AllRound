"""Synthetic response fixtures for the task-local model log."""

import asyncio
import functools
import json
from contextlib import closing
from unittest.mock import Mock

import httpx
import pytest
from skydive_agent.config import LLMConfig
from skydive_agent.llm.client import UnifiedDualModeLLM
from skydive_agent.types import ActionResult

from allround import engine
from allround.config import Settings
from allround.model_calls import ObservedHTTP
from allround.tasks import TaskStore
from allround.worker import Worker


def _sse(delta):
    return "data: " + json.dumps({"choices": [{"delta": delta}]}) + "\n\n"


def test_model_records_end_to_end(tmp_path, monkeypatch):
    sent = []
    verbs = []
    secret = "test-credential"
    first_marker = "fixture-A"
    second_marker = "fixture-B"

    def respond(request):
        if request.method != "POST":
            return httpx.Response(404)
        payload = json.loads(request.content)
        sent.append(payload)
        assert request.headers["authorization"] == "Bearer " + secret
        assert "chat_template_kwargs" not in payload
        if not payload.get("response_format"):
            text = _sse({"reasoning_content": first_marker + " test-cr"})
            text += _sse({"reasoning_content": "edential https://example.org/path"})
            text += _sse({"content": 'click 20 20\nsay "ok"\ndone "done"\n'})
            usage = {
                "prompt_tokens": 20,
                "completion_tokens": 10,
                "completion_tokens_details": {"reasoning_tokens": 3},
            }
            text += "data: " + json.dumps({"usage": usage, "choices": []}) + "\n\ndata: [DONE]\n\n"
            return httpx.Response(200, text=text)
        decision = {"task_completed": True, "should_continue": False, "next_action_plan": ""}
        msg = {"content": json.dumps(decision), "reasoning": second_marker}
        return httpx.Response(
            200, json={"choices": [{"message": msg}], "usage": {"reasoning_tokens": 1}}
        )

    async def fake_action(self, cmd, frame):
        verbs.append(cmd.verb)
        return ActionResult(command=cmd)

    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        functools.partial(httpx.AsyncClient, transport=httpx.MockTransport(respond)),
    )
    monkeypatch.setattr(engine, "capture_windows_screen", engine._synthetic_frame)
    monkeypatch.setattr(engine, "GlobalEscMonitor", Mock())
    monkeypatch.setattr(
        engine.WindowsEngine, "screen_size", staticmethod(lambda: {"width": 448, "height": 256})
    )
    monkeypatch.setattr(engine.WindowsExecutor, "execute", fake_action)

    async def check(store):
        service = engine.WindowsEngine(
            live=True,
            data_dir=tmp_path / "runs",
            model="test",
            base_url="https://example.org/v1",
            token=secret,
        )
        worker = Worker(store, service, timeout_s=8)
        worker.start()
        try:
            task = worker.submit("测试记录")
            async with asyncio.timeout(10):
                while store.get(task["id"])["status"] in {"queued", "running"}:
                    await asyncio.sleep(0.01)
            return task["id"]
        finally:
            await worker.close()

    path = tmp_path / "db.sqlite3"
    with closing(TaskStore(path)) as store:
        task_id = asyncio.run(check(store))
    with closing(TaskStore(path)) as after:
        history = after.conversation(task_id)
        assert history[0]["status"] == "completed" and history[0]["result"] == "ok"
        assert len(sent) == 2 and verbs == ["click", "say", "done"]
        assert first_marker not in str(sent) and second_marker not in str(sent)
        calls = [event for event in history[0]["events"] if event["kind"] == "model"]
        assert len(calls) == 2 and all(event["has_reasoning"] for event in calls)
        assert "动作生成" in calls[0]["message"] and "思考 3" in calls[0]["message"]
        assert "结果复核" in calls[1]["message"] and "思考 1" in calls[1]["message"]
        first = after.reasoning(task_id, calls[0]["id"])
        assert first_marker in first and secret not in first and "https://" not in first
        assert after.reasoning(task_id, calls[1]["id"]) == second_marker
        for value in (history, after.events(task_id), engine._history_summary(history, secret)):
            assert first_marker not in str(value) and second_marker not in str(value)


@pytest.mark.parametrize("capture", [True, False])
def test_sse_observer_does_not_buffer_or_change_actions(capture):
    records = []
    marker = "test-field"
    released = asyncio.Event()

    class Chunks(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield (_sse({"thinking": marker}) + _sse({"content": "hello"})).encode()
            await released.wait()
            yield b'data: {"usage":{"reasoning_tokens":0}}\n\ndata: [DONE]\n\n'

    async def check():
        transport = httpx.MockTransport(lambda req: httpx.Response(200, stream=Chunks()))
        async with httpx.AsyncClient(transport=transport) as client:
            api = ObservedHTTP(client, lambda msg, detail: records.append((msg, detail)), "", capture)
            async with api.stream("POST", "https://example.org") as response:
                async for line in response.aiter_lines():
                    if "hello" in line:
                        assert records == []
                        released.set()

    asyncio.run(asyncio.wait_for(check(), timeout=3))
    assert len(records) == 1 and "思考 0" in records[0][0]
    assert records[0][1] == (marker if capture else None)


def test_missing_field_never_promotes_content_to_reasoning():
    async def check():
        records = []
        payload = {"choices": [{"message": {"content": "public-answer"}}]}
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(lambda _: httpx.Response(200, json=payload))
        ) as client:
            api = ObservedHTTP(client, lambda msg, detail: records.append((msg, detail)), "", True)
            await api.post("https://example.org", json={"response_format": {"type": "json_object"}})
            await api.post("https://example.org", json={"max_tokens": 1})
        return records

    records = asyncio.run(check())
    assert len(records) == 1 and records[0][1] is None
    assert "未返回思考文本" in records[0][0] and "public-answer" not in str(records)


_REFLECTION = {
    "model": "fixture",
    "stream": False,
    "response_format": {"type": "json_object"},
    "temperature": 0.2,
    "max_tokens": 512,
}
_STREAM = {**_REFLECTION, "stream": True, "stream_options": {"include_usage": True}}


def test_action_previews_mask_split_secrets_before_any_action():
    chunks = [
        "fixture-A ",
        "PRIVATE_",
        "CONFIG_KEY ",
        "BEA",
        "rer  ",
        " PRIVATE_BEARER",
        "_END ",
        "hTt",
        "Ps://PRIVATE_HOST",
        "/embedded ",
        "da",
        "ta:im",
        "age/png;base64,PRIVATE_IMAGE",
        " sk-",
        "PRIVATE_SK ",
        "fixture-Z.",
    ]
    fields = ("reasoning_content", "reasoning", "thinking")
    lines = [_sse({fields[i % 3]: part}) for i, part in enumerate(chunks)]
    lines += [_sse({"content": "ordinary-output"}), "data: [DONE]\n\n"]
    previews = []
    records = []

    async def run():
        transport = httpx.MockTransport(lambda _: httpx.Response(200, text="".join(lines)))
        async with httpx.AsyncClient(transport=transport) as client:
            api = ObservedHTTP(
                client,
                lambda _, value: records.append(value),
                "PRIVATE_CONFIG_KEY",
                True,
                lambda *event: previews.append(event),
            )
            async with api.stream("POST", "https://example.org") as response:
                seen = []
                async for line in response.aiter_lines():
                    if "ordinary-output" in line:
                        assert previews[-1][2] == "delta"
                        assert previews[-1][3].endswith("fixture-Z.")
                    seen.append(line)
                assert seen == "".join(lines).splitlines()

    asyncio.run(run())
    assert previews[0] == (1, "动作生成", "start", "")
    assert len(previews) == len(chunks) + 2
    assert previews[-1] == (1, "动作生成", "done", records[0])
    for _, _, _, text in previews:
        assert all(
            part not in text.lower() for part in ("private", "ordinary", "bearer", "https", "data:")
        )
    assert "fixture-A" in records[0]


def test_preview_tail_keeps_advancing_after_storage_truncation():
    events = []
    records = []
    lines = _sse({"thinking": "x" * 35000}) + _sse({"reasoning": "end!"}) + "data: [DONE]\n"

    async def run():
        transport = httpx.MockTransport(lambda _: httpx.Response(200, text=lines))
        async with httpx.AsyncClient(transport=transport) as client:
            api = ObservedHTTP(
                client,
                lambda _, value: records.append(value),
                "",
                True,
                lambda *event: events.append(event),
            )
            async with api.stream("POST", "https://example.org") as response:
                async for _ in response.aiter_lines():
                    pass

    asyncio.run(run())
    assert all(len(e[3]) <= 4096 for e in events)
    assert events[-1][3] == "x" * 4092 + "end!"
    assert "截断" in records[0] and "end!" not in records[0]


def test_reflection_stream_precedes_answer_and_reassembles_json():
    events = []
    records = []
    first = asyncio.Event()

    def preview(*event):
        events.append(event)
        if event[2] == "delta":
            first.set()

    class Packets(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield _sse({"reasoning_content": "fixture-X."}).encode()
            await first.wait()
            yield _sse({"content": '{"task_'}).encode()
            yield _sse({"content": 'completed":true}'}).encode()
            yield b'data: {"choices":[],"usage":{"completion_tokens":8}}\n\ndata: [DONE]\n\n'

    def respond(request):
        assert json.loads(request.content) == _STREAM
        assert request.headers["X-Fixture"] == "test"
        return httpx.Response(200, stream=Packets(), headers={"Content-Type": "text/event-stream"})

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            api = ObservedHTTP(client, lambda *record: records.append(record), "", True, preview)
            response = await api.post(
                "https://example.org", json=_REFLECTION, headers={"X-Fixture": "test"}
            )
            return response.json()

    data = asyncio.run(asyncio.wait_for(run(), timeout=3))
    assert not _REFLECTION["stream"]
    assert json.loads(data["choices"][0]["message"]["content"]) == {"task_completed": True}
    assert data["usage"]["completion_tokens"] == 8
    assert [event[2] for event in events] == ["start", "delta", "done"]
    assert events[-1] == (1, "结果复核", "done", "fixture-X.")
    assert len(records) == 1 and records[0][1] == "fixture-X."


def test_length_without_content_preserves_upstream_rescue():
    calls = []
    events = []

    def respond(request):
        if request.method != "POST":
            return httpx.Response(404)
        payload = json.loads(request.content)
        assert payload["stream_options"]["include_usage"]
        assert payload["response_format"] == {"type": "json_object"}
        calls.append(payload)
        if len(calls) == 1:
            body = _sse({"reasoning_content": "fixture-limit."})
            body += 'data: {"choices":[{"delta":{},"finish_reason":"length"}]}\n\ndata: [DONE]\n\n'
            return httpx.Response(200, text=body)
        return httpx.Response(200, text=_sse({"content": "{}"}) + "data: [DONE]\n\n")

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            config = LLMConfig(base_url="https://example.org/v1", dialect="openai", api_key_cleared=True)
            api = ObservedHTTP(client, None, "", True, lambda *event: events.append(event))
            model = UnifiedDualModeLLM(config, http_client=api)
            result = await model.reflect_low_thinking([{"role": "user", "content": "fixture"}])
            assert result.content == "{}"
            await model.aclose()

    asyncio.run(run())
    assert len(calls) == 2 and "fixture-limit." in calls[1]["messages"][-1]["content"]
    assert [e[0] for e in events if e[2] == "start"] == [1, 2]
    assert events[-1] == (2, "结果复核", "done", "")


def test_preview_callback_failure_never_stalls_action_stream():
    lines = _sse({"thinking": "fixture-valid."}) + _sse({"content": "answer"}) + "data: [DONE]\n\n"
    records = []

    def broken(_number, _stage, state, _text):
        if state == "delta":
            raise RuntimeError("fixture-failure")

    async def run():
        transport = httpx.MockTransport(lambda _: httpx.Response(200, text=lines))
        async with httpx.AsyncClient(transport=transport) as client:
            api = ObservedHTTP(client, lambda _, value: records.append(value), "", True, broken)
            async with api.stream("POST", "https://example.org") as response:
                assert [line async for line in response.aiter_lines()] == lines.splitlines()

    asyncio.run(run())
    assert records == ["fixture-valid."]


@pytest.mark.parametrize("status", [200, 400, 422, 429, 500])
def test_only_explicit_reflection_stream_rejection_retries(status):
    payloads = []
    events = []
    body = {"choices": [{"message": {"content": "{}", "thinking": "fixture-Y."}}]}

    def respond(request):
        payloads.append(json.loads(request.content))
        return httpx.Response(status if len(payloads) == 1 else 200, json=body)

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            api = ObservedHTTP(client, None, "", True, lambda *event: events.append(event))
            response = await api.post("https://example.org", json=_REFLECTION)
            assert response.json() == body
            return response.status_code

    retry = status in (400, 422)
    assert asyncio.run(run()) == (200 if retry else status)
    assert payloads == [_STREAM] + ([_REFLECTION] if retry else [])
    assert [event[2] for event in events].count("delta") == int(status == 200 or retry)
    assert events[0][2] == "start" and events[-1][2] == "done"


@pytest.mark.parametrize("capture", [False, True])
def test_opt_out_or_no_preview_uses_original_reflection_request(capture):
    sink = Mock()
    records = []

    def respond(request):
        assert json.loads(request.content) == _REFLECTION
        return httpx.Response(
            200, json={"choices": [{"message": {"content": "{}", "thinking": "fixture"}}]}
        )

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            api = ObservedHTTP(
                client, lambda _, value: records.append(value), "", capture, None if capture else sink
            )
            await api.post("https://example.org", json=_REFLECTION)

    asyncio.run(run())
    sink.assert_not_called()
    assert records == ["fixture" if capture else None]


@pytest.mark.parametrize("failure", [KeyError, asyncio.CancelledError, RuntimeError])
def test_reflection_errors_and_truncated_stream_never_retry(failure):
    events = []
    requests = []

    def respond(request):
        requests.append(request.method)
        if failure is RuntimeError:
            return httpx.Response(200, text=_sse({"content": "{}"}))  # missing completion marker
        raise failure

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            api = ObservedHTTP(client, None, "", True, lambda *event: events.append(event))
            await api.post("https://example.org", json=_REFLECTION)

    with pytest.raises(failure):
        asyncio.run(run())
    assert requests == ["POST"]
    assert [event[2] for event in events] == ["start", "done"]


def test_recording_toggle_separate_from_inference(tmp_path, monkeypatch):
    for name in (
        "SKYDIVE_API_BASE_URL",
        "SKYDIVE_MODEL",
        "SKYDIVE_API_TOKEN",
        "ALLROUND_RECORD_REASONING",
    ):
        monkeypatch.delenv(name, raising=False)
    env = tmp_path / ".env"
    env.write_text(
        "SKYDIVE_API_BASE_URL=http://localhost:8000/v1\nSKYDIVE_MODEL=demo\n", encoding="utf-8"
    )
    assert Settings.load(True, tmp_path).record_reasoning
    monkeypatch.setenv("ALLROUND_RECORD_REASONING", "0")
    assert not Settings.load(True, tmp_path).record_reasoning
