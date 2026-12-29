# M0 · 离线持仓计算内核

M0 不接大模型、不接行情 API，只用 CSV 和纯函数把持仓、现金、盈亏算对。

## 运行

在 `agent_practice/` 根目录运行：

```bash
.venv/bin/python finance_coach/m0/calc.py
.venv/bin/python -m unittest discover -s finance_coach/m0 -t finance_coach/m0 -v
```

## 文件

- [`calc.py`](calc.py)：CSV 读取、成交重放、持仓快照、最大回撤。
- [`test_calc.py`](test_calc.py)：费用、均价、已实现/浮动盈亏、缺价、非法数据等测试。
- [`data/`](data/)：账户、成交和最新价示例数据。

## 核心口径

- 买入费用资本化进持仓成本；卖出费用减少卖出净收入。
- 卖出不改变单位均价，按当前均价结转成本。
- 总盈亏 = 已实现盈亏 + 浮动盈亏；无出入金时等于“总资产 - 初始本金”。
- 缺最新价时标记 `missing_prices`，不使用成本价冒充市价。
- M0 仅支持 CNY 现货多头，不支持做空、分红、拆分和融资融券。
