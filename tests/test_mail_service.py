"""Mailbox → durable queue → simulated agents → outbound receipt. Never contacts a provider."""

import asyncio
import time
from contextlib import closing
from dataclasses import replace
from email.message import EmailMessage
from email.policy import SMTP

import pytest
from starlette.testclient import TestClient

from allround import mail_imap, mail_smtp
from allround.api import create_app
from allround.config import BASE_URL, Settings
from allround.mail_config import MIB, MailConfig
from allround.mail_service import MailService
from allround.mail_smtp import send_reply as build_reply
from allround.tasks import TaskStore
from allround.worker import Worker

OWNER = "me@example.org"
OTHER = "other@example.org"
FORM = dict(enabled=True, address="tasks@example.org", senders=[OWNER],
            password="dummy-mail-credential", code="", reply=True)
HEADERS = {"X-AllRound": "1", "X-AllRound-Mode": "local"}


def message(title, *, sender=OWNER, body="ignored", file=False, number=1):
    m = EmailMessage(policy=SMTP)
    m["From"] = sender
    m["To"] = FORM["address"]
    m["Reply-To"] = "not-whitelisted@example.org"
    m["Message-ID"] = f"<id{number}@example.org>"
    m["Subject"] = title
    m.set_content(body)
    if file:
        m.add_attachment(b"example", maintype="text", subtype="plain", filename="资料.txt")
    return m.as_bytes()


class Engine:
    version = "fake"

    def __init__(self):
        self.calls = []

    def screen_size(self):
        return None

    async def run(self, text, **kwargs):
        self.calls.append((text, kwargs))
        return "任务的最终结果"

    async def close(self):
        pass


class Inbox:
    def __init__(self, monkeypatch):
        self.inbox, self.sent, self.downloaded = [], [], []
        self.validity = 34
        monkeypatch.setattr(mail_imap, "poll", self.poll)
        monkeypatch.setattr(mail_imap, "fetch_message", self.fetch)
        monkeypatch.setattr(mail_smtp, "send_reply", lambda cfg, **params: self.sent.append(params))
        monkeypatch.setattr(mail_smtp, "check_smtp", lambda cfg: None)

    def poll(self, cfg, old):
        high = len(self.inbox)
        pairs = []
        if old and old[0] == self.validity:
            pairs = [(i + 1, self.inbox[i].split(b"\r\n\r\n")[0] + b"\r\n\r\n")
                     for i in range(old[1], high)][:20]
        return mail_imap.Batch(self.validity, high, pairs)

    def fetch(self, cfg, validity, uid):
        self.downloaded.append(uid)
        return self.inbox[uid - 1]


@pytest.fixture
def inbox(monkeypatch):
    return Inbox(monkeypatch)


@pytest.fixture
def service(tmp_path, inbox):
    settings = Settings(live=True, data_root=tmp_path)
    with closing(TaskStore(settings.data_dir / "tasks.sqlite3")) as store:
        worker = Worker(store, Engine(), 10)
        mail = MailService(settings, worker)
        mail.config = MailConfig().edit({**FORM, "allow_model": True, "serial": "test-serial"}, "live")
        worker.prepare_text = mail.prepare_text
        yield mail


async def wait_for_results(service):
    async with asyncio.timeout(3):
        while service.worker.busy:
            await asyncio.sleep(0.01)
    while pending := service.store.next_reply():
        await service.reply(pending)


def test_mailbox_routing_reconnect_and_receipts(inbox, service):
    async def run():
        cfg = service.config
        worker = service.worker
        worker.start()
        try:
            inbox.inbox.append(message("[任务] 历史", number=0))
            await service.receive(cfg)
            inbox.inbox.extend([
                message("[任务] 伪造", sender=OTHER),
                message("日常邮件"),
                message("[任务] 帮忙写提纲"),
                message("[任务] 帮忙写提纲"),
                message("任务", body="[手机] 计算 8 × 9", number=2),
                message("[任务] 【协同】", body="从手机读数写入电脑", number=3),
            ])
            await service.receive(cfg)
            await service.receive(cfg)
            await wait_for_results(service)
            assert len(inbox.sent) == 3 and inbox.downloaded == [6, 7]
            assert all(r["recipient"] == OWNER and r["result"] == "任务的最终结果" for r in inbox.sent)
            assert [r["message_id"] for r in inbox.sent] == [f"<id{i}@example.org>" for i in (1, 2, 3)]
            assert [t for t, _ in worker.engine.calls] == ["帮忙写提纲", "计算 8 × 9", "从手机读数写入电脑"]
            assert [d.get("target", "windows") for _, d in worker.engine.calls] == [
                "windows", "android", "cooperative"]
            assert worker.engine.calls[-1][1]["serial"] == "test-serial"
            assert all(not d["history"] for _, d in worker.engine.calls)
            assert service.store.mail_cursor(cfg.epoch) == (34, 7)
            inbox.validity += 1
            inbox.inbox.append(message("[任务] 忽略旧任务", number=4))
            await service.receive(cfg)
            assert service.store.mail_cursor(cfg.epoch) == (35, 8)
            assert not worker.busy
        finally:
            await worker.close()
    asyncio.run(run())


def test_attachments_and_retry_not_reexecution(inbox, service, monkeypatch):
    async def run():
        cfg = service.config = replace(service.config, attachments=True, code="examplecode")
        service.worker.start()
        try:
            await service.receive(cfg)
            inbox.inbox.extend([
                message("[任务] 口令缺失", file=True),
                message("[任务:examplecode] 整理资料", file=True, number=2),
            ])
            await service.receive(cfg)
            assert inbox.downloaded == [2]
            task, = service.store.list_recent()
            path = service.root / task["id"]
            assert (path / "input/资料.txt").read_bytes() == b"example"
            (path / "output/示例.png").write_bytes(b"example-png")
            sent = mail_smtp.send_reply

            def transient(*args, **kwargs):
                raise mail_smtp.RetryableMailError("发信服务器暂不可用。")

            monkeypatch.setattr(mail_smtp, "send_reply", transient)
            await wait_for_results(service)
            assert service.store.mail_job(task["id"])["attempts"] == 1
            assert service.store.next_reply() is None
            service.store.reply_state(task["id"], "pending", 0)
            monkeypatch.setattr(mail_smtp, "send_reply", sent)
            await wait_for_results(service)
            assert inbox.sent[0]["files"] == [("示例.png", b"example-png")]
            (text, _), = service.worker.engine.calls
            assert str(path / "input") in text and str(path / "output") in text
            assert "examplecode" not in text and "examplecode" not in str(task)
            assert service.store.mail_job(task["id"])["reply"] == "sent"
        finally:
            await service.worker.close()
    asyncio.run(run())


def test_custom_limit_round_trip_above_the_old_message_and_file_caps(inbox, service, monkeypatch):
    # Use both real MIME paths and the actual queue, but no SMTP/IMAP network access.
    def capture(cfg, receipt):
        assert receipt["To"] == OWNER
        inbox.sent.append([(p.get_filename(), len(p.get_payload(decode=True)))
                           for p in receipt.iter_attachments()])
        return ""

    monkeypatch.setattr(mail_smtp, "send_reply", build_reply)
    monkeypatch.setattr(mail_smtp, "_smtp", capture)

    async def run():
        cfg = service.config = replace(
            service.config, attachments=True, code="examplecode", attachment_mb=18, attachment_count=6
        )
        service.worker.start()
        try:
            await service.receive(cfg)
            m = EmailMessage(policy=SMTP)
            m["From"], m["Subject"] = OWNER, "[任务:examplecode] 整理附件"
            m.set_content("资料")
            for i in range(6):
                m.add_attachment(b"x" * (3 * MIB), maintype="application", subtype="pdf", filename=f"{i}.pdf")
            inbox.inbox.append(m.as_bytes())
            del m
            assert 12 * MIB < len(inbox.inbox[0]) <= cfg.message_limit
            await service.receive(cfg)
            task, = service.store.list_recent()
            folder = service.root / task["id"]
            for i in range(6):
                data = (folder / "input" / f"{i}.pdf").read_bytes()
                assert data == b"x" * (3 * MIB)
                (folder / "output" / f"{i}.pdf").write_bytes(data)
            await wait_for_results(service)
            assert inbox.sent == [[(f"{i}.pdf", 3 * MIB) for i in range(6)]]
            assert "6 个附件" in service.last_result
        finally:
            await service.worker.close()
    asyncio.run(run())


def test_over_limit_skips_input_and_only_returns_text_for_large_output(inbox, service):
    async def run():
        cfg = service.config = replace(service.config, attachments=True, attachment_mb=1)
        service.worker.start()
        try:
            await service.receive(cfg)
            m = EmailMessage(policy=SMTP)
            m["From"], m["Subject"] = OWNER, "[任务] 读取附件"
            m.set_content("资料")
            m.add_attachment(b"x" * (MIB + 1), maintype="text", subtype="plain", filename="input.txt")
            inbox.inbox.append(m.as_bytes())
            await service.receive(cfg)
            assert "超过 1 MiB" in service.last_result and not service.store.list_recent()
            inbox.inbox.append(message("[任务] 生成报告", number=2))
            await service.receive(cfg)
            task, = service.store.list_recent()
            (service.root / task["id"] / "output/report.txt").write_bytes(b"y" * (MIB + 1))
            await wait_for_results(service)
            assert not inbox.sent[0]["files"] and "未附带文件" in inbox.sent[0]["result"]
            assert "1 MiB" in service.last_result
        finally:
            await service.worker.close()
    asyncio.run(run())


def test_invalid_local_filename_cannot_block_later_tasks(inbox, service, monkeypatch):
    from allround import mail_files

    def broken_folder(*args):
        raise ValueError("sensitive file error")

    async def run():
        cfg = service.config = replace(service.config, attachments=True)
        service.worker.start()
        try:
            await service.receive(cfg)
            monkeypatch.setattr(mail_files, "prepare", broken_folder)
            inbox.inbox.extend([
                message("[任务] 整理资料", file=True),
                message("[任务] 查看屏幕尺寸", number=2),
            ])
            await service.receive(cfg)
            await wait_for_results(service)
            assert service.store.mail_cursor(cfg.epoch) == (34, 2)
            assert [text for text, _ in service.worker.engine.calls] == ["查看屏幕尺寸"]
            assert len(inbox.sent) == 1
        finally:
            await service.worker.close()
    asyncio.run(run())


def test_full_queue_and_config_change(inbox, service):
    async def run():
        cfg = service.config
        service.worker.start()
        try:
            await service.receive(cfg)
            inbox.inbox.append(message("[任务] 正常任务"))
            pending = [service.store.enqueue("test")["id"] for _ in range(50)]
            # Freeze claiming to inspect the exact queue boundary.
            original = service.store.claim
            service.store.claim = lambda: None
            assert await service.receive(cfg) == 5
            assert service.store.mail_cursor(cfg.epoch) == (34, 0)
            for uid in pending:
                service.store.cancel(uid)
            await service.receive(cfg)
            assert service.store.mail_cursor(cfg.epoch) == (34, 1)
            service.config = replace(cfg, senders=(OTHER,))
            service.store.claim = original
            service.worker.wake()
            await wait_for_results(service)
            assert not service.worker.engine.calls and not inbox.sent
            assert service.store.counts()["failed"] == 1
        finally:
            await service.worker.close()
    asyncio.run(run())


def test_mail_cursor_and_enqueue_rollback_and_restart(tmp_path):
    db = tmp_path / "example.db"
    job = dict(id="b" * 32, sender=OWNER, message_id="", files=False, reply=True, text="task",
               target="windows", serial="")
    with closing(TaskStore(db)) as store:
        assert not store.record_mail("e", 2, 4)
        with pytest.raises(ValueError):
            store.record_mail("e", 2, 5, {**job, "target": "android"})
        assert store.mail_cursor("e") == (2, 4)
        assert store.record_mail("e", 2, 5, job)
    with closing(TaskStore(db)) as store:
        store.recover()
        assert not store.record_mail("e", 2, 5, job)
        assert store.claim()["id"] == job["id"]
        store.finish(job["id"], "completed", result="ok")
        assert store.next_reply()["result"] == "ok"
        store.reply_state(job["id"], "sending")
    with closing(TaskStore(db)) as store:
        store.recover()
        assert not store.next_reply()
        assert store.mail_job(job["id"])["reply"] == "unknown"
        assert store.delete_conversation(job["id"])
        assert not store.record_mail("e", 2, 5, job)


def test_mail_api_and_background_worker(tmp_path, inbox, monkeypatch):
    settings = Settings(live=False, data_root=tmp_path)
    monkeypatch.setattr("allround.mail_service._INTERVAL", 0.05)
    engine = Engine()
    with TestClient(create_app(settings, engine=engine), base_url=BASE_URL, headers=HEADERS) as client:
        assert not client.get("/api/mail").json()["enabled"]
        assert client.get("/api/mail", headers={"X-AllRound": ""}).status_code == 403
        assert client.get("/api/mail", headers={"X-AllRound-Mode": "live"}).status_code == 409
        assert client.post("/api/mail", json={**FORM, "senders": []}).status_code == 400
        assert client.post("/api/mail", json={**FORM, "allow_model": True}).status_code == 400
        assert client.post("/api/mail/test", json=FORM).status_code == 200
        assert not client.get("/api/mail").json()["has_password"]
        res = client.post("/api/mail", json=FORM)
        assert res.status_code == 200 and res.json()["has_password"]
        assert FORM["password"] not in res.text
        for _ in range(100):
            if "收件正常" in client.get("/api/mail").json()["status"]:
                break
            time.sleep(0.01)
        else:
            pytest.fail("mail service did not baseline")
        inbox.inbox.extend([
            message("[任务] 不允许自由文字"), message("[任务] [手机] 打开记事本"),
            message("[任务] 检查运行环境", number=2),
        ])
        for _ in range(100):
            if engine.calls:
                break
            time.sleep(0.02)
        assert [t for t, _ in engine.calls] == ["检查运行环境"]
        assert client.get("/api/status").json()["mode"] == "local"
        assert FORM["password"] not in client.get("/api/mail").text
    inbox.inbox.append(message("[任务] 查看屏幕尺寸", number=3))
    with TestClient(create_app(settings, engine=engine), base_url=BASE_URL, headers=HEADERS) as client:
        assert client.get("/api/mail").json()["has_password"]
        for _ in range(100):
            if len(engine.calls) == 2:
                break
            time.sleep(0.02)
        assert [t for t, _ in engine.calls] == ["检查运行环境", "查看屏幕尺寸"]
        assert client.post("/api/mail", json={**FORM, "enabled": False, "password": ""}).is_success
        assert not client.get("/api/mail").json()["enabled"]
