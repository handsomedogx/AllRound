"""Check the file picker contract and exercise actual dashboard handlers without a workstation."""

import re
import shutil
import subprocess
from pathlib import Path

import pytest

from allround.task_files import TYPES

WEB = Path(__file__).resolve().parents[1] / "src" / "allround" / "dashboard"


def test_file_picker_matches_attachment_policy():
    html = (WEB / "index.html").read_text(encoding="utf-8")
    picker = re.search(r'<input [^>]*id="file-picker"[^>]*>', html)[0]
    assert 'type="file"' in picker and "multiple" in picker
    assert set(re.search(r'accept="([^"]+)"', picker)[1].split(",")) == set(TYPES)


def test_composer_attachments():
    node = shutil.which("node")
    if not node or int(subprocess.check_output([node, "-p", "process.versions.node.split('.')[0]"])) < 20:
        pytest.skip("Node 20 or newer required for the dashboard File API test")
    subprocess.run([node, Path(__file__).with_suffix(".cjs"), WEB], check=True, timeout=15)
