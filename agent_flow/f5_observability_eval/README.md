# F5：可观测与评估回归

让每次运行“看得见”（节点耗时、token、错误落库），并把黄金集批量评估变成可重复的回归基线：改 prompt、加节点、换模型后，能立刻看到通过率变化、**新引入的失败**和被修复的用例。

## 运行

在 `agent_practice/` 根目录：

```bash
# 离线黄金集评估（确定性后端，不需要模型 Key），自动与上一基线对比
.venv/bin/python agent_flow/f5_observability_eval/run_eval.py

# 评估 F1 真实 ReAct 模型（先 source ~/.zshrc 注入 DOUBAO_API_KEY2）
.venv/bin/python agent_flow/f5_observability_eval/run_eval.py --backend f1

# 节点级 trace + token 演示
.venv/bin/python agent_flow/f5_observability_eval/trace_demo.py

# 17 个离线测试
.venv/bin/python agent_flow/f5_observability_eval/test_f5.py
```

评估库默认在 `agent_flow/data/observability.db`（已被 `.gitignore` 忽略），可用 `--db` 指定；`--no-save` 只跑不落库。全部通过退出码为 0，否则为 1，可直接接 CI。

## 两块能力

### 1. Trace 与 token（[`observability.py`](./observability.py)）

- `runs`：一条用例/请求的总耗时、状态、token、错误；
- `spans`：一次 run 内各节点的耗时与异常，用 `with tracer.span("节点名")` 埋点（见 [`observed_graph.py`](./observed_graph.py)）；
- token 通过 LangChain 回调 `Tracer.usage_callback()` 从模型返回的 `usage_metadata` 自动累计；非模型调用可 `tracer.add_usage(...)` 兜底。
- 用 `contextvars` 隔离并发 run，span 自动归属当前 run。

### 2. 黄金集评估与基线对比

- [`eval_cases.py`](./eval_cases.py)：用例 = 问题 + 期望（调用的工具、必含/禁止关键词、错误类型、工具轮数、交易指令护栏）。
- [`checks.py`](./checks.py)：不调用模型的规则判定，逐条输出 check 与失败原因。
- [`evaluation.py`](./evaluation.py)：`run_suite` 批量执行、计时、捕获单条异常并落库；`compare_reports` 对比两次结果，给出新增失败 / 已修复 / 持续失败 / 通过率差值。
- [`backends.py`](./backends.py)：
  - `DeterministicFinanceBackend`：关键词路由 + M2 只读工具 + 模板答案，**无 LLM、结果可复算**，用于离线验证评估流水线本身；
  - `F1AgentBackend`：复用 F1 LangGraph ReAct 图跑真实模型。

> 确定性后端通过率高，只代表“评估器和数据链路正确”，**不代表真实模型水平**；评估模型请用 `--backend f1`。

## 与 finance_coach/m4 的关系

M4 已有更细的判定器（答案数字必须能在工具结果溯源、歧义、软/硬严重级、LLM-as-judge 思路）。F5 不重复实现这些规则，而是补齐工程闭环：**批量调度、trace/token、结果持久化、跨版本基线对比、CI 退出码**。需要更强判定时，可把 M4 的 `judge_case` 接进 `run_suite`。

## 测试要点

判定器各维度、预期内业务错误（`UNKNOWN_CODE`）不算执行崩溃、单条用例异常不影响整批、token 与 span 落库、基线新增失败/修复/通过率变化、M2 数据集成冒烟。

## 下一步

- **F6（可选）**：规划与子图——supervisor 分发、plan-execute、上下文隔离。
- **F7**：服务化上线——FastAPI/SSE、后台 worker、定时触发、Docker 与数据备份；F5 的评估可作为发布前回归门禁。

## 源码

- 存储与 Tracer：[`observability.py`](./observability.py)
- 规则判定：[`checks.py`](./checks.py)
- 批量运行与对比：[`evaluation.py`](./evaluation.py)
- 被测后端：[`backends.py`](./backends.py)
- 黄金集：[`eval_cases.py`](./eval_cases.py)
- trace 演示图：[`observed_graph.py`](./observed_graph.py)
- CLI：[`run_eval.py`](./run_eval.py) ｜ [`trace_demo.py`](./trace_demo.py) ｜ 测试：[`test_f5.py`](./test_f5.py)
