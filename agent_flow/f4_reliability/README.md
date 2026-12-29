# F4：可靠性——重试、幂等、检查点重放、并发锁

让每日复盘任务在“行情超时、外部发布响应丢失、定时任务重复触发、多 worker 并发”这些真实故障下不重发、不重复跑、可恢复。全部用假行情和假外部 API 做故障注入，不访问网络。

## 运行

在 `agent_practice/` 根目录：

```bash
# 五个故障/保护场景演示
.venv/bin/python agent_flow/f4_reliability/demo.py

# 11 个离线测试
.venv/bin/python agent_flow/f4_reliability/test_f4.py
```

## 覆盖的四个机制

1. **重试与退避**（[`retry.py`](./retry.py)）
   - 瞬时错误（超时/限流/5xx，`RetryableError`）按指数退避重试；
   - 永久错误（参数非法/未知代码，`NonRetryableError`）立即失败，不浪费重试；
   - 重试耗尽抛 `RetryExhausted`，图走到 `failed` 终点而不是崩在调度层。

2. **检查点失败重放**（[`reliability_graph.py`](./reliability_graph.py)）
   - 节点抛错后检查点停在该节点（`next=('publish',)`）；
   - 同一 `thread_id` 用 `app.invoke(None, config)` 从断点续跑，已完成的取数/计算节点不重跑。

3. **幂等键与发布台账**（[`external_api.py`](./external_api.py)、[`reliability_store.py`](./reliability_store.py)）
   - 幂等键用确定性业务键 `report:{thread_id}:{date}`，不用随机 UUID；
   - 外部 API 用自己的幂等表去重（模拟支付/推送开放平台），本地 `published_reports` 是第二道台账；
   - 关键窗口：外部已提交但响应丢失、本地台账和检查点还没写 → 重放时用同一幂等键，外部不重复发送。这是“至少一次重试 + 幂等去重 = 效果上恰好一次”。

4. **并发租约锁**（`run_leases` 表 + `run_once`）
   - cron 重复触发或多实例抢同一作业时，`acquire_lease` 失败者直接 `skipped`；
   - 租约带 TTL，持有者被强杀后超时可被抢占；正常结束/抛错都主动释放，TTL 只是兜底。

## 一个重要边界

外部系统的幂等存储和本地台账是两个库、无法放进同一个数据库事务。因此不能依赖“本地事务回滚”来保证外部不重复，只能靠**稳定幂等键 + 可安全重放**。改价/计算等纯本地节点则可以放心重跑（无外部副作用）。

## 测试要点

- 退避序列 `[0.5, 1.0]`、永久错误只调用 1 次、耗尽时次数与延迟；
- 租约互斥、同 owner 重入、非持有者不能释放、TTL 过期抢占；
- 发布“提交后断连”：崩溃时外部 `sent=1`、本地台账为空；`invoke(None)` 恢复后外部真实发送仍为 1、但发生第 2 次幂等请求，台账落库；
- 同一业务键重复触发，不产生第二条发布记录。

## 下一步 F5

可观测与评估：记录每次运行的节点耗时/token/错误，把 M4 的黄金集判定接成回归测试，量化改动有没有让摘要/工具选择变差。

## 源码

- 重试退避：[`retry.py`](./retry.py)
- 租约与发布台账：[`reliability_store.py`](./reliability_store.py)
- 幂等外部 API 模拟：[`external_api.py`](./external_api.py)
- 可靠性图与调度入口：[`reliability_graph.py`](./reliability_graph.py)
- 演示：[`demo.py`](./demo.py) ｜ 测试：[`test_f4.py`](./test_f4.py)
