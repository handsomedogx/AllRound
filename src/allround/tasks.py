"""Persistent FIFO with a fixed control target per conversation."""

import json
import logging
import re
import sqlite3
import unicodedata
from contextlib import suppress
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from threading import RLock
from uuid import uuid4

from . import task_files
from .secure_store import crypt

_TERMINAL = ("completed", "failed", "cancelled", "interrupted")
_COLUMNS = (
    "id, conversation_id, target, serial, text, status, result, error, "
    "created_at, started_at, finished_at, web_attachments"
)
_EVENT_COLUMNS = (
    "id, kind, message, created_at, reasoning IS NOT NULL AS has_reasoning, detail IS NOT NULL AS has_detail"
)


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds")


def validate_target(target: str, serial: str) -> None:
    if target == "windows":
        if serial != "":
            raise ValueError("Windows 任务不能指定手机序列号。")
    elif target in ("android", "cooperative"):
        # ADB serials include USB IDs, IP endpoints and mDNS service names.
        if not isinstance(serial, str) or not re.fullmatch(
            r"[A-Za-z0-9\[][-A-Za-z0-9_.:\[\]%]{0,254}", serial
        ):
            raise ValueError("请选择有效的 ADB 手机。")
    else:
        raise ValueError("控制目标无效，请选择 Windows、手机或协同。")


def _public_task(row: sqlite3.Row) -> dict:
    task = dict(row)
    if manifest := task.pop("web_attachments"):
        task["attachments"] = [
            {"name": item["name"], "size": item["size"]} for item in json.loads(manifest)
        ]
    return task


def _public_event(row: sqlite3.Row) -> dict:
    event = dict(row)
    available = event.pop("has_reasoning")
    if event["kind"] == "model":
        event["has_reasoning"] = bool(available)
    if event.pop("has_detail") and event["kind"] != "screenshot":
        event["has_detail"] = True
    return event


def _wechat_digest(epoch: str, message_id: str) -> bytes:
    if not isinstance(message_id, str) or not message_id:
        raise ValueError("微信消息编号无效。")
    # A batch can be redelivered even after the user deleted the conversation.
    return sha256(f"{len(epoch)}:{epoch}{message_id}".encode()).digest()


class ScheduleQueueFull(RuntimeError):
    """Keep the due time unchanged until another task fits in the shared queue."""


class ConversationsBusy(RuntimeError):
    """At least one selected conversation still has queued or running work."""


class TaskStore:
    """Each state change is one atomic statement. Recovery is explicit at startup."""

    def __init__(self, path: Path):
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        self.web_root = path.absolute().parent / "web-files"
        self._lock = RLock()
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
                target      TEXT NOT NULL DEFAULT 'windows',
                serial      TEXT NOT NULL DEFAULT '',
                custom_title TEXT,
                archived    INTEGER NOT NULL DEFAULT 0 CHECK (archived IN (0, 1)),
                text        TEXT NOT NULL,
                web_attachments TEXT,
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
            CREATE TABLE IF NOT EXISTS schedules (
                id TEXT PRIMARY KEY, config TEXT NOT NULL, next_run TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS schedules_due ON schedules(next_run) WHERE next_run!='';
            CREATE TABLE IF NOT EXISTS schedule_runs (
                seq INTEGER PRIMARY KEY,
                schedule_id TEXT NOT NULL REFERENCES schedules(id) ON DELETE CASCADE,
                task_id TEXT NOT NULL UNIQUE REFERENCES tasks(id) ON DELETE CASCADE,
                run TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS schedule_history ON schedule_runs(schedule_id,seq DESC);
            CREATE TABLE IF NOT EXISTS task_events (
                id         INTEGER PRIMARY KEY,
                task_id    TEXT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
                kind       TEXT NOT NULL,
                message    TEXT NOT NULL,
                reasoning  TEXT CHECK (reasoning IS NULL OR kind = 'model'),
                detail     BLOB,
                created_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS task_events_task ON task_events(task_id);
            CREATE TABLE IF NOT EXISTS mail_cursor (
                epoch TEXT PRIMARY KEY, validity INTEGER NOT NULL, uid INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS mail_jobs (
                task_id TEXT PRIMARY KEY REFERENCES tasks(id) ON DELETE CASCADE,
                epoch TEXT NOT NULL, sender TEXT NOT NULL, message_id TEXT NOT NULL,
                files INTEGER NOT NULL, reply TEXT NOT NULL, attempts INTEGER DEFAULT 0,
                next_try INTEGER DEFAULT 0
            );
            CREATE UNIQUE INDEX IF NOT EXISTS mail_message
                ON mail_jobs(epoch,sender,message_id) WHERE message_id != '';
            CREATE INDEX IF NOT EXISTS mail_outbox ON mail_jobs(reply,next_try);
            CREATE TABLE IF NOT EXISTS wechat_cursor (
                epoch TEXT PRIMARY KEY, cursor BLOB NOT NULL
            );
            CREATE TABLE IF NOT EXISTS wechat_seen (
                digest BLOB PRIMARY KEY
            ) WITHOUT ROWID;
            CREATE TABLE IF NOT EXISTS wechat_jobs (
                task_id TEXT PRIMARY KEY REFERENCES tasks(id) ON DELETE CASCADE,
                epoch TEXT NOT NULL, context BLOB,
                files INTEGER NOT NULL DEFAULT 0, has_input INTEGER NOT NULL DEFAULT 0,
                reply TEXT NOT NULL DEFAULT 'pending'
                    CHECK (reply IN ('pending','sending','sent','unknown'))
            );
            CREATE INDEX IF NOT EXISTS wechat_outbox ON wechat_jobs(epoch,reply);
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
        # All existing conversations predate Android support, including queued work.
        if "target" not in columns:
            self._db.execute("ALTER TABLE tasks ADD COLUMN target TEXT NOT NULL DEFAULT 'windows'")
        if "serial" not in columns:
            self._db.execute("ALTER TABLE tasks ADD COLUMN serial TEXT NOT NULL DEFAULT ''")
        if "custom_title" not in columns:
            self._db.execute("ALTER TABLE tasks ADD COLUMN custom_title TEXT")
        if "web_attachments" not in columns:
            self._db.execute("ALTER TABLE tasks ADD COLUMN web_attachments TEXT")
        if "archived" not in columns:
            self._db.execute(
                "ALTER TABLE tasks ADD COLUMN archived INTEGER NOT NULL DEFAULT 0 CHECK (archived IN (0, 1))"
            )
        # As with custom_title, only the first turn owns the flag. A real follow-up
        # restores it atomically, including retries and transactional WeChat batches.
        self._db.execute(
            "CREATE INDEX IF NOT EXISTS tasks_archived ON tasks(conversation_id) WHERE archived = 1"
        )
        self._db.execute("""
            CREATE TRIGGER IF NOT EXISTS tasks_restore_conversation AFTER INSERT ON tasks
            WHEN NEW.id != NEW.conversation_id
            BEGIN
                UPDATE tasks SET archived = 0
                WHERE conversation_id = NEW.conversation_id AND archived = 1;
            END
        """)
        if "finish_tie" not in columns:
            self._db.execute("ALTER TABLE tasks ADD COLUMN finish_tie INTEGER")
        wechat = {row["name"] for row in self._db.execute("PRAGMA table_info(wechat_jobs)")}
        if "files" not in wechat:
            self._db.execute("ALTER TABLE wechat_jobs ADD COLUMN files INTEGER NOT NULL DEFAULT 0")
        if "has_input" not in wechat:
            self._db.execute("ALTER TABLE wechat_jobs ADD COLUMN has_input INTEGER NOT NULL DEFAULT 0")
        if not self._db.execute("PRAGMA table_info(wechat_threads)").fetchone():
            self._db.execute("""
                CREATE TABLE wechat_threads (
                    epoch TEXT NOT NULL, target TEXT NOT NULL, serial TEXT NOT NULL,
                    conversation_id TEXT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
                    PRIMARY KEY (epoch,target,serial)
                ) WITHOUT ROWID
            """)
            # Continue the latest legacy thread per device once. Deleting a newer
            # thread must never resurrect older context on the next restart.
            self._db.execute("""
                INSERT OR REPLACE INTO wechat_threads(epoch,target,serial,conversation_id)
                SELECT w.epoch,t.target,t.serial,t.conversation_id
                FROM wechat_jobs w JOIN tasks t ON t.id=w.task_id ORDER BY t.seq
            """)
        event_columns = {row["name"] for row in self._db.execute("PRAGMA table_info(task_events)")}
        if "detail" not in event_columns:
            self._db.execute("ALTER TABLE task_events ADD COLUMN detail BLOB")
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
            self._db.execute("UPDATE mail_jobs SET reply='unknown' WHERE reply='sending'")
            self._db.execute("UPDATE wechat_jobs SET reply='unknown', context=NULL WHERE reply='sending'")
            return self._db.execute(
                """UPDATE tasks SET status = 'interrupted', finished_at = ?, error = ?
                   WHERE status = 'running'""",
                (_now(), "服务重启时任务尚未结束，请核对实际结果后再重试。"),
            ).rowcount

    def enqueue(
        self, text: str, conversation_id: str | None = None, *, target: str = "windows", serial: str = "",
        _id: str | None = None, web_attachments: list[dict] | None = None,
    ) -> dict:
        validate_target(target, serial)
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
                f"""INSERT INTO tasks (
                        id, conversation_id, target, serial, text, status, created_at, web_attachments
                    )
                    SELECT :id, COALESCE(:cid, :id), :target, :serial, :text, 'queued', :now, :files
                    WHERE :cid IS NULL OR EXISTS (
                        SELECT 1 FROM tasks
                        WHERE conversation_id = :cid AND target = :target AND serial = :serial
                    )
                    RETURNING {_COLUMNS}""",
                {
                    "id": _id or uuid4().hex, "cid": conversation_id, "target": target,
                    "serial": serial, "text": text, "now": _now(),
                    "files": json.dumps(web_attachments, ensure_ascii=False) if web_attachments else None,
                },
            ).fetchone()
            if row is None:
                raise ValueError("会话不存在或控制设备已变化，请新建会话。")
            return _public_task(row)

    def web_manifest(self, task_id: str) -> list[dict]:
        with self._lock:
            row = self._db.execute("SELECT web_attachments FROM tasks WHERE id=?", (task_id,)).fetchone()
            return json.loads(row[0]) if row and row[0] else []

    def active_web_files(self) -> set[str]:
        with self._lock:
            return {row[0] for row in self._db.execute("""
                SELECT id FROM tasks WHERE web_attachments IS NOT NULL AND finished_at IS NULL
            """)}

    def _cleanup_web_files(self, deleted: list[sqlite3.Row]) -> None:
        for row in deleted:
            if row["has_files"]:
                with suppress(ValueError):
                    task_files.cleanup(self.web_root, row["id"])

    def save_schedule(self, schedule_id: str, config: dict, next_run: str) -> None:
        """An empty next_run denotes a paused (or already fired one-time) schedule."""
        payload = json.dumps(config, ensure_ascii=False)
        with self._lock:
            if not schedule_id:
                self._db.execute(
                    "INSERT INTO schedules(id,config,next_run) VALUES(?,?,?)",
                    (uuid4().hex, payload, next_run),
                )
            elif not self._db.execute(
                "UPDATE schedules SET config=?,next_run=? WHERE id=?", (payload, next_run, schedule_id)
            ).rowcount:
                raise ValueError("定时任务不存在，请刷新列表。")

    def delete_schedule(self, schedule_id: str) -> None:
        with self._lock:
            if not self._db.execute("DELETE FROM schedules WHERE id=?", (schedule_id,)).rowcount:
                raise ValueError("定时任务不存在，请刷新列表。")

    def schedules(self, *, due: str = "", schedule_id: str = "") -> list[dict]:
        """Read only the due index for timer polls. History follows the actual queue status."""
        with self._lock:
            if due:
                rows = self._db.execute(
                    "SELECT * FROM schedules WHERE next_run!='' AND next_run<=? ORDER BY next_run,rowid",
                    (due,),
                )
            elif schedule_id:
                rows = self._db.execute("SELECT * FROM schedules WHERE id=?", (schedule_id,))
            else:
                rows = self._db.execute("SELECT * FROM schedules ORDER BY rowid DESC")
            result = []
            for row in rows:
                try:
                    config = json.loads(row["config"])
                    if not isinstance(config, dict):
                        raise ValueError
                except (ValueError, RecursionError):
                    if due:
                        continue  # A corrupt local row must not block every other schedule.
                    raise ValueError("无法读取定时任务，请检查本机任务数据库。") from None
                entry = {"id": row["id"], "config": config, "next_run": row["next_run"]}
                if not due and not schedule_id:
                    entry["history"] = [dict(run) for run in self._db.execute("""
                        SELECT r.task_id,t.status,r.run FROM schedule_runs r JOIN tasks t ON t.id=r.task_id
                        WHERE r.schedule_id=? ORDER BY r.seq DESC LIMIT 10
                    """, (row["id"],))]
                result.append(entry)
            return result

    def advance_schedule(self, entry: dict, next_run: str, *, run_at: str = "") -> bool:
        """Compare and advance the observed schedule and optionally enqueue in the same commit."""
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                current = self._db.execute(
                    "SELECT config,next_run FROM schedules WHERE id=?", (entry["id"],)
                ).fetchone()
                if (not current or current["next_run"] != entry["next_run"]
                        or json.loads(current["config"]) != entry["config"]):
                    self._db.execute("ROLLBACK")
                    return False
                if run_at:
                    if self._db.execute("SELECT count(*) FROM tasks WHERE status='queued'").fetchone()[0] >= 50:
                        raise ScheduleQueueFull("排队任务已满，请稍后再试。")
                    config = entry["config"]
                    task = self.enqueue(config["text"], target=config["target"], serial=config["serial"])
                    self._db.execute(
                        "UPDATE tasks SET custom_title=? WHERE id=?",
                        (("定时 · " + config["name"])[:80], task["id"]),
                    )
                    self._db.execute(
                        "INSERT INTO schedule_runs(schedule_id,task_id,run) VALUES(?,?,?)",
                        (entry["id"], task["id"], run_at),
                    )
                self._db.execute("UPDATE schedules SET next_run=? WHERE id=?", (next_run, entry["id"]))
                self._db.execute("COMMIT")
                return True
            except BaseException:
                self._db.execute("ROLLBACK")
                raise

    def mail_cursor(self, epoch: str) -> tuple[int, int] | None:
        with self._lock:
            row = self._db.execute(
                "SELECT validity,uid FROM mail_cursor WHERE epoch=?", (epoch,)
            ).fetchone()
            return (row[0], row[1]) if row else None

    def record_mail(self, epoch: str, validity: int, uid: int, job: dict | None = None) -> bool:
        """Advance a single INBOX cursor and enqueue the corresponding task atomically."""
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                moved = self._db.execute("""
                    INSERT INTO mail_cursor VALUES (?,?,?)
                    ON CONFLICT(epoch) DO UPDATE SET validity=excluded.validity, uid=excluded.uid
                    WHERE validity != excluded.validity OR uid < excluded.uid
                """, (epoch, validity, uid)).rowcount
                if moved and job and job["message_id"]:
                    duplicate = self._db.execute(
                        "SELECT 1 FROM mail_jobs WHERE epoch=? AND sender=? AND message_id=?",
                        (epoch, job["sender"], job["message_id"]),
                    ).fetchone()
                    if duplicate:
                        job = None
                if moved and job:
                    self.enqueue(job["text"], target=job["target"], serial=job["serial"], _id=job["id"])
                    self._db.execute(
                        "UPDATE tasks SET custom_title=? WHERE id=?",
                        ((f"邮件 · {job['sender']} · " + " ".join(job["text"].split()))[:80], job["id"]),
                    )
                    self._db.execute("""
                        INSERT INTO mail_jobs(task_id,epoch,sender,message_id,files,reply)
                        VALUES (?,?,?,?,?,?)
                    """, (job["id"], epoch, job["sender"], job["message_id"],
                          job["files"], "pending" if job["reply"] else "off"))
                self._db.execute("COMMIT")
                return bool(moved and job)
            except BaseException:
                self._db.execute("ROLLBACK")
                raise

    def mail_job(self, task_id: str) -> dict | None:
        with self._lock:
            row = self._db.execute("SELECT * FROM mail_jobs WHERE task_id=?", (task_id,)).fetchone()
            return dict(row) if row else None

    def next_reply(self) -> dict | None:
        with self._lock:
            row = self._db.execute("""
                SELECT m.*,t.status,t.result FROM mail_jobs m JOIN tasks t ON t.id=m.task_id
                WHERE m.reply='pending' AND m.next_try<=unixepoch() AND t.finished_at IS NOT NULL
                ORDER BY t.seq LIMIT 1
            """).fetchone()
            return dict(row) if row else None

    def reply_state(self, task_id: str, state: str, delay: int = 0):
        with self._lock:
            self._db.execute("""
                UPDATE mail_jobs SET reply=?, attempts=attempts+(?='sending'), next_try=unixepoch()+?
                WHERE task_id=?
            """, (state, state, delay, task_id))

    def active_mail_files(self) -> set[str]:
        with self._lock:
            return {row[0] for row in self._db.execute("""
                SELECT task_id FROM mail_jobs m JOIN tasks t ON m.task_id=t.id
                WHERE m.files AND (t.finished_at IS NULL OR m.reply IN ('pending','sending'))
            """)}

    def wechat_cursor(self, epoch: str) -> str:
        with self._lock:
            row = self._db.execute("SELECT cursor FROM wechat_cursor WHERE epoch=?", (epoch,)).fetchone()
        if not row:
            return ""
        return crypt(row[0], "wechat cursor v1 " + epoch.encode().hex(), decrypt=True).decode()

    def wechat_seen(self, epoch: str, message_id: str) -> bool:
        digest = _wechat_digest(epoch, message_id)
        with self._lock:
            return bool(self._db.execute("SELECT 1 FROM wechat_seen WHERE digest=?", (digest,)).fetchone())

    def _enqueue_wechat(self, epoch: str, job: dict) -> None:
        route = (epoch, job["target"], job["serial"])
        thread = None
        if not job.get("new_chat"):
            thread = self._db.execute("""
                SELECT conversation_id FROM wechat_threads WHERE epoch=? AND target=? AND serial=?
            """, route).fetchone()
        task_id = job.get("id") or uuid4().hex
        if not isinstance(task_id, str) or not re.fullmatch("[0-9a-f]{32}", task_id):
            raise ValueError("微信任务编号无效。")
        self.enqueue(
            job["text"], thread[0] if thread else None,
            target=job["target"], serial=job["serial"], _id=task_id,
        )
        if thread is None:
            title = ("微信 · " + " ".join(job["text"].split()))[:80]
            self._db.execute("UPDATE tasks SET custom_title=? WHERE id=?", (title, task_id))
            self._db.execute("""
                INSERT INTO wechat_threads(epoch,target,serial,conversation_id) VALUES(?,?,?,?)
                ON CONFLICT(epoch,target,serial) DO UPDATE SET conversation_id=excluded.conversation_id
            """, (*route, task_id))
        if receipt := job.get("receipt"):
            # Complete the receipt inside the transaction before any worker can see it.
            self._db.execute("""
                UPDATE tasks SET status='completed', result=?, finished_at=? WHERE id=?
            """, (receipt, _now(), task_id))
        context = crypt(job["context"].encode(), "wechat context v1 " + task_id)
        self._db.execute("""
            INSERT INTO wechat_jobs(task_id,epoch,context,files,has_input) VALUES(?,?,?,?,?)
        """, (task_id, epoch, context, bool(job.get("files")), bool(job.get("has_input"))))

    def record_wechat(self, epoch: str, cursor: str, jobs: list[dict]) -> int:
        """Persist a batch prefix and advance the cursor only after all messages were handled."""
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                queued = self._db.execute(
                    "SELECT count(*) FROM tasks WHERE status='queued'"
                ).fetchone()[0]
                added = 0
                for job in jobs:
                    digest = _wechat_digest(epoch, job["message_id"])
                    if self._db.execute("SELECT 1 FROM wechat_seen WHERE digest=?", (digest,)).fetchone():
                        continue
                    if not job.get("receipt"):
                        if queued >= 50:
                            break
                        queued += 1
                    self._enqueue_wechat(epoch, job)
                    self._db.execute("INSERT INTO wechat_seen VALUES(?)", (digest,))
                    added += 1
                else:
                    if cursor:
                        protected = crypt(cursor.encode(), "wechat cursor v1 " + epoch.encode().hex())
                        self._db.execute("""
                            INSERT INTO wechat_cursor(epoch,cursor) VALUES(?,?)
                            ON CONFLICT(epoch) DO UPDATE SET cursor=excluded.cursor
                        """, (epoch, protected))
                self._db.execute("COMMIT")
                return added
            except BaseException:
                self._db.execute("ROLLBACK")
                raise

    def wechat_epoch(self, task_id: str) -> str | None:
        with self._lock:
            row = self._db.execute("SELECT epoch FROM wechat_jobs WHERE task_id=?", (task_id,)).fetchone()
            return row[0] if row else None

    def wechat_context(self, task_id: str, epoch: str) -> str | None:
        with self._lock:
            row = self._db.execute(
                "SELECT context FROM wechat_jobs WHERE task_id=? AND epoch=? AND reply='pending'",
                (task_id, epoch),
            ).fetchone()
        if row is None:
            return None
        return crypt(row["context"], "wechat context v1 " + task_id, decrypt=True).decode()

    def wechat_files(self, task_id: str) -> bool:
        with self._lock:
            row = self._db.execute("SELECT files FROM wechat_jobs WHERE task_id=?", (task_id,)).fetchone()
            return bool(row and row[0])

    def wechat_inputs(self, task_id: str) -> list[str]:
        """Limit context to the last 50 uploads at or before this particular turn."""
        with self._lock:
            rows = self._db.execute("""
                SELECT p.id FROM tasks t JOIN wechat_jobs w ON w.task_id=t.id
                JOIN tasks p ON p.conversation_id=t.conversation_id AND p.seq<=t.seq
                JOIN wechat_jobs prior ON prior.task_id=p.id AND prior.epoch=w.epoch
                WHERE t.id=? AND prior.has_input ORDER BY p.seq DESC LIMIT 50
            """, (task_id,)).fetchall()
            return [row[0] for row in reversed(rows)]

    def wechat_queued(self, epoch: str, conversation_id: str) -> list[dict]:
        with self._lock:
            rows = self._db.execute(f"""
                SELECT {_COLUMNS} FROM tasks t JOIN wechat_jobs w ON t.id=w.task_id
                WHERE w.epoch=? AND t.conversation_id=? AND t.status='queued' ORDER BY t.seq
            """, (epoch, conversation_id))
            return [_public_task(row) for row in rows]

    def active_wechat_files(self, epoch: str) -> set[str]:
        with self._lock:
            return {row[0] for row in self._db.execute("""
                SELECT w.task_id FROM wechat_jobs w JOIN tasks t ON t.id=w.task_id
                WHERE (w.files OR w.has_input) AND (
                    t.finished_at IS NULL OR (w.epoch=? AND w.reply IN ('pending','sending'))
                    OR (w.has_input AND EXISTS (
                        SELECT 1 FROM tasks n JOIN wechat_jobs job ON job.task_id=n.id
                        WHERE n.conversation_id=t.conversation_id AND n.seq>=t.seq AND n.finished_at IS NULL
                    ))
                )
            """, (epoch,))}

    def wechat_reply(self, epoch: str) -> dict | None:
        with self._lock:
            row = self._db.execute("""
                SELECT w.task_id,t.status,t.result,t.error,w.context,w.files
                FROM wechat_jobs w JOIN tasks t ON t.id=w.task_id
                WHERE w.epoch=? AND w.reply='pending' AND t.finished_at IS NOT NULL
                ORDER BY t.finished_at,t.finish_tie,t.seq LIMIT 1
            """, (epoch,)).fetchone()
        if not row:
            return None
        reply = dict(row)
        if reply.pop("files"):
            reply["files"] = True
        purpose = "wechat context v1 " + reply["task_id"]
        reply["context"] = crypt(reply["context"], purpose, decrypt=True).decode()
        return reply

    def wechat_reply_state(self, task_id: str, state: str) -> bool:
        """Claim a finished reply once and discard its private context after delivery or uncertainty."""
        if state not in {"sending", "sent", "unknown"}:
            raise ValueError("微信回信状态无效。")
        previous = "pending" if state == "sending" else "sending"
        with self._lock:
            return self._db.execute("""
                UPDATE wechat_jobs SET reply=:state, context=CASE WHEN :state='sending' THEN context END
                WHERE task_id=:id AND reply=:previous
                  AND EXISTS (SELECT 1 FROM tasks WHERE id=:id AND finished_at IS NOT NULL)
            """, {"state": state, "id": task_id, "previous": previous}).rowcount == 1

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
            return _public_task(row) if row is not None else None

    def get(self, task_id: str) -> dict | None:
        with self._lock:
            row = self._db.execute(f"SELECT {_COLUMNS} FROM tasks WHERE id = ?", (task_id,)).fetchone()
            return _public_task(row) if row is not None else None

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
            return _public_task(row) if row is not None else None

    def add_event(
        self, task_id: str, kind: str, message: str, *, reasoning: str | None = None, detail: str | None = None
    ) -> bool:
        """Persist a progress event only while this task is still running."""
        if kind != "model" or not isinstance(reasoning, str) or not reasoning.strip():
            reasoning = None
        protected = None
        if detail:
            try:
                protected = crypt(detail.encode(), "detail v1 " + task_id)
            except (OSError, UnicodeError):
                logging.getLogger(__name__).warning("Could not protect event detail, retaining summary only")
        if kind == "screenshot" and not protected:
            return False
        with self._lock:
            row = self._db.execute(
                """INSERT INTO task_events (task_id, kind, message, reasoning, created_at, detail)
                   SELECT id, ?, ?, ?, ?, ? FROM tasks WHERE id = ? AND status = 'running'""",
                (kind, message, reasoning, _now(), protected, task_id),
            )
            return row.rowcount == 1

    def detail(self, task_id: str, event_id: int, *, screenshot_only=False) -> str | None:
        if not 0 < event_id <= 2**63 - 1:
            return None
        with self._lock:
            row = self._db.execute(
                "SELECT detail FROM task_events WHERE task_id=? AND id=? AND (?=0 OR kind='screenshot')",
                (task_id, event_id, int(screenshot_only)),
            ).fetchone()
        if row and row["detail"]:
            return crypt(row["detail"], "detail v1 " + task_id, decrypt=True).decode()
        return None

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

    def conversation_info(self, conversation_id: str) -> dict | None:
        with self._lock:
            row = self._db.execute(
                """SELECT coalesce(custom_title, substr(text, 1, 40)) AS title, target, serial, archived FROM tasks
                   WHERE conversation_id = ? ORDER BY seq LIMIT 1""",
                (conversation_id,),
            ).fetchone()
            return {**row, "archived": bool(row["archived"])} if row else None

    def conversation_title(self, conversation_id: str) -> str | None:
        info = self.conversation_info(conversation_id)
        return info["title"] if info else None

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

    def archive_conversation(self, conversation_id: str, archived: bool) -> bool:
        """Set a conversation's visibility, without affecting its tasks or delivery."""
        if not isinstance(archived, bool):
            raise ValueError("归档状态必须是布尔值。")
        with self._lock:
            row = self._db.execute(
                """UPDATE tasks SET archived = ?
                   WHERE seq = (SELECT min(seq) FROM tasks WHERE conversation_id = ?)
                   RETURNING seq""",
                (archived, conversation_id),
            ).fetchone()
            return row is not None

    def delete_conversation(self, conversation_id: str) -> bool:
        """One guarded write removes all turns, the title and their cascaded events."""
        with self._lock:
            deleted = self._db.execute(
                """DELETE FROM tasks WHERE conversation_id = :cid AND NOT EXISTS (
                       SELECT 1 FROM tasks WHERE conversation_id = :cid AND status IN ('running', 'queued')
                   ) RETURNING id, web_attachments IS NOT NULL AS has_files""",
                {"cid": conversation_id},
            ).fetchall()
        self._cleanup_web_files(deleted)
        return bool(deleted)

    def batch_conversations(self, ids: list[str], action: str) -> int:
        """Apply a single action to every selected conversation, or leave all of them intact."""
        if action not in ("archive", "restore", "delete"):
            raise ValueError("请选择归档、恢复或删除会话。")
        if not isinstance(ids, list) or not 1 <= len(ids) <= 500:
            raise ValueError("请一次选择 1 到 500 个会话。")
        selected = tuple(ids)
        if any(not isinstance(cid, str) or not re.fullmatch("[0-9a-f]{32}", cid) for cid in selected):
            raise ValueError("无效的会话编号。")
        if len(set(selected)) != len(selected):
            raise ValueError("会话编号不能重复。")
        slots = ",".join("?" for _ in selected)
        with self._lock:
            # A concurrent connection must not enqueue a follow-up between validation and deletion.
            self._db.execute("BEGIN IMMEDIATE")
            try:
                rows = self._db.execute(
                    f"""SELECT min(seq) AS first_seq, max(status IN ('running','queued')) AS busy
                        FROM tasks WHERE conversation_id IN ({slots}) GROUP BY conversation_id""",
                    selected,
                ).fetchall()
                if len(rows) != len(selected):
                    raise LookupError("部分会话已不存在，请刷新后重新选择。本次未作更改。")
                if action == "delete":
                    busy = sum(row["busy"] for row in rows)
                    if busy:
                        raise ConversationsBusy(f"有 {busy} 个会话仍有执行中或排队的任务，本次未删除任何会话。")
                    deleted = self._db.execute(
                        f"""DELETE FROM tasks WHERE conversation_id IN ({slots})
                            RETURNING id, web_attachments IS NOT NULL AS has_files""", selected,
                    ).fetchall()
                else:
                    # A migrated conversation ID can differ from its first task's ID.
                    self._db.execute(
                        f"UPDATE tasks SET archived = ? WHERE seq IN ({slots})",
                        (action == "archive", *(row["first_seq"] for row in rows)),
                    )
                self._db.execute("COMMIT")
            except BaseException:
                if self._db.in_transaction:
                    self._db.execute("ROLLBACK")
                raise
        if action == "delete":
            self._cleanup_web_files(deleted)
        return len(selected)

    def conversations(
        self, *, limit: int = 40, offset: int = 0, query: str = "", archived: bool = False,
    ) -> list[dict]:
        """Match any turn, retaining the title, count and latest turn of the whole conversation."""
        with self._lock:
            rows = self._db.execute(
                """WITH page AS (
                       SELECT conversation_id, MIN(seq) AS first_seq, MAX(seq) AS last_seq,
                              COUNT(*) AS task_count
                       FROM tasks
                       WHERE (conversation_id IN (
                           SELECT conversation_id FROM tasks WHERE archived = 1
                       )) = :archived
                         AND (:q = '' OR conversation_id IN (
                             SELECT conversation_id FROM tasks
                             WHERE instr(lower(text), lower(:q))
                                OR instr(lower(custom_title), lower(:q))
                                OR instr(lower(result), lower(:q))
                                OR instr(lower(error), lower(:q))
                         ))
                       GROUP BY conversation_id
                       ORDER BY last_seq DESC LIMIT :limit OFFSET :offset
                   )
                   SELECT page.conversation_id AS id, coalesce(first.custom_title, substr(first.text, 1, 40)) AS title,
                          coalesce(last.finished_at, last.started_at, last.created_at) AS updated_at,
                          last.status, page.task_count, last.text AS last_text, first.target, first.serial
                   FROM page
                   JOIN tasks AS first ON first.seq = page.first_seq
                   JOIN tasks AS last ON last.seq = page.last_seq
                   ORDER BY page.last_seq DESC""",
                {"q": query.strip(), "archived": archived, "limit": max(0, limit), "offset": max(0, offset)},
            )
            return [{**row, "archived": archived} for row in rows]

    def conversation(
        self, conversation_id: str, *, limit: int = 30, before: str | None = None,
        skip_media_receipts: bool = False,
    ) -> list[dict]:
        """Return the latest page, oldest first. Cursors are scoped to the selected conversation."""
        with self._lock:
            rows = self._db.execute(
                f"""SELECT {_COLUMNS} FROM tasks
                    WHERE conversation_id = :cid AND (:before IS NULL OR seq < (
                        SELECT seq FROM tasks WHERE id = :before AND conversation_id = :cid
                    ))
                    AND (NOT :skip OR NOT EXISTS (
                        SELECT 1 FROM wechat_jobs w WHERE w.task_id=tasks.id AND w.has_input AND NOT w.files
                    ))
                    ORDER BY seq DESC LIMIT :limit""",
                {"cid": conversation_id, "before": before, "limit": max(0, limit), "skip": skip_media_receipts},
            )
            tasks = {row["id"]: {**_public_task(row), "events": []} for row in rows}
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
            return [_public_task(row) for row in rows]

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
