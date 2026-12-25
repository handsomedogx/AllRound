"""Create verified SQLite snapshots without importing the application or its configuration."""

import sqlite3
import sys
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4


def backup(data_dir: Path) -> Path | None:
    sources = [data_dir / mode / "tasks.sqlite3" for mode in ("local", "live")]
    sources = [path for path in sources if path.is_file()]
    if not sources:
        return None

    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S.%fZ")
    folder = data_dir / "backups" / f"{stamp}-{uuid4().hex[:8]}"
    folder.mkdir(parents=True, exist_ok=False)
    for source in sources:
        target = folder / source.parent.name / source.name
        target.parent.mkdir()
        # SQLite sees committed WAL pages. Never copy a live database as a plain file.
        uri = source.resolve().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True)) as reader, closing(sqlite3.connect(target)) as copy:
            reader.backup(copy)
            copy.execute("PRAGMA journal_mode=DELETE")
            if copy.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
                raise sqlite3.DatabaseError(f"{source.parent.name} 备份未通过完整性检查")
    # Interrupted backups lack this marker and must not be used.
    (folder / "COMPLETE").write_text("".join(f"{p.parent.name}/tasks.sqlite3\n" for p in sources))
    return folder


def main() -> int:
    try:
        folder = backup(Path(__file__).resolve().parent / "data")
    except (OSError, sqlite3.Error) as exc:
        print(f"备份失败，请勿使用缺少 COMPLETE 标记的目录。{exc}", file=sys.stderr)
        return 1
    print(f"历史备份已通过完整性检查，保存于 {folder}" if folder else "未找到本机历史数据库，已跳过。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
