"""Exercise the console, durable queue and file lifecycle without touching the desktop."""

import base64
import io
import json
import os

import pytest
from PIL import Image
from test_console import TestDesktop, client_for, submit, wait_for

from allround import task_files


class Desktop(TestDesktop):
    def __init__(self):
        super().__init__()
        self.images = []

    async def run(self, text, *, attachment_images=(), **kwargs):
        self.images.append(attachment_images)
        await super().run(text, **kwargs)
        return "完成"


def upload(name="文档.txt", data=b"private contents"):
    return {"name": name, "data": base64.b64encode(data).decode("ascii")}


def png():
    buf = io.BytesIO()
    Image.new("RGB", (1600, 800), "blue").save(buf, "PNG")
    return buf.getvalue()


def test_upload_metadata_images_and_retry_isolation(tmp_path):
    desktop = Desktop()
    document, photo = b"private contents" * 3000, png()
    attachments = [upload("z.txt", document), upload("a.png", photo)]
    meta = [{"name": "z.txt", "size": len(document)}, {"name": "a.png", "size": len(photo)}]
    body = {"text": "根据文档描述图片", "attachments": attachments}
    root = tmp_path / "live/web-files"
    with client_for(tmp_path, desktop, live=True) as client:
        response = client.post("/api/tasks", json=body)
        assert response.status_code == 202, response.text
        task = response.json()
        task_id = task["id"]
        path = f"/api/tasks/{task_id}"
        address = f"/api/conversations/{task_id}"
        finished = wait_for(client, path, "completed")
        for turn in (task, finished, client.get(address).json()["tasks"][0],
                     client.get("/api/tasks").json()["tasks"][0]):
            assert turn["text"] == body["text"] and turn["attachments"] == meta
            assert "sha256" not in str(turn) and "web-files" not in str(turn)
            assert attachments[0]["data"] not in str(turn) and "private contents" not in str(turn)
        folder = root / task_id / "input"
        assert (folder / "z.txt").read_bytes() == document
        assert (folder / "a.png").read_bytes() == photo
        prompt, = desktop.executed
        assert prompt.startswith(body["text"]) and "private contents" not in prompt
        assert json.dumps([str(folder / "z.txt"), str(folder / "a.png")], ensure_ascii=False) in prompt
        frame, = desktop.images[0]
        assert (frame.width, frame.height) == (1280, 640)
        assert frame.jpeg_bytes.startswith(b"\xff\xd8")
        after = client.post("/api/tasks", json={"text": "下一任务", "conversation_id": task_id}).json()
        wait_for(client, "/api/tasks/" + after["id"], "completed")
        assert desktop.executed[-1] == "下一任务" and not desktop.images[-1]

    # A restarted queue copies the verified originals, never reuses the previous job's folder.
    with client_for(tmp_path, Desktop(), live=True) as client:
        retry = client.post(path + "/retry", json={}).json()
        assert retry["attachments"] == meta and retry["conversation_id"] == task_id
        wait_for(client, "/api/tasks/" + retry["id"], "completed")
        assert (root / retry["id"] / "input/a.png").read_bytes() == photo
        (folder / "z.txt").write_bytes(b"x" * len(document))
        rejected = client.post(path + "/retry", json={})
        assert rejected.status_code == 400 and "重新上传" in rejected.json()["error"]
        assert client.post(address + "/delete", json={"confirm": True}).is_success
        assert not list(root.iterdir())


def test_invalid_uploads_never_run_text_or_leave_originals(tmp_path):
    desktop = Desktop()
    with client_for(tmp_path, desktop, live=True) as client:
        for files in (
            None, {}, "text", [None], [{}], [{"name": "a.txt", "data": 42}],
            [{"name": "a.txt", "data": "%%"}], [upload(data=b"")], [upload("bad.png")],
            [upload("wrong.jpg", png())], [upload("../a.txt")], [upload("C:\\a.txt")],
            [upload("file.txt:bad.txt")], [upload("nul.txt")], [upload("bad.exe")],
            [upload("File.txt"), upload("file.txt")], [upload(f"{i}.txt") for i in range(6)],
        ):
            response = client.post("/api/tasks", json={"text": "请求", "attachments": files})
            assert response.status_code == 400 and "private" not in response.text
        body = {"text": "请求", "attachments": [upload()]}
        assert client.post("/api/tasks", json=body | {"text": " "}).status_code == 400
        for edit in (
            {"text": "打开计算器"}, {"text": "测试任务链路"}, {"text": "测试视觉模型"},
            {"target": "android", "serial": "USB"}, {"target": "cooperative", "serial": "USB"},
            {"serial": "USB"},
        ):
            assert client.post("/api/tasks", json=body | edit).status_code == 422
        missing = body | {"conversation_id": "a" * 32}
        assert client.post("/api/tasks", json=missing).status_code == 400
        assert not client.get("/api/tasks").json()["tasks"]
        assert not list((tmp_path / "live/web-files").iterdir())
        assert not desktop.executed
    with client_for(tmp_path, Desktop()) as client:
        assert client.post("/api/tasks", json=body).status_code == 422


def test_combined_size_limit(tmp_path):
    desktop = Desktop()
    half = b"x" * (8 * task_files.MIB)
    body = {"text": "合并内容", "attachments": [upload("1.txt", half), upload("2.txt", half + b"x")]}
    with client_for(tmp_path, desktop, live=True) as client:
        response = client.post("/api/tasks", json=body)
        assert response.status_code == 400 and "16 MiB" in response.json()["error"]
        assert not desktop.executed and not client.get("/api/tasks").json()["tasks"]


@pytest.mark.parametrize("missing", [True, False])
def test_restart_protects_queued_files_and_expiry_prevents_empty_retries(tmp_path, missing):
    desktop = Desktop()
    with client_for(tmp_path, desktop, live=True) as client:
        submit(client, "检查运行环境")
        assert desktop.started.wait(1)
        body = {"text": "检查上传内容", "attachments": [upload()]}
        task_id = client.post("/api/tasks", json=body).json()["id"]
        path = f"/api/tasks/{task_id}"
        store = client.app.state.worker.store
        root = store.web_root
        folder = root / task_id
        doc = folder / "input/文档.txt"
        os.utime(folder, (1, 1))
        task_files.prune(root, store.active_web_files())
        assert doc.exists()
        if missing:
            doc.unlink()
    after = Desktop()
    with client_for(tmp_path, after, live=True) as client:
        wait_for(client, path, "failed" if missing else "completed")
        assert bool(after.executed) is not missing
        task_files.prune(root, client.app.state.worker.store.active_web_files())
        assert not folder.exists()
        assert client.post(path + "/retry", json={}).status_code == 400
        another = client.post("/api/tasks", json=body).json()["id"]
        wait_for(client, f"/api/tasks/{another}", "completed")
        delete = {"action": "delete", "ids": [another, task_id], "confirm": True}
        assert client.post("/api/conversations/batch", json=delete).is_success
        assert not list(root.iterdir())
