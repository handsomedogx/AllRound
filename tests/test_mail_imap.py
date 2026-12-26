import imaplib
import ssl
import traceback
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import MagicMock, call

import pytest

from allround.mail_config import MIB, MailConfig
from allround.mail_imap import Batch, MailError, fetch_message, poll


@pytest.fixture
def inbox(monkeypatch):
    config = SimpleNamespace(
        host="imap.qq.com", port=993, address="tasks@example.invalid", password="dummy-token",
        message_limit=MailConfig().message_limit,
    )
    connect = MagicMock()
    client = connect.return_value.__enter__.return_value
    client.login.return_value = client.select.return_value = client.xatom.return_value = ("OK", [])
    client.response.side_effect = lambda name: (name, [{"UIDVALIDITY": b"42", "UIDNEXT": b"501"}[name]])
    monkeypatch.setattr(imaplib, "IMAP4_SSL", connect)
    return config, connect, client


@pytest.mark.parametrize("cursor", [None, (7, 10), (42, 500)])
def test_baseline_or_unchanged_only_reads_metadata(inbox, cursor):
    config, connect, client = inbox
    assert poll(config, cursor) == Batch(42, 500, [])
    assert connect.call_args.args == (config.host, 993)
    assert 0 < connect.call_args.kwargs["timeout"] <= 30
    context = connect.call_args.kwargs["ssl_context"]
    assert context.verify_mode == ssl.CERT_REQUIRED and context.check_hostname
    client.login.assert_called_once_with(config.address, config.password)
    client.select.assert_called_once_with("INBOX", readonly=True)
    client.xatom.assert_not_called()
    client.uid.assert_not_called()
    connect.return_value.__exit__.assert_called_once()


def test_netease_identifies_before_readonly_select(inbox):
    config, _, client = inbox
    config.host = "imap.163.com"
    client.response.side_effect = lambda name: (name, [b"1"])
    assert poll(config, None) == Batch(1, 0, [])
    assert [c[0] for c in client.method_calls[:3]] == ["login", "xatom", "select"]
    command, ident = client.xatom.call_args.args
    assert command == "ID" and "AllRound" in ident
    assert config.address not in ident and config.password not in ident


def test_sparse_uids_reordered_folded_headers_and_snapshot_bounds(inbox):
    config, _, client = inbox
    folded = b"From: A\r\n <a@example.invalid>\r\nSubject: one\r\n two\r\n\r\n"
    client.uid.side_effect = [
        ("OK", [b"500 401 1 401 501"]),
        ("OK", [
            (b"2 (BODY[HEADER]<0> {3}", b"abc"), b" UID 500)",
            b"3 (FLAGS (\\Seen))",
            (b"1 (UID 401 BODY[HEADER]<0> {51}", folded), b")",
        ]),
    ]
    assert poll(config, (42, 400)) == Batch(42, 500, [(401, folded), (500, b"abc")])
    assert client.uid.call_args_list == [
        call("SEARCH", None, "UID", "401:500"),
        call("FETCH", "401,500", "(UID BODY.PEEK[HEADER]<0.32769>)"),
    ]


def test_only_first_twenty_and_skip_oversized_header(inbox):
    config, _, client = inbox
    uids = list(range(1, 450, 20))
    parts = []
    for uid in uids[:20]:
        header = b"x" * (32769 if uid == 1 else 32768)
        parts.extend([(f"1 (UID {uid} BODY[HEADER]".encode(), header), b")"])
    client.uid.side_effect = [
        ("OK", [" ".join(map(str, reversed(uids))).encode()]),
        ("OK", parts),
    ]
    batch = poll(config, (42, 0))
    assert [uid for uid, _ in batch.messages] == uids[:20]
    assert client.uid.call_args.args[1] == ",".join(map(str, uids[:20]))
    assert batch.messages[0][1] == b"" and len(batch.messages[1][1]) == 32768
    assert batch.high == 500


def test_deleted_range_does_not_fetch(inbox):
    config, _, client = inbox
    client.uid.return_value = ("OK", [b""])
    assert poll(config, (42, 15)) == Batch(42, 500, [])
    client.uid.assert_called_once_with("SEARCH", None, "UID", "16:500")


@pytest.mark.parametrize("responses", [
    [("NO", [b"dummy-token"])],
    [("OK", [None])],
    [("OK", [b"120"]), ("NO", [b"dummy-token"])],
    [("OK", [b"120"]), ("OK", [None])],
    [("OK", [b"120"]), ("OK", [(b"4 (UID 121", b"abc")])],
])
def test_failed_or_incomplete_fetch_never_advances_cursor(inbox, responses):
    config, _, client = inbox
    client.uid.side_effect = responses
    with pytest.raises(MailError) as caught:
        poll(config, (42, 100))
    assert config.password not in str(caught.value)


@pytest.mark.parametrize("value", [None, b"0", b"bad"])
def test_invalid_mailbox_metadata(inbox, value):
    config, _, client = inbox
    client.response.side_effect = lambda name: (name, [value])
    with pytest.raises(MailError):
        poll(config, None)
    client.uid.assert_not_called()


@pytest.mark.parametrize(
    "fault", [ssl.SSLCertVerificationError, TimeoutError, OSError, imaplib.IMAP4.error]
)
def test_never_exposes_server_or_login_details(inbox, fault):
    config, _, client = inbox
    client.login.side_effect = fault(config.password)
    with pytest.raises(MailError) as caught:
        poll(config, None)
    assert config.password not in "".join(traceback.format_exception(caught.value))
    assert caught.value.__context__ is None


def test_message_fetch_separate_readonly_session_preserves_bytes(inbox):
    config, connect, client = inbox
    raw = b"Subject: test\r\nContent-Type: application/octet-stream\r\n\r\n\x00\xff\r\n"
    client.uid.return_value = ("OK", [(b"9 (UID 482 BODY[]<0> {67}", raw), b")"])
    assert poll(config, None) == Batch(42, 500, [])
    assert fetch_message(config, 42, 482) == raw
    assert connect.call_count == 2
    assert client.select.call_args_list == [call("INBOX", readonly=True)] * 2
    client.uid.assert_called_once_with("FETCH", "482", "(UID BODY.PEEK[]<0.12582913>)")


@pytest.mark.parametrize("size", [None, 12582912, 12582913])
def test_message_deleted_or_size_boundary(inbox, size):
    config, _, client = inbox
    parts = [None] if size is None else [(b"1 (UID 2 BODY[]", b"z" * size), b")"]
    client.uid.return_value = ("OK", parts)
    value = fetch_message(config, 42, 2)
    if size == 12582912:
        assert len(value) == size
    else:
        assert value is None


def test_message_requires_same_mailbox(inbox):
    config, _, client = inbox
    with pytest.raises(MailError):
        fetch_message(config, 41, 2)
    client.uid.assert_not_called()


@pytest.mark.parametrize(("mb", "wire_mb"), [(1, 12), (16, 24), (32, 48), (100, 150)])
def test_fetch_uses_configured_wire_budget(inbox, mb, wire_mb):
    _, _, client = inbox
    cfg = MailConfig(host="imap.example.invalid", attachments=True, attachment_mb=mb)
    client.uid.return_value = ("OK", [(b"1 (UID 2 BODY[]", b"content"), b")"])
    assert fetch_message(cfg, 42, 2) == b"content"
    client.uid.assert_called_once_with("FETCH", "2", f"(UID BODY.PEEK[]<0.{wire_mb * MIB + 1}>)")


def test_message_network_failure_is_retryable(inbox):
    config, _, client = inbox
    client.uid.side_effect = TimeoutError(config.password)
    with pytest.raises(MailError, match="超时"):
        fetch_message(config, 42, 2)


def test_imaplib_wire_commands_and_literal_handling(monkeypatch):
    # Exercise the real stdlib parser and ID extension with an in-memory transcript.
    config = SimpleNamespace(host="imap.163.com", port=993, address="test@example.invalid", password="test")
    header = b"Subject: first\r\n second\r\n\r\n"
    sock = MagicMock()
    sock.makefile.return_value = BytesIO(
        b"* OK ready\r\n* CAPABILITY IMAP4rev1 ID\r\nA0 OK capabilities\r\n"
        b"A1 OK logged in\r\n* ID NIL\r\nA2 OK id\r\n"
        b"* 1 EXISTS\r\n* OK [UIDVALIDITY 42] valid\r\n* OK [UIDNEXT 51] next\r\n"
        b"A3 OK [READ-ONLY] examined\r\n"
        b"* SEARCH 50\r\nA4 OK searched\r\n"
        b"* 1 FETCH (BODY[HEADER]<0> {%d}\r\n%s UID 50)\r\nA5 OK fetched\r\n"
        b"* BYE closing\r\nA6 OK logout\r\n" % (len(header), header)
    )
    monkeypatch.setattr(imaplib.IMAP4_SSL, "_create_socket", lambda self, timeout: sock)
    monkeypatch.setattr(imaplib, "Commands", imaplib.Commands.copy())
    monkeypatch.setattr(imaplib, "Int2AP", lambda _: b"A")
    assert poll(config, (42, 5)) == Batch(42, 50, [(50, header)])
    sent = [c.args[0] for c in sock.sendall.call_args_list]
    assert sent[2].startswith(b"A2 ID ")
    assert sent[3:] == [
        b"A3 EXAMINE INBOX\r\n",
        b"A4 UID SEARCH UID 6:50\r\n",
        b"A5 UID FETCH 50 (UID BODY.PEEK[HEADER]<0.32769>)\r\n",
        b"A6 LOGOUT\r\n",
    ]
