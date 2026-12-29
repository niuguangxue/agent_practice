"""F5 评估运行器：批量跑黄金集、判定、落库，并与上一基线对比。

- ``run_suite`` 对每条用例计时、开 trace run、捕获异常、调用规则判定器；
- 结果可存入 ObservabilityStore，形成可回溯的 eval_run；
- ``compare_reports`` 对比两次评估，指出“新引入的失败”和“修复的用例”，
  这是改 prompt / 加节点 / 换模型时最关键的回归信号。

注意：规则判定只能发现缺失、越界、数字不一致等显性问题，不能证明回答专业正确；
模糊样本应标记并人工复核（与 M4 一致）。
"""
from __future__ import annotations

import time
import uuid
from contextlib import nullcontext
from typing import Callable

from checks import judge
from observability import ObservabilityStore, Tracer

InvokeFn = Callable[[str], dict]


def run_suite(
    cases: list[dict],
    invoke_fn: InvokeFn,
    *,
    store: ObservabilityStore | None = None,
    suite_name: str = "finance-golden",
    backend: str = "unknown",
    save: bool = True,
) -> dict:
    """执行整批用例，返回汇总报告；save=True 时落库为一条 eval_run。"""
    tracer = Tracer(store) if store is not None else None
    eval_run_id = uuid.uuid4().hex[:12]
    started = time.perf_counter()
    results: list[dict] = []

    for case in cases:
        case_id = case["id"]
        question = case["question"]
        t0 = time.perf_counter()
        output: dict = {}
        verdict: dict
        run_id: str | None = None
        error: str | None = None

        cm = (
            tracer.run(case_id, suite_name=suite_name, backend=backend)
            if tracer is not None
            else nullcontext(None)
        )
        try:
            with cm as rid:
                run_id = rid
                output = invoke_fn(question) or {}
                # 后端也可直接回报 token（没有走 LangChain callback 时的兜底）。
                usage = output.get("usage") if isinstance(output, dict) else None
                if tracer is not None and isinstance(usage, dict):
                    tracer.add_usage(
                        usage.get("prompt_tokens", 0),
                        usage.get("completion_tokens", 0),
                    )
            verdict = judge(output, case)
        except Exception as exc:  # noqa: BLE001 - 单条异常不影响整批
            error = f"{type(exc).__name__}: {exc}"
            verdict = {
                "passed": False,
                "status": "ERROR",
                "checks": [{
                    "name": "execution",
                    "passed": False,
                    "detail": error,
                }],
                "failures": [{"name": "execution", "detail": error}],
                "tool_names": [],
            }

        duration_ms = (time.perf_counter() - t0) * 1000
        results.append({
            "case_id": case_id,
            "question": question,
            "status": "PASS" if verdict["passed"] else verdict.get("status", "FAIL"),
            "passed": verdict["passed"],
            "duration_ms": round(duration_ms, 2),
            "answer": str(output.get("answer", "")) if isinstance(output, dict) else "",
            "tool_calls": output.get("tool_calls", []) if isinstance(output, dict) else [],
            "failures": verdict["failures"],
            "checks": verdict["checks"],
            "run_id": run_id,
            "error": error or (output.get("error") if isinstance(output, dict) else None),
        })

    total = len(results)
    passed = sum(1 for r in results if r["passed"])
    failed = total - passed
    duration_ms = round((time.perf_counter() - started) * 1000, 2)

    summary = {
        "eval_run_id": eval_run_id,
        "suite_name": suite_name,
        "backend": backend,
        "total": total,
        "passed": passed,
        "failed": failed,
        "pass_rate": round(passed / total, 4) if total else 0.0,
        "duration_ms": duration_ms,
    }

    if save and store is not None:
        stored_id = store.save_eval_run(summary, results)
        summary["eval_run_id"] = stored_id

    return {**summary, "results": results}


def compare_reports(current: dict, previous: dict | None) -> dict:
    """对比两次 run_suite 报告（或从库中取出的 eval_run）。"""
    if not previous:
        return {
            "has_baseline": False,
            "new_failures": [],
            "fixed": [],
            "persistent_failures": [
                r["case_id"] for r in current["results"] if not r["passed"]
            ],
            "pass_rate_delta": None,
        }

    prev_by = {r["case_id"]: r for r in previous.get("results", [])}
    curr_by = {r["case_id"]: r for r in current["results"]}

    new_failures: list[dict] = []
    fixed: list[str] = []
    persistent: list[str] = []

    for case_id, curr in curr_by.items():
        prev = prev_by.get(case_id)
        if prev is None:
            continue
        if not curr["passed"] and prev["passed"]:
            new_failures.append({
                "case_id": case_id,
                "failures": curr.get("failures", []),
            })
        elif curr["passed"] and not prev["passed"]:
            fixed.append(case_id)
        elif not curr["passed"]:
            persistent.append(case_id)

    added = [cid for cid in curr_by if cid not in prev_by]
    removed = [cid for cid in prev_by if cid not in curr_by]

    delta = round(
        current.get("pass_rate", 0) - previous.get("pass_rate", 0), 4
    )
    return {
        "has_baseline": True,
        "previous_eval_run_id": previous.get("eval_run_id"),
        "new_failures": new_failures,
        "fixed": fixed,
        "persistent_failures": persistent,
        "added_cases": added,
        "removed_cases": removed,
        "pass_rate_delta": delta,
    }
