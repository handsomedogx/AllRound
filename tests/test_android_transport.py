"""Synthetic ADB replies only. Never start a server or touch real devices."""

import io
import shlex
import subprocess
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from PIL import Image

from allround import android

SERIAL = "192.0.2.1:43210"
DEVICES = (
    "List of devices attached\n"
    f"{SERIAL}  device product:test model:Pixel_8 device:foo transport_id:11\n"
    "other    device model:Phone transport_id:12\n"
    "usb1234  unauthorized transport_id:13\n"
    "old1234  offline\n"
).encode()
POLICY = b"showing=false\ninteractiveState=INTERACTIVE_STATE_AWAKE\nmIsShowing=false"
CALC = "com.coloros.calculator"
ACTIVITY = f"{CALC}/com.android.calculator2.Calculator"


@pytest.fixture(autouse=True)
def no_adb(monkeypatch):
    monkeypatch.setattr(android.subprocess, "run", Mock(side_effect=AssertionError("external I/O")))


@pytest.fixture
def transport(monkeypatch):
    png = io.BytesIO()
    Image.new("RGBA", (150, 300), "red").save(png, "PNG")
    replies = {
        ("devices", "-l"): DEVICES,
        ("get-serialno",): SERIAL.encode(),
        ("shell", "dumpsys", "window", "policy"): POLICY,
        ("shell", "dumpsys", "window", "displays"): f"mCurrentFocus=Window{{x u0 {ACTIVITY}}}".encode(),
        ("exec-out", "screencap", "-p"): png.getvalue(),
        ("shell", "am", "start", "-W", "-n", ACTIVITY): b"Status: ok",
    }
    sent = []

    def adb(*args, **kwargs):
        if args == ("devices", "-l"):
            return replies[args]
        assert args[:2] == ("-t", "11")
        args = args[2:]
        if args[:2] in (("shell", "input"), ("shell", "am")):
            sent.append(args[2:])
            if args[1] == "input":
                return b""
        if args[:4] == ("shell", "cmd", "package", "resolve-activity"):
            return f"priority=0\n{ACTIVITY}\n".encode() if args[-1] == CALC else b"No activity found"
        return replies[args]

    monkeypatch.setattr(android, "_adb", adb)
    return SimpleNamespace(device=android.AndroidDevice(SERIAL), replies=replies, sent=sent)


def test_list_and_select(transport):
    assert android.list_devices() == [
        {"serial": SERIAL, "model": "Pixel 8", "state": "device"},
        {"serial": "other", "model": "Phone", "state": "device"},
        {"serial": "usb1234", "model": "", "state": "unauthorized"},
        {"serial": "old1234", "model": "", "state": "offline"},
    ]
    for invalid in ("", None, "missing", "usb1234", "old1234"):
        with pytest.raises(RuntimeError):
            android.AndroidDevice(invalid)
    transport.replies[("devices", "-l")] = DEVICES + DEVICES
    with pytest.raises(RuntimeError):
        android.AndroidDevice(SERIAL)


def test_capture_and_actions(transport):
    d = transport.device
    frame = d.capture()
    assert frame.size == (150, 300)
    assert frame.mode == "RGB"
    assert d.foreground() == CALC
    d.open_app("计算器")
    d.tap(3, 4)
    d.swipe(10, 100, 10, 150, 250)
    d.key("home")
    assert transport.sent == [
        ("start", "-W", "-n", ACTIVITY),
        ("tap", "3", "4"),
        ("swipe", "10", "100", "10", "150", "250"),
        ("keyevent", "3"),
    ]


def test_no_model_supplied_shell_or_invalid_input(transport):
    d = transport.device
    d.capture()
    for method, args in [
        (d.tap, (-1, 25)), (d.tap, (1, 300)), (d.tap, (True, 1)), (d.tap, ("3", 2)),
        (d.swipe, (1, 2, 3, 4, 5001)), (d.key, ("3; echo test",)),
        (d.open_app, ("com.example/.MainActivity",)), (d.open_app, ("foo.bar; echo test",)),
        (d.open_app, ("foo.bar",)), (d.type_text, ("a\nb",)), (d.type_text, ("中文",)),
        (d.type_text, ("%s",)),
    ]:
        with pytest.raises(RuntimeError):
            method(*args)
    assert not transport.sent
    text = "I can't; echo $HOME & $(echo test)"
    d.type_text(text)
    assert shlex.split(transport.sent[-1][1]) == [text.replace(" ", "%s")]


@pytest.mark.parametrize("policy", [
    b"", POLICY.replace(b"showing=false", b"showing=true"),
    POLICY.replace(b"AWAKE", b"ASLEEP"), POLICY + b"\ninputRestricted=true",
])
def test_locked_or_unknown_fails_closed(transport, policy):
    transport.replies[("shell", "dumpsys", "window", "policy")] = policy
    with pytest.raises(RuntimeError, match="解锁"):
        transport.device.capture()
    with pytest.raises(RuntimeError, match="解锁"):
        transport.device.key("home")
    assert not transport.sent


def test_reused_transport_and_invalid_capture(transport):
    transport.replies[("exec-out", "screencap", "-p")] = b"invalid"
    with pytest.raises(RuntimeError, match="截图"):
        transport.device.capture()
    transport.replies[("get-serialno",)] = b"other"
    with pytest.raises(RuntimeError, match="变化"):
        transport.device.key("home")
    assert not transport.sent


def test_rotated_display_stops_tap(transport):
    transport.device.capture()
    transport.replies[("shell", "dumpsys", "window", "displays")] = (
        b"Display: mDisplayId=0 (organized)\ncur=300x150"
    )
    with pytest.raises(RuntimeError, match="方向"):
        transport.device.tap(10, 20)
    assert not transport.sent


def test_xianyu_launches_only_resolved_activity(transport, monkeypatch):
    activity = "com.taobao.idlefish/.MainActivity"
    transport.replies[("shell", "am", "start", "-W", "-n", activity)] = b"Status: ok"
    original = transport.device._shell

    def shell(*args):
        if args[:3] == ("cmd", "package", "resolve-activity"):
            assert args[-1] == "com.taobao.idlefish"
            return activity
        return original(*args)

    monkeypatch.setattr(transport.device, "_shell", shell)
    transport.device.open_app("闲鱼")
    assert transport.sent == [("start", "-W", "-n", activity)]


def test_app_aliases_use_validated_packages(transport, monkeypatch):
    monkeypatch.setitem(android.ANDROID_APP_PACKAGES, "alias", CALC)
    monkeypatch.setitem(android.ANDROID_APP_PACKAGES, "unsafe", "com.example; echo bad")
    transport.device.open_app("Alias")
    with pytest.raises(RuntimeError):
        transport.device.open_app("unsafe")
    assert transport.sent == [("start", "-W", "-n", ACTIVITY)]


def test_controls_only_usable_labels_in_foreground_app(transport):
    attrs = 'package="com.coloros.calculator" clickable="true" enabled="true" bounds="[0,20][20,40]"'
    elements = [
        f'<node {attrs} content-desc="  equals  "/>',
        f'<node {attrs} text="7"/>',
        f'<node {attrs} text="secret" password="true"/>',
        f'<node {attrs} text="other"/>'.replace(CALC, "com.example"),
        f'<node {attrs} text="hidden" visible-to-user="false"/>',
        f'<node {attrs} text="disabled"/>'.replace("true", "false"),
    ]
    cmd = ("exec-out", "uiautomator", "dump", "/dev/tty")
    transport.replies[cmd] = ("<hierarchy>" + "".join(elements) + "</hierarchy>log").encode()
    assert transport.device.controls() == [("equals", 10, 30), ("7", 10, 30)]
    transport.replies[cmd] = b"malformed"
    assert transport.device.controls() == []


def test_hidden_subprocess_and_private_errors(monkeypatch):
    monkeypatch.setattr(android, "_executable", lambda: "path/adb.exe")
    run = Mock(return_value=SimpleNamespace(returncode=1, stderr=b"private"))
    monkeypatch.setattr(android.subprocess, "run", run)
    with pytest.raises(RuntimeError) as exc:
        android.list_devices()
    assert "private" not in str(exc.value)
    assert run.call_args.args[0] == ["path/adb.exe", "devices", "-l"]
    assert run.call_args.kwargs["creationflags"] == getattr(subprocess, "CREATE_NO_WINDOW", 0)
    run.side_effect = subprocess.TimeoutExpired("private", 10)
    with pytest.raises(RuntimeError, match="超时"):
        android.list_devices()


def test_local_sdk_fallback(monkeypatch, tmp_path):
    monkeypatch.delenv("ANDROID_HOME", raising=False)
    monkeypatch.delenv("ANDROID_SDK_ROOT", raising=False)
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    exe = tmp_path / "Android" / "Sdk" / "platform-tools" / "adb.exe"
    exe.parent.mkdir(parents=True)
    exe.touch()
    assert android._executable() == str(exe)


def test_first_observation_wakes_nonsecure_phone_only(transport, monkeypatch):
    d = transport.device
    key = ("shell", "dumpsys", "window", "policy")
    transport.replies[key] = POLICY.replace(b"AWAKE", b"SLEEP") + b"\nsecure=false"
    shell = d._shell

    def wake(*args):
        if args == ("input", "keyevent", "KEYCODE_WAKEUP"):
            transport.replies[key] = POLICY
        return shell(*args)

    monkeypatch.setattr(d, "_shell", wake)
    assert d.foreground() == CALC
    transport.replies[key] = POLICY.replace(b"AWAKE", b"SLEEP") + b"\nsecure=false"
    with pytest.raises(RuntimeError, match="解锁"):
        d.foreground()
    assert transport.sent == [("keyevent", "KEYCODE_WAKEUP")]


def test_secure_lock_never_receives_input(transport):
    transport.replies[("shell", "dumpsys", "window", "policy")] = (
        POLICY.replace(b"showing=false", b"showing=true").replace(b"AWAKE", b"SLEEP") + b"\nsecure=true"
    )
    with pytest.raises(RuntimeError, match="安全锁屏"):
        transport.device.foreground()
    assert not transport.sent


@pytest.mark.parametrize(("attrs", "count"), [
    ('text=""', 0), ('text="推荐词" hint="推荐词"', 0), ('text="搜索热门" showing-hint-text="true"', 0),
    ('text="abc" hint="搜索"', 3), ('text="secret" password="true"', None),
])
def test_editor_exposes_count_not_placeholder_or_input(transport, attrs, count):
    cmd = ("exec-out", "uiautomator", "dump", "/dev/tty")
    transport.replies[cmd] = (
        f'<hierarchy><node package="{CALC}" class="android.widget.EditText" focused="true" '
        f'clickable="true" enabled="true" bounds="[10,20][90,40]" {attrs}/></hierarchy>'
    ).encode()
    assert transport.device.controls() == []
    assert transport.device.focused_editor == (None if count is None else (count, (10, 20, 90, 40)))
    transport.replies[cmd] = b"malformed"
    assert transport.device.controls() == []
    assert transport.device.focused_editor is None
