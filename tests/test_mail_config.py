"""Mailbox settings with synthetic credentials, no network and only temporary storage."""

import os
from pathlib import Path

import pytest

from allround.mail_config import MIB, MailConfig


def settings(**changes):
    return {
        "enabled": True, "address": "inbox@example.invalid", "password": "dummy-app-password",
        "code": "test_code", "senders": ["sender@example.invalid"], **changes,
    }


def test_missing_config_is_disabled_and_does_not_touch_disk(tmp_path):
    directory = tmp_path / "local"
    assert MailConfig.load(directory) == MailConfig()
    assert not directory.exists()


def test_attachment_defaults_and_legacy_update_preserve_credentials():
    before = MailConfig().edit(settings(allow_model=True, attachments=True), "live")
    assert before.public()["attachment_mb"] == 16
    assert before.public()["attachment_count"] == 5
    assert before.message_limit == 24 * MIB
    form = settings(allow_model=True, attachments=True, code="", password="")
    full = before.edit({**form, "attachment_mb": 100, "attachment_count": 50}, "live")
    assert full.attachment_limit == 100 * MIB
    assert full.message_limit == 150 * MIB and full.attachment_count == 50
    assert full.code == before.code and full.epoch == before.epoch
    assert full.edit(form, "live") == full
    assert full.edit({**form, "attachments": False}, "live").message_limit == 12 * MIB


@pytest.mark.parametrize("key,invalid", [
    ("attachment_mb", 0), ("attachment_mb", 101), ("attachment_mb", 16.5), ("attachment_mb", True),
    ("attachment_count", -1), ("attachment_count", 51), ("attachment_count", "5"), ("attachment_count", None),
])
def test_attachment_limits_are_bounded_in_save_and_test(key, invalid):
    for testing in (True, False):
        with pytest.raises(ValueError, match="附件"):
            MailConfig().edit(settings(**{key: invalid}), "live", test=testing)


@pytest.mark.skipif(os.name != "nt", reason="Windows DPAPI")
def test_dpapi_roundtrip_and_mode_isolation(tmp_path):
    local, live = tmp_path / "local", tmp_path / "live"
    first = MailConfig().edit(settings(), "local")
    first.save(local)
    assert MailConfig.load(local) == first
    raw = (local / "mail.dpapi").read_bytes()
    for secret in (first.address, first.password, first.code, first.epoch, first.senders[0]):
        assert secret.encode() not in raw

    live.mkdir()
    (live / "mail.dpapi").write_bytes(raw)
    with pytest.raises(OSError):
        MailConfig.load(live)

    second = MailConfig().edit(settings(
        allow_model=True, serial="test-usb", attachments=True, attachment_mb=37, attachment_count=11,
    ), "live")
    second.save(live)
    assert MailConfig.load(live) == second
    assert MailConfig.load(local) == first
    assert [p.name for p in live.iterdir()] == ["mail.dpapi"]


@pytest.mark.skipif(os.name != "nt", reason="Windows DPAPI")
def test_failed_atomic_replace_preserves_previous_settings(tmp_path, monkeypatch):
    directory = tmp_path / "local"
    first = MailConfig().edit(settings(), "local")
    first.save(directory)

    def fail_replace(self, target):
        assert target == directory / "mail.dpapi"
        raise PermissionError("test")

    monkeypatch.setattr(Path, "replace", fail_replace)
    with pytest.raises(PermissionError):
        first.edit(settings(password="replacement-password"), "local").save(directory)
    assert [p.name for p in directory.iterdir()] == ["mail.dpapi"]
    assert MailConfig.load(directory) == first


@pytest.mark.parametrize(("domain", "server_domain"), [
    ("qq.com", "qq.com"), ("foxmail.com", "qq.com"), ("163.com", "163.com"),
    ("googlemail.com", "gmail.com"), ("icloud.com", "mail.me.com"),
    ("example.invalid", "example.invalid"),
])
def test_provider_defaults(domain, server_domain):
    config = MailConfig().edit(settings(address=f"  TEST@{domain.upper()}  "), "local")
    assert config.address == f"test@{domain}"
    assert (config.host, config.port) == (f"imap.{server_domain}", 993)
    assert (config.smtp_host, config.smtp_port) == (f"smtp.{server_domain}", 465)


def test_public_settings_and_repr_never_expose_credentials_or_epoch():
    config = MailConfig().edit(settings(), "local")
    public = config.public()
    assert public["has_password"] and public["has_code"]
    assert not {"epoch", "password", "code"}.intersection(public)
    for secret in (config.epoch, config.password, config.code):
        assert secret not in repr(public) and secret not in repr(config)


@pytest.mark.parametrize("change", [
    {"address": "changed@example.invalid"}, {"host": "imap2.example.invalid"},
    {"smtp_host": "smtp2.example.invalid"}, {"port": 995}, {"smtp_port": 466},
])
def test_changed_account_or_endpoint_requires_fresh_password_even_for_test(change):
    original = MailConfig().edit(settings(), "local")
    for testing in (False, True):
        with pytest.raises(ValueError, match="授权码"):
            original.edit(settings(password="", **change), "local", test=testing)
    updated = original.edit(settings(password="new-fake-password", code="", **change), "local")
    assert updated.password != original.password and updated.epoch != original.epoch
    if "address" in change:
        assert not updated.code


def test_preserve_secrets_clear_code_and_restart_subscription():
    original = MailConfig().edit(settings(), "local")
    changed = original.edit(settings(password="  ", code="", reply=True), "local")
    assert changed.password == original.password and changed.code == original.code
    assert changed.epoch == original.epoch and changed.reply
    cleared = changed.edit(settings(password="", code="-"), "local")
    assert not cleared.code and not cleared.public()["has_code"]
    disabled = cleared.edit(settings(enabled=False, password="", code="", senders=[]), "local")
    enabled = disabled.edit(settings(password="", code=""), "local")
    assert enabled.epoch != original.epoch
    assert enabled.password == original.password


def test_allowlist_required_except_for_connection_check():
    data = settings(senders=[])
    with pytest.raises(ValueError, match="白名单"):
        MailConfig().edit(data, "local")
    assert MailConfig().edit(data, "local", test=True).senders == ()
    with pytest.raises(ValueError, match="授权码"):
        MailConfig().edit(settings(enabled=False, password=""), "local", test=True)
    normalized = MailConfig().edit(settings(senders=[
        "SENDER@example.invalid", " sender@example.invalid ", "other+tag@example.invalid",
    ]), "local")
    assert normalized.senders == ("sender@example.invalid", "other+tag@example.invalid")


@pytest.mark.parametrize("bad", [
    ["*@example.invalid"], ["name <a@example.invalid>"], ["a@example.invalid,other@example.invalid"],
    ["sender@example.invalid\r\nBcc: other@example.invalid"], ["name..name@example.invalid"],
    ["a@example.invalid"] * 101, "a@example.invalid", [None],
])
def test_no_invalid_or_wildcard_senders(bad):
    with pytest.raises(ValueError):
        MailConfig().edit(settings(senders=bad), "local")


def test_agent_settings_are_constrained_by_mode():
    data = settings(allow_model=True, serial="test-usb", attachments=True)
    with pytest.raises(ValueError, match="模型模式"):
        MailConfig().edit(data, "local")
    live = MailConfig().edit(data, "live")
    assert live.allow_model and live.attachments and live.serial == "test-usb"
    builtins = live.edit({**data, "allow_model": False}, "live")
    assert not builtins.allow_model and not builtins.attachments and not builtins.serial


def test_untrusted_metadata_and_proxy_fields_are_ignored():
    data = settings(
        epoch="forged", has_password=False, has_code=False, proxy="https://proxy.invalid",
        smtp_proxy="smtp.proxy.invalid", mode="live", target="android",
    )
    config = MailConfig().edit(data, "local")
    assert config.epoch != "forged"
    assert config.public()["has_password"] and config.public()["has_code"]
    assert config.host == "imap.example.invalid" and config.smtp_host == "smtp.example.invalid"
    assert not {"proxy", "smtp_proxy", "mode", "target"}.intersection(config.public())


@pytest.mark.parametrize("invalid", [
    {"host": "imap://server.invalid"}, {"host": "127.0.0.1"}, {"smtp_host": "smtp.example.invalid:465"},
    {"port": True}, {"port": 0}, {"smtp_port": 65536}, {"smtp_port": "465"},
    {"allow_model": 1}, {"reply": "true"}, {"attachments": 0}, {"enabled": None},
    {"code": "short"}, {"code": "dummy-app-password"}, {"code": "contains spaces"},
    {"serial": "bad device id", "allow_model": True}, {"password": "test\r\ninvalid"},
    {"address": "test\ud800@example.invalid"}, {"code": "test\udfffcode"},
])
def test_invalid_connection_and_control_fields(invalid):
    with pytest.raises(ValueError):
        MailConfig().edit(settings(**invalid), "live")
