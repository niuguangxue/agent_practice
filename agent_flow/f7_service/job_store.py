"""F7 服务端任务存储：jobs + job_events（SQLite）。

分工：
- ``jobs``：异步研究任务的当前状态、请求、最终结果/错误、幂等键；
- ``job_events``：只增的事件日志（排队、节点进度、完成、失败），
  SSE 先按 seq 回放历史、再轮询增量，因此断线/晚连接都不丢进度。

并发：
- 多 worker 用 ``claim_job`` 的条件更新（CAS）保证同一个 queued 任务
  只会被一个执行者从 queued 改成 running；
- 幂等键 ``idempotency_key`` 唯一，重复提交返回同一个 job，不重复执行。

这是“业务任务库”；LangGraph 图自身的检查点（F2）是另一套表，二者不混用。
"""
from __future__ import annotations

import json
import sqlite3
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any

QUEUED = "queued"
RUNNING = "running"
SUCCEEDED = "succeeded"
FAILED = "failed"
TERMINAL_STATUSES = {SUCCEEDED, FAILED}


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def new_job_id() -> str:
    return uuid.uuid4().hex[:16]


class JobStore:
    def __init__(self, db_path: str | Path):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(
            str(self.db_path), check_same_thread=False, timeout=30
        )
        self.conn.row_factory = sqlite3.Row
        # WAL + busy_timeout：web 线程与 worker 线程/独立进程并发读写同一文件。
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA busy_timeout=30000")
        self.init_schema()

    def init_schema(self) -> None:
        self.conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS jobs (
                job_id          TEXT PRIMARY KEY,
                thread_id       TEXT NOT NULL,
                request         TEXT NOT NULL,
                status          TEXT NOT NULL DEFAULT 'queued',
                idempotency_key TEXT,
                result_json     TEXT,
                error           TEXT,
                created_at      TEXT,
                started_at      TEXT,
                finished_at     TEXT
            );

            CREATE UNIQUE INDEX IF NOT EXISTS idx_jobs_idem
                ON jobs(idempotency_key)
                WHERE idempotency_key IS NOT NULL;

            CREATE INDEX IF NOT EXISTS idx_jobs_status ON jobs(status);

            CREATE TABLE IF NOT EXISTS job_events (
                seq      INTEGER PRIMARY KEY AUTOINCREMENT,
                job_id   TEXT NOT NULL,
                type     TEXT NOT NULL,
                payload  TEXT,
                ts       TEXT
            );

            CREATE INDEX IF NOT EXISTS idx_events_job_seq
                ON job_events(job_id, seq);
            """
        )
        self.conn.commit()

    # ---------------- jobs ----------------

    def create_job(
        self,
        request: str,
        *,
        job_id: str | None = None,
        thread_id: str | None = None,
        idempotency_key: str | None = None,
    ) -> tuple[dict, bool]:
        """创建任务。命中幂等键时返回 (已有 job, False)，否则 (新 job, True)。"""
        if idempotency_key:
            existing = self.get_by_idempotency_key(idempotency_key)
            if existing is not None:
                return existing, False

        job_id = job_id or new_job_id()
        thread_id = thread_id or f"job:{job_id}"
        now = _now()
        self.conn.execute(
            """INSERT INTO jobs
               (job_id, thread_id, request, status, idempotency_key, created_at)
               VALUES (?, ?, ?, 'queued', ?, ?)""",
            (job_id, thread_id, request, idempotency_key, now),
        )
        self.conn.commit()
        self.add_event(job_id, "queued", {"request": request})
        return self.get_job(job_id), True

    def get_job(self, job_id: str) -> dict | None:
        row = self.conn.execute(
            "SELECT * FROM jobs WHERE job_id=?", (job_id,)
        ).fetchone()
        return self._job_to_dict(row) if row else None

    def get_by_idempotency_key(self, key: str) -> dict | None:
        row = self.conn.execute(
            "SELECT * FROM jobs WHERE idempotency_key=?", (key,)
        ).fetchone()
        return self._job_to_dict(row) if row else None

    def list_jobs(self, limit: int = 30) -> list[dict]:
        rows = self.conn.execute(
            "SELECT * FROM jobs ORDER BY created_at DESC, rowid DESC LIMIT ?",
            (limit,),
        ).fetchall()
        return [self._job_to_dict(r) for r in rows]

    def claim_job(self, job_id: str) -> bool:
        """CAS：仅当任务仍为 queued 时认领为 running。返回是否认领成功。"""
        cur = self.conn.execute(
            """UPDATE jobs SET status='running', started_at=?
               WHERE job_id=? AND status='queued'""",
            (_now(), job_id),
        )
        self.conn.commit()
        return cur.rowcount == 1

    def claim_next_queued(self) -> dict | None:
        """独立 worker 用：取最早的 queued 任务并原子认领。"""
        row = self.conn.execute(
            """SELECT job_id FROM jobs
               WHERE status='queued'
               ORDER BY created_at ASC, rowid ASC LIMIT 1"""
        ).fetchone()
        if row is None:
            return None
        job_id = row["job_id"]
        return self.get_job(job_id) if self.claim_job(job_id) else None

    def mark_succeeded(self, job_id: str, result: dict) -> None:
        self.conn.execute(
            """UPDATE jobs
               SET status='succeeded', result_json=?, error=NULL, finished_at=?
               WHERE job_id=?""",
            (json.dumps(result, ensure_ascii=False, default=str), _now(), job_id),
        )
        self.conn.commit()

    def mark_failed(self, job_id: str, error: str) -> None:
        self.conn.execute(
            """UPDATE jobs SET status='failed', error=?, finished_at=?
               WHERE job_id=?""",
            (error, _now(), job_id),
        )
        self.conn.commit()

    # ---------------- events ----------------

    def add_event(self, job_id: str, event_type: str, payload: dict | None = None) -> int:
        cur = self.conn.execute(
            "INSERT INTO job_events (job_id, type, payload, ts) VALUES (?, ?, ?, ?)",
            (
                job_id,
                event_type,
                json.dumps(payload or {}, ensure_ascii=False, default=str),
                _now(),
            ),
        )
        self.conn.commit()
        return int(cur.lastrowid)

    def list_events(self, job_id: str, after_seq: int = 0) -> list[dict]:
        rows = self.conn.execute(
            """SELECT seq, job_id, type, payload, ts
               FROM job_events
               WHERE job_id=? AND seq>?
               ORDER BY seq ASC""",
            (job_id, after_seq),
        ).fetchall()
        events = []
        for r in rows:
            item = dict(r)
            item["payload"] = json.loads(item["payload"] or "{}")
            events.append(item)
        return events

    @staticmethod
    def _job_to_dict(row: sqlite3.Row) -> dict:
        item = dict(row)
        raw = item.pop("result_json", None)
        item["result"] = json.loads(raw) if raw else None
        return item

    def close(self) -> None:
        self.conn.close()
