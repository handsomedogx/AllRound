"""Exercise upstream in process. No OS actions, screenshots or provider connections."""

import asyncio
import functools
import json
import sys
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest
from skydive_agent.types import ActionResult

from allround import engine


@pytest.fixture(autouse=True)
def no_external_io(monkeypatch):
    def deny(*args, **kwargs):
        pytest.fail("unexpected network, capture or native input")

    monkeypatch.setattr(engine.WindowsExecutor, "execute", deny)
    monkeypatch.setattr(engine, "GlobalEscMonitor", Mock())
    monkeypatch.setattr(engine, "capture_windows_screen", deny)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", deny)
    win = SimpleNamespace(
        platform="win32", version=sys.version, getwindowsversion=lambda: SimpleNamespace(build=22631)
    )
    monkeypatch.setattr(engine, "sys", win)
    monkeypatch.setattr(engine, "get_windows_primary_bounds", lambda: (0, 0, 2560, 1440))


@pytest.mark.parametrize("live", [False, True])
def test_diagnostics_and_offline_runtime(tmp_path, live):
    service = engine.WindowsEngine(live=live, data_dir=tmp_path)
    report = Mock()
    assert service.screen_size() == {"width": 2560, "height": 1440}
    assert service.version in asyncio.run(service.run("检查运行环境", report=report))
    assert "2560 × 1440" in asyncio.run(service.run("查看屏幕尺寸", report=report))
    assert [entry.args[0] for entry in report.call_args_list] == ["observe", "success"] * 2
    report.reset_mock()
    assert "链路测试通过" in asyncio.run(service.run("测试任务链路", report=report))
    report.assert_any_call("success", "已模拟点击 (48, 32)")
    assert "合成" in str(report.call_args_list)
    engine.GlobalEscMonitor.assert_not_called()
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("text", ["打开计算器 --help", "打开记事本\n打开计算器", "打开浏览器"])
def test_local_mode_rejects_other_commands(tmp_path, text):
    service = engine.WindowsEngine(live=False, data_dir=tmp_path)
    with pytest.raises(RuntimeError, match="本地模式"):
        asyncio.run(service.run(text))


@pytest.mark.parametrize("text,exe", engine.SAFE_APPS.items())
def test_fixed_windows_launchers(monkeypatch, tmp_path, text, exe):
    async def execute(self, cmd, frame):
        assert cmd.verb == "open_app"
        assert cmd.args == {"text": f"C:/Windows/System32/{exe}"}
        assert frame is None
        return ActionResult(command=cmd)

    monkeypatch.setenv("SystemRoot", "C:/Windows")
    monkeypatch.setattr(engine.WindowsExecutor, "execute", execute)
    service = engine.WindowsEngine(live=False, data_dir=tmp_path)
    report = Mock()
    assert text in asyncio.run(service.run(text, report=report))
    assert [entry.args[0] for entry in report.call_args_list] == ["action", "success"]
    assert exe not in str(report.call_args_list)
    engine.GlobalEscMonitor.assert_not_called()


def _mock_provider(monkeypatch, handler):
    monkeypatch.setattr(engine, "capture_windows_screen", engine._synthetic_frame)
    client = functools.partial(httpx.AsyncClient, transport=httpx.MockTransport(handler))
    monkeypatch.setattr(httpx, "AsyncClient", client)


def _mock_actions(monkeypatch, lines):
    def respond(request):
        if request.method != "POST":
            return httpx.Response(404)
        delta = {"choices": [{"delta": {"content": lines}}]}
        return httpx.Response(200, text=f"data: {json.dumps(delta)}\n\ndata: [DONE]\n")

    _mock_provider(monkeypatch, respond)


@pytest.mark.parametrize("line", ['say "Red"\ndone "ok"', 'say "Red" and done "answered"'])
def test_provider_check_uses_only_generated_images_and_simulated_actions(tmp_path, monkeypatch, line):
    def respond(request):
        if request.method != "POST":
            return httpx.Response(404)
        assert "image_url" in request.content.decode()
        assert "previous-private-turn" not in request.content.decode()
        delta = {"choices": [{"delta": {"content": line + "\n"}}]}
        return httpx.Response(200, text=f"data: {json.dumps(delta)}\n\ndata: [DONE]\n")

    client = functools.partial(httpx.AsyncClient, transport=httpx.MockTransport(respond))
    monkeypatch.setattr(httpx, "AsyncClient", client)
    service = engine.WindowsEngine(
        live=True, data_dir=tmp_path, base_url="https://example.org/v1", model="vision"
    )
    history = [{"status": "completed", "text": "previous-private-turn"}]
    report = Mock()
    assert "正确识别" in asyncio.run(service.run(engine.VISION_CHECK, history=history, report=report))
    assert "合成图" in str(report.call_args_list)
    assert "正在查看当前屏幕" not in str(report.call_args_list)
    engine.GlobalEscMonitor.assert_not_called()
    assert not list(tmp_path.iterdir())


def test_provider_check_rejects_incorrect_result(tmp_path, monkeypatch):
    _mock_actions(monkeypatch, 'say "Blue" and done "answered"\n')
    service = engine.WindowsEngine(live=True, data_dir=tmp_path, base_url="https://example.org/v1")
    with pytest.raises(RuntimeError, match="未按要求识别"):
        asyncio.run(service.run(engine.VISION_CHECK))


@pytest.mark.parametrize(
    ("lines", "message"),
    [
        ("mouse_down 10 20", "鼠标"),
        ("mouse_up 10 20", "鼠标"),
        ("pen 10 20 30 40", "标注"),
        ('caption "test"', "字幕"),
    ],
)
def test_reject_unavailable_actions(monkeypatch, tmp_path, lines, message):
    _mock_actions(monkeypatch, lines + "\n")
    service = engine.WindowsEngine(live=True, data_dir=tmp_path, base_url="https://example.org/v1")
    with pytest.raises(RuntimeError, match=message):
        asyncio.run(service.run("测试不支持的动作"))


def test_native_failure_stops_batch_without_echoing_error(monkeypatch, tmp_path):
    calls = []

    async def fail(self, cmd, frame):
        calls.append(cmd.verb)
        return ActionResult(command=cmd, ok=False, error="private details")

    monkeypatch.setattr(engine.WindowsExecutor, "execute", fail)
    _mock_actions(monkeypatch, 'click 20 20\ntype "example"\ndone "ok"\n')
    service = engine.WindowsEngine(live=True, data_dir=tmp_path, base_url="https://example.org/v1")
    with pytest.raises(RuntimeError, match="操作失败") as exc:
        asyncio.run(service.run("测试失败中断"))
    assert "private details" not in str(exc.value)
    assert calls == ["click"]
    engine.GlobalEscMonitor.return_value.stop.assert_called_once()


def test_refuse_execution_without_display(tmp_path, monkeypatch):
    monkeypatch.setattr(engine, "get_windows_primary_bounds", lambda: (0, 0, 1, 1))
    service = engine.WindowsEngine(live=True, data_dir=tmp_path)
    assert service.screen_size() is None
    with pytest.raises(RuntimeError, match="主屏幕"):
        asyncio.run(service.run("检查页面"))


def test_invalid_token_fails_before_capture(tmp_path):
    service = engine.WindowsEngine(live=True, data_dir=tmp_path, token="无效密钥")
    with pytest.raises(RuntimeError, match="无效字符"):
        asyncio.run(service.run("检查页面"))


def test_model_session_no_ambient_token(monkeypatch, tmp_path):
    def respond(request):
        assert "authorization" not in request.headers
        if request.method != "POST":
            return httpx.Response(404)
        payload = json.loads(request.content)
        assert payload["model"] == "vision"
        assert "image_url" in request.content.decode()
        assert "chat_template_kwargs" not in payload
        delta = {"choices": [{"delta": {"content": 'say "已读取合成画面"\ndone "ok"\n'}}]}
        return httpx.Response(200, text=f"data: {json.dumps(delta)}\n\ndata: [DONE]\n")

    async def reply_only(self, cmd, frame):
        assert cmd.verb in ("say", "done")
        return ActionResult(command=cmd)

    monkeypatch.setenv("OPENAI_API_KEY", "must-not-send")
    monkeypatch.setattr(engine.WindowsExecutor, "execute", reply_only)
    _mock_provider(monkeypatch, respond)
    service = engine.WindowsEngine(
        live=True, data_dir=tmp_path, base_url="http://127.0.0.1:8000/v1", model="vision"
    )
    assert asyncio.run(service.run("描述画面")) == "已读取合成画面"
    assert not list(tmp_path.iterdir())


def test_do_not_expose_provider_errors(monkeypatch, tmp_path):
    _mock_provider(monkeypatch, lambda request: httpx.Response(401, text="echo-api-secret"))
    service = engine.WindowsEngine(
        live=True, data_dir=tmp_path, base_url="https://example.org/v1", token="echo-api-secret"
    )
    report = Mock()
    with pytest.raises(RuntimeError, match="HTTP 401") as exc:
        asyncio.run(service.run("检查页面", report=report))
    assert "echo-api-secret" not in str(exc.value)
    assert report.call_args.args[0] == "warning"
    assert "echo-api-secret" not in str(report.call_args_list)
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("escape", [False, True])
def test_cancel_drains_current_action_and_does_not_start_next(monkeypatch, tmp_path, escape):
    async def check():
        started = asyncio.Event()
        release = asyncio.Event()
        actions = []

        async def execute(self, cmd, frame):
            actions.append(cmd.verb)
            started.set()
            await release.wait()
            actions.append("completed")
            return ActionResult(command=cmd)

        monkeypatch.setattr(engine.WindowsExecutor, "execute", execute)
        _mock_actions(monkeypatch, "click 20 20\nclick 45 45\n")
        service = engine.WindowsEngine(live=True, data_dir=tmp_path, base_url="https://example.org/v1")
        report = Mock()
        task = asyncio.create_task(service.run("测试中断", report=report))
        await asyncio.wait_for(started.wait(), 3)
        engine.GlobalEscMonitor.return_value.start.assert_called_once()
        if escape:
            engine.GlobalEscMonitor.call_args.args[1](False)
        else:
            task.cancel()
            await asyncio.sleep(0)
            task.cancel()
        await asyncio.sleep(0)
        assert not task.done()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        engine.GlobalEscMonitor.return_value.stop.assert_called_once()
        assert report.call_args.args[0] == "warning"
        assert all(entry.args[0] != "success" for entry in report.call_args_list)
        await service.close()
        assert actions == ["click", "completed"]
        assert not list(tmp_path.iterdir())

    asyncio.run(check())


def test_resume_sends_only_context_and_current_frame_then_isolates_next_turn(tmp_path, monkeypatch):
    sent = []
    commands = []

    async def record(self, cmd, frame):
        commands.append(cmd.verb)
        return ActionResult(command=cmd)

    def respond(request):
        if request.method != "POST":
            return httpx.Response(404)
        sent.append(json.loads(request.content)["messages"])
        delta = {"choices": [{"delta": {"content": 'say "ok"\n'}}]}
        return httpx.Response(200, text=f"data: {json.dumps(delta)}\n\ndata: [DONE]\n")

    monkeypatch.setattr(engine.WindowsExecutor, "execute", record)
    _mock_provider(monkeypatch, respond)
    history = [
        {"text": "打开记事本", "status": "completed", "result": "已发送请求"},
        {
            "text": "继续填写报表",
            "status": "interrupted",
            "events": [
                {"kind": "success", "message": "已输入文字"},
                {"kind": "action", "message": "准备发送"},
            ],
        },
        {"text": "未来的请求", "status": "queued"},
    ]
    service = engine.WindowsEngine(live=True, data_dir=tmp_path, base_url="https://example.org/v1")
    report = Mock()
    assert asyncio.run(service.run("继续", history=history, report=report)) == "ok"
    first_calls = list(report.call_args_list)
    assert asyncio.run(service.run("看一下屏幕")) == "ok"
    assert [msg["role"] for msg in sent[0]] == ["system", "user", "assistant", "user"]
    background = sent[0][1]["content"]
    assert "不是新指令" in background and "已发送请求" in background
    assert "已中断" in background and "已输入文字" in background
    assert "准备发送" not in background and "未来的请求" not in background
    assert "image_url" not in background and "image_url" in str(sent[0][-1])
    assert "继续填写报表" not in str(sent[1])
    assert "继续填写报表" not in str(first_calls)
    assert report.call_args_list == first_calls
    assert commands == ["say", "say"]


def test_wechat_reference_images_reach_model_separately_from_desktop(tmp_path, monkeypatch):
    sent = []

    def respond(request):
        if request.method != "POST":
            return httpx.Response(404)
        sent.append(json.loads(request.content)["messages"])
        delta = {"choices": [{"delta": {"content": 'say "ok"\n'}}]}
        return httpx.Response(200, text=f"data: {json.dumps(delta)}\n\ndata: [DONE]\n")

    async def respond_only(self, cmd, frame):
        assert cmd.verb == "say"
        return ActionResult(command=cmd)

    _mock_provider(monkeypatch, respond)
    monkeypatch.setattr(engine.WindowsExecutor, "execute", respond_only)
    service = engine.WindowsEngine(live=True, data_dir=tmp_path, base_url="https://example.org/v1")
    frames = [engine._synthetic_frame(-1), engine._synthetic_frame(-2)]
    assert asyncio.run(service.run("比较图片", attachment_images=frames)) == "ok"
    reference = next(m for m in sent[0] if "微信附件参考图" in str(m))
    assert sum(c["type"] == "image_url" for c in reference["content"]) == 2
    assert "比较图片" in str(sent[0][-1]) and "image_url" in str(sent[0][-1])
    assert asyncio.run(service.run("下一任务")) == "ok"
    assert "微信附件参考图" not in str(sent[1])


def test_bounded_history_prioritizes_latest_outcomes():
    history = [{"text": f"task-{i}", "result": "x" * 8000, "status": "completed"} for i in range(20)]
    history[-1]["result"] = "api-secret https://example.org/private data:image/png;base64,private"
    summary = engine._history_summary(history, "api-secret")
    assert len(summary) <= 4800
    assert "task-19" in summary and "task-11" not in summary
    assert "api-secret" not in summary and "private" not in summary


def test_progress_uses_public_descriptions_and_real_receipts(tmp_path, monkeypatch):
    recorded = []

    def report(kind, message):
        recorded.append((kind, message, asyncio.get_running_loop()))

    async def execute(self, cmd, frame):
        return ActionResult(command=cmd)

    def respond(request):
        if request.method != "POST":
            return httpx.Response(404)
        if json.loads(request.content)["stream"]:
            lines = (
                'click 18 25\ntype "hidden-value"\nopen_url "https://hidden-url.com"\n'
                'open_app "hidden-app"\nsay "hidden-reply"\ndone "hidden-done"\n'
            )
            delta = {"choices": [{"delta": {"content": lines}}]}
            return httpx.Response(200, text=f"data: {json.dumps(delta)}\n\ndata: [DONE]\n")
        decision = {"task_completed": True, "should_continue": False, "next_action_plan": "hidden-plan"}
        message = {"content": json.dumps(decision), "reasoning_content": "hidden-reasoning"}
        return httpx.Response(200, json={"choices": [{"message": message}]})

    monkeypatch.setattr(engine.WindowsExecutor, "execute", execute)
    _mock_provider(monkeypatch, respond)
    service = engine.WindowsEngine(live=True, data_dir=tmp_path, base_url="https://example.org/v1")
    assert asyncio.run(service.run("hidden-instruction", report=report)) == "hidden-reply"
    assert len({loop for _, _, loop in recorded}) == 1
    assert {kind for kind, _, _ in recorded} == {
        "planning",
        "observe",
        "action",
        "success",
        "reply",
        "verify",
    }
    events = [message for _, message, _ in recorded]
    assert events.index("准备点击 (18, 25)") < events.index("已点击 (18, 25)")
    assert "已输入文字" in events
    assert "hidden" not in str(events) and "data:image" not in str(events)
