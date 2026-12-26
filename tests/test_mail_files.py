"""MIME and per-task file isolation. All disk access uses pytest's private tree."""

import os
from email import message_from_bytes, policy
from email.message import EmailMessage

import pytest

from allround.mail_config import MIB, MailConfig
from allround.mail_files import cleanup, collect, prepare, read_files

JOB = "7c" * 16
LIMIT = 16 * MIB


def test_inline_images_and_documents_unchanged_in_separate_directories(tmp_path):
    message = EmailMessage()
    message.set_content("任务文字")
    message.add_alternative("<img src='cid:img'>", subtype="html")
    message.get_payload()[1].add_related(b"picture", maintype="image", subtype="png", cid="<img>")
    message.add_attachment(b"document", maintype="application", subtype="pdf", filename="资料.PDF")
    message.add_attachment(b"text", maintype="application", subtype="octet-stream", filename="表格.csv")
    files = read_files(message_from_bytes(message.as_bytes(), policy=policy.default))
    assert files == [("attachment-1.png", b"picture"), ("资料.PDF", b"document"), ("表格.csv", b"text")]
    root = tmp_path / "mail-files"
    prepare(root, JOB, files)
    for name, data in files:
        assert (root / JOB / "input" / name).read_bytes() == data
    assert collect(root, JOB) == []
    (root / JOB / "output" / "总结.txt").write_bytes(b"summary")
    assert collect(root, JOB) == [("总结.txt", b"summary")]
    with pytest.raises(ValueError):
        prepare(root, JOB, [])
    assert collect(root, JOB) == [("总结.txt", b"summary")]
    cleanup(root, JOB)
    assert not (root / JOB).exists()
    cleanup(root, JOB)


@pytest.mark.parametrize("name", [
    "../secret.txt", "C:secret.txt", r"..\secret.txt", "aux.txt", "COM1 .PNG", "bad:stream.txt",
    "evil.cmd", "evil.exe", "bad.vbs", "bad.html", ".hidden.txt", "a\u202e.txt", "file.txt ",
])
def test_unsafe_filenames_do_not_disclose_data_or_create_any_files(tmp_path, name):
    root = tmp_path / "mail-files"
    with pytest.raises(ValueError) as error:
        prepare(root, JOB, [("ok.txt", b"ok"), (name, b"private")])
    assert name not in str(error.value)
    assert not root.exists()


def test_rejects_malformed_duplicate_or_unsupported_mime():
    message = EmailMessage()
    message.set_content("body")
    for name in ("Photo.jpg", "PHOTO.JPG"):
        message.add_attachment(b"image", maintype="image", subtype="jpeg", filename=name)
    with pytest.raises(ValueError, match="重复"):
        read_files(message)
    message.clear_content()
    message.add_attachment(b"binary", maintype="application", subtype="x-msdownload", filename="a.pdf")
    with pytest.raises(ValueError, match="格式"):
        read_files(message)
    broken = message_from_bytes(
        b"Content-Type: image/jpeg\r\nContent-Transfer-Encoding: base64\r\n\r\n!bad!\r\n",
        policy=policy.default,
    )
    with pytest.raises(ValueError, match="格式"):
        read_files(broken)


def test_file_and_byte_budgets_are_per_task(tmp_path):
    message = EmailMessage()
    for i in range(6):
        message.add_attachment(b"image", maintype="image", subtype="png", filename=f"{i}.png")
    with pytest.raises(ValueError, match="5"):
        read_files(message)
    root = tmp_path / "mail-files"
    prepare(root, JOB, [])
    out = root / JOB / "output"
    (out / "1.pdf").write_bytes(b"p" * LIMIT)
    assert len(collect(root, JOB)[0][1]) == LIMIT
    (out / "2.txt").write_bytes(b"a")
    with pytest.raises(ValueError, match="总大小"):
        collect(root, JOB)
    with pytest.raises(ValueError, match="总大小"):
        prepare(root, "a" * 32, [("big.txt", b"x" * LIMIT), ("extra.csv", b"x")])


def test_custom_budget_applies_to_input_staging_and_output(tmp_path):
    cfg = MailConfig(allow_model=True, attachments=True, attachment_mb=1, attachment_count=2)
    message = EmailMessage()
    message.set_content("input")
    files = [("a.txt", b"x" * (MIB - 1)), ("b.txt", b"b")]
    for name, data in files:
        message.add_attachment(data, maintype="text", subtype="plain", filename=name)
    assert read_files(message, cfg) == files
    root = tmp_path / "files"
    prepare(root, JOB, files, cfg)
    out = root / JOB / "output"
    for name, data in files:
        (out / name).write_bytes(data)
    assert collect(root, JOB, cfg) == files
    (out / "b.txt").write_bytes(b"bb")
    with pytest.raises(ValueError, match="总大小"):
        collect(root, JOB, cfg)
    with pytest.raises(ValueError, match="总大小"):
        prepare(root, "b" * 32, [("a.pdf", b"x" * (MIB + 1))], cfg)
    (out / "b.txt").write_bytes(b"b")
    (out / "c.txt").write_bytes(b"")
    message.add_attachment(b"", maintype="text", subtype="plain", filename="c.txt")
    with pytest.raises(ValueError, match="2 个"):
        read_files(message, cfg)
    with pytest.raises(ValueError, match="2 个"):
        collect(root, JOB, cfg)


def test_partial_write_failure_is_cleaned_and_sanitized(tmp_path, monkeypatch):
    root = tmp_path / "mail-files"
    file_type = type(root)
    original = file_type.open

    def fail_second(path, *args, **kwargs):
        if path == root / JOB / "input" / "next.txt":
            raise OSError("private filesystem detail")
        return original(path, *args, **kwargs)

    monkeypatch.setattr(file_type, "open", fail_second)
    with pytest.raises(ValueError) as error:
        prepare(root, JOB, [("first.txt", b"data"), ("next.txt", b"data")])
    assert "private" not in str(error.value)
    assert not (root / JOB).exists()


def test_rejects_output_directories_and_hardlinks(tmp_path):
    root = tmp_path / "mail-files"
    prepare(root, JOB, [])
    out = root / JOB / "output"
    (out / "folder.txt").mkdir()
    with pytest.raises(ValueError):
        collect(root, JOB)
    (out / "folder.txt").rmdir()
    private = tmp_path / "private.txt"
    private.write_bytes(b"private")
    (out / "linked.txt").hardlink_to(private)
    with pytest.raises(ValueError, match="路径"):
        collect(root, JOB)
    cleanup(root, JOB)
    assert private.read_bytes() == b"private"


def _directory_link(target, link):
    if os.name == "nt":
        from _winapi import CreateJunction

        CreateJunction(str(target), str(link))
    else:
        link.symlink_to(target, target_is_directory=True)


def test_no_redirected_output_or_cleanup_outside_task(tmp_path):
    root = tmp_path / "mail-files"
    prepare(root, JOB, [])
    private = tmp_path / "private"
    private.mkdir()
    (private / "private.txt").write_bytes(b"private")
    out = root / JOB / "output"
    out.rmdir()
    _directory_link(private, out)
    with pytest.raises(ValueError, match="路径"):
        collect(root, JOB)
    cleanup(root, JOB)
    _directory_link(private, root / JOB)
    with pytest.raises(ValueError, match="路径"):
        cleanup(root, JOB)
    assert (private / "private.txt").read_bytes() == b"private"


def test_rejects_unowned_or_invalid_directories(tmp_path):
    root = tmp_path / "mail-files"
    (root / JOB).mkdir(parents=True)
    for job in (JOB, "../", "", "x" * 32, "1" * 33):
        with pytest.raises(ValueError):
            cleanup(root, job)
        with pytest.raises(ValueError):
            prepare(root, job, [])
    assert (root / JOB).is_dir()
