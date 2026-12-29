"""F3 人工审批命令行：发起复盘 -> 看待办 -> 批准/驳回/改价恢复。

在 agent_practice/ 根目录运行（纯本地确定性流程，不需要模型 Key）：

  # 注入一个异常波动，触发暂停（本地只有单日收盘价，涨跌幅用 --jump 模拟）
  .venv/bin/python agent_flow/f3_hitl/approve_cli.py start \
      --thread demo --jump 513050:0.197

  .venv/bin/python agent_flow/f3_hitl/approve_cli.py pending

  .venv/bin/python agent_flow/f3_hitl/approve_cli.py approve --thread demo --note 已核对
  # 或：
  .venv/bin/python agent_flow/f3_hitl/approve_cli.py reject  --thread demo --reason 价格有误
  .venv/bin/python agent_flow/f3_hitl/approve_cli.py edit    --thread demo \
      --code 513050 --price 0.868 --note 更正收盘价
"""
from __future__ import annotations

import argparse
import sys
from datetime import date
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
F2_DIR = ROOT / "f2_checkpoint"
for p in (str(ROOT), str(F2_DIR), str(HERE)):
    if p not in sys.path:
        sys.path.insert(0, p)

from common.task_store import TaskStore  # noqa: E402
from memory_graph import DEFAULT_DB_PATH, close as close_saver, make_saver  # noqa: E402

from approval_graph import (  # noqa: E402
    build_approval_graph,
    get_pending_payload,
    resume_with_decision,
    start_review,
)


def parse_jumps(items: list[str] | None) -> dict[str, float]:
    jumps: dict[str, float] = {}
    for item in items or []:
        if ":" not in item:
            raise SystemExit(f"--jump 格式应为 CODE:PCT，例如 513050:0.197，收到 {item}")
        code, pct = item.split(":", 1)
        jumps[code.strip()] = float(pct)
    return jumps


def print_report(result: dict) -> None:
    status = result.get("final_status")
    print(f"最终状态：{status}")
    report = result.get("published_report")
    if not report:
        return
    print(
        f"日期 {report['report_date']} | 总资产 {report.get('total_assets')} "
        f"| 现金 {report.get('cash')} | 浮盈合计 {report.get('unrealized_pnl_total')}"
    )
    if report.get("corrections"):
        print("本次改价：", report["corrections"])
    for p in report.get("positions", []):
        print(
            f"  {p.get('code')} {p.get('name')}: "
            f"{p.get('quantity')} 份, 最新 {p.get('last_price')}, "
            f"市值 {p.get('market_value')}, 浮盈 {p.get('unrealized_pnl')}"
        )


def main() -> None:
    parser = argparse.ArgumentParser(description="F3 人机协同审批 CLI")
    parser.add_argument("--db", default=str(DEFAULT_DB_PATH), help="SQLite 库路径")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_start = sub.add_parser("start", help="发起一次复盘审批流")
    p_start.add_argument("--thread", default=None)
    p_start.add_argument("--date", default=date.today().isoformat())
    p_start.add_argument("--data-dir", default=None)
    p_start.add_argument("--jump", action="append", help="模拟单日涨跌幅 CODE:PCT，可多次")

    sub.add_parser("pending", help="列出待审批任务")

    p_app = sub.add_parser("approve", help="批准并恢复")
    p_app.add_argument("--thread", required=True)
    p_app.add_argument("--note", default="")

    p_rej = sub.add_parser("reject", help="驳回并终止")
    p_rej.add_argument("--thread", required=True)
    p_rej.add_argument("--reason", default="")

    p_edit = sub.add_parser("edit", help="更正价格后发布")
    p_edit.add_argument("--thread", required=True)
    p_edit.add_argument("--code", required=True)
    p_edit.add_argument("--price", type=float, required=True)
    p_edit.add_argument("--note", default="")

    args = parser.parse_args()

    store = TaskStore(args.db)
    saver = make_saver(args.db)
    app = build_approval_graph(store, checkpointer=saver)

    try:
        if args.cmd == "pending":
            tasks = store.list_pending()
            if not tasks:
                print("暂无待审批任务。")
            for t in tasks:
                print(f"- {t['task_id']} | thread={t['thread_id']} | {t['report_date']}")
                print(f"    原因：{t['reason']}")
            return

        if args.cmd == "start":
            thread = args.thread or f"review-{args.date}"
            result = start_review(
                app,
                thread_id=thread,
                report_date=args.date,
                data_dir=args.data_dir,
                price_jumps=parse_jumps(args.jump),
            )
            payload = get_pending_payload(app, thread)
            if payload is not None:
                print(f"⏸  已暂停，等待人工审批（thread={thread}）")
                print("原因：", payload.get("reason"))
                print("恢复命令：")
                print(f"  approve --thread {thread}")
                print(f"  reject  --thread {thread} --reason '...'")
                print(f"  edit    --thread {thread} --code 513050 --price 0.868")
            else:
                print("无风险，已自动发布。")
                print_report(result)
            return

        thread = args.thread
        if args.cmd == "approve":
            decision = {"action": "approve", "note": args.note}
        elif args.cmd == "reject":
            decision = {"action": "reject", "reason": args.reason}
        else:
            decision = {
                "action": "edit",
                "note": args.note,
                "price_overrides": {args.code: args.price},
            }

        result = resume_with_decision(app, thread, decision)
        print_report(result)
    finally:
        close_saver(saver)
        store.close()


if __name__ == "__main__":
    main()
