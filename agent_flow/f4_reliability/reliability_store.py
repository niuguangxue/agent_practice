"""F4 可靠性存储：并发租约锁 + 发布幂等台账（SQLite）。

两张表对应两个真实问题：

1. ``run_leases``：防止定时任务/cron 重复触发或多 worker 并发跑同一个作业。
   租约带 TTL，持有者崩溃后，超时租约可被别人抢占，避免死锁。

2. ``published_reports``：图侧发布台账，以确定性幂等键（thread+日期）为主键。
   节点因“外部调用成功但检查点未写入”而重放时，用它判断本地是否已完成。

注意：这是“自己系统”的库；被调用的外部发布 API 有它自己的幂等存储，
见 ``external_api.py``。真实环境两者不在同一数据库、无法同一事务，
所以要靠稳定幂等键 + 失败重放达成“效果上只发布一次”。
"""
from __future__ import annotations

import json
import os
import sqlite3
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any


def _now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")


def new_owner() -> str:
    return f"pid-{os.getpid()}-{uuid.uuid4().hex[:8]}"


class ReliabilityStore:
    def __init__(self, db_path: str | Path):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.init_schema()

    def init_schema(self) -> None:
        self.conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS run_leases (
                lock_key   TEXT PRIMARY KEY,
                owner      TEXT NOT NULL,
                expires_at REAL NOT NULL,
                updated_at TEXT
            );

            CREATE TABLE IF NOT EXISTS published_reports (
                idem_key    TEXT PRIMARY KEY,
                thread_id   TEXT NOT NULL,
                report_date TEXT,
                status      TEXT NOT NULL DEFAULT 'done',
                result_json TEXT,
                created_at  TEXT,
                updated_at  TEXT
            );
            """
        )
        self.conn.commit()

    # ---------------- 租约锁 ----------------

    def acquire_lease(
        self,
        lock_key: str,
        owner: str | None = None,
        ttl_seconds: float = 300.0,
        *,
        now: float | None = None,
    ) -> str | None:
        """获取租约。成功返回 owner 令牌；被他人持有且未过期返回 None。

        同一 owner 重复获取会刷新租约（可重入）；过期租约可被新 owner 抢占。
        ``now`` 可注入，便于测试 TTL 过期。
        """
        import time

        current_time = time.time() if now is None else now
        token = owner or new_owner()

        row = self.conn.execute(
            "SELECT owner, expires_at FROM run_leases WHERE lock_key=?",
            (lock_key,),
        ).fetchone()

        if (
            row is not None
            and row["owner"] != token
            and float(row["expires_at"]) > current_time
        ):
            return None

        self.conn.execute(
            """
            INSERT INTO run_leases (lock_key, owner, expires_at, updated_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(lock_key) DO UPDATE SET
                owner=excluded.owner,
                expires_at=excluded.expires_at,
                updated_at=excluded.updated_at
            """,
            (lock_key, token, current_time + ttl_seconds, _now_iso()),
        )
        self.conn.commit()
        return token

    def release_lease(self, lock_key: str, owner: str) -> bool:
        """仅持有者本人能释放；返回是否真的删除了租约。"""
        cur = self.conn.execute(
            "DELETE FROM run_leases WHERE lock_key=? AND owner=?",
            (lock_key, owner),
        )
        self.conn.commit()
        return cur.rowcount > 0

    def get_lease(self, lock_key: str) -> dict | None:
        row = self.conn.execute(
            "SELECT * FROM run_leases WHERE lock_key=?", (lock_key,)
        ).fetchone()
        return dict(row) if row else None

    # ---------------- 发布台账 ----------------

    def mark_report_published(
        self,
        idem_key: str,
        thread_id: str,
        report_date: str,
        result: dict[str, Any],
    ) -> None:
        now = _now_iso()
        self.conn.execute(
            """
            INSERT INTO published_reports
                (idem_key, thread_id, report_date, status, result_json,
                 created_at, updated_at)
            VALUES (?, ?, ?, 'done', ?, ?, ?)
            ON CONFLICT(idem_key) DO UPDATE SET
                status='done',
                result_json=excluded.result_json,
                updated_at=excluded.updated_at
            """,
            (
                idem_key,
                thread_id,
                report_date,
                json.dumps(result, ensure_ascii=False, default=str),
                now,
                now,
            ),
        )
        self.conn.commit()

    def get_published_report(self, idem_key: str) -> dict | None:
        row = self.conn.execute(
            "SELECT * FROM published_reports WHERE idem_key=?", (idem_key,)
        ).fetchone()
        if row is None:
            return None
        item = dict(row)
        item["result"] = json.loads(item.pop("result_json") or "{}")
        return item

    def count_published(self) -> int:
        return self.conn.execute(
            "SELECT COUNT(*) AS n FROM published_reports"
        ).fetchone()["n"]

    def close(self) -> None:
        self.conn.close()
