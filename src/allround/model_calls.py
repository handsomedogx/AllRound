"""Observe the user's OpenAI-compatible provider without changing the action stream."""

import asyncio
import json
import logging
import re
import time
from collections.abc import Callable
from contextlib import asynccontextmanager, contextmanager
from typing import Any

import httpx
from skydive_agent.llm.client import UnifiedDualModeLLM

from .operation import DetailReporter, exchange
from .preview import ModelPreviewCallback

ModelCallback = Callable[[str, str | None], None]
_LIMIT = 32768
_TAIL = 4096
_FIELDS = ("reasoning_content", "reasoning", "thinking")
log = logging.getLogger(__name__)


_LINKS = ("http://", "https://", "data:image/")
_PREFIXES = {word[:i] for word in (*_LINKS, "sk-", "bearer ") for i in range(1, len(word))}


class _Filter:
    """Redact before emitting anything. A sensitive prefix can span many SSE chunks."""

    def __init__(self, token: str):
        self.token = token
        self.pending = ""
        self.skip = ""
        self.previous = ""

    def feed(self, text: str) -> str:
        out = []
        text = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", text)
        for char in text.encode("utf-8", "replace").decode("utf-8"):
            if self.skip:
                if not char.isspace():
                    self.skip = "value"
                    continue
                if self.skip == "before":
                    continue  # Whitespace between Bearer and its value.
                self.skip = ""
            self.pending += char
            while self.pending:
                lower = self.pending.lower()
                bearer = lower[:-1] == "bearer" and char.isspace()
                key = lower == "sk-" and not (self.previous.isascii() and self.previous.isalnum())
                if lower in _LINKS or bearer or key:
                    out.append("[链接已隐藏]" if lower in _LINKS else "[密钥已隐藏]")
                    self.skip = "before" if bearer else "value"
                    self.pending = ""
                elif self.token == self.pending:
                    out.append("[密钥已隐藏]")
                    self.pending = ""
                elif lower in _PREFIXES or self.token.startswith(self.pending):
                    break
                else:
                    self.previous = self.pending[0]
                    out.append(self.previous)
                    self.pending = self.pending[1:]
        return "".join(out)


def _counts(usage: dict) -> list[str]:
    details = usage.get("completion_tokens_details")
    thinking = details.get("reasoning_tokens") if isinstance(details, dict) else None
    if thinking is None:
        thinking = usage.get("reasoning_tokens")
    fields = (
        ("输入", usage.get("prompt_tokens")),
        ("输出", usage.get("completion_tokens")),
        ("思考", thinking),
    )
    return [f"{label} {value}" for label, value in fields if type(value) is int and 0 <= value < 10**12]


def _request_text(body: dict) -> str:
    """Snapshot just model and message text, excluding headers, reasoning and media."""
    lines = [f"模型  {body.get('model', '')}"]
    for item in body.get("messages") or ():
        if not isinstance(item, dict):
            continue
        content = item.get("content")
        if isinstance(content, list):
            content = "\n".join(
                part["text"] if part.get("type") in ("text", "input_text")
                and isinstance(part.get("text"), str) else "[图片或附件已省略]"
                for part in content if isinstance(part, dict)
            )
        if isinstance(content, str):
            lines.append(f"[{item.get('role', '')}]\n{content}")
    return "\n\n".join(lines)


class _Call:
    """Observe explicit provider reasoning and normal text on separate channels."""

    def __init__(
        self, number: int, stage: str, capture: bool, token: str, preview: ModelPreviewCallback | None
    ):
        self.number = number
        self.stage = stage
        self.started = time.monotonic()
        self.usage = {}
        self.parts = []
        self.capture = capture
        self.filter = _Filter(token)
        self.preview = preview
        self.tail = ""
        self.size = 0
        self.truncated = False
        self.has_choice = False
        self.request_text = ""
        self.output = []
        self.output_size = 0

    def notify(self, state: str):
        if self.preview is not None:
            try:
                self.preview(self.number, self.stage, state, self.tail)
            except Exception:  # noqa: BLE001 - an optional display must never interrupt desktop actions
                self.preview = None
                log.warning("Stopped preview for %s after a callback failure", self.stage)

    def append(self, safe: str) -> None:
        if self.preview is not None:
            self.tail = (self.tail + safe)[-_TAIL:]
        if safe and not self.truncated:
            available = _LIMIT - self.size
            self.parts.append(safe[:available])
            self.size += min(available, len(safe))
            self.truncated = len(safe) > available

    def collect(self, packet: Any) -> None:
        if not isinstance(packet, dict) or packet.get("error"):
            return
        if isinstance(usage := packet.get("usage"), dict):
            self.usage.update(usage)
        choices = packet.get("choices")
        if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
            return
        self.has_choice = True
        message = choices[0].get("delta") or choices[0].get("message")
        if not isinstance(message, dict):
            return
        if self.request_text and isinstance(content := message.get("content"), str):
            if self.output_size < _LIMIT * 2:
                self.output.append(content[:_LIMIT * 2 - self.output_size])
            self.output_size += len(content)
        if not self.capture:
            return
        # Only explicit reasoning fields may enter the preview and reasoning panel.
        for key in _FIELDS:
            part = message.get(key)
            if isinstance(part, str) and part:
                self.append(self.filter.feed(part))
                self.notify("delta")
                break

    def save(self, record: ModelCallback | None) -> None:
        if not self.has_choice or record is None:
            return
        elapsed = time.monotonic() - self.started
        text = "".join(self.parts).strip()
        if self.truncated:
            text += "\n[内容过长，已截断]"
        summary = [f"第 {self.number} 次 · {self.stage}", f"{elapsed:.2f} 秒"]
        counts = _counts(self.usage)
        if counts:
            summary.append(" / ".join(counts) + " tokens")
        if not text:
            summary.append("接口未返回思考文本" if self.capture else "未保存思考文本")
        try:
            if isinstance(record, DetailReporter):
                output = "".join(self.output)
                if self.output_size > _LIMIT * 2:
                    output += "\n[响应过长，已截断]"
                detail = exchange(self.request_text, output or None, token=self.filter.token)
                record(" · ".join(summary), text or None, detail=detail)
            else:
                record(" · ".join(summary), text or None)
        except Exception:  # noqa: BLE001 - storage failure must never repeat a real desktop action
            log.warning("Failed to store provider metrics for %s", self.stage)


class _Stream:
    """Pass each decoded SSE line on immediately, including unrecognized events."""

    def __init__(self, response, call):
        self.response = response
        self.call = call

    def __getattr__(self, name):
        return getattr(self.response, name)

    async def aiter_lines(self):
        async for line in self.response.aiter_lines():
            if line.startswith("data:"):
                raw = line[5:].strip()
                if raw and raw != "[DONE]":
                    try:
                        packet = json.loads(raw)
                    except (ValueError, RecursionError):
                        pass
                    else:
                        self.call.collect(packet)
            yield line


async def _read_reflection(response: httpx.Response, call: _Call) -> httpx.Response:
    """Adapt a complete SSE response to the JSON body expected by MiniSkydive."""
    if not response.is_success or "application/json" in response.headers.get("content-type", "").lower():
        await response.aread()
        if response.is_success:
            call.collect(response.json())
        return response

    fields: dict[str, list[str]] = {}
    finish = None
    done = False
    plain = []
    async for line in response.aiter_lines():
        if plain or line.lstrip().startswith("{"):  # JSON without a Content-Type header
            plain.append(line)
            continue
        if not line.startswith("data:"):
            continue
        raw = line[5:].strip()
        if raw == "[DONE]":
            done = True
            break
        if not raw:
            continue
        packet = json.loads(raw)
        if not isinstance(packet, dict) or packet.get("error") is not None:
            raise RuntimeError("模型复核流返回错误。")
        call.collect(packet)
        if not packet.get("choices"):
            continue
        choice = packet["choices"][0]
        finish = choice.get("finish_reason") or finish
        message = choice.get("delta") or choice.get("message") or {}
        for key in ("content", *_FIELDS):
            if isinstance(value := message.get(key), str) and value:
                fields.setdefault(key, []).append(value)

    if plain:
        data = json.loads("\n".join(plain))
        call.collect(data)
    else:
        message = {key: "".join(parts) for key, parts in fields.items()}
        # At the token limit MiniSkydive retries an empty answer with thinking
        # disabled. Preserve the provider fields for that existing recovery path.
        rescue = (
            finish == "length"
            and not message.get("content", "").strip()
            and any(key in message for key in _FIELDS)
        )
        complete = (finish == "stop" or (finish is None and done)) and "content" in message
        if not (rescue or complete):
            raise RuntimeError("模型复核流未完整结束。")
        data = {"choices": [{"message": message, "finish_reason": finish}], "usage": call.usage}
    return httpx.Response(response.status_code, json=data, request=response.request)


class ObservedHTTP:
    """One task-local observer with an opt-in provider preview."""

    def __init__(
        self,
        client,
        callback: ModelCallback | None,
        token: str,
        capture: bool,
        preview: ModelPreviewCallback | None = None,
    ):
        self.client = client
        self.callback = callback
        self.token = token
        self.capture = capture
        self.preview = preview if capture else None
        self.count = 0

    def __getattr__(self, name):
        return getattr(self.client, name)

    @contextmanager
    def _observe(self, label, body):
        self.count += 1
        call = _Call(self.count, label, self.capture, self.token, self.preview)
        if isinstance(self.callback, DetailReporter) and isinstance(body, dict):
            call.request_text = _request_text(body)
        call.notify("start")
        try:
            yield call
            # Only a normal end can disambiguate a final partial prefix.
            call.append(call.filter.pending)
            call.save(self.callback)
        finally:
            call.notify("done")

    @asynccontextmanager
    async def stream(self, method, url, **kwargs):
        with self._observe("动作生成", kwargs.get("json")) as call:
            async with self.client.stream(method, url, **kwargs) as response:
                yield _Stream(response, call) if response.is_success else response

    async def post(self, url, **kwargs):
        # The upstream also posts cache warm-ups with a one-token budget.
        body = kwargs.get("json", {})
        if body.get("max_tokens") == 1 or not body.get("response_format"):
            return await self.client.post(url, **kwargs)
        with self._observe("结果复核", body) as call:
            if self.preview is not None:
                stream_options = {**(body.get("stream_options") or {}), "include_usage": True}
                options = {**kwargs, "json": {**body, "stream": True, "stream_options": stream_options}}
                async with self.client.stream("POST", url, **options) as response:
                    if response.status_code not in (400, 422):
                        return await _read_reflection(response, call)
                # Retry the original request once only after an explicit rejection.
            response = await self.client.post(url, **kwargs)
            if response.is_success:
                try:
                    data = response.json()
                except (ValueError, RecursionError):
                    return response
                call.collect(data)
            return response


@asynccontextmanager
async def model_for_task(
    config,
    record: ModelCallback | None,
    capture: bool,
    preview: ModelPreviewCallback | None = None,
    *,
    require_client: bool = False,
):
    """Inject a task-local HTTP client through MiniSkydive's supported constructor."""
    if not require_client and record is None and not (capture and preview is not None):
        yield None  # SkyDiveRuntime supplies and owns its default client.
        return
    # Loading the Windows trust store can take seconds. Keep status, cancellation
    # and device switching responsive while constructing the task-local client.
    client = await asyncio.to_thread(
        httpx.AsyncClient, timeout=httpx.Timeout(config.timeout_s, connect=10.0), trust_env=False,
    )
    async with client:
        observer = ObservedHTTP(client, record, config.api_key_value, capture, preview)
        yield UnifiedDualModeLLM(config, http_client=observer)
