"""Persistent FIFO for one interactive Windows desktop."""

import re
import sqlite3
import unicodedata
from datetime import UTC, datetime
from pathlib import Path
from threading import Lock
from uuid import uuid4

_TERMINAL = ("completed", "failed", "cancelled", "interrupted")
_COLUMNS = "id, conversation_id, text, status, result, error, created_at, started_at, finished_at"
_EVENT_COLUMNS = "id, kind, message, created_at, reasoning IS NOT NULL AS has_reasoning"


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds")


def _public_event(row: sqlite3.Row) -> dict:
    event = dict(row)
    available = event.pop("has_reasoning")
    if event["kind"] == "model":
        event["has_reasoning"] = bool(available)
    return event


class TaskStore:
    """Each state change is one atomic statement. Recovery is explicit at startup."""

    def __init__(self, path: Path):
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = Lock()
        self._db = sqlite3.connect(path, check_same_thread=False, autocommit=True)
        self._db.row_factory = sqlite3.Row
        try:
            self._init_schema()
        except sqlite3.Error:
            self._db.close()  # Closing rolls back any incomplete migration.
            raise

    def _init_schema(self) -> None:
        # Serialize schema discovery and the legacy backfill across connections.
        self._db.executescript("""
            PRAGMA journal_mode = WAL;
            PRAGMA foreign_keys = ON;
            BEGIN IMMEDIATE;
            CREATE TABLE IF NOT EXISTS tasks (
                seq         INTEGER PRIMARY KEY,
                id          TEXT NOT NULL UNIQUE,
                conversation_id TEXT NOT NULL,
                custom_title TEXT,
                text        TEXT NOT NULL,
                status      TEXT NOT NULL CHECK (status IN (
                    'queued', 'running', 'completed', 'failed', 'cancelled', 'interrupted'
                )),
                result      TEXT,
                error       TEXT,
                created_at  TEXT NOT NULL,
                started_at  TEXT,
                finished_at TEXT,
                finish_tie  INTEGER
            );
            CREATE INDEX IF NOT EXISTS tasks_status ON tasks(status);
            CREATE INDEX IF NOT EXISTS tasks_recent ON tasks((status = 'running') DESC, seq DESC);
            CREATE TABLE IF NOT EXISTS task_events (
                id         INTEGER PRIMARY KEY,
                task_id    TEXT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
                kind       TEXT NOT NULL,
                message    TEXT NOT NULL,
                reasoning  TEXT CHECK (reasoning IS NULL OR kind = 'model'),
                created_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS task_events_task ON task_events(task_id);
        """)
        columns = {row["name"] for row in self._db.execute("PRAGMA table_info(tasks)")}
        if "conversation_id" not in columns:
            self._db.execute("ALTER TABLE tasks ADD COLUMN conversation_id TEXT")
            self._db.execute("""
                UPDATE tasks SET conversation_id = CASE
                    WHEN length(id) = 32 AND id NOT GLOB '*[^0-9a-f]*' THEN id
                    ELSE lower(hex(randomblob(16)))
                END
            """)
        self._db.execute("CREATE INDEX IF NOT EXISTS tasks_conversation ON tasks(conversation_id)")
        if "custom_title" not in columns:
            self._db.execute("ALTER TABLE tasks ADD COLUMN custom_title TEXT")
        if "finish_tie" not in columns:
            self._db.execute("ALTER TABLE tasks ADD COLUMN finish_tie INTEGER")
        event_columns = {row["name"] for row in self._db.execute("PRAGMA table_info(task_events)")}
        if "reasoning" not in event_columns:
            self._db.execute(
                "ALTER TABLE task_events ADD COLUMN reasoning TEXT CHECK (reasoning IS NULL OR kind = 'model')"
            )
        self._db.execute("""
            CREATE INDEX IF NOT EXISTS tasks_finished ON tasks(finished_at, finish_tie, seq)
            WHERE finished_at IS NOT NULL
        """)
        # A later queued task can be cancelled before the running task finishes, even
        # in the same millisecond. Record completion order for those timestamps.
        self._db.execute("""
            CREATE TRIGGER IF NOT EXISTS tasks_finish_tie AFTER UPDATE OF finished_at ON tasks
            WHEN NEW.finished_at IS NOT NULL
            BEGIN
                UPDATE tasks SET finish_tie = (
                    SELECT coalesce(max(finish_tie), 0) + 1 FROM tasks WHERE finished_at = NEW.finished_at
                ) WHERE seq = NEW.seq;
            END
        """)
        self._db.execute("COMMIT")

    def recover(self) -> int:
        """Never replay a possibly successful desktop action after a crash."""
        with self._lock:
            return self._db.execute(
                """UPDATE tasks SET status = 'interrupted', finished_at = ?, error = ?
                   WHERE status = 'running'""",
                (_now(), "服务重启时任务尚未结束，请核对实际结果后再重试。"),
            ).rowcount

    def enqueue(self, text: str, conversation_id: str | None = None) -> dict:
        if not text.strip():
            raise ValueError("任务内容不能为空")
        if conversation_id == "":
            conversation_id = None
        if conversation_id is not None and (
            not isinstance(conversation_id, str) or not re.fullmatch("[0-9a-f]{32}", conversation_id)
        ):
            raise ValueError("无效的会话编号")
        with self._lock:
            row = self._db.execute(
                f"""INSERT INTO tasks (id, conversation_id, text, status, created_at)
                    SELECT :id, COALESCE(:cid, :id), :text, 'queued', :now
                    WHERE :cid IS NULL OR EXISTS (SELECT 1 FROM tasks WHERE conversation_id = :cid)
                    RETURNING {_COLUMNS}""",
                {"id": uuid4().hex, "cid": conversation_id, "text": text, "now": _now()},
            ).fetchone()
            if row is None:
                raise ValueError("未找到指定会话")
            return dict(row)

    def claim(self) -> dict | None:
        # Use insertion order even when timestamps tie or the system clock changes.
        with self._lock:
            row = self._db.execute(
                f"""UPDATE tasks SET status = 'running', started_at = ?
                    WHERE NOT EXISTS (SELECT 1 FROM tasks WHERE status = 'running')
                      AND seq = (SELECT seq FROM tasks WHERE status = 'queued' ORDER BY seq LIMIT 1)
                    RETURNING {_COLUMNS}""",
                (_now(),),
            ).fetchone()
            return dict(row) if row is not None else None

    def get(self, task_id: str) -> dict | None:
        with self._lock:
            row = self._db.execute(f"SELECT {_COLUMNS} FROM tasks WHERE id = ?", (task_id,)).fetchone()
            return dict(row) if row is not None else None

    def active_task(self) -> dict | None:
        tasks = self.list_recent(1, status="running")
        return tasks[0] if tasks else None

    def last_finished_task(self) -> dict | None:
        with self._lock:
            row = self._db.execute(
                f"""SELECT {_COLUMNS} FROM tasks
                    WHERE finished_at IS NOT NULL AND status NOT IN ('queued', 'running')
                    ORDER BY finished_at DESC, finish_tie DESC, seq DESC LIMIT 1"""
            ).fetchone()
            return dict(row) if row is not None else None

    def add_event(self, task_id: str, kind: str, message: str, *, reasoning: str | None = None) -> bool:
        """Persist a progress event only while this task is still running."""
        if kind != "model" or not isinstance(reasoning, str) or not reasoning.strip():
            reasoning = None
        with self._lock:
            row = self._db.execute(
                """INSERT INTO task_events (task_id, kind, message, reasoning, created_at)
                   SELECT id, ?, ?, ?, ? FROM tasks WHERE id = ? AND status = 'running'""",
                (kind, message, reasoning, _now(), task_id),
            )
            return row.rowcount == 1

    def reasoning(self, task_id: str, event_id: int) -> str | None:
        """Read one explicitly requested model response field, scoped to its owning task."""
        if not 0 < event_id <= 2**63 - 1:
            return None
        with self._lock:
            row = self._db.execute(
                "SELECT reasoning FROM task_events WHERE task_id = ? AND id = ? AND kind = 'model'",
                (task_id, event_id),
            ).fetchone()
            return row["reasoning"] if row else None

    def events(self, task_id: str) -> list[dict]:
        with self._lock:
            rows = self._db.execute(
                f"SELECT {_EVENT_COLUMNS} FROM task_events WHERE task_id = ? ORDER BY id",
                (task_id,),
            )
            return [_public_event(row) for row in rows]

    def conversation_title(self, conversation_id: str) -> str | None:
        with self._lock:
            row = self._db.execute(
                """SELECT coalesce(custom_title, substr(text, 1, 40)) FROM tasks
                   WHERE conversation_id = ? ORDER BY seq LIMIT 1""",
                (conversation_id,),
            ).fetchone()
            return row[0] if row else None

    def rename_conversation(self, conversation_id: str, title: str) -> str | None:
        # Store the optional title on the first turn, preserving the original text and history.
        if (
            not isinstance(title, str)
            or not title.strip()
            or len(title) > 80
            or any(unicodedata.category(ch) in {"Cc", "Cf", "Cs", "Zl", "Zp"} for ch in title)
        ):
            raise ValueError("请输入 1 到 80 个字的标题，不能包含换行或控制字符。")
        with self._lock:
            row = self._db.execute(
                """UPDATE tasks SET custom_title = ?
                   WHERE seq = (SELECT min(seq) FROM tasks WHERE conversation_id = ?)
                   RETURNING custom_title""",
                (title.strip(), conversation_id),
            ).fetchone()
            return row[0] if row else None

    def delete_conversation(self, conversation_id: str) -> bool:
        """One guarded write removes all turns, the title and their cascaded events."""
        with self._lock:
            deleted = self._db.execute(
                """DELETE FROM tasks WHERE conversation_id = :cid AND NOT EXISTS (
                       SELECT 1 FROM tasks WHERE conversation_id = :cid AND status IN ('running', 'queued')
                   )""",
                {"cid": conversation_id},
            )
            return deleted.rowcount > 0

    def conversations(self, *, limit: int = 40, offset: int = 0, query: str = "") -> list[dict]:
        """Match any turn, retaining the title, count and latest turn of the whole conversation."""
        with self._lock:
            rows = self._db.execute(
                """WITH page AS (
                       SELECT conversation_id, MIN(seq) AS first_seq, MAX(seq) AS last_seq,
                              COUNT(*) AS task_count
                       FROM tasks
                       WHERE :q = '' OR conversation_id IN (
                           SELECT conversation_id FROM tasks
                           WHERE instr(lower(text), lower(:q))
                              OR instr(lower(custom_title), lower(:q))
                              OR instr(lower(result), lower(:q))
                              OR instr(lower(error), lower(:q))
                       )
                       GROUP BY conversation_id
                       ORDER BY last_seq DESC LIMIT :limit OFFSET :offset
                   )
                   SELECT page.conversation_id AS id, coalesce(first.custom_title, substr(first.text, 1, 40)) AS title,
                          coalesce(last.finished_at, last.started_at, last.created_at) AS updated_at,
                          last.status, page.task_count, last.text AS last_text
                   FROM page
                   JOIN tasks AS first ON first.seq = page.first_seq
                   JOIN tasks AS last ON last.seq = page.last_seq
                   ORDER BY page.last_seq DESC""",
                {"q": query.strip(), "limit": max(0, limit), "offset": max(0, offset)},
            )
            return [dict(row) for row in rows]

    def conversation(
        self, conversation_id: str, *, limit: int = 30, before: str | None = None
    ) -> list[dict]:
        """Return the latest page, oldest first. Cursors are scoped to the selected conversation."""
        with self._lock:
            rows = self._db.execute(
                f"""SELECT {_COLUMNS} FROM tasks
                    WHERE conversation_id = :cid AND (:before IS NULL OR seq < (
                        SELECT seq FROM tasks WHERE id = :before AND conversation_id = :cid
                    ))
                    ORDER BY seq DESC LIMIT :limit""",
                {"cid": conversation_id, "before": before, "limit": max(0, limit)},
            )
            tasks = {row["id"]: {**row, "events": []} for row in rows}
            if not tasks:
                return []
            # Load the page's events in one indexed pass, without duplicating large task results.
            marks = ",".join("?" for _ in tasks)
            events = self._db.execute(
                f"""SELECT task_id, {_EVENT_COLUMNS} FROM task_events
                    WHERE task_id IN ({marks}) ORDER BY task_id, id""",
                tuple(tasks),
            )
            for event in events:
                item = _public_event(event)
                task_id = item.pop("task_id")
                tasks[task_id]["events"].append(item)
            return list(reversed(tasks.values()))

    def list_recent(self, limit: int = 80, *, status: str | None = None, offset: int = 0) -> list[dict]:
        """Filter before paging. The insertion sequence breaks ties between timestamps."""
        bounds = (max(0, limit), max(0, offset))
        with self._lock:
            if status is None:
                rows = self._db.execute(
                    f"""SELECT {_COLUMNS} FROM tasks
                        ORDER BY (status = 'running') DESC, seq DESC LIMIT ? OFFSET ?""",
                    bounds,
                )
            else:
                rows = self._db.execute(
                    f"""SELECT {_COLUMNS} FROM tasks
                        WHERE status = ? ORDER BY seq DESC LIMIT ? OFFSET ?""",
                    (status, *bounds),
                )
            return [dict(row) for row in rows]

    def finish(
        self,
        task_id: str,
        status: str,
        result: str | None = None,
        error: str | None = None,
    ) -> bool:
        if status not in _TERMINAL:
            raise ValueError(f"无效的任务结束状态 {status!r}")
        with self._lock:
            return (
                self._db.execute(
                    """UPDATE tasks SET status = ?, result = ?, error = ?, finished_at = ?
                   WHERE id = ? AND status = 'running'""",
                    (status, result, error, _now(), task_id),
                ).rowcount
                == 1
            )

    def cancel(self, task_id: str) -> bool:
        with self._lock:
            return (
                self._db.execute(
                    """UPDATE tasks SET status = 'cancelled', finished_at = ?
                   WHERE id = ? AND status IN ('queued', 'running')""",
                    (_now(), task_id),
                ).rowcount
                == 1
            )

    def counts(self) -> dict[str, int]:
        with self._lock:
            counts = dict.fromkeys(("queued", "running", *_TERMINAL), 0)
            counts.update(self._db.execute("SELECT status, COUNT(*) FROM tasks GROUP BY status"))
            return counts

    def close(self) -> None:
        with self._lock:
            self._db.close()
