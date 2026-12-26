"""Exercise provisioning without downloading or executing binaries."""

import hashlib
import io
import zipfile
from unittest.mock import Mock

import pytest

from allround import scrcpy_install as installer


@pytest.fixture
def package(monkeypatch):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as archive:
        for name in installer.REQUIRED:
            archive.writestr(f"{installer.FOLDER}/{name}", b"fixture")
    payload = buf.getvalue()
    monkeypatch.setattr(installer, "SHA256", hashlib.sha256(payload).hexdigest())
    monkeypatch.setattr(installer.urllib.request, "urlopen", Mock(return_value=io.BytesIO(payload)))
    return payload


def test_install_once(tmp_path, package):
    installer.install(tmp_path)
    installer.install(tmp_path)
    assert installer.ready(tmp_path / installer.FOLDER)
    installer.urllib.request.urlopen.assert_called_once_with(installer.URL, timeout=20)


def test_offline_repair_keeps_original(tmp_path, package):
    target = tmp_path / installer.FOLDER
    target.mkdir()
    (target / "scrcpy.exe").write_bytes(b"old")
    (tmp_path / (installer.FOLDER + ".zip")).write_bytes(package)
    installer.install(tmp_path)
    installer.urllib.request.urlopen.assert_not_called()
    assert installer.ready(target)
    backup, = tmp_path.glob("*.previous-*")
    assert (backup / "scrcpy.exe").read_bytes() == b"old"


def test_corrupt_zip_never_replaces_files(tmp_path, package):
    target = tmp_path / installer.FOLDER
    target.mkdir()
    (target / "scrcpy-server").write_bytes(b"original")
    (tmp_path / (installer.FOLDER + ".zip")).write_bytes(package[:-1])
    with pytest.raises(ValueError, match="SHA-256"):
        installer.install(tmp_path)
    assert (target / "scrcpy-server").read_bytes() == b"original"
    assert not (target / "scrcpy.exe").exists()
