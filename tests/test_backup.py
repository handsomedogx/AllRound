import sqlite3
from contextlib import closing

import pytest

from backup import backup


def test_backup_sees_only_committed_wal_and_preserves_older_snapshots(tmp_path):
    root = tmp_path / "模拟 data #1"
    source = root / "live" / "tasks.sqlite3"
    source.parent.mkdir(parents=True)
    with closing(sqlite3.connect(source)) as writer:
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute("CREATE TABLE sample (n INTEGER)")
        writer.execute("INSERT INTO sample VALUES (1)")
        writer.commit()
        writer.execute("INSERT INTO sample VALUES (2)")
        first = backup(root)
        assert writer.in_transaction
        writer.commit()
        second = backup(root)
        assert first != second
        assert writer.execute("PRAGMA journal_mode").fetchone() == ("wal",)
    for folder, expected in ((first, [(1,)]), (second, [(1,), (2,)])):
        assert (folder / "COMPLETE").is_file()
        assert not (folder / "local").exists()
        with closing(sqlite3.connect(folder / "live/tasks.sqlite3")) as db:
            assert db.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
            assert db.execute("SELECT * FROM sample ORDER BY n").fetchall() == expected


def test_modes_are_separate_and_missing_files_are_skipped(tmp_path):
    assert backup(tmp_path) is None
    assert not list(tmp_path.iterdir())
    for mode in ("local", "live"):
        (tmp_path / mode).mkdir()
        with closing(sqlite3.connect(tmp_path / mode / "tasks.sqlite3")) as db:
            db.execute(f"CREATE TABLE {mode} (n INTEGER)")
    folder = backup(tmp_path)
    for mode in ("local", "live"):
        with closing(sqlite3.connect(folder / mode / "tasks.sqlite3")) as db:
            assert db.execute("SELECT name FROM sqlite_schema WHERE type='table'").fetchall() == [
                (mode,)
            ]


def test_corrupt_source_does_not_produce_completed_backup(tmp_path):
    (tmp_path / "local").mkdir()
    (tmp_path / "local/tasks.sqlite3").write_bytes(b"invalid fixture" * 100)
    with pytest.raises(sqlite3.Error):
        backup(tmp_path)
    assert not list(tmp_path.glob("backups/*/COMPLETE"))
