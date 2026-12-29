# M2 · 多工具路由、参数校验与容错

在 M1 单工具闭环上扩展为三个只读工具，重点练“模型传参不可信”时的工程处理。

## 运行

在 `agent_practice/` 根目录：

```bash
source ~/.zshrc
.venv/bin/python finance_coach/m2/agent.py "518880 现在多少份，浮盈多少？"
.venv/bin/python finance_coach/m2/agent.py "我已经落袋了多少收益？"
```

离线测试（不调用模型）：

```bash
.venv/bin/python -m unittest discover -s finance_coach/m2 -t finance_coach/m2 -v
```

## 文件

- [`agent.py`](agent.py)：三个工具、代码归一化、名称匹配、统一错误信封、tool loop。
- [`test_agent.py`](test_agent.py)：18 个用例，含归一化、清仓/未卖出语义、参数错误和“错误代码后自纠”的假模型多轮 loop。

## 工具

| 工具 | 参数 | 用途 |
|---|---|---|
| `get_account_snapshot` | 无 | 现金、总资产、仓位、总盈亏 |
| `get_position_detail` | `code` 必填 | 单标的持仓/浮盈/累计已实现盈亏 |
| `get_realized_pnl` | `code` 可选 | 已实现盈亏明细，不传查全部 |

## 设计要点

- **代码归一化**：兼容 `sh518880`、`518880.SH`、带空格和数字入参；字符串处理保留港股前导 `0`。
- **名称兜底**：代码匹配不到时按标的名称精确/包含匹配；多义匹配返回 `AMBIGUOUS_CODE` 候选，不猜一个。
- **统一返回信封**：成功 `{"ok": true, ...}`，失败 `{"ok": false, "error": {type, message, ...}}`。
- **可自纠错误**：`UNKNOWN_CODE` 带 `available_codes`，提示模型换参数重试；`INVALID_ARGUMENT`、`UNKNOWN_TOOL`、坏 JSON、CSV 计算异常都不中断 loop。
- **区分业务状态**：持仓中 `open`、已清仓 `closed`、仅有行情 `no_position`；“从未卖出”返回空列表加说明，而不是报错。
- 仍然只读、不接交易；计算复用 [`../m0/calc.py`](../m0/calc.py)。

## 下一步

M3 引入 SQLite：成交/持仓/查询记录落库、重复导入幂等、代码与名称主数据，替代当前每次直接读 CSV 重放。
