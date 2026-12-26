"""Exercise the QR workflow with real PNG generation and simulated ADB responses."""

import base64
import re
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from unittest.mock import Mock, call

import pytest

from allround import android, phone_pairing
from allround.phone_registry import PhoneRegistry

ADDRESS = "192.168.1.35:37123"
PAIRING = "_adb-tls-pairing._tcp"


@pytest.fixture
def registry(tmp_path, monkeypatch):
    monkeypatch.setattr(android, "_adb", Mock(return_value=b"List of discovered mdns services\n"))
    monkeypatch.setattr(phone_pairing.segno, "make_qr", Mock(wraps=phone_pairing.segno.make_qr))
    return PhoneRegistry(tmp_path)


def start(registry):
    result = registry.handle({"action": "qr_start"})
    assert set(result) == {"session", "qr", "expires_in"} and result["expires_in"] == 120
    header, image = result["qr"].split(",", 1)
    assert header == "data:image/png;base64" and base64.b64decode(image).startswith(b"\x89PNG\r\n\x1a\n")
    payload = phone_pairing.segno.make_qr.call_args.args[0]
    service, code = re.fullmatch(r"WIFI:T:ADB;S:(studio-[a-z0-9]{10});P:([\w-]{16,});;", payload).groups()
    assert result["session"] not in payload and code not in repr(result)
    return {"action": "qr_poll", "session": result["session"]}, service, code


def test_match_only_the_scanned_qr_and_pair_once_over_stdin(registry, tmp_path, caplog):
    poll, service, code = start(registry)
    unrelated = (f"adb-other {PAIRING} {ADDRESS}\n"
                 f"{service}-extra {PAIRING} {ADDRESS}\n"
                 f"{service} _adb-tls-connect._tcp {ADDRESS}\n"
                 f"{service} {PAIRING} {ADDRESS} extra\n")
    found = f"{service}\t{PAIRING}.\t{ADDRESS}\r\n"
    android._adb.side_effect = [
        unrelated.encode(), (unrelated + found * 2).encode(),
        f"Enter pairing code: Successfully paired to {ADDRESS} [guid=adb-Example]\r\n".encode(),
    ]
    assert registry.handle(poll) == {"paired": False}
    assert registry.handle({**poll, "address": "10.0.0.1:9", "code": "123456"}) == {"paired": True}
    with pytest.raises(ValueError, match="失效"):
        registry.handle(poll)
    assert android._adb.call_args_list == [
        call("mdns", "services", timeout=5), call("mdns", "services", timeout=5),
        call("pair", ADDRESS, input_data=(code + "\n").encode(), timeout=15),
    ]
    assert code not in caplog.text and not list(tmp_path.iterdir())


@pytest.mark.parametrize("endpoint", ["127.0.0.1:5555", "8.8.8.8:5555", "10.0.0.1:0", "[::1]:123"])
def test_matching_service_must_still_have_a_private_ipv4_endpoint(registry, endpoint):
    poll, service, _ = start(registry)
    android._adb.return_value = f"{service} {PAIRING} {endpoint}\n".encode()
    with pytest.raises(ValueError, match="局域网"):
        registry.handle(poll)
    android._adb.assert_called_once_with("mdns", "services", timeout=5)


def test_ambiguous_pairing_service_is_rejected(registry):
    poll, service, _ = start(registry)
    android._adb.return_value = (
        f"{service} {PAIRING} {ADDRESS}\n{service} {PAIRING} 10.0.0.1:42001\n".encode()
    )
    with pytest.raises(ValueError, match="多台"):
        registry.handle(poll)
    assert android._adb.call_count == 1


def test_start_cancel_and_expiration_cannot_affect_another_session(registry, monkeypatch):
    now = Mock(return_value=30)
    monkeypatch.setattr(phone_pairing, "monotonic", now)
    old, service, code = start(registry)
    active, new_service, new_code = start(registry)
    assert active != old and service != new_service and code != new_code
    for invalid in [old, {"action": "qr_poll"}, {"action": "qr_poll", "session": []}]:
        with pytest.raises(ValueError, match="失效"):
            registry.handle(invalid)
    assert registry.handle({**old, "action": "qr_cancel"}) == {"cancelled": False}
    assert registry.handle(active) == {"paired": False}
    now.return_value = 150
    with pytest.raises(ValueError, match="失效"):
        registry.handle(active)
    assert android._adb.call_count == 1


@pytest.mark.parametrize("during_lookup", ["cancel", "replace", "expire"])
def test_invalidating_qr_during_mdns_lookup_prevents_pairing(registry, during_lookup, monkeypatch):
    now = Mock(return_value=0)
    monkeypatch.setattr(phone_pairing, "monotonic", now)
    poll, service, _ = start(registry)
    entered, release = Event(), Event()

    def lookup(*args, **kwargs):
        entered.set()
        assert release.wait(5)
        return f"{service} {PAIRING} {ADDRESS}".encode()

    android._adb.side_effect = lookup
    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(registry.handle, poll)
        try:
            assert entered.wait(5)
            assert registry.handle(poll) == {"paired": False}
            if during_lookup == "cancel":
                assert registry.handle({**poll, "action": "qr_cancel"}) == {"cancelled": True}
            elif during_lookup == "expire":
                now.return_value = 120
            else:
                replacement, _, _ = start(registry)
        finally:
            release.set()
        with pytest.raises(ValueError, match="失效"):
            pending.result(timeout=5)
    assert android._adb.call_count == 1
    if during_lookup == "replace":
        assert registry.handle({**replacement, "action": "qr_cancel"}) == {"cancelled": True}


@pytest.mark.parametrize("failure", ["mdns", "pair", "wrong-address"])
def test_adb_failures_revoke_code_and_never_echo_secrets(registry, failure, caplog):
    poll, service, code = start(registry)
    private = RuntimeError("private " + code)
    found = f"{service} {PAIRING} {ADDRESS}".encode()
    wrong = f"Successfully paired to 10.0.0.1:123 [guid=private-{code}]".encode()
    android._adb.side_effect = [private] if failure == "mdns" else [found, private if failure == "pair" else wrong]
    with pytest.raises(ValueError) as exc:
        registry.handle(poll)
    assert code not in str(exc.value) + caplog.text and "private" not in str(exc.value)
    with pytest.raises(ValueError, match="失效"):
        registry.handle(poll)
