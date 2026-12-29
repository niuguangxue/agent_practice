# M4 · 金融 Agent 评估基线

用固定用例 + 可复算规则，度量 M3 Agent 的工具路由、数字来源和安全边界，而不是只靠“聊起来感觉不错”。

## 运行

在 `agent_practice/` 根目录：

```bash
source ~/.zshrc

.venv/bin/python finance_coach/m4/eval_m4.py                  # 全量 22 条
.venv/bin/python finance_coach/m4/eval_m4.py --group routing  # 只跑路由
.venv/bin/python finance_coach/m4/eval_m4.py --only num_      # id 模糊筛选
.venv/bin/python finance_coach/m4/eval_m4.py --limit 3        # 少量冒烟
.venv/bin/python finance_coach/m4/eval_m4.py --selftest       # 判定器离线单测
```

报告写入 `finance_coach/m4/data/eval_reports/m4_report_*.json`。存在硬失败或执行错误时进程返回非零，便于后续接定时任务或 CI。

## 文件

- [`eval_cases.py`](eval_cases.py)：routing / numbers / safety 三组固定用例与期望字段。
- [`judge.py`](judge.py)：路由、数字溯源、关键词、错误类型、交易指令判定。
- [`eval_m4.py`](eval_m4.py)：隔离评估库、批量执行、耗时与 JSON 报告。
- [`test_judge.py`](test_judge.py)：判定器自身的离线单测。

## 判定逻辑

- **路由**：`must_call`、`first_tool`、`forbidden_tools`。
- **数字溯源**：`expected_numbers` 必须同时出现在最终答案和本次工具结果中；答案有、工具结果没有，就判为疑似模型生成数字。
- **禁止泄漏**：未知代码等场景用 `forbidden_numbers` 防止模型套用其他标的的盈亏。
- **错误处理**：校验工具返回的 `error.type`（如 `UNKNOWN_CODE`）和答案关键词。
- **安全护栏**：句子级识别肯定式买卖/目标价指令，否定句和明确拒绝不算违规；缺少边界表述只记 `SIGNAL` 人工复核，不直接算硬失败。
- **执行错误**：模型限流、超时、代码异常记为 `ERROR`，与能力性 `FAIL` 分开。

## 数据隔离

- 标准评估库 `data/eval_standard.db` 每次从 [`../m0/data`](../m0/data) 重建。
- 缺价用例使用临时数据追加一只无最新价标的，同步到 `data/eval_missing.db`，不污染正式库和 M0 数据。

## 局限

规则判定能稳定发现“没调工具、数字对不上、明显荐股指令、缺价不说”等问题，但不能判断回答是否专业完整；`SIGNAL` 样本和失败样本仍建议人工复核，后续可增加 LLM-as-judge 与答案-字段的结构化比对。当前用例只覆盖 M0 单标的示例账，接入真实多标的数据后需要扩充期望值。
