"""M7：持仓复盘 Web 台（FastAPI + SSE）。

在 agent_practice/ 根目录运行：
  .venv/bin/python finance_coach/m7/web_app.py
然后浏览器打开 http://127.0.0.1:8770

设计要点：
- 不重写计算：所有数字、落库、摘要降级都复用 M6 的 run_daily()。
- SSE 实时步骤：M6 每完成一个步骤通过 on_event 回调推送，Web 层用队列转给浏览器。
- 并发保护：同一日期同时只允许一个运行任务（内存锁，教学版；多进程/重启不保留）。
- 只读接口直接查 M6 的 SQLite；写操作只有“触发一次本地复盘”，不接券商、不下单。
"""
from __future__ import annotations

import json
import queue
import sys
import threading
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, StreamingResponse
from pydantic import BaseModel

M7_DIR = Path(__file__).resolve().parent
M6_DIR = M7_DIR.parent / "m6"
STATIC_DIR = M7_DIR / "static"

sys.path.insert(0, str(M6_DIR))

import daily_workflow as wf  # noqa: E402

HOST = "127.0.0.1"
PORT = 8770

STEP_LABELS = {
    "sync": "同步 CSV",
    "compute_snapshot": "as-of 计算快照",
    "persist_snapshot": "保存快照",
    "generate_summary": "生成摘要",
    "persist_report": "保存报告",
}

STATUS_LABELS = {
    "success": "成功",
    "degraded": "降级继续",
    "skipped": "跳过",
    "failed": "失败",
}


class RunRequest(BaseModel):
    date: str | None = None
    use_llm: bool = False


def _public_result(result: dict) -> dict:
    """SSE done 事件只带状态与提示，完整 Markdown 由前端随后走详情接口拉取。"""
    return {
        "run_id": result.get("run_id"),
        "report_date": result.get("report_date"),
        "status": result.get("status"),
        "summary_source": result.get("summary_source"),
        "warnings": result.get("warnings", []),
        "report_path": result.get("report_path"),
        "error": result.get("error"),
    }


def create_app(
    *,
    data_dir: Path | str | None = None,
    db_path: Path | str | None = None,
    report_dir: Path | str | None = None,
) -> FastAPI:
    """应用工厂：测试可注入临时 data/db/report 目录，生产用 M6 默认路径。"""
    data_dir = Path(data_dir) if data_dir else wf.DATA_DIR
    db_path = Path(db_path) if db_path else wf.DEFAULT_DB_PATH
    report_dir = Path(report_dir) if report_dir else wf.REPORT_DIR

    app = FastAPI(title="M7 持仓复盘台")
    running: set[str] = set()
    run_lock = threading.Lock()

    def ensure_schema() -> None:
        conn = wf.finance_db.connect(db_path)
        try:
            wf.init_m6_db(conn)
        finally:
            conn.close()

    def run_workflow(date: str | None, use_llm: bool, on_event=None) -> dict:
        return wf.run_daily(
            date,
            data_dir=data_dir,
            db_path=db_path,
            report_dir=report_dir,
            use_llm=use_llm,
            trigger_type="web",
            on_event=on_event,
        )

    # ---------------- 页面 ----------------

    @app.get("/", include_in_schema=False)
    def index():
        index_file = STATIC_DIR / "index.html"
        if not index_file.exists():
            raise HTTPException(status_code=500, detail=f"缺少前端文件：{index_file}")
        return FileResponse(index_file)

    @app.get("/api/config")
    def config():
        from datetime import datetime

        return {
            "default_date": datetime.now().date().isoformat(),
            "step_labels": STEP_LABELS,
            "status_labels": STATUS_LABELS,
        }

    # ---------------- 只读查询 ----------------

    @app.get("/api/reports")
    def list_reports():
        ensure_schema()
        return wf.list_reports(db_path)

    @app.get("/api/reports/{date}")
    def get_report(date: str):
        try:
            wf.validate_date(date)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        report = wf.get_report(date, db_path)
        if report is None:
            raise HTTPException(status_code=404, detail=f"未找到 {date} 的报告")
        return report

    @app.get("/api/runs")
    def list_runs(limit: int = 20):
        ensure_schema()
        limit = max(1, min(int(limit), 100))
        conn = wf.finance_db.connect(db_path)
        try:
            rows = conn.execute(
                """
                SELECT run_id, report_date, status, trigger_type,
                       steps_json, warnings_json, error, started_at, finished_at
                FROM daily_report_runs
                ORDER BY started_at DESC, rowid DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
        finally:
            conn.close()

        items: list[dict[str, Any]] = []
        for row in rows:
            item = dict(row)
            item["steps"] = json.loads(item.pop("steps_json") or "[]")
            item["warnings"] = json.loads(item.pop("warnings_json") or "[]")
            items.append(item)
        return items

    # ---------------- 触发运行（同步 JSON，方便脚本/测试） ----------------

    @app.post("/api/run")
    def run_sync(body: RunRequest):
        date = body.date
        if date:
            try:
                wf.validate_date(date)
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc

        key = date or "today"
        with run_lock:
            if key in running:
                raise HTTPException(status_code=409, detail=f"{key} 已有运行任务")
            running.add(key)

        try:
            result = run_workflow(date, body.use_llm)
        except Exception as exc:  # 日期/计算等致命错误返回 500，信息可展示
            raise HTTPException(status_code=500, detail=f"{type(exc).__name__}: {exc}") from exc
        finally:
            with run_lock:
                running.discard(key)

        return _public_result(result)

    # ---------------- SSE 流式运行（浏览器实时步骤） ----------------

    @app.get("/api/run/stream")
    def run_stream(date: str | None = None, use_llm: bool = False):
        if date:
            try:
                wf.validate_date(date)
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc

        key = date or "today"
        with run_lock:
            if key in running:
                raise HTTPException(status_code=409, detail=f"{key} 已有运行任务")
            running.add(key)

        events: queue.Queue = queue.Queue()
        sentinel = object()

        def emit(event: str, data: dict) -> None:
            events.put((event, data))

        def on_step(step: dict) -> None:
            emit("step", step)

        def worker() -> None:
            try:
                result = run_workflow(date, use_llm, on_event=on_step)
                emit("done", _public_result(result))
            except Exception as exc:  # 致命错误也通过 error 事件告知页面
                emit("fatal", {"error": f"{type(exc).__name__}: {exc}"})
            finally:
                with run_lock:
                    running.discard(key)
                events.put(sentinel)

        threading.Thread(target=worker, daemon=True).start()

        def event_generator():
            while True:
                item = events.get()
                if item is sentinel:
                    break
                event, data = item
                payload = json.dumps(data, ensure_ascii=False)
                yield f"event: {event}\ndata: {payload}\n\n"

        return StreamingResponse(
            event_generator(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    return app


app = create_app()


if __name__ == "__main__":
    import uvicorn

    print(f"M7 持仓复盘台：http://{HOST}:{PORT}")
    uvicorn.run(app, host=HOST, port=PORT, log_level="info")
