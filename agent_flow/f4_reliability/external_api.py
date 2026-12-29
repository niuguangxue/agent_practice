"""F4：模拟“支持幂等键的外部发布 API”。

真实对应：支付/消息推送/报表开放平台等——客户端为每次业务操作生成稳定的
幂等键（如 ``report:{thread}:{date}``），服务端用它去重；网络超时时客户端
可以安全重试，服务端不会重复执行。

这里用独立的一张表模拟“外部系统自己的幂等存储”（与本地
``published_reports`` 不是同一个库/事务），并可注入“服务端已落库、
但响应在网络中丢失”的故障：此时调用方抛错、本地检查点未更新，
恢复重放必须靠同一个幂等键避免重复发布。
"""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime
from pathlib import Path

from retry import RetryableError


class FakeReportApi:
    def __init__(self, db_path: str | Path):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self.conn.execute(
            """
            CREATE TABLE IF NOT EXISTS sent_reports (
                idem_key    TEXT PRIMARY KEY,
                payload_json TEXT,
                created_at  TEXT
            )
            """
        )
        self.conn.commit()
        # 进程内调用次数（含被幂等去重的重试请求），用于测试观察。
        self.calls = 0
        # 真正产生“首次发送副作用”的次数；重复键不会增加。
        self.sent = 0

    def publish(
        self,
        idem_key: str,
        payload: dict,
        *,
        crash_after_first_commit: bool = False,
    ) -> dict:
        self.calls += 1

        existing = self.conn.execute(
            "SELECT idem_key FROM sent_reports WHERE idem_key=?", (idem_key,)
        ).fetchone()
        if existing is not None:
            # 服务端识别为重复请求：不再次发送，回传首次结果。
            return {
                "idem_key": idem_key,
                "duplicate": True,
                "delivered": False,
                "note": "外部 API 幂等命中，未重复发送",
            }

        self.conn.execute(
            "INSERT INTO sent_reports (idem_key, payload_json, created_at) VALUES (?, ?, ?)",
            (
                idem_key,
                json.dumps(payload, ensure_ascii=False, default=str),
                datetime.now().isoformat(timespec="seconds"),
            ),
        )
        self.conn.commit()
        self.sent += 1

        if crash_after_first_commit:
            # 模拟：服务端已接收并落库，但响应超时/连接重置，调用方以为失败。
            raise RetryableError("连接在服务端提交后重置（响应丢失）")

        return {
            "idem_key": idem_key,
            "duplicate": False,
            "delivered": True,
            "note": "外部 API 首次发送成功",
        }

    def count_sent_rows(self) -> int:
        return self.conn.execute(
            "SELECT COUNT(*) AS n FROM sent_reports"
        ).fetchone()[0]

    def close(self) -> None:
        self.conn.close()
