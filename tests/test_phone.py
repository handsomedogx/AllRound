"""Exercise the complete phone route without sending data or touching a real phone."""

import asyncio
import functools
import json
import threading
from unittest.mock import Mock

import httpx
import pytest
from PIL import Image

from allround import engine, phone

TARGET = {"target": "android", "serial": "test-phone"}


@pytest.fixture
def device(monkeypatch):
    device = Mock()
    device.foreground.return_value = "com.example.app"
    device.capture.return_value = Image.new("RGB", (101, 201))
    device.controls.return_value = [("提交", 36, 72)]
    monkeypatch.setattr(phone, "AndroidDevice", Mock(return_value=device))
    monkeypatch.setattr(engine, "GlobalEscMonitor", Mock())
    monkeypatch.setattr(engine, "_DesktopExecutor", Mock(side_effect=AssertionError("desktop input")))
    monkeypatch.setattr(engine, "_desktop_frame", Mock(side_effect=AssertionError("desktop capture")))
    return device


def test_phone_overrides_windows_shortcut_and_records_calls(tmp_path, monkeypatch, device):
    requests = []
    actions = iter([{"action": "tap", "label": "提交"}, {"action": "done", "answer": "完成 secret"}])

    def provider(request):
        if request.method != "POST":
            return httpx.Response(404)
        requests.append(json.loads(request.content))
        delta = {"choices": [{"delta": {"content": json.dumps(next(actions))}}]}
        return httpx.Response(200, text=f"data: {json.dumps(delta)}\n\ndata: [DONE]\n")

    monkeypatch.setattr(httpx, "AsyncClient", functools.partial(
        httpx.AsyncClient, transport=httpx.MockTransport(provider)
    ))
    service = engine.WindowsEngine(
        live=True, data_dir=tmp_path, base_url="https://example.org/v1", model="vision", token="secret"
    )
    observer = Mock()
    result = asyncio.run(service.run("打开计算器", **TARGET, on_model_call=observer))
    assert result == "完成 [已隐藏]"
    phone.AndroidDevice.assert_called_once_with(TARGET["serial"])
    assert observer.call_count == len(requests) == device.capture.call_count == 2
    for request in requests:
        content = request["messages"][-1]["content"]
        assert request["model"] == "vision"
        assert content[1]["image_url"]["url"].startswith("data:image/jpeg;base64,")
    assert json.loads(content[0]["text"])["已执行动作"] == [{"action": "tap", "label": "提交"}]
    device.tap.assert_called_once_with(36, 72)
    engine.GlobalEscMonitor.return_value.stop.assert_called_once()
    assert not list(tmp_path.iterdir())


def test_reject_local_and_unbound_device(tmp_path, device):
    service = engine.WindowsEngine(live=False, data_dir=tmp_path)
    for route in (TARGET, {"target": "android"}, {"target": "other"}, {"serial": "one"}):
        with pytest.raises(RuntimeError):
            asyncio.run(service.run("打开计算器", **route))
    phone.AndroidDevice.assert_not_called()


@pytest.mark.parametrize("choice", [
    {"action": "shell", "text": "anything"},
    {"action": "tap", "label": "不在屏幕上"},
    {"action": "tap", "x": -1, "y": 20},
    {"action": "tap", "x": True, "y": 20},
    {"action": "open", "name": "计算器"},
    {"action": "key", "name": "home"},
])
def test_reject_bad_or_out_of_scope_actions(device, choice):
    with pytest.raises(phone.PhoneError):
        phone._command(device, choice, (100, 200), [], True)
    assert not device.mock_calls


def test_swipe_mapping(device):
    choice = {"action": "swipe", "x": 500, "y": 1000, "x2": 500, "y2": 250}
    _, fn, args = phone._command(device, choice, (101, 201), [], False)
    assert fn is device.swipe and args == (50, 200, 50, 50, 400)


def test_foreground_changed_during_inference(device):
    class Model:
        async def stream_fast_action(self, messages):
            device.foreground.return_value = "com.other.app"
            yield '{"action":"tap","label":"提交"}'

    with pytest.raises(phone.PhoneError, match="切换"):
        asyncio.run(phone.run_phone("test-phone", "测试", "", Model(), Mock()))
    device.tap.assert_not_called()


def test_cancel_drains_adb_action():
    entered = threading.Event()
    release = threading.Event()

    def touch():
        entered.set()
        release.wait(3)

    async def run():
        task = asyncio.create_task(phone._device_call(touch))
        assert await asyncio.to_thread(entered.wait, 2)
        task.cancel()
        await asyncio.sleep(0.01)
        assert not task.done()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(run())


@pytest.mark.parametrize("controls", [[], [("详情", 5, 8), ("详情", 60, 90)]])
def test_unresolved_label_reobserves_before_coordinate_tap(device, controls):
    device.controls.return_value = controls
    device.capture.side_effect = [Image.new("RGB", size, "white") for size in [(101, 201), (201, 401)]]
    states = []

    class Model:
        async def stream_fast_action(self, messages):
            states.append(json.loads(messages[-1]["content"][0]["text"]))
            device.tap.assert_not_called()
            if len(states) == 1:
                yield '{"action":"tap","label":"详情"}'
            else:
                yield '{"action":"tap","x":500,"y":250}'

    async def run():
        choice, size, hints = await phone.phone_step(device, None, Model(), {}, "", Mock())
        await phone.phone_action(device, choice, size, hints, False, Mock())

    asyncio.run(run())
    assert len(states) == 2
    feedback = states[1]["上一步未执行"]
    assert feedback["原始指令"] == '{"action":"tap","label":"详情"}'
    assert f"匹配到 {len(controls)} 个不同位置" in feedback["校验错误"][0]
    assert all(state["可点击控件"] == [] for state in states)
    device.tap.assert_called_once_with(100, 100)


@pytest.mark.parametrize("case, error", [("repeat", "仍无法"), ("black", "全黑"), ("switch", "应用已变化")])
def test_unresolved_label_retry_stops_safely(device, case, error):
    if case != "black":
        device.capture.return_value = Image.new("RGB", (101, 201), "white")
    if case == "switch":
        device.foreground.side_effect = ["app"] * 3 + ["other"]

    class Model:
        async def stream_fast_action(self, messages):
            yield '{"action":"tap","label":"详情"}'

    with pytest.raises(phone.PhoneError, match=error):
        asyncio.run(phone.run_phone("test-phone", "查看详情", "", Model(), Mock()))
    assert device.capture.call_count == {"switch": 1, "black": 2, "repeat": 6}[case]
    device.tap.assert_not_called()


@pytest.mark.parametrize("stuck", [False, True])
def test_phone_carries_visual_context_and_limits_scrolling(device, monkeypatch, stuck):
    from unittest.mock import AsyncMock

    monkeypatch.setattr(phone.asyncio, "sleep", AsyncMock())
    frames = [Image.new("RGB", (101, 201), color) for color in ("red", "blue", "yellow", "green")]
    device.capture.side_effect = frames
    calls = []

    class Model:
        async def stream_fast_action(self, messages):
            index = len(calls)
            state = json.loads(messages[-1]["content"][0]["text"])
            calls.append(state)
            assert messages[-1]["content"][1]["image_url"]["url"] == phone._image_url(frames[index])
            if index:
                assert len(messages) == 4
                assert messages[1]["content"][1]["image_url"]["url"] == phone._image_url(frames[index-1])
                assert state["本轮观察记录"][0] == "商品1"
                assert state["收集目标"] == 10
            else:
                assert len(messages) == 2
                assert state["本轮观察记录"] == []
            start = 1 if stuck else index * 2 + 1
            yield json.dumps(dict(action="swipe", x=500, y=800, x2=500, y2=200, goal=10,
                                  observations=[f"商品{i}" for i in range(start, start + 4)]))

    emit = Mock()
    result = asyncio.run(phone.run_phone("test-phone", "再试试", "打开闲鱼看看主页推流的10条信息", Model(), emit))
    assert device.swipe.call_count == 3
    assert [s["已记录条数"] for s in calls] == ([0, 4, 4, 4] if stuck else [0, 4, 6, 8])
    assert "商品1" not in str(emit.mock_calls)
    if stuck:
        assert "4/10" in result
    else:
        assert result.splitlines()[1:] == [f"{i}. 商品{i}" for i in range(1, 11)]


def test_screenshot_then_repair_duplicate_y_before_input(device):
    from allround.operation import DetailReporter

    captures = []
    states = []
    device.capture.return_value = Image.new("RGB", (101, 201), "blue")
    responses = iter([
        '{"action":"swipe","x":500,"y":300,"x2":500,"y":900,"observations":["未确认"]}',
        '{"action":"swipe","x":500,"y":300,"x2":500,"y2":900}',
        '{"action":"done","answer":"已处理"}',
    ])

    class Model:
        async def stream_fast_action(self, messages):
            assert len(captures) == 1
            states.append(json.loads(messages[-1]["content"][0]["text"]))
            yield next(responses)

    report = DetailReporter(Mock(), screenshot=captures.append)
    result = asyncio.run(phone.run_phone("demo", "截图发我看看？然后看看第2条商品", "", Model(), report))
    assert result == "已处理"
    assert captures == [phone._image_url(device.capture.return_value)]
    assert states[0]["已执行动作"] == [{"action": "screenshot"}]
    feedback = states[1]["上一步未执行"]
    assert feedback["原始指令"].count('"y":') == 2
    assert feedback["校验错误"] == ["字段 y 重复出现", "缺少必填字段 y2"]
    assert "上一步未执行" not in states[2]
    assert states[1]["本轮观察记录"] == []
    assert device.capture.call_count == 4
    device.swipe.assert_called_once_with(50, 60, 50, 180, 400)


def test_invalid_point_retry_is_bounded(device):
    device.capture.return_value = Image.new("RGB", (101, 201), "blue")

    class Model:
        async def stream_fast_action(self, messages):
            yield '{"action":"tap","x":-1,"y":500}'

    with pytest.raises(phone.PhoneError, match="重试"):
        asyncio.run(phone.run_phone("demo", "点一下", "", Model(), Mock()))
    assert device.capture.call_count == 6
    device.tap.assert_not_called()


def test_no_screenshot_without_current_request():
    for request in ("看看第2条商品", "不要截图"):
        memory = phone.PhoneMemory(request)
        memory.frame = "data:image/jpeg;base64,AAA"
        emit = Mock()
        with pytest.raises(phone.PhoneError):
            memory.send_screenshot(emit)
        emit.screenshot.assert_not_called()


def test_observations_do_not_require_product_fields():
    memory = phone.PhoneMemory("看看闲鱼的3条信息")
    notes = ["冲锋衣 包邮", "¥300", "显示器…"]
    memory.remember({"action": "swipe", "observations": notes}, Mock(), after_swipe=False)
    assert memory.context()["本轮观察记录"] == notes
    assert all(word not in phone._INSTRUCTIONS for word in ("商品", "价格", "标题", "卖家"))


def test_fifth_retry_can_recover_mixed_invalid_actions_without_replaying(device):
    device.capture.return_value = Image.new("RGB", (101, 201), "blue")
    replies = iter(["", '{"action":"tap","x":-1,"y":1}', '{"action":"tap","label":"未知"}',
                    "", '{"action":"swipe"}', '{"action":"tap","label":"提交"}',
                    '{"action":"done","answer":"完成"}'])

    class Model:
        async def stream_fast_action(self, messages):
            yield next(replies)

    assert asyncio.run(phone.run_phone("demo", "测试", "", Model(), Mock())) == "完成"
    assert device.capture.call_count == 7
    device.tap.assert_called_once_with(36, 72)
    device.swipe.assert_not_called()


@pytest.mark.parametrize("incomplete", ["", '{"action":"swipe","x":'])
def test_missing_or_partial_model_output_is_reobserved_once(device, incomplete):
    device.capture.return_value = Image.new("RGB", (101, 201), "blue")
    states = []

    class Model:
        async def stream_fast_action(self, messages):
            states.append(json.loads(messages[-1]["content"][0]["text"]))
            yield incomplete if len(states) == 1 else '{"action":"done","answer":"已核对"}'

    assert asyncio.run(phone.run_phone("demo", "看看", "", Model(), Mock())) == "已核对"
    assert device.capture.call_count == 2
    feedback = states[1]["上一步未执行"]
    assert feedback["原始指令"] == incomplete
    assert ("第 1 行第 23 列" if incomplete else "返回为空") in feedback["校验错误"][0]
    assert states[1]["已执行动作"] == []
    device.swipe.assert_not_called()


def test_failed_json_retry_does_not_loop(device):
    device.capture.return_value = Image.new("RGB", (101, 201), "blue")

    class Model:
        async def stream_fast_action(self, messages):
            yield ""

    with pytest.raises(phone.PhoneError, match="重试后"):
        asyncio.run(phone.run_phone("demo", "看看", "", Model(), Mock()))
    assert device.capture.call_count == 6


def test_normal_product_ellipses_and_seller_omissions_are_valid():
    memory = phone.PhoneMemory("看看闲鱼的3条信息")
    notes = ["包邮 27寸微曲屏显示器… ¥160 极品机…", "夏季棉麻连衣裙... ￥88", "标题被截断：便携风扇 ¥23 卖家被截断"]
    memory.remember({"action": "swipe", "observations": notes}, Mock(), after_swipe=False)
    assert memory.context()["本轮观察记录"] == notes


def test_empty_search_does_not_override_model_navigation(device):
    history = engine._history_summary([dict(status="completed", text="看看商品",
        result="已记录 2 条信息\n1. 运动鞋 ¥70\n2. 27寸显示器 ¥160")], "")
    device.foreground.return_value = "com.taobao.idlefish"
    device.controls.return_value = [("返回", 8, 12), ("搜索", 95, 12), ("拍照搜索", 82, 12), ("显示器", 30, 50)]
    device.focused_editor = (0, (15, 8, 75, 20))

    class Model:
        async def stream_fast_action(self, messages):
            state = json.loads(messages[-1]["content"][0]["text"])
            assert state["历史摘要"] == history and state["聚焦输入框已输入字数"] == 0
            assert "定位提示" not in state
            if not state["已执行动作"]:
                yield '{"action":"tap","label":"显示器"}'
            else:
                yield '{"action":"done","answer":"完成"}'

    asyncio.run(phone.run_phone("demo", "看第2条", history, Model(), Mock()))
    device.tap.assert_called_once_with(30, 50)


def test_empty_editor_skips_backspace_and_cannot_repeat_tap(device):
    device.capture.return_value = Image.new("RGB", (101, 201), "blue")
    device.focused_editor = (0, (15, 8, 75, 20))

    class Model:
        async def stream_fast_action(self, messages):
            yield '{"action":"key","name":"delete"}'

    with pytest.raises(phone.PhoneError, match="输入框已为空"):
        asyncio.run(phone.run_phone("demo", "看看", "", Model(), Mock()))
    device.key.assert_not_called()
    tap = dict(action="tap", x=400, y=60)
    assert phone._empty_editor_action(tap, device.focused_editor, {}, (101, 201))
    assert not phone._empty_editor_action(tap, (3, (15, 8, 75, 20)), {}, (101, 201))


def test_model_wire_feedback_preserves_raw_and_only_last_error(device, tmp_path, monkeypatch):
    device.capture.return_value = Image.new("RGB", (101, 201), "white")
    bad = [
        '  <tool_call>\n{"action":"swipe","x":500,"y":300,"x2":500,"y":800}  ',
        '{"action":"swipe","x":-2,"y":true,"x2":500,"y2":800}',
    ]
    replies = iter([*bad, '{"action":"swipe","x":500,"y":300,"x2":500,"y2":800}',
                    '{"action":"done","answer":"完成"}'])
    requests = []

    def provider(request):
        if request.method != "POST":
            return httpx.Response(404)
        requests.append(json.loads(request.content)["messages"])
        reply = next(replies)
        parts = [json.dumps({"choices": [{"delta": {"content": chunk}}]}) for chunk in (reply[:9], reply[9:])]
        return httpx.Response(200, text="".join(f"data: {part}\n\n" for part in parts) + "data: [DONE]\n")

    monkeypatch.setattr(httpx, "AsyncClient", functools.partial(
        httpx.AsyncClient, transport=httpx.MockTransport(provider)
    ))
    service = engine.WindowsEngine(
        live=True, data_dir=tmp_path, base_url="https://example.org/v1", model="vision", token="secret"
    )
    report = Mock()
    assert asyncio.run(service.run("滑动", **TARGET, report=report)) == "完成"
    assert all(messages[0]["content"] == phone._INSTRUCTIONS for messages in requests)
    states = [json.loads(messages[-1]["content"][0]["text"]) for messages in requests]
    for n in (1, 2):
        feedback = states[n]["上一步未执行"]
        assert feedback["原始指令"] == bad[n-1] and feedback["重试次数"] == n
        assert states[n]["已执行动作"] == []
    assert states[1]["上一步未执行"]["校验错误"] == [
        "JSON 对象外有多余的 <tool_call> 标记", "字段 y 重复出现", "缺少必填字段 y2",
    ]
    assert states[2]["上一步未执行"]["校验错误"] == ["x=-2 越界，范围 0..1000", "y 必须是整数，范围 0..1000"]
    assert "上一步未执行" not in states[3] and len(states[3]["已执行动作"]) == 1
    assert "<tool_call>" not in str(report.mock_calls)
    device.swipe.assert_called_once_with(50, 60, 50, 160, 400)


def test_video_frames_can_change_on_every_observation(device):
    frames = [Image.new("RGB", (101, 201), color) for color in ("blue", "red", "green")]
    device.capture.side_effect = frames
    device.controls.return_value = []
    seen = []

    class Model:
        async def stream_fast_action(self, messages):
            seen.append(messages[-1]["content"][1]["image_url"]["url"])
            if len(seen) < 3:
                yield '{"action":"tap","x":500,"y":500}'
            else:
                yield '{"action":"done","answer":"完成"}'

    asyncio.run(phone.run_phone("demo", "操作视频播放器", "", Model(), Mock()))
    assert seen == [phone._image_url(frame) for frame in frames]
    assert device.tap.call_count == 2
    assert device.capture.call_count == 3


def test_app_transition_replaces_stale_frame_and_controls_without_replaying_tap(device):
    device.foreground.side_effect = ["home"] * 4 + ["store", "", "store", "store", "store"]
    frames = [Image.new("RGB", (101, 201), color) for color in ("blue", "red", "green")]
    device.capture.side_effect = frames
    device.controls.side_effect = [[("商店", 15, 20)], [("旧页面", 10, 10)], [("更新", 50, 50)]]
    seen = []

    class Model:
        async def stream_fast_action(self, messages):
            content = messages[-1]["content"]
            state = json.loads(content[0]["text"])
            seen.append((state["前台应用"], state["可点击控件"], content[1]["image_url"]["url"]))
            if len(seen) == 1:
                yield '{"action":"tap","label":"商店"}'
            else:
                yield '{"action":"done","answer":"已打开"}'

    asyncio.run(phone.run_phone("demo", "打开商店", "", Model(), Mock()))
    assert seen == [("home", ["商店"], phone._image_url(frames[0])),
                    ("store", ["更新"], phone._image_url(frames[2]))]
    device.tap.assert_called_once_with(15, 20)


def test_continuous_app_changes_are_bounded(device):
    device.foreground.side_effect = ["home", "store"] * 6
    model = Mock()
    with pytest.raises(phone.PhoneError, match="多次读取"):
        asyncio.run(phone.run_phone("demo", "查看", "", model, Mock()))
    assert device.capture.call_count == 6
    model.stream_fast_action.assert_not_called()
    device.tap.assert_not_called()


@pytest.mark.parametrize("focus", [[""], ["home", "home", "store"]])
def test_confined_observation_never_follows_another_app(device, focus):
    device.foreground.side_effect = focus
    model = Mock()
    with pytest.raises(phone.PhoneError, match="应用"):
        asyncio.run(phone.run_phone("demo", "仅限当前应用：查看", "", model, Mock()))
    model.stream_fast_action.assert_not_called()
