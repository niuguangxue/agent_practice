# F0：LangGraph 图基础

把 M6 的固定复盘流程抽象成一张最小状态图，覆盖：共享状态、普通边、条件分支、失败重试环和模板降级。

## 运行

在 `agent_practice/` 根目录：

```bash
.venv/bin/python agent_flow/f0_graph_basics/demo.py
.venv/bin/python agent_flow/f0_graph_basics/test_f0.py
```

## 知识点

- `StateGraph(ReviewState)`：用 `TypedDict` 定义共享状态。
- 节点是 `(state) -> dict`，返回的字段会合并回状态。
- 默认合并是**覆盖**；列表字段用自定义 reducer `merge_list` 做追加（等价于 `Annotated[list, operator.add]`，并兼容 `None`）。
- `add_edge` 是固定转移；`add_conditional_edges` 由路由函数按状态选择下一节点。
- `llm -> llm` 是重试环，退出靠 `max_llm_attempts`；`recursion_limit` 是防死循环的兜底。
- 缺价、LLM 降级都属于“带警告完成”，不是整体失败。

## 源码

- 图定义：[`graph.py`](./graph.py)
- 命令行演示：[`demo.py`](./demo.py)
- 测试：[`test_f0.py`](./test_f0.py)

## 下一步 F1

把模拟的 `llm` 节点换成真实模型 + 只读工具调用循环：模型决定调用哪个持仓工具，工具异常回填为 `ToolMessage`，并用步数上限熔断。
