"""Check the sibling repository. Only --apply may fetch or update files."""

import argparse
import subprocess
import sys

from restore import LOCK
from run import ROOT, UPSTREAM, status


def git(*args: str) -> str:
    return subprocess.check_output(
        ["git", "-C", str(UPSTREAM.parent), *args], encoding="utf-8", errors="replace"
    ).strip()


def main(apply: bool) -> None:
    if not (UPSTREAM.parent / ".git").exists():
        raise RuntimeError("没有找到同级目录中的 MiniSkydive Git 仓库。")
    current = git("rev-parse", "HEAD")
    remote = git("ls-remote", "--exit-code", "origin", "refs/heads/main").split()[0]
    print(f"MiniSkydive  本地 {current[:10]}  origin/main {remote[:10]}", flush=True)
    pinned = LOCK.read_text(encoding="ascii").strip()
    if current == remote and (not apply or current == pinned):
        print("提交版本一致。")
        if current != pinned:
            print("当前版本与锁定版本不同。使用 --apply 重新测试，通过后刷新版本锁。")
        return
    if not apply:
        print("版本存在差异。确认需要更新时，先停止 AllRound，再运行 upstream.bat --apply。")
        return
    if status():
        raise RuntimeError("请先运行 stop.bat，关闭 AllRound 后再更新。")
    if git("branch", "--show-current") != "main" or git("status", "--porcelain"):
        raise RuntimeError("仅支持更新干净的 main 分支，请先检查自己的改动。")
    if current != remote:
        git("fetch", "origin", "refs/heads/main")
        if git("rev-parse", "FETCH_HEAD") != remote:
            raise RuntimeError("检查期间上游版本发生变化，请再次检查。")
        if git("merge-base", current, remote) != current:
            raise RuntimeError("本地存在独立提交，已停止更新。请自行核对分支。")
        print(git("merge", "--ff-only", remote))
    print("正在检查与 AllRound 的兼容性。", flush=True)
    subprocess.run([sys.executable, "-B", "-X", "utf8", "-m", "pytest", "-q"], cwd=ROOT, check=True)
    if git("rev-parse", "HEAD") != remote or git("status", "--porcelain"):
        raise RuntimeError("测试期间上游版本或工作区有变化，保留原版本锁。")
    if remote != pinned:
        pending = LOCK.with_suffix(".lock.tmp")
        pending.write_text(remote + "\n", encoding="ascii", newline="\n")
        pending.replace(LOCK)
        print("已验证新版本，请将 miniskydive.lock 和本次适配一起提交。")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="检查 MiniSkydive 上游版本")
    parser.add_argument("--apply", action="store_true", help="只快进更新干净的 main 分支")
    try:
        main(parser.parse_args().apply)
    except subprocess.CalledProcessError as error:
        print("命令未通过，请检查上述输出与 MiniSkydive 当前版本。", file=sys.stderr)
        sys.exit(error.returncode)
    except (RuntimeError, OSError) as error:
        sys.exit(str(error))
