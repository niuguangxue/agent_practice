"""F5 trace 演示：跑一张带 span 的图，打印每次 run 的节点耗时与 token。

    .venv/bin/python agent_flow/f5_observability_eval/trace_demo.py
"""
from __future__ import annotations

import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from observability import ObservabilityStore, Tracer  # noqa: E402
from observed_graph import build_observed_graph  # noqa: E402

DEFAULT_DB = ROOT / "data" / "observability.db"


def main() -> None:
    store = ObservabilityStore(DEFAULT_DB)
    tracer = Tracer(store)
    app = build_observed_graph(tracer)

    with tracer.run("trace-demo", suite_name="demo", backend="observed-graph") as run_id:
        result = app.invoke({
            "holdings": {"513050": 500, "518880": 100},
        })

    run = store.get_run(run_id)
    spans = store.list_spans(run_id)

    print("== 运行结果 ==")
    print(result["summary"])
    print("\n== Run ==")
    print(
        f"{run['run_id']} | {run['status']} | {run['duration_ms']:.1f} ms | "
        f"tokens {run['prompt_tokens']}+{run['completion_tokens']}"
        f"={run['total_tokens']}"
    )
    print("\n== Spans ==")
    for s in spans:
        print(f"- {s['node']:<14} {s['status']:<5} {s['duration_ms']:>7.2f} ms")

    store.close()
    print(f"\n已写入 {DEFAULT_DB}（runs/spans 表）。")


if __name__ == "__main__":
    main()
