"""Bootstrap the pinned sibling checkout on a new Windows workstation."""

import re
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

ROOT = Path(__file__).resolve().parent
LOCK = ROOT / "miniskydive.lock"
OFFICIAL = "https://github.com/MiG-NJU/MiniSkydive.git"
REQUIRED = ("src/skydive_agent/agent/runtime.py", "windows/miniskydive_win.py")


def git(folder: Path, *args: str) -> str:
    return subprocess.check_output(
        ["git", "-C", str(folder), *args], encoding="utf-8", errors="replace"
    ).strip()


def check_sources(folder: Path) -> None:
    if not all((folder / path).is_file() for path in REQUIRED):
        raise RuntimeError(f"{folder} 缺少所需的 MiniSkydive 源码。请核对目录，未覆盖任何已有文件。")


def restore(destination: Path, commit: str, url: str) -> bool:
    if not re.fullmatch("[0-9a-f]{40}", commit):
        raise RuntimeError("miniskydive.lock 中的提交号无效。")
    if destination.exists() or destination.is_symlink():
        check_sources(destination)
        if (destination / ".git").exists():
            current = git(destination, "rev-parse", "HEAD")
            if current != commit:
                print(
                    f"保留现有 MiniSkydive {current[:10]}，已验证版本为 {commit[:10]}。请运行 check.bat。"
                )
        return False

    print(f"正在准备 MiniSkydive {commit[:10]} ...", flush=True)
    # Only touch a fresh staging checkout. A failed or interrupted download
    # cannot be mistaken for an installed MiniSkydive on the next launch.
    with TemporaryDirectory(dir=destination.parent, prefix=".allround-setup-") as staging:
        parent = Path(staging)
        repo = parent / "MiniSkydive"
        git(
            parent,
            "clone",
            "--quiet",
            "--no-checkout",
            "--single-branch",
            "--branch",
            "main",
            "--",
            url,
            str(repo),
        )
        try:
            git(repo, "merge-base", "--is-ancestor", commit, "origin/main")
        except subprocess.CalledProcessError as exc:
            raise RuntimeError("官方 main 中找不到锁定的版本，请核对 miniskydive.lock。") from exc
        git(repo, "switch", "--quiet", "-C", "main", "--no-track", commit)
        git(repo, "branch", "--set-upstream-to=origin/main", "main")
        check_sources(repo)
        if git(repo, "rev-parse", "HEAD") != commit or destination.exists():
            raise RuntimeError("提交号或目标目录已变化，已停止安装。")
        repo.rename(destination)
    return True


if __name__ == "__main__":
    try:
        restore(ROOT.parent / "MiniSkydive", LOCK.read_text(encoding="ascii").strip(), OFFICIAL)
    except (OSError, RuntimeError, subprocess.CalledProcessError) as exc:
        print(f"MiniSkydive 准备失败。{exc}", file=sys.stderr)
        sys.exit(1)
