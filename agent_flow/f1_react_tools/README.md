# F1：Agent 工具循环（ReAct + LangGraph）

把 F0 的固定节点换成“模型决定调哪个只读工具”的循环：模型输出 `tool_calls` → `ToolNode` 执行 M2 工具 → 结果作为 `ToolMessage` 回填 → 模型继续，直到给出最终回答或触发轮数上限。

## 运行

在 `agent_practice/` 根目录（需要真实模型 Key）：

```bash
source ~/.zshrc
.venv/bin/python agent_flow/f1_react_tools/demo.py "513050 现在浮盈多少？"
```

离线测试（假模型 + 真实只读工具，不调网络）：

```bash
.venv/bin/python agent_flow/f1_react_tools/test_f1.py
```

## 知识点

- `MessagesState` + `add_messages` reducer：消息列表自动追加，不用自己拼历史。
- `bind_tools` 把工具 schema 交给模型；`ToolNode` 执行工具；`tools_condition` 按是否有 `tool_calls` 条件跳转。
- 工具适配层在 [`../common/finance_tools.py`](../common/finance_tools.py)：按文件加载 `finance_coach/m2`，复用账户快照、单标的详情、已实现盈亏三个函数和统一错误信封，不复制计算。
- 工具异常被转成 `{ok:false}` 文本回填，`UNKNOWN_CODE/AMBIGUOUS_CODE` 可被模型用于自纠。
- 熔断双保险：agent 节点按“工具轮数”计数提前终止，`recursion_limit` 做图引擎兜底。
- 系统提示固化只读边界：数字只能来自工具、缺价明说、不输出交易指令。

## 数据目录

默认读 `finance_coach/m6/data`（当前唯一默认数据集）。可用 `--data-dir` 或环境变量 `FINANCE_DATA_DIR` 覆盖；测试直接读本地 CSV。

## 源码

- 图与循环：[`graph.py`](./graph.py)
- 命令行：[`demo.py`](./demo.py)
- 离线测试：[`test_f1.py`](./test_f1.py)
- 模型工厂：[`../common/model.py`](../common/model.py)
- 工具适配：[`../common/finance_tools.py`](../common/finance_tools.py)

## 下一步 F2

当前没有检查点，进程退出后多轮上下文丢失。F2 接入 `SqliteSaver` 和 `thread_id`，实现多轮记忆、中断后用同一线程恢复。
