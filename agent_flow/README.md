# agent_flow：从状态机到上线的 LangGraph 实战库

以“可中断、可恢复、可审计的持仓研究任务”为主线，用 LangGraph 循序渐进实现。金融计算复用 `finance_coach` 已验证的内核，本库重点是**状态编排、持久化、人机协同、可靠性、评估与部署**，不重新实现算账逻辑。

> 教学项目：只读数据、不接券商、不下单、不生成确定性买卖指令；取不到的数据标“未取到”，金额由确定性代码计算。

## 路线

| 阶段 | 主题 | 关键能力 | 状态 |
| --- | --- | --- | --- |
| F0 | [图基础](./f0_graph_basics/) | State/节点/边/条件路由/reducer/重试环 | ✅ |
| F1 | [Agent 工具循环](./f1_react_tools/) | `bind_tools`、ToolNode、ReAct 循环、熔断、只读护栏 | ✅ |
| F2 | [持久化与恢复](./f2_checkpoint/) | SqliteSaver、`thread_id`、checkpoint、跨进程续跑 | ✅ |
| F3 | [人机协同](./f3_hitl/) | `interrupt`、`Command(resume=...)`、审批与改数 | ✅ |
| F4 | [可靠性](./f4_reliability/) | 重试退避、幂等键、检查点重放、租约锁、故障注入 | ✅ |
| F5 | [可观测与评估](./f5_observability_eval/) | trace、token/耗时、黄金集回归、基线对比 | ✅ |
| F6 | [规划与子图](./f6_planning_subgraphs/) | 子图、supervisor / plan-execute、上下文隔离 | ✅ |
| F7 | [服务化](./f7_service/) | FastAPI/SSE、后台 worker、任务持久化、幂等与认领锁 | ✅ |

每阶独立目录、可运行 demo、离线测试和简要 README。

## 运行环境

解释器使用 `agent_practice/.venv`（已装 LangGraph 1.x）。F0 仅依赖 `langgraph`；后续阶段按需在 `requirements.txt` 追加。

```bash
cd agent_practice
.venv/bin/python agent_flow/f0_graph_basics/demo.py
.venv/bin/python agent_flow/f0_graph_basics/test_f0.py
```

## 与既有项目的关系

- `finance_coach/m0`：移动加权成本、已实现/浮动盈亏等计算口径。
- `finance_coach/m2`：带参数校验和统一错误协议的只读工具。
- `finance_coach/m3`：SQLite 同步幂等、审计。
- `finance_coach/m6`：跨天工作流、as-of 快照、摘要降级。
- `finance_coach/m7`：FastAPI + SSE，F7 服务化时复用经验。

F0 用确定性模拟讲清图概念；F1 已通过 `common/finance_tools.py` 适配层复用 M2 只读工具（读 CSV）；F2/F4 起再接 M3/M6 的持久化同步与跨天状态。
