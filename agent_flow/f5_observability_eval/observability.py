"""F5 可观测：每次评估运行、每个节点 span、token 用量落 SQLite。

三张表：
- ``runs``：一个用例（或一次请求）一条，记录总耗时、状态、token、错误；
- ``spans``：一次 run 内部的节点级耗时/异常（由 Tracer.span 埋点）；
- ``eval_runs`` / ``eval_results``：整批黄金集评估的汇总与逐条判定结果。

设计为零外部服务：本地 SQLite + 标准库计时。token 通过 LangChain 回调
从模型返回的 ``usage_metadata`` 提取；没有模型调用时为 0。
"""
from __future__ import annotations

import json
import sqlite3
import time
import uuid
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime
from pathlib import Path
from typing import Any

_run_state: ContextVar[dict | None] = ContextVar("f5_run_state", default=None)


def _now() -> str:
    return datetime.now().isoformat(timespec="milliseconds")


def extract_usage_from_llm_result(response: Any) -> tuple[int, int]:
    """从 LangChain ``LLMResult`` 提取 (prompt_tokens, completion_tokens)。

    优先用新版 ``AIMessage.usage_metadata``，兼容旧版 ``llm_output.token_usage``。
    单独成函数便于用假对象离线测试，不依赖真实模型。
    """
    prompt = completion = 0

    generations = getattr(response, "generations", None) or []
    for gen_list in generations:
        for gen in gen_list or []:
            message = getattr(gen, "message", None)
            usage = getattr(message, "usage_metadata", None)
            if isinstance(usage, dict):
                prompt += int(usage.get("input_tokens") or usage.get("prompt_tokens") or 0)
                completion += int(
                    usage.get("output_tokens") or usage.get("completion_tokens") or 0
                )

    llm_output = getattr(response, "llm_output", None)
    if isinstance(llm_output, dict):
        token_usage = llm_output.get("token_usage") or llm_output.get("usage") or {}
        if isinstance(token_usage, dict):
            prompt += int(token_usage.get("prompt_tokens") or token_usage.get("input_tokens") or 0)
            completion += int(
                token_usage.get("completion_tokens") or token_usage.get("output_tokens") or 0
            )

    return prompt, completion


class ObservabilityStore:
    def __init__(self, db_path: str | Path):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.init_schema()

    def init_schema(self) -> None:
        self.conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS runs (
                run_id            TEXT PRIMARY KEY,
                suite_name        TEXT,
                case_id           TEXT,
                backend           TEXT,
                thread_id         TEXT,
                status            TEXT,
                duration_ms       REAL,
                prompt_tokens     INTEGER DEFAULT 0,
                completion_tokens INTEGER DEFAULT 0,
                total_tokens      INTEGER DEFAULT 0,
                error             TEXT,
                started_at        TEXT
            );

            CREATE TABLE IF NOT EXISTS spans (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                run_id      TEXT,
                node        TEXT,
                status      TEXT,
                duration_ms REAL,
                error       TEXT,
                ts          TEXT
            );

            CREATE TABLE IF NOT EXISTS eval_runs (
                eval_run_id TEXT PRIMARY KEY,
                suite_name  TEXT,
                backend     TEXT,
                total       INTEGER,
                passed      INTEGER,
                failed      INTEGER,
                pass_rate   REAL,
                duration_ms REAL,
                created_at  TEXT,
                summary_json TEXT
            );

            CREATE TABLE IF NOT EXISTS eval_results (
                id           INTEGER PRIMARY KEY AUTOINCREMENT,
                eval_run_id  TEXT,
                case_id      TEXT,
                status       TEXT,
                passed       INTEGER,
                duration_ms  REAL,
                answer       TEXT,
                failures_json TEXT,
                checks_json  TEXT,
                ts           TEXT
            );

            CREATE INDEX IF NOT EXISTS idx_eval_results_run
                ON eval_results(eval_run_id);
            CREATE INDEX IF NOT EXISTS idx_spans_run ON spans(run_id);
            """
        )
        self.conn.commit()

    # ---------------- runs / spans ----------------

    def insert_run_start(
        self, run_id: str, suite_name: str, case_id: str,
        backend: str | None, thread_id: str | None,
    ) -> None:
        self.conn.execute(
            """INSERT INTO runs
               (run_id, suite_name, case_id, backend, thread_id, status, started_at)
               VALUES (?, ?, ?, ?, ?, 'running', ?)""",
            (run_id, suite_name, case_id, backend, thread_id, _now()),
        )
        self.conn.commit()

    def finish_run(
        self, run_id: str, status: str, duration_ms: float,
        prompt_tokens: int, completion_tokens: int, error: str | None,
    ) -> None:
        self.conn.execute(
            """UPDATE runs SET status=?, duration_ms=?, prompt_tokens=?,
                   completion_tokens=?, total_tokens=?, error=?
               WHERE run_id=?""",
            (
                status, duration_ms, prompt_tokens, completion_tokens,
                prompt_tokens + completion_tokens, error, run_id,
            ),
        )
        self.conn.commit()

    def add_span(
        self, run_id: str, node: str, status: str,
        duration_ms: float, error: str | None,
    ) -> None:
        self.conn.execute(
            """INSERT INTO spans (run_id, node, status, duration_ms, error, ts)
               VALUES (?, ?, ?, ?, ?, ?)""",
            (run_id, node, status, duration_ms, error, _now()),
        )
        self.conn.commit()

    def get_run(self, run_id: str) -> dict | None:
        row = self.conn.execute(
            "SELECT * FROM runs WHERE run_id=?", (run_id,)
        ).fetchone()
        return dict(row) if row else None

    def list_spans(self, run_id: str) -> list[dict]:
        rows = self.conn.execute(
            "SELECT * FROM spans WHERE run_id=? ORDER BY id", (run_id,)
        ).fetchall()
        return [dict(r) for r in rows]

    # ---------------- eval runs ----------------

    def save_eval_run(self, summary: dict, results: list[dict]) -> str:
        eval_run_id = summary.get("eval_run_id") or uuid.uuid4().hex[:12]
        self.conn.execute(
            """INSERT INTO eval_runs
               (eval_run_id, suite_name, backend, total, passed, failed,
                pass_rate, duration_ms, created_at, summary_json)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                eval_run_id,
                summary.get("suite_name"),
                summary.get("backend"),
                summary.get("total"),
                summary.get("passed"),
                summary.get("failed"),
                summary.get("pass_rate"),
                summary.get("duration_ms"),
                _now(),
                json.dumps(summary, ensure_ascii=False, default=str),
            ),
        )
        for r in results:
            self.conn.execute(
                """INSERT INTO eval_results
                   (eval_run_id, case_id, status, passed, duration_ms, answer,
                    failures_json, checks_json, ts)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    eval_run_id,
                    r.get("case_id"),
                    r.get("status"),
                    1 if r.get("passed") else 0,
                    r.get("duration_ms"),
                    (r.get("answer") or "")[:4000],
                    json.dumps(r.get("failures", []), ensure_ascii=False),
                    json.dumps(r.get("checks", []), ensure_ascii=False),
                    _now(),
                ),
            )
        self.conn.commit()
        return eval_run_id

    def list_eval_runs(self, suite_name: str | None = None, limit: int = 20) -> list[dict]:
        if suite_name:
            rows = self.conn.execute(
                """SELECT * FROM eval_runs WHERE suite_name=?
                   ORDER BY created_at DESC, rowid DESC LIMIT ?""",
                (suite_name, limit),
            ).fetchall()
        else:
            rows = self.conn.execute(
                "SELECT * FROM eval_runs ORDER BY created_at DESC, rowid DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [dict(r) for r in rows]

    def latest_eval_run(self, suite_name: str) -> dict | None:
        rows = self.list_eval_runs(suite_name, limit=1)
        return self.get_eval_run(rows[0]["eval_run_id"]) if rows else None

    def get_eval_run(self, eval_run_id: str) -> dict | None:
        head = self.conn.execute(
            "SELECT * FROM eval_runs WHERE eval_run_id=?", (eval_run_id,)
        ).fetchone()
        if head is None:
            return None
        summary = dict(head)
        rows = self.conn.execute(
            "SELECT * FROM eval_results WHERE eval_run_id=? ORDER BY id",
            (eval_run_id,),
        ).fetchall()
        results = []
        for row in rows:
            item = dict(row)
            item["passed"] = bool(item["passed"])
            item["failures"] = json.loads(item.pop("failures_json") or "[]")
            item["checks"] = json.loads(item.pop("checks_json") or "[]")
            results.append(item)
        summary["results"] = results
        return summary

    def close(self) -> None:
        self.conn.close()


class Tracer:
    """绑定一个 ObservabilityStore，用上下文管理器记录 run/span。

    run 之间通过 contextvar 隔离当前 run_id 与 token 累加，嵌套 span 自动归属。
    """

    def __init__(self, store: ObservabilityStore | None):
        self.store = store

    @property
    def current_run_id(self) -> str | None:
        state = _run_state.get()
        return state["run_id"] if state else None

    @contextmanager
    def run(
        self,
        case_id: str,
        *,
        suite_name: str = "default",
        backend: str | None = None,
        thread_id: str | None = None,
    ):
        run_id = uuid.uuid4().hex[:16]
        if self.store is not None:
            self.store.insert_run_start(
                run_id, suite_name, case_id, backend, thread_id
            )

        token = _run_state.set(
            {"run_id": run_id, "prompt": 0, "completion": 0}
        )
        start = time.perf_counter()
        error: str | None = None
        status = "ok"
        try:
            yield run_id
        except Exception as exc:  # noqa: BLE001 - 记录后继续抛出，由评估器兜底
            status = "error"
            error = f"{type(exc).__name__}: {exc}"
            raise
        finally:
            duration_ms = (time.perf_counter() - start) * 1000
            state = _run_state.get() or {"prompt": 0, "completion": 0}
            if self.store is not None:
                self.store.finish_run(
                    run_id,
                    status,
                    duration_ms,
                    state["prompt"],
                    state["completion"],
                    error,
                )
            _run_state.reset(token)

    def add_usage(self, prompt_tokens: int, completion_tokens: int) -> None:
        state = _run_state.get()
        if state is None:
            return
        state["prompt"] += int(prompt_tokens or 0)
        state["completion"] += int(completion_tokens or 0)

    @contextmanager
    def span(self, node: str):
        run_id = self.current_run_id
        start = time.perf_counter()
        error: str | None = None
        status = "ok"
        try:
            yield
        except Exception as exc:  # noqa: BLE001
            status = "error"
            error = f"{type(exc).__name__}: {exc}"
            raise
        finally:
            duration_ms = (time.perf_counter() - start) * 1000
            if self.store is not None and run_id is not None:
                self.store.add_span(run_id, node, status, duration_ms, error)

    def usage_callback(self):
        """返回绑定到当前 run 的 LangChain 回调；无活动 run 时用量被忽略。"""
        from langchain_core.callbacks import BaseCallbackHandler

        tracer = self

        class _UsageHandler(BaseCallbackHandler):
            def on_llm_end(self, response, **kwargs):  # noqa: ANN001
                prompt, completion = extract_usage_from_llm_result(response)
                tracer.add_usage(prompt, completion)

        return _UsageHandler()
