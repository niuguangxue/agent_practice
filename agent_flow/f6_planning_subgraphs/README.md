# F6：规划、子图与上下文隔离（Plan-Execute / Supervisor）

面对“看下总资产、对比两只持仓、再查已实现盈亏”这种多步请求，单轮 ReAct 容易走一步看一步、上下文越堆越长。F6 用两种经典编排把它拆开：**先规划再逐步执行**，以及 **Supervisor 集中分派**；每个动作都在独立的研究子图里完成，只把精简结果交回父图。

## 运行

在 `agent_practice/` 根目录（只读本地账本，不需要模型 Key）：

```bash
.venv/bin/python agent_flow/f6_planning_subgraphs/demo.py
.venv/bin/python agent_flow/f6_planning_subgraphs/test_f6.py
```

## 结构

- [`planning.py`](./planning.py)：规则 planner，把请求拆成 `steps[{id,tool,args,reason}]`；识别不到时给出澄清计划。
- [`research_subgraph.py`](./research_subgraph.py)：单步研究子图（`validate → call_tool → normalize`），复用 M2 只读工具，错误转结构化 finding。
- [`synthesis.py`](./synthesis.py)：确定性汇总器，数字只来自 finding，附“不构成投资建议”边界。
- [`plan_execute_graph.py`](./plan_execute_graph.py)：`plan → execute 循环 → synthesize`，空计划走 `clarify`。
- [`supervisor_graph.py`](./supervisor_graph.py)：`init → supervisor ⇄ worker → synthesize`，带步数熔断。
- [`demo.py`](./demo.py) / [`test_f6.py`](./test_f6.py)。

## 两个核心设计

### 1. 上下文隔离（子图 + 白名单 + 结果裁剪）

- 父图状态里有 `request/plan/step_index/findings/audit`，但调用子图时只通过 `subgraph_input` 传 `tool_name/tool_args` 两个白名单键；父级对话和历史不灌进每个工具节点。
- M2 的完整原始返回只存在于子图内部的 `raw` 通道，`normalize` 裁剪成账户/持仓/盈亏所需字段后才作为 `finding` 流出。
- 测试用 `SpySubgraph` 断言：子图每次收到的键恰好是白名单，不含 `request/findings`。

这就是上下文工程的最小落地：**给子图最小输入，从子图回收最小结构化结果**，而不是共享一个越来越大的消息列表。

### 2. Plan-Execute 与 Supervisor 的取舍

| 模式 | 决策方式 | 适合 |
| --- | --- | --- |
| Plan-Execute | 先一次性生成完整计划，再按 `step_index` 推进 | 步骤可预判、需要先展示/审批计划（可接 F3 的 interrupt）、要按计划审计 |
| Supervisor | 每轮由调度者根据队列和最新结果决定下一个 worker | 需要动态改派、失败后换专家、多 worker 分工 |

当前用确定性规则，两者拓扑相似；把 `rule_based_plan` 或 `supervisor_node` 的决策换成 LLM（输出同一套 step schema），差异才真正显现。Supervisor 图额外演示了 `max_steps` 熔断，防止异常分派形成循环。

## 错误处理

单个标的查不到（`UNKNOWN_CODE`）不会中断整个循环：该步产生错误 finding 并附带候选，汇总状态标为 `partial`，其余步骤照常输出；完全无法识别意图时进入 `clarify`，而不是硬查或编造。

## 接真实 LLM 的位置

- LLM Planner：实现 `plan(request) -> {"steps": [...]}`，替换 `run_research(..., planner=...)`；建议用结构化输出/JSON 校验，并在执行前保留步骤上限。
- LLM 汇总：替换 `synthesize_node`，但只允许引用结构化 findings 中的数字（呼应 F5 的“数字可溯源”判定）。
- 若需要“计划生成后人工确认再执行”，可在 `plan` 与 `execute` 之间插入 F3 的 `interrupt` 审批门。

## 下一步 F7

服务化上线：FastAPI/SSE 暴露研究任务、后台 worker + 检查点恢复、定时触发、Docker 与数据备份；F5 评估作为发布前回归门禁，F4 的幂等/锁用于防止定时任务重复执行。

## 源码

- 规划：[`planning.py`](./planning.py)
- 研究子图：[`research_subgraph.py`](./research_subgraph.py)
- 汇总：[`synthesis.py`](./synthesis.py)
- Plan-Execute：[`plan_execute_graph.py`](./plan_execute_graph.py)
- Supervisor：[`supervisor_graph.py`](./supervisor_graph.py)
- 演示：[`demo.py`](./demo.py) ｜ 测试：[`test_f6.py`](./test_f6.py)
