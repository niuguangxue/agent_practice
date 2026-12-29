"""M6 每日复盘工作流入口，供手动补跑或 cron/launchd 调用。

在 agent_practice/ 根目录运行（数据默认在 finance_coach/m6/data/）：
  .venv/bin/python finance_coach/m6/run_daily.py
  .venv/bin/python finance_coach/m6/run_daily.py --date 2026-12-29 --no-llm
  .venv/bin/python finance_coach/m6/run_daily.py --list
  .venv/bin/python finance_coach/m6/run_daily.py --show 2026-12-29

可用 --data-dir/--db/--report-dir 覆盖默认路径。

关键步骤失败时退出码为 1，便于调度器告警；摘要降级/缺价不算进程失败。
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

M6_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(M6_DIR))

from daily_workflow import (  # noqa: E402
    DATA_DIR,
    DEFAULT_DB_PATH,
    REPORT_DIR,
    get_report,
    list_reports,
    run_daily,
)


def main() -> int:
    parser = argparse.ArgumentParser(description="M6 每日复盘工作流")
    parser.add_argument("--date", help="复盘日期 YYYY-MM-DD，默认今天")
    parser.add_argument("--data-dir", type=Path, default=DATA_DIR,
                        help="账户/成交/行情 CSV 目录")
    parser.add_argument("--db", type=Path, default=DEFAULT_DB_PATH,
                        help="SQLite 路径")
    parser.add_argument("--report-dir", type=Path, default=REPORT_DIR,
                        help="Markdown/JSON 报告输出目录")
    parser.add_argument("--no-llm", action="store_true", help="强制使用模板摘要")
    parser.add_argument("--no-sync", action="store_true", help="跳过 CSV 同步")
    parser.add_argument("--list", action="store_true", help="列出已生成报告")
    parser.add_argument("--show", help="查看指定日期报告 Markdown")
    args = parser.parse_args()

    if args.list:
        rows = list_reports(args.db)
        if not rows:
            print("暂无报告。")
        for r in rows:
            print(
                f"{r['report_date']}  {r['status']}  "
                f"{r['summary_source']}  {r['updated_at']}"
            )
        return 0

    if args.show:
        report = get_report(args.show, args.db)
        if report is None:
            print(
                f"未找到 {args.show} 的报告（库 {args.db}）。\n"
                f"可先运行：.venv/bin/python finance_coach/m6/run_daily.py "
                f"--date {args.show} --no-llm"
            )
            return 1
        print(report["report_md"])
        return 0

    result = run_daily(
        args.date,
        data_dir=args.data_dir,
        db_path=args.db,
        use_llm=not args.no_llm,
        trigger_type="cli",
        sync_enabled=not args.no_sync,
        report_dir=args.report_dir,
    )

    print(json.dumps({
        "run_id": result["run_id"],
        "date": result["report_date"],
        "status": result["status"],
        "summary_source": result.get("summary_source"),
        "warnings": result.get("warnings", []),
        "report_path": result.get("report_path"),
        "error": result.get("error"),
    }, ensure_ascii=False, indent=2))

    if result["status"] != "success":
        return 1

    if result.get("report_md"):
        print("\n" + "=" * 60)
        print(result["report_md"])

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
