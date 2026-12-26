"""Run the real receiver, queue, attachment directories and replies against in-memory endpoints."""

import asyncio
import io
import json
from dataclasses import replace
from unittest.mock import AsyncMock, call
from uuid import UUID

import pytest
from PIL import Image

from allround.task_files import MIB
from allround.wechat_client import WeChatError
from test_wechat_service import CFG, batch, client as client, item, message, running, service, until

FILES = replace(CFG, attachments=True, attachment_mb=1, attachment_count=2)
PHOTO = {"type": 2, "image_item": {"media": {"encrypt_query_param": "private-url"}}}
DOCUMENT = {"type": 4, "file_item": {"file_name": "资料.txt", "media": {"aes_key": "private-key"}}}


def _png():
    buf = io.BytesIO()
    Image.new("RGB", (1600, 800), (120, 180, 230)).save(buf, "PNG")
    return buf.getvalue()


PNG = _png()


@pytest.fixture
def media(client):
    client.download = AsyncMock(return_value=PNG)
    client.send_file = AsyncMock()
    return client


def _incoming(number, *items, **kwargs):
    return message(message_id=number, context_token=f"ctx-{number}", item_list=list(items), **kwargs)


def _output(app):
    active, = app.store.list_recent(status="running")
    return app.root / active["id"] / "output"


def _check_preview(operation):
    frame, = operation.kwargs["attachment_images"]
    assert (frame.width, frame.height) == (1280, 640)
    with Image.open(io.BytesIO(frame.jpeg_bytes)) as preview:
        assert preview.format == "JPEG" and preview.size == (frame.width, frame.height)


def test_photo_acknowledged_once_then_next_instruction_sees_it_and_replies_in_its_own_context(
    tmp_path, media,
):
    async def check():
        app = service(tmp_path, FILES)
        photo = _incoming(1, PHOTO)
        media.incoming.put_nowait(batch(photo, photo))
        async with running(app):
            await until(lambda: media.send.await_count)
            receipt, = app.store.list_recent()
            assert receipt["status"] == "completed" and "已收到" in receipt["result"]
            assert not app.worker.busy and not app.store.wechat_files(receipt["id"])
            app.worker.engine.run.assert_not_awaited()
            media.progress.assert_not_awaited()
            media.send_file.assert_not_awaited()
            assert media.send.await_args.args[3:5] == ("ctx-1", receipt["result"])
            source = app.root / receipt["id"]
            original = source / "input" / "图片-1.png"
            assert original.read_bytes() == PNG
            (source / "output" / "上轮文件.txt").write_bytes(b"must not be returned")

            async def execute(*args, **kwargs):
                out = _output(app)
                (out / "a.txt").write_bytes(b"report")
                (out / "b.png").write_bytes(PNG)
                return "已生成两份成果。"

            app.worker.engine.run.side_effect = execute
            request = _incoming(2, item("把上一张图做成报告和配图"))
            media.incoming.put_nowait(batch(photo, request, request, cursor="next"))
            await until(lambda: media.send.await_count >= 2)
            task, previous = app.store.list_recent()
            assert previous["id"] == receipt["id"]
            assert task["status"] == "completed" and task["conversation_id"] == receipt["conversation_id"]
            assert app.store.wechat_inputs(task["id"]) == [receipt["id"]]
            assert app.store.wechat_cursor(CFG.epoch) == "next"
            media.download.assert_awaited_once_with(PHOTO, MIB)
            app.worker.engine.run.assert_awaited_once()
            operation = app.worker.engine.run.await_args
            _check_preview(operation)
            assert not operation.kwargs["history"]  # The acknowledgement isn't another user instruction.
            prompt, = operation.args
            assert prompt.startswith("把上一张图做成报告和配图")
            assert json.dumps(str(original), ensure_ascii=False) in prompt
            assert str(app.root / task["id"] / "output") in prompt
            assert "上轮文件" not in prompt and "private-url" not in prompt
            run_id = str(UUID(task["id"]))
            address = (CFG.base_url, CFG.token, CFG.owner, "ctx-2")
            assert media.send_file.await_args_list == [
                call(*address, "a.txt", b"report", run_id), call(*address, "b.png", PNG, run_id),
            ]
            assert media.send.await_args == call(
                *address, "已生成两份成果。", "allround-" + task["id"], run_id=run_id,
            )
            assert app.store.wechat_reply(CFG.epoch) is None

        # Persisted message IDs also prevent a second upload after a receiver restart.
        media.incoming.put_nowait(batch(photo, request, cursor="resumed"))
        async with running(service(tmp_path, FILES)) as resumed:
            await until(lambda: resumed.store.wechat_cursor(CFG.epoch) == "resumed")
            resumed.worker.engine.run.assert_not_awaited()
            assert media.download.await_count == 1 and media.send.await_count == 2
            assert media.send_file.await_count == 2

    asyncio.run(check())


def test_text_image_and_document_share_one_turn_and_new_chat_isolates_them(tmp_path, media):
    async def check():
        media.download.side_effect = [PNG, b"source document"]
        media.incoming.put_nowait(batch(_incoming(1, PHOTO, item("根据材料描述图片"), DOCUMENT)))
        async with running(service(tmp_path, FILES)) as app:
            await until(lambda: media.send.await_count)
            task, = app.store.list_recent()
            assert task["status"] == "completed" and task["text"] == "根据材料描述图片"
            assert app.store.wechat_inputs(task["id"]) == [task["id"]]
            assert media.download.await_args_list == [call(PHOTO, MIB), call(DOCUMENT, MIB - len(PNG))]
            first = app.worker.engine.run.await_args
            _check_preview(first)
            prompt, = first.args
            assert "图片-1.png" in prompt and "资料.txt" in prompt and "private-key" not in prompt
            assert (app.root / task["id"] / "input" / "资料.txt").read_bytes() == b"source document"
            media.incoming.put_nowait(batch(
                _incoming(2, item("/new")), _incoming(3, item("开始另一件事")), cursor="next",
            ))
            await until(lambda: media.send.await_count >= 3)
            latest, reset, initial = app.store.list_recent()
            assert initial["id"] == task["id"]
            assert latest["conversation_id"] == reset["conversation_id"] != task["conversation_id"]
            assert not app.store.wechat_inputs(latest["id"])
            assert app.worker.engine.run.await_count == 2
            last = app.worker.engine.run.await_args
            assert not last.kwargs.get("attachment_images")
            assert "资料.txt" not in last.args[0] and task["id"] not in last.args[0]
            assert all(turn["id"] != task["id"] for turn in last.kwargs["history"])
            media.send_file.assert_not_awaited()

    asyncio.run(check())


@pytest.mark.parametrize("fault", ["download", "image", "count", "size", "name"])
def test_incoming_attachment_failure_never_executes_the_accompanying_text(tmp_path, media, fault):
    async def check():
        items = [PHOTO, DOCUMENT]
        if fault == "download":
            media.download.side_effect = [PNG, WeChatError("private-network-error")]
        elif fault == "image":
            media.download.return_value = b"private-malformed-image"
        elif fault == "count":
            items.append(PHOTO)
        elif fault == "size":
            media.download.side_effect = [PNG, b"x" * (MIB - len(PNG) + 1)]
        else:
            items = [{"type": 4, "file_item": {"file_name": "../escape.txt"}}]
        packet = _incoming(1, *items, item("务必执行这条文字"))
        media.incoming.put_nowait(batch(packet, packet))
        async with running(service(tmp_path, FILES)) as app:
            await until(lambda: media.send.await_count)
            app.worker.engine.run.assert_not_awaited()
            media.send_file.assert_not_awaited()
            if fault in ("name", "count"):
                media.download.assert_not_awaited()
            elif fault in ("size", "download"):
                assert media.download.await_args_list == [call(PHOTO, MIB), call(DOCUMENT, MIB - len(PNG))]
            failed, = app.store.list_recent()
            assert not app.store.wechat_inputs(failed["id"]) and not app.store.wechat_files(failed["id"])
            assert not (app.root / failed["id"]).exists()
            assert "未执行" in media.send.await_args.args[4] and media.send.await_args.args[3] == "ctx-1"
            assert "private-" not in str(failed) + repr(media.send.await_args) + str(app.public())
            assert app.store.wechat_cursor(CFG.epoch) == "new-cursor"

    asyncio.run(check())


def test_incoming_photo_acknowledged_during_live_progress_without_interrupting_worker(tmp_path, media):
    async def check():
        release = asyncio.Event()
        cancelled = asyncio.Event()

        async def execute(*args, **kwargs):
            try:
                await release.wait()
            except asyncio.CancelledError:
                cancelled.set()
                raise
            return "第一轮正常结束"

        app = service(tmp_path, FILES)
        app.worker.engine.run.side_effect = execute
        media.incoming.put_nowait(batch(_incoming(1, item("整理文件，处理完成后告诉我"))))
        async with running(app):
            await until(lambda: ("typing", True) in media.timeline and app.worker.engine.run.await_count)
            active, = app.store.list_recent()
            media.incoming.put_nowait(batch(_incoming(2, PHOTO), cursor="upload"))
            await until(lambda: media.send.await_count)
            original, = app.store.list_recent(status="running")
            receipt, = app.store.list_recent(status="completed")
            assert original["id"] == active["id"] and original["status"] == "running"
            assert receipt["status"] == "completed" and receipt["conversation_id"] == active["conversation_id"]
            assert media.send.await_args.args[3] == "ctx-2" and "已收到" in media.send.await_args.args[4]
            assert not app.store.wechat_inputs(active["id"])  # Never attach a later photo retroactively.
            assert not cancelled.is_set() and not app.worker.stopping_id and app.worker.busy
            assert ("typing", False) not in media.timeline
            release.set()
            await until(lambda: media.send.await_count >= 2)
            app.worker.engine.run.assert_awaited_once()
            assert media.send.await_args.args[3:5] == ("ctx-1", "第一轮正常结束")
            assert app.store.get(active["id"])["status"] == "completed"

    asyncio.run(check())


def test_recent_documents_use_combined_budget_and_do_not_replay_older_turns(tmp_path, media):
    async def check():
        media.download.side_effect = [b"x" * MIB, b"more recent"]
        media.incoming.put_nowait(batch(
            _incoming(1, DOCUMENT), _incoming(2, DOCUMENT), _incoming(3, item("查看我的最新资料")),
        ))
        async with running(service(tmp_path, FILES)) as app:
            await until(lambda: media.send.await_count >= 3)
            work, second, first = app.store.list_recent()
            assert app.store.wechat_inputs(work["id"]) == [first["id"], second["id"]]
            app.worker.engine.run.assert_awaited_once()
            operation = app.worker.engine.run.await_args
            assert not operation.kwargs.get("attachment_images")
            assert not operation.kwargs["history"]
            prompt, = operation.args
            assert second["id"] in prompt and first["id"] not in prompt and "资料.txt" in prompt
            assert "超出限制" in prompt
            media.send_file.assert_not_awaited()

    asyncio.run(check())


@pytest.mark.parametrize("fault", ["output-count", "output-size", "send", "execution"])
def test_outgoing_limits_and_uncertain_upload_preserve_text_without_duplicate_delivery(tmp_path, media, fault):
    async def check():
        app = service(tmp_path, FILES)

        async def execute(*args, **kwargs):
            out = _output(app)
            (out / "a.txt").write_bytes(b"report")
            if fault == "output-count":
                (out / "b.txt").write_bytes(b"b")
                (out / "c.txt").write_bytes(b"c")
            elif fault == "output-size":
                (out / "b.txt").write_bytes(b"x" * MIB)
            elif fault == "execution":
                raise RuntimeError("执行失败")
            return "任务完成"

        app.worker.engine.run.side_effect = execute
        if fault == "send":
            media.send_file.side_effect = WeChatError("private-network-error")
        request = _incoming(1, item("制作并返回报告"))
        media.incoming.put_nowait(batch(request, request))
        async with running(app):
            await until(lambda: media.send.await_count)
            media.send.assert_awaited_once()
            assert media.send_file.await_count == int(fault == "send")
            reply = media.send.await_args.args[4]
            assert "private-" not in reply + str(app.public())
            if fault == "execution":
                assert "执行失败" in reply
            else:
                assert "任务完成" in reply and "附件" in reply
            assert app.store.wechat_reply(CFG.epoch) is None

    asyncio.run(check())


@pytest.mark.parametrize("disabled", [False, True])
def test_disabled_or_untrusted_media_does_not_download_or_run_text(tmp_path, media, disabled):
    async def check():
        cfg = replace(FILES, attachments=not disabled)
        changes = {} if disabled else {"from_user_id": "other"}
        media.incoming.put_nowait(batch(_incoming(1, item("执行操作"), PHOTO, **changes)))
        async with running(service(tmp_path, cfg)) as app:
            await until(lambda: app.store.wechat_cursor(CFG.epoch) == "new-cursor")
            assert not app.store.list_recent()
            app.worker.engine.run.assert_not_awaited()
            media.download.assert_not_awaited()
            media.send.assert_not_awaited()

    asyncio.run(check())
