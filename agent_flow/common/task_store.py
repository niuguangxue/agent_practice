"""人工审批任务表（业务侧待办存储）。

和 LangGraph checkpointer 的分工：
- checkpointer（SqliteSaver）持久化“图执行到哪个节点、状态是什么”，用于 interrupt/resume；
- approval_tasks 是可查询的业务待办表：待审批列表、审批原因、审批结论、发布状态。

两者可共用同一个 SQLite 文件，但表互不影响。写入均按 task_id 幂等 upsert，
因为 resume 时 interrupt 所在节点会从头重放，upsert 不能产生重复审批单。
"""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime
from pathlib import Path

PENDING = "pending"
APPROVED = "approved"
REJECTED = "rejected"
EDITED = "edited"
PUBLISHED = "published"

_ACTION_TO_STATUS = {
    "approve": APPROVED,
    "reject": REJECTED,
    "edit": EDITED,
}


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


class TaskStore:
    def __init__(self, db_path: str | Path):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.init_schema()

    def init_schema(self) -> None:
        self.conn.execute(
            """
            CREATE TABLE IF NOT EXISTS approval_tasks (
                task_id      TEXT PRIMARY KEY,
                thread_id    TEXT NOT NULL,
                report_date  TEXT,
                reason       TEXT,
                payload_json TEXT,
                status       TEXT NOT NULL DEFAULT 'pending',
                decision_json TEXT,
                created_at   TEXT,
                updated_at   TEXT
            )
            """
        )
        self.conn.commit()

    def upsert_pending(
        self,
        task_id: str,
        thread_id: str,
        report_date: str,
        reason: str,
        payload: dict,
    ) -> None:
        now = _now()
        self.conn.execute(
            """
            INSERT INTO approval_tasks
                (task_id, thread_id, report_date, reason, payload_json,
                 status, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, 'pending', ?, ?)
            ON CONFLICT(task_id) DO UPDATE SET
                reason=excluded.reason,
                payload_json=excluded.payload_json,
                status='pending',
                updated_at=excluded.updated_at
            """,
            (
                task_id,
                thread_id,
                report_date,
                reason,
                json.dumps(payload, ensure_ascii=False, default=str),
                now,
                now,
            ),
        )
        self.conn.commit()

    def mark_decision(self, task_id: str, action: str, decision: dict) -> str:
        status = _ACTION_TO_STATUS.get(action, action)
        self.conn.execute(
            """
            UPDATE approval_tasks
            SET status=?, decision_json=?, updated_at=?
            WHERE task_id=?
            """,
            (
                status,
                json.dumps(decision or {}, ensure_ascii=False, default=str),
                _now(),
                task_id,
            ),
        )
        self.conn.commit()
        return status

    def mark_published(self, task_id: str) -> None:
        self.conn.execute(
            "UPDATE approval_tasks SET status=?, updated_at=? WHERE task_id=?",
            (PUBLISHED, _now(), task_id),
        )
        self.conn.commit()

    def get(self, task_id: str) -> dict | None:
        row = self.conn.execute(
            "SELECT * FROM approval_tasks WHERE task_id=?", (task_id,)
        ).fetchone()
        return self._row_to_dict(row) if row else None

    def list_by_status(self, status: str = PENDING) -> list[dict]:
        rows = self.conn.execute(
            "SELECT * FROM approval_tasks WHERE status=? ORDER BY updated_at DESC",
            (status,),
        ).fetchall()
        return [self._row_to_dict(r) for r in rows]

    def list_pending(self) -> list[dict]:
        return self.list_by_status(PENDING)

    @staticmethod
    def _row_to_dict(row: sqlite3.Row) -> dict:
        item = dict(row)
        item["payload"] = json.loads(item.pop("payload_json") or "{}")
        item["decision"] = json.loads(item.pop("decision_json") or "{}")
        return item

    def close(self) -> None:
        self.conn.close()
