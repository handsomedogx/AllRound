"""Exercise checkout recovery exclusively against temporary local repositories."""

import subprocess

import pytest

from restore import restore


def git(root, *args):
    return subprocess.run(
        [
            "git",
            "-c",
            "user.name=Fixture",
            "-c",
            "user.email=fixture@example.invalid",
            "-c",
            "commit.gpgsign=false",
            *args,
        ],
        cwd=root,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


@pytest.fixture
def source(tmp_path):
    repo = tmp_path / "fixture"
    repo.mkdir()
    git(repo, "init", "-b", "main")
    runtime = repo / "src/skydive_agent/agent/runtime.py"
    client = repo / "windows/miniskydive_win.py"
    for path in (runtime, client):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("# initial", encoding="utf-8")
    git(repo, "add", ".")
    git(repo, "commit", "-m", "initial")
    first = git(repo, "rev-parse", "HEAD")
    runtime.write_text("# updated", encoding="utf-8")
    git(repo, "commit", "-am", "updated")
    return str(repo), first, git(repo, "rev-parse", "HEAD")


def test_restore_pins_main_and_leaves_existing_checkout_alone(tmp_path, source):
    url, first, second = source
    dest = tmp_path / "MiniSkydive"
    assert restore(dest, first, url) is True
    assert git(dest, "branch", "--show-current") == "main"
    assert git(dest, "rev-parse", "HEAD") == first
    runtime = dest / "src/skydive_agent/agent/runtime.py"
    assert runtime.read_text(encoding="utf-8") == "# initial"
    runtime.write_text("# local change", encoding="utf-8")
    for requested in (first, second):
        assert restore(dest, requested, url) is False
        assert git(dest, "rev-parse", "HEAD") == first
        assert runtime.read_text(encoding="utf-8") == "# local change"


def test_restore_never_downgrades_existing_checkout(tmp_path, source):
    url, first, second = source
    dest = tmp_path / "MiniSkydive"
    git(tmp_path, "clone", url, str(dest))
    assert restore(dest, first, url) is False
    assert git(dest, "rev-parse", "HEAD") == second


def test_restore_preserves_invalid_directory(tmp_path, source):
    url, first, _ = source
    dest = tmp_path / "MiniSkydive"
    dest.mkdir()
    marker = dest / "keep.txt"
    marker.write_bytes(b"preserve")
    with pytest.raises(RuntimeError):
        restore(dest, first, url)
    assert list(dest.iterdir()) == [marker]
    assert marker.read_bytes() == b"preserve"


@pytest.mark.parametrize("bad_revision", ["HEAD", "f" * 40])
def test_restore_rejects_invalid_or_missing_commit(tmp_path, source, bad_revision):
    url, _, _ = source
    dest = tmp_path / "MiniSkydive"
    with pytest.raises(RuntimeError):
        restore(dest, bad_revision, url)
    assert not dest.exists()
