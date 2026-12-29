"""F5 黄金集评估 CLI：跑一批用例、打印结果、与上一基线对比。

在 agent_practice/ 根目录运行：

    # 离线确定性后端（不需要模型 Key，验证评估流水线）
    .venv/bin/python agent_flow/f5_observability_eval/run_eval.py

    # F1 真实模型后端（需先 source ~/.zshrc 注入 DOUBAO_API_KEY2）
    .venv/bin/python agent_flow/f5_observability_eval/run_eval.py --backend f1

    # 不写库 / 指定库
    .venv/bin/python agent_flow/f5_observability_eval/run_eval.py --no-save
    .venv/bin/python agent_flow/f5_observability_eval/run_eval.py --db /tmp/f5.db

退出码：全部通过为 0，存在失败/错误为 1（可接 CI 或 git hook）。
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
for p in (str(ROOT), str(HERE)):
    if p not in sys.path:
        sys.path.insert(0, p)

from backends import DeterministicFinanceBackend, F1AgentBackend  # noqa: E402
from eval_cases import CASES  # noqa: E402
from evaluation import compare_reports, run_suite  # noqa: E402
from observability import ObservabilityStore, Tracer  # noqa: E402

DEFAULT_DB = ROOT / "data" / "observability.db"
SUITE_NAME = "finance-golden"


def build_backend(name: str, tracer: Tracer, data_dir: str | None):
    if name == "f1":
        return F1AgentBackend(tracer=tracer, data_dir=data_dir)
    return DeterministicFinanceBackend(data_dir=data_dir)


def main() -> int:
    parser = argparse.ArgumentParser(description="F5 黄金集评估")
    parser.add_argument("--backend", choices=["deterministic", "f1"],
                        default="deterministic")
    parser.add_argument("--db", default=str(DEFAULT_DB))
    parser.add_argument("--data-dir", default=None)
    parser.add_argument("--no-save", action="store_true", help="不写入评估库")
    parser.add_argument("--no-compare", action="store_true", help="不与上一基线对比")
    args = parser.parse_args()

    store = None if args.no_save else ObservabilityStore(args.db)
    tracer = Tracer(store)
    backend = build_backend(args.backend, tracer, args.data_dir)

    previous = None
    if store is not None and not args.no_compare:
        previous = store.latest_eval_run(SUITE_NAME)

    print(f"== 评估套件 {SUITE_NAME} | 后端 {args.backend} | {len(CASES)} 条 ==")
    report = run_suite(
        CASES,
        backend.ask,
        store=store,
        suite_name=SUITE_NAME,
        backend=args.backend,
        save=not args.no_save,
    )

    for r in report["results"]:
        icon = "✅" if r["passed"] else ("💥" if r["status"] == "ERROR" else "❌")
        print(f"{icon} {r['case_id']:<28} {r['duration_ms']:>8.1f} ms")
        if not r["passed"]:
            for f in r["failures"]:
                print(f"     - {f['name']}: {f['detail']}")

    print(
        f"\n合计 {report['total']} | 通过 {report['passed']} | "
        f"失败 {report['failed']} | 通过率 {report['pass_rate']:.1%} | "
        f"耗时 {report['duration_ms']:.0f} ms"
    )
    if report.get("eval_run_id"):
        print(f"评估记录：{report['eval_run_id']}（库 {args.db}）")

    if not args.no_compare:
        diff = compare_reports(report, previous)
        if not diff["has_baseline"]:
            print("\n（首次运行，已建立基线；下次运行将对比新增失败/修复。）")
        else:
            print(f"\n与上一基线 {diff['previous_eval_run_id']} 对比：")
            delta = diff["pass_rate_delta"]
            if delta is not None:
                arrow = "↑" if delta > 0 else ("↓" if delta < 0 else "=")
                print(f"  通过率变化：{arrow} {delta:+.1%}")
            if diff["new_failures"]:
                print("  🚨 新引入失败：")
                for item in diff["new_failures"]:
                    names = "; ".join(f["name"] for f in item["failures"])
                    print(f"     - {item['case_id']}: {names}")
            if diff["fixed"]:
                print(f"  ✅ 已修复：{', '.join(diff['fixed'])}")
            if diff["persistent_failures"]:
                print(f"  ⚠️  持续失败：{', '.join(diff['persistent_failures'])}")
            if not (diff["new_failures"] or diff["fixed"] or diff["persistent_failures"]):
                print("  用例结果与基线一致。")

    if store is not None:
        store.close()

    return 1 if report["failed"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
