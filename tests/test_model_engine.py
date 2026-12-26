"""GUI model checks use synthetic frames and in-process HTTP transports only."""

import asyncio
import json
import os
import traceback

import httpx
import pytest

from allround import engine

_URL = "https://provider.invalid/v1"
_KEY = "fake-gui-credential"


@pytest.fixture(autouse=True)
def isolate(monkeypatch):
    def deny(*args, **kwargs):
        pytest.fail("unexpected network, desktop, keyboard or mouse access")

    monkeypatch.setattr(engine, "capture_windows_screen", deny)
    monkeypatch.setattr(engine, "get_windows_primary_bounds", deny)
    monkeypatch.setattr(engine, "GlobalEscMonitor", deny)
    monkeypatch.setattr(engine.WindowsExecutor, "execute", deny)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", deny)
    for key in (
        "SKYDIVE_API_TOKEN", "SKYDIVE_LLM_API_KEY", "SKYDIVE_DS_LLM_API_KEY", "OPENAI_API_KEY",
        "SKYDIVE_FALLBACK_API_TOKEN", "SKYDIVE_API_BASE_URL", "SKYDIVE_MODEL", "OPENAI_BASE_URL",
    ):
        monkeypatch.setenv(key, "ambient-value")
    monkeypatch.setenv("NO_PROXY", "other.invalid")
    monkeypatch.setenv("no_proxy", "other.invalid")


def _provider(monkeypatch, respond):
    original = httpx.AsyncClient

    def factory(**kwargs):
        assert kwargs["trust_env"] is False
        return original(transport=httpx.MockTransport(respond), **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", factory)


def _stream(*tokens):
    def packet(token):
        return json.dumps({"choices": [{"delta": {"content": token}}]})

    data = "".join(f"data: {packet(token)}\n\n" for token in tokens)
    return httpx.Response(200, text=data + "data: [DONE]\n\n")


def _probe(token=_KEY):
    return asyncio.run(engine.test_model_connection(base_url=_URL + "/", model="vision", token=token))


@pytest.mark.parametrize("token", [_KEY, ""])
def test_one_synthetic_request_and_no_global_changes(monkeypatch, token):
    sent = []

    def respond(request):
        sent.append(request)
        return _stream("Re", "d.")

    _provider(monkeypatch, respond)
    before = os.environ.copy()
    assert "红色" in _probe(token)
    assert os.environ.copy() == before
    [request] = sent
    assert request.method == "POST" and str(request.url) == _URL + "/chat/completions"
    assert request.headers.get("authorization") == (f"Bearer {token}" if token else None)
    assert request.extensions["timeout"]["read"] <= 40
    payload = json.loads(request.content)
    assert payload["stream"] and payload["model"] == "vision"
    assert "ambient-value" not in str(payload)
    [message] = payload["messages"]
    prompt, image = message["content"]
    assert message["role"] == "user" and "红" not in prompt["text"]
    assert image["image_url"]["url"] == engine._synthetic_frame(1).data_url()


@pytest.mark.parametrize(("response", "match"), [
    (httpx.Response(401, text="private-provider-data"), "HTTP 401"),
    (httpx.Response(302, headers={"location": "https://private-provider-data.invalid/"}), "HTTP 302"),
    (httpx.Response(200, text="data: private-provider-data"), "连接失败"),
    (httpx.Response(200, text='data: {"error":"private-provider-data"}'), "未正确识别"),
    (_stream('say "Blue"'), "未正确识别"),
    (_stream("private-provider-data"), "未正确识别"),
    (httpx.ReadTimeout("private-provider-data"), "超时"),
    (httpx.ConnectError("private-provider-data"), "连接失败"),
])
def test_probe_errors_do_not_expose_provider_or_key(monkeypatch, response, match):
    def respond(request):
        if isinstance(response, Exception):
            raise response
        return response

    _provider(monkeypatch, respond)
    with pytest.raises(ValueError, match=match) as caught:
        _probe()
    detail = "".join(traceback.format_exception(caught.value))
    assert _KEY not in detail and "private-provider-data" not in detail
    assert caught.value.__context__ is None


def test_probe_timeout_covers_entire_response_and_closes_client(monkeypatch):
    cancelled = []

    async def stall(request):
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.append(True)

    timeout = asyncio.timeout

    def short_timeout(seconds):
        assert seconds == 40
        return timeout(0.15)

    _provider(monkeypatch, stall)
    monkeypatch.setattr(asyncio, "timeout", short_timeout)
    with pytest.raises(ValueError, match="超时"):
        _probe()
    assert cancelled == [True]


def test_configure_between_tasks_uses_new_values_and_clears_old_key(tmp_path, monkeypatch):
    sent = []

    def respond(request):
        if request.method != "POST":
            return httpx.Response(404)
        sent.append((str(request.url), json.loads(request.content)["model"], request.headers.get("authorization")))
        return _stream('say "red"\ndone "ok"\n')

    _provider(monkeypatch, respond)
    service = engine.WindowsEngine(live=True, data_dir=tmp_path, model="old", base_url=_URL, token=_KEY)
    assert "正确识别" in asyncio.run(service.run(engine.VISION_CHECK))
    service.configure_model(base_url="http://localhost:8000/v1/", model="new", token="", record_reasoning=False)
    assert not service.record_reasoning
    assert "正确识别" in asyncio.run(service.run(engine.VISION_CHECK))
    assert sent == [
        (_URL + "/chat/completions", "old", f"Bearer {_KEY}"),
        ("http://localhost:8000/v1/chat/completions", "new", None),
    ]
    assert not list(tmp_path.iterdir())


def test_invalid_or_busy_changes_leave_active_settings_alone(tmp_path, monkeypatch):
    service = engine.WindowsEngine(live=True, data_dir=tmp_path, model="old", base_url=_URL, token=_KEY)
    changed = dict(base_url="http://localhost/v1", model="other", token="", record_reasoning=False)
    with pytest.raises(ValueError, match="无效"):
        service.configure_model(**{**changed, "token": "invalid\nsecret"})
    monkeypatch.setattr(service, "_active", object())
    with pytest.raises(ValueError, match="空闲"):
        service.configure_model(**changed)
    cfg = engine.AppConfig().llm
    cfg.fallback_base_url = "https://other.invalid"
    cfg.fallback_api_key_value = "unwanted"
    service._configure_llm(cfg)
    assert service.record_reasoning and cfg.api_key() == _KEY
    assert cfg.model == "old" and cfg.base_url == _URL
    assert not cfg.fallback_base_url and not cfg.fallback_api_key_value
