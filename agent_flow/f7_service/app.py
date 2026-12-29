"""F7 HTTP 服务：提交研究任务、查询状态、SSE 实时事件。

复用 F6 Plan-Execute 图与 F7 JobStore/JobRunner。默认只监听本机；
需要手机局域网访问时用 run_server.py 并设置 HOST=0.0.0.0。

路由：
- POST /api/jobs                 创建任务（支持幂等键），后台异步执行
- GET  /api/jobs                 最近任务列表
- GET  /api/jobs/{id}            任务状态与最终结果
- GET  /api/jobs/{id}/events     事件历史（支持 ?after_seq= 断线续传）
- GET  /api/jobs/{id}/stream     SSE：先回放历史，再推送增量直到 completed/failed
- GET  /healthz                  健康检查
- GET  /                         单页控制台（static/index.html）
"""
from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import FileResponse, StreamingResponse
from pydantic import BaseModel, Field

from job_store import TERMINAL_STATUSES, JobStore
from runner import JobRunner, default_graph_factory

HERE = Path(__file__).resolve().parent
INDEX_HTML = HERE / "static" / "index.html"
DEFAULT_DB = HERE.parent / "data" / "f7_jobs.db"

TERMINAL_EVENT_TYPES = {"completed", "failed"}


class JobCreate(BaseModel):
    request: str = Field(..., min_length=1, description="研究请求，不能为空")
    thread_id: str | None = None
    idempotency_key: str | None = None


def _public_job(job: dict) -> dict:
    """列表/创建响应不带庞大 findings，详情接口才返回完整 result。"""
    return {
        "job_id": job["job_id"],
        "thread_id": job["thread_id"],
        "request": job["request"],
        "status": job["status"],
        "idempotency_key": job.get("idempotency_key"),
        "error": job.get("error"),
        "created_at": job.get("created_at"),
        "started_at": job.get("started_at"),
        "finished_at": job.get("finished_at"),
        "result": job.get("result"),
    }


def create_app(
    db_path: str | Path = DEFAULT_DB,
    *,
    data_dir: str | None = None,
    graph_factory=None,
    runner: JobRunner | None = None,
) -> FastAPI:
    store = JobStore(db_path)
    own_runner = runner is None
    runner = runner or JobRunner(
        store,
        graph_factory=graph_factory
        or (lambda: default_graph_factory(data_dir)),
    )

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        yield
        if own_runner:
            runner.shutdown(wait=False)
        store.close()

    app = FastAPI(title="F7 持仓研究任务服务", version="0.1.0", lifespan=lifespan)
    # 工厂阶段就挂载，便于未进入 lifespan（如部分测试）时也能取到并清理。
    app.state.store = store
    app.state.runner = runner

    @app.get("/healthz")
    def healthz() -> dict:
        return {"ok": True, "service": "f7-research-jobs"}

    @app.get("/")
    def index() -> FileResponse:
        if not INDEX_HTML.exists():
            raise HTTPException(status_code=404, detail="前端页面缺失")
        return FileResponse(str(INDEX_HTML))

    @app.post("/api/jobs", status_code=201)
    def create_job(body: JobCreate) -> dict:
        request = body.request.strip()
        if not request:
            raise HTTPException(status_code=422, detail="request 不能为空白")

        job, created = store.create_job(
            request,
            thread_id=body.thread_id,
            idempotency_key=body.idempotency_key,
        )
        # 只有新任务才调度；幂等命中的已存在任务不重复执行。
        if created and job["status"] == "queued":
            runner.submit_async(job)

        return {**_public_job(job), "created": created}

    @app.get("/api/jobs")
    def list_jobs(limit: int = Query(30, ge=1, le=200)) -> dict:
        return {"jobs": [_public_job(j) for j in store.list_jobs(limit)]}

    @app.get("/api/jobs/{job_id}")
    def get_job(job_id: str) -> dict:
        job = store.get_job(job_id)
        if job is None:
            raise HTTPException(status_code=404, detail="job 不存在")
        return _public_job(job)

    @app.get("/api/jobs/{job_id}/events")
    def get_events(
        job_id: str, after_seq: int = Query(0, ge=0)
    ) -> dict:
        if store.get_job(job_id) is None:
            raise HTTPException(status_code=404, detail="job 不存在")
        return {"events": store.list_events(job_id, after_seq)}

    @app.get("/api/jobs/{job_id}/stream")
    async def stream_events(
        job_id: str, after_seq: int = Query(0, ge=0)
    ) -> StreamingResponse:
        if store.get_job(job_id) is None:
            raise HTTPException(status_code=404, detail="job 不存在")

        async def event_generator():
            seq = after_seq
            idle_rounds = 0
            while True:
                events = store.list_events(job_id, seq)
                saw_terminal_event = False

                for event in events:
                    seq = event["seq"]
                    if event["type"] in TERMINAL_EVENT_TYPES:
                        saw_terminal_event = True
                    payload = json.dumps(event, ensure_ascii=False, default=str)
                    yield (
                        f"id: {event['seq']}\n"
                        f"event: {event['type']}\n"
                        f"data: {payload}\n\n"
                    )

                if saw_terminal_event:
                    # 显式结束事件，前端 EventSource 收到后可主动关闭。
                    yield "event: done\ndata: {}\n\n"
                    break

                # 兜底：任务已终态但终态事件因极端时序缺失时，避免无限挂起。
                job = store.get_job(job_id)
                if job and job["status"] in TERMINAL_STATUSES and not events:
                    idle_rounds += 1
                    if idle_rounds > 20:  # 约 5 秒无新事件
                        yield "event: done\ndata: {}\n\n"
                        break
                else:
                    idle_rounds = 0

                await asyncio.sleep(0.25)

        return StreamingResponse(
            event_generator(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )

    return app
