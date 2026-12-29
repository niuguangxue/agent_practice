# M6：跨天复盘工作流与定时任务

把 M0–M5 的“单次问答/单次计算”串成一条可重复运行的**每日盘后工作流**：
同步 CSV → 按日期截取账本（as-of）→ 确定性计算 → 快照/报告落库 → 生成摘要 → 输出 Markdown/JSON。
支持指定日期补跑、重复运行幂等覆盖、失败留痕，并用 cron/launchd 定时触发。

> 教学示例，不接券商、不下单、不发布到线上；取不到的价格写“未取到”，不编造数字。

## 知识点

- **as-of 快照**：补跑历史日期时，只使用 `trade_date <= 当日` 的成交和 `price_date <= 当日` 的最新价，不用未来数据。
- **工作流编排与失败分级**：
  - 计算、快照落库、报告落库是关键步骤，失败则整次 `failed` 并写 `daily_report_runs`；
  - CSV 同步失败在“已有本地库”时降级继续；摘要 LLM 失败降级为确定性模板，只记 warning。
- **幂等**：`daily_snapshots`、`daily_reports` 按日期 `UPSERT`（一天只保留最新版）；`daily_report_runs` 每次运行追加，保留执行历史。
- **可观测**：每次运行记录每个步骤的状态（success/degraded/skipped/failed）、耗时、警告和错误。
- **调度**：cron 定时 + 手动按日期补跑；调度器环境不加载 `~/.zshrc`，密钥和路径要在启动脚本里显式准备。

## 文件

- [`daily_workflow.py`](daily_workflow.py)：M6 表结构、as-of 查询、Markdown 渲染、`run_daily()` 主流程、报告查询。
- [`summary.py`](summary.py)：复盘摘要；LLM 只复述快照 JSON，失败由 [`template_summary`](summary.py) 兜底。
- [`run_daily.py`](run_daily.py)：命令行入口（`--date/--data-dir/--db/--report-dir/--no-llm/--no-sync/--list/--show`）。
- `data/`：唯一默认数据集，一组单日（2026-12-29）构造持仓 CSV、运行库与报告。
- [`test_m6.py`](test_m6.py)：9 个离线测试（不联网、不调模型）。
- [`deploy/run_daily.sh.example`](deploy/run_daily.sh.example)、[`deploy/crontab.example`](deploy/crontab.example)：启动脚本与 cron 示例（需手动安装，不会自动生效）。

复用的上游模块：M0 [`calc.py`](../m0/calc.py)（计算口径）、M3 [`db.py`](../m3/db.py) 与 [`sync.py`](../m3/sync.py)（建表、CSV 同步幂等）。

## 运行

在 `agent_practice/` 根目录（默认读写 `finance_coach/m6/data/`）：

```bash
# 跑指定日期（默认尝试 LLM 摘要；无 key/失败自动降级模板）
.venv/bin/python finance_coach/m6/run_daily.py --date 2026-12-29 --no-llm

# 列出报告 / 查看某天 Markdown
.venv/bin/python finance_coach/m6/run_daily.py --list
.venv/bin/python finance_coach/m6/run_daily.py --show 2026-12-29

# 跳过 CSV 同步、或用 --data-dir/--db/--report-dir 接入其他目录
.venv/bin/python finance_coach/m6/run_daily.py --date 2026-12-29 --no-llm --no-sync

# 测试
.venv/bin/python finance_coach/m6/test_m6.py
```

`data/` 下的 `account.csv`、`trades_sample.csv`、`prices_sample.csv` 是默认输入（构造数据）；
`finance.db` 与 `reports/` 是运行产物（已被 `.gitignore` 忽略，可删除后由 CSV 重建），
包含 M3 原表和 `daily_snapshots` / `daily_reports` / `daily_report_runs`。

当前默认数据只有 2026-12-29 一天：现金 98,438.40、市值 1,561.50、浮盈 −0.10、总资产 99,999.90。

## 跨天 as-of 逻辑的测试口径

`test_m6.py` 会在临时目录复制 M0 的三笔成交（12-01/12-10 买入、12-15 卖出）验证历史截取与盈亏，无需维护第二个运行库：

- `2026-12-10`：两笔买入后现金 92,390，无当日价，`is_complete=false`。
- `2026-12-15`：卖出 600 份，已实现盈亏 191，剩余 900 份、现金 95,625，仍缺价。
- `2026-12-29`：价格齐备，总资产 100,575，浮盈 384。

## 定时任务（可选）

```bash
cp finance_coach/m6/deploy/run_daily.sh.example finance_coach/m6/deploy/run_daily.sh
chmod +x finance_coach/m6/deploy/run_daily.sh
# 按 deploy/crontab.example 用 crontab -e 安装；macOS 睡眠错过时可改用 launchd 或手动补跑。
```

## 边界与下一步

- 本阶段只在本地 SQLite + CSV 上跑，不接实时行情、不连真实投资账本、不发布 Web。
- 后续 M7 可把 `run_daily()` 的结果用 FastAPI/SSE 暴露成网页与运行进度；M8 再做容器化、云主机定时部署和数据库备份。
