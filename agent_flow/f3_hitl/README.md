# F3：人机协同审批（interrupt / resume）

报告发布前做风险检查：无异常自动发布；检测到缺价或异常波动时，图通过 `interrupt` 暂停并落审批单，进程可以退出。人工在 CLI 批准、驳回或更正价格后，用 `Command(resume=...)` 从暂停点继续，而不是重跑整个流程。

## 运行（纯本地，不需要模型 Key）

在 `agent_practice/` 根目录：

```bash
DB=/tmp/f3_demo.db   # 演示用临时库；正式使用可省略 --db，默认用 F2 的检查点库

# 1) 注入异常波动，发起审批
.venv/bin/python agent_flow/f3_hitl/approve_cli.py --db "$DB" start \
    --thread demo --date 2026-12-29 --jump 513050:0.197

# 2) 查看待办
.venv/bin/python agent_flow/f3_hitl/approve_cli.py --db "$DB" pending

# 3a) 批准 / 3b) 驳回 / 3c) 改价后发布
.venv/bin/python agent_flow/f3_hitl/approve_cli.py --db "$DB" approve --thread demo --note 已核对
.venv/bin/python agent_flow/f3_hitl/approve_cli.py --db "$DB" reject  --thread demo --reason 价格有误
.venv/bin/python agent_flow/f3_hitl/approve_cli.py --db "$DB" edit    --thread demo \
    --code 513050 --price 0.868 --note 更正收盘价
```

`--jump CODE:PCT` 可重复传入。本地 CSV 只有单日收盘价、没有前收，所以涨跌幅用该参数模拟；缺价则由快照中的 `last_price=null` 自动识别。

## 知识点

- `interrupt(payload)` 在审批节点内挂起图，payload 可从 `get_state(...).tasks[*].interrupts` 读取。
- `Command(resume=decision)` 在同一 `thread_id` 恢复，`interrupt` 的返回值就是人工决定。
- 必须配合 F2 的 checkpointer，暂停状态才能跨进程保留。
- **节点重放语义**：恢复时 `interrupt` 所在节点会从头再执行一次，再由 `interrupt` 直接返回 resume 值；因此审批单按确定性 `task_id` 幂等 upsert，避免重复待办。已完成的前置节点（取数、风控）走检查点，不会重跑（测试用调用计数验证）。
- 业务待办表 `approval_tasks`（[`../common/task_store.py`](../common/task_store.py)）与 LangGraph 检查点分工：前者可查询、带审批结论；后者负责图恢复。
- 改价只重算本次待发布报告（市值/浮盈/总资产），不回写 CSV 或账本库。

## 测试

```bash
.venv/bin/python agent_flow/f3_hitl/test_f3.py
```

覆盖：自动发布、暂停建单、批准恢复且前置节点不重跑、驳回、改价重算、关闭连接后跨进程恢复。

## 下一步 F4

进入可靠性：外部行情超时重试与退避、重复触发的幂等键、节点失败重放、并发锁和故障注入测试。

## 源码

- 审批图与重算：[`approval_graph.py`](./approval_graph.py)
- 命令行：[`approve_cli.py`](./approve_cli.py)
- 审批存储：[`../common/task_store.py`](../common/task_store.py)
- 测试：[`test_f3.py`](./test_f3.py)
