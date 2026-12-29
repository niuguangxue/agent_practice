"""F7 任务执行器：把 F6 的 Plan-Execute 图跑在后台，并把进度写入事件日志。

两种用法：
- Web 进程内：``JobRunner.submit_async(job)`` 丢进线程池，适合单机/演示；
- 独立 worker 进程：循环调用 ``claim_and_run_next()``，用 CAS 认领 queued 任务，
  可与 Web 进程分离、可多副本（同一任务不会被两个 worker 执行）。

图本身是确定性只读计算；业务上的“部分标的失败/需澄清”属于正常完成
（status=partial/clarify），只有图抛异常才把 job 标记为 failed。
"""
from __future__ import annotations

import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Callable

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
F6_DIR = ROOT / "f6_planning_subgraphs"
for p in (str(ROOT), str(F6_DIR)):
    if p not in sys.path:
        sys.path.insert(0, p)

from job_store import JobStore  # noqa: E402


def default_graph_factory(data_dir: str | None = None):
    # 延迟导入，便于测试用假图替换，也避免无依赖时导入本模块即失败。
    from plan_execute_graph import build_plan_execute_graph

    return build_plan_execute_graph(data_dir=data_dir)


class JobRunner:
    def __init__(
        self,
        store: JobStore,
        *,
        graph_factory: Callable[[], object] | None = None,
        max_workers: int = 2,
    ):
        self.store = store
        self.graph_factory = graph_factory or (lambda: default_graph_factory())
        self.executor = ThreadPoolExecutor(
            max_workers=max_workers, thread_name_prefix="f7-worker"
        )

    # ---------- 异步入口 ----------

    def submit_async(self, job: dict) -> None:
        """提交一个刚创建的 queued 任务到线程池（幂等重复 job 不应再调）。"""
        self.executor.submit(self.process_job, job["job_id"])

    def shutdown(self, wait: bool = True) -> None:
        self.executor.shutdown(wait=wait)

    # ---------- 同步执行原语 ----------

    def process_job(self, job_id: str) -> bool:
        """认领并执行指定任务；认领失败（已被别的 worker 拿走）返回 False。"""
        job = self.store.get_job(job_id)
        if job is None or job["status"] != "queued":
            return False
        if not self.store.claim_job(job_id):
            return False
        self._execute(job)
        return True

    def claim_and_run_next(self) -> dict | None:
        """认领最早的 queued 任务并执行（供独立 worker 循环）。"""
        job = self.store.claim_next_queued()
        if job is None:
            return None
        self._execute(job)
        return self.store.get_job(job["job_id"])

    def drain(self, limit: int = 100) -> int:
        """同步排空所有 queued 任务（测试 / 一次性 worker）。返回处理条数。"""
        processed = 0
        for _ in range(limit):
            queued = [
                j for j in self.store.list_jobs(limit=limit)
                if j["status"] == "queued"
            ]
            if not queued:
                break
            # list_jobs 按时间倒序；取最早的一条。
            job = queued[-1]
            if self.process_job(job["job_id"]):
                processed += 1
        return processed

    # ---------- 真正跑图 ----------

    def _execute(self, job: dict) -> None:
        job_id = job["job_id"]
        request = job["request"]
        self.store.add_event(job_id, "started", {"thread_id": job.get("thread_id")})

        try:
            graph = self.graph_factory()
            findings: list[dict] = []
            final_update: dict = {}

            stream = graph.stream(
                {"request": request, "findings": [], "audit": []},
                config={"recursion_limit": 60},
                stream_mode="updates",
            )

            for chunk in stream:
                # updates 模式：{节点名: 该节点返回的状态增量}
                for node, update in (chunk or {}).items():
                    if not isinstance(update, dict):
                        continue
                    new_findings = update.get("findings")
                    if isinstance(new_findings, list):
                        findings.extend(new_findings)

                    audit = update.get("audit") or []
                    self.store.add_event(job_id, "node", {
                        "node": node,
                        "audit": audit[-1] if audit else None,
                        "step_index": update.get("step_index"),
                        "status": update.get("status"),
                    })

                    # 最终字段以 synthesize/clarify 节点的返回为准。
                    for key in ("final_report", "status", "plan_note"):
                        if key in update:
                            final_update[key] = update[key]

            result = {
                "status": final_update.get("status", "done"),
                "report": final_update.get("final_report", ""),
                "plan_note": final_update.get("plan_note", ""),
                "findings_count": len(findings),
                "findings": findings,
            }
            self.store.mark_succeeded(job_id, result)
            self.store.add_event(job_id, "completed", {
                "status": result["status"],
                "findings_count": result["findings_count"],
            })
        except Exception as exc:  # noqa: BLE001 - 任何异常都落库，不让 worker 线程静默死掉
            error = f"{type(exc).__name__}: {exc}"
            self.store.mark_failed(job_id, error)
            self.store.add_event(job_id, "failed", {"error": error})
