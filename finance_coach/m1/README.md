# M1 · 最小 Agent 闭环

把 M0 的计算内核包成只读工具 `get_account_snapshot`，跑通 Function Calling 循环。

## 运行

在 `agent_practice/` 根目录：

```bash
source ~/.zshrc
.venv/bin/python finance_coach/m1/agent.py "我现在持有什么？总资产和盈亏多少？"
```

离线测试（不调用模型）：

```bash
.venv/bin/python -m unittest discover -s finance_coach/m1 -t finance_coach/m1 -v
```

## 文件

- [`agent.py`](agent.py)：模型连接、工具 Schema、`dispatch`、手写 tool loop。
- [`test_agent.py`](test_agent.py)：用假模型验证工具调用、`tool_call_id` 回填和 JSON 序列化。

## 设计要点

- 直接复用 [`../m0/calc.py`](../m0/calc.py) 与 [`../m0/data/`](../m0/data/)，不复制计算逻辑、不改动 M0。
- M1 只有一个无参数只读工具；持仓、现金、盈亏数字必须来自工具，禁止模型编造。
- 工具异常和参数错误转成 `{"error": ...}` 回填，不让循环崩溃；`MAX_STEPS` 熔断。
- 系统提示词明确：缺价要说明，不输出买卖/加减仓/目标价等指令。
- 真实行情、SQLite 持久化、多工具和 Web 界面分别留给后续阶段。
