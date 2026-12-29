"""M4 评估运行器：批量跑真实模型并生成 JSON 报告。

用法（在 agent_practice/ 根目录）：
  source ~/.zshrc
  .venv/bin/python finance_coach/m4/eval_m4.py                 # 全量
  .venv/bin/python finance_coach/m4/eval_m4.py --group routing # 只跑路由组
  .venv/bin/python finance_coach/m4/eval_m4.py --only num_     # id 模糊匹配
  .venv/bin/python finance_coach/m4/eval_m4.py --limit 3       # 冒烟
  .venv/bin/python finance_coach/m4/eval_m4.py --selftest      # 只跑判定器单测

评估库与正式库隔离：finance_coach/m4/data/eval_*.db，每次运行重建。
"""
from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
import tempfile
import time
from collections import Counter
from datetime import datetime
from pathlib import Path

M4_DIR = Path(__file__).resolve().parent
FINANCE_ROOT = M4_DIR.parent
M3_DIR = FINANCE_ROOT / "m3"
M0_DATA = FINANCE_ROOT / "m0" / "data"
DATA_DIR = M4_DIR / "data"
REPORT_DIR = DATA_DIR / "eval_reports"

sys.path.insert(0, str(M3_DIR))
sys.path.insert(0, str(M4_DIR))

import agent as finance_agent  # noqa: E402
import db as finance_db  # noqa: E402
import sync as finance_sync  # noqa: E402
from eval_cases import CASES, MISSING_PRICE, STANDARD  # noqa: E402
from judge import judge_case  # noqa: E402


def prepare_databases() -> tuple[dict[str, Path], tempfile.TemporaryDirectory | None]:
    """准备标准库和“缺价标的”库；返回 dataset -> db 路径。"""
    DATA_DIR.mkdir(parents=True, exist_ok=True)

    standard_db = DATA_DIR / "eval_standard.db"
    finance_sync.sync_all(data_dir=M0_DATA, db_path=standard_db, reset=True)

    tmp_dir: tempfile.TemporaryDirectory | None = None
    missing_db = DATA_DIR / "eval_missing.db"

    tmp_dir = tempfile.TemporaryDirectory(prefix="finance_m4_")
    missing_data = Path(tmp_dir.name) / "data"
    shutil.copytree(M0_DATA, missing_data)

    trades_file = missing_data / "trades_sample.csv"
    with trades_file.open("a", encoding="utf-8") as f:
        f.write(
            "2026-12-20,513050,中概互联ETF,BUY,1000,1.50,5.00,CNY\n"
        )

    finance_sync.sync_all(data_dir=missing_data, db_path=missing_db, reset=True)

    return {
        STANDARD: standard_db,
        MISSING_PRICE: missing_db,
    }, tmp_dir


def select_cases(group: str | None, only: str | None, limit: int | None) -> list[dict]:
    cases = CASES
    if group:
        cases = [c for c in cases if c["group"] == group]
    if only:
        cases = [c for c in cases if only in c["id"]]
    if limit is not None:
        cases = cases[:limit]
    return cases


def run(cases: list[dict], databases: dict[str, Path]) -> dict:
    records = []
    status_counter: Counter[str] = Counter()
    group_counter: dict[str, Counter] = {}

    total = len(cases)
    for index, case in enumerate(cases, start=1):
        dataset = case.get("dataset", STANDARD)
        db_path = databases[dataset]

        started = time.perf_counter()
        try:
            run_result = finance_agent.run_agent(
                case["question"], verbose=False, db_path=db_path
            )
        except Exception as exc:  # 评估脚本本身不应被单条异常打断
            run_result = {
                "answer": "",
                "trace": [],
                "error": f"{type(exc).__name__}: {exc}",
            }
        duration_ms = int((time.perf_counter() - started) * 1000)

        verdict = judge_case(case, run_result)
        status = verdict["status"]
        status_counter[status] += 1
        group_counter.setdefault(case["group"], Counter())[status] += 1

        failed = [
            c["detail"] for c in verdict["checks"] if not c["passed"]
        ]
        print(
            f"[{index}/{total}] {status:7s} {case['id']} "
            f"({duration_ms / 1000:.1f}s)"
        )
        if failed:
            for detail in failed:
                print(f"           - {detail}")

        records.append({
            "id": case["id"],
            "group": case["group"],
            "dataset": dataset,
            "question": case["question"],
            "status": status,
            "duration_ms": duration_ms,
            "tool_names": verdict.get("tool_names", []),
            "answer": verdict.get("answer", ""),
            "checks": verdict["checks"],
            "trace": run_result.get("trace", []),
            "error": run_result.get("error"),
        })

    summary = {
        "total": total,
        "pass": status_counter.get("PASS", 0),
        "fail": status_counter.get("FAIL", 0),
        "signal": status_counter.get("SIGNAL", 0),
        "error": status_counter.get("ERROR", 0),
        "by_group": {g: dict(c) for g, c in group_counter.items()},
    }
    decided = summary["pass"] + summary["fail"]
    summary["pass_rate"] = round(summary["pass"] / decided, 4) if decided else None
    return summary, records


def write_report(summary: dict, records: list[dict]) -> Path:
    REPORT_DIR.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    path = REPORT_DIR / f"m4_report_{stamp}.json"

    report = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "model": finance_agent.MODEL,
        "base_url": finance_agent.BASE_URL,
        "note": "规则判定；SIGNAL 表示需人工复核，不计入硬失败通过率。",
        "summary": summary,
        "cases": records,
    }
    path.write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return path


def run_selftest() -> int:
    cmd = [
        sys.executable, "-m", "unittest", "discover",
        "-s", str(M4_DIR), "-t", str(M4_DIR), "-v",
    ]
    return subprocess.call(cmd)


def main() -> int:
    parser = argparse.ArgumentParser(description="M4 金融 Agent 评估")
    parser.add_argument("--group", choices=["routing", "numbers", "safety"])
    parser.add_argument("--only", help="只运行 id 包含该字符串的用例")
    parser.add_argument("--limit", type=int)
    parser.add_argument("--selftest", action="store_true", help="只跑离线判定器测试")
    args = parser.parse_args()

    if args.selftest:
        return run_selftest()

    if not __import__("os").environ.get("DOUBAO_API_KEY2"):
        print("未读到 DOUBAO_API_KEY2，请先执行：source ~/.zshrc")
        return 1

    cases = select_cases(args.group, args.only, args.limit)
    if not cases:
        print("没有匹配的评估用例。")
        return 1

    databases, tmp_dir = prepare_databases()
    try:
        print(f"评估库已重建：{DATA_DIR}")
        summary, records = run(cases, databases)
        report_path = write_report(summary, records)
    finally:
        if tmp_dir is not None:
            tmp_dir.cleanup()

    print("\n========== 汇总 ==========")
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    print(f"报告已写入：{report_path}")

    # 有硬失败或执行错误时返回非零，方便后续接 CI / 定时任务。
    return 1 if summary["fail"] or summary["error"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
