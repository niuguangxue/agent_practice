# M3 · SQLite 持久化与幂等同步

把 M2“每次直接读 CSV 重放”升级为：CSV 校验后同步进 SQLite，Agent 从数据库读数，并记录工具调用审计。

## 运行

在 `agent_practice/` 根目录：

```bash
source ~/.zshrc

# 可选：手动同步（Agent 启动时也会自动做一次幂等同步）
.venv/bin/python finance_coach/m3/sync.py
.venv/bin/python finance_coach/m3/sync.py --reset   # 删库重建

# 运行 Agent
.venv/bin/python finance_coach/m3/agent.py "518880 现在多少份，浮盈多少？"
```

离线测试：

```bash
.venv/bin/python -m unittest discover -s finance_coach/m3 -t finance_coach/m3 -v
```

## 文件

- [`db.py`](db.py)：连接与表结构（account / trades / prices / import_runs / tool_calls）。
- [`sync.py`](sync.py)：CSV 校验、文件 hash、成交指纹与价格 upsert。
- [`repository.py`](repository.py)：从 SQLite 取数并复用 [`../m0/calc.py`](../m0/calc.py) 计算。
- [`agent.py`](agent.py)：三个只读工具、tool loop、调用审计。
- [`test_m3.py`](test_m3.py)：幂等、价格历史、计算一致性、审计日志和假模型 loop。

## 设计要点

- **两层幂等**：`import_runs` 记录文件 SHA-256，未变化直接跳过；强制重放时成交用 `trade_uid` 指纹 `INSERT OR IGNORE`，价格按 `(code, price_date, source)` upsert。
- **顺序保留**：`trades.row_order` 保存 CSV 内行序，同日成交按 `trade_date, row_order` 重放，避免超卖/成本结转顺序错乱。
- **价格历史**：每次同步的新日期价格作为新行保留，查询时按日期取最新；不用新价覆盖旧日期。
- **计算口径不重写**：DB 只存取，盈亏仍由 M0 内核计算，测试锁定 900 份、已实现 191、浮盈 384、总资产 100575。
- **工具审计**：每次调用写 `tool_calls`（参数、`ok`、`error_type`、耗时），便于后续评估和排查。
- **已知局限**：没有券商成交编号时，完全同字段的两笔成交会被指纹去重；接入真实账单后应改用成交唯一编号。当前仍是只读查询，不支持在对话中改账。

## 下一步

M4 做金融评估基线：固定问答/工具路由/数字一致性用例，批量跑模型并输出报告，把“提示词约束”变成可度量的准确率。
