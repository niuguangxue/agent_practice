# F7 服务化：把研究图变成可提交、可追踪的后台任务

F0–F6 的图都在命令行里一次跑完。F7 解决“做成一个网页/接口给别人用”时的基本问题：
HTTP 提交后立即返回、后台执行、进度实时推送、刷新或重连不丢状态、重复点击不重复跑、
多 worker 不抢同一任务、进程重启后任务记录还在。

> 仍然只读本地账本、不接券商、不下单；本阶段只做**本地/局域网可跑的服务化**，
> 云部署、域名、容器编排等见文末“上线清单（本阶段不实施）”。

## 启动

在 `agent_practice/` 根目录：

```bash
.venv/bin/python agent_flow/f7_service/run_server.py
# 打开 http://127.0.0.1:8780
```

手机局域网访问（同一 Wi-Fi）：

```bash
HOST=0.0.0.0 PORT=8780 .venv/bin/python agent_flow/f7_service/run_server.py
# 用电脑局域网 IP:8780 访问
```

可选环境变量：`F7_DB`（任务库路径，默认 `agent_flow/data/f7_jobs.db`）、
`FINANCE_DATA_DIR`（透传给 M2 的数据目录，默认走 M6 数据集）。

## 文件与职责

- [`job_store.py`](./job_store.py)：`jobs` + `job_events` 两张 SQLite 表。
  - 任务状态机：`queued → running → succeeded/failed`；
  - `idempotency_key` 部分唯一索引：相同键重复提交返回同一个 job；
  - `claim_job` 用条件 UPDATE 做 CAS 认领，多 worker 不会重复执行；
  - 事件只增、带自增 `seq`，支持 `?after_seq=` 断线回放。
- [`runner.py`](./runner.py)：`JobRunner`。
  - Web 进程内线程池 `submit_async`，或独立 worker 用 `claim_and_run_next` 循环；
  - 用 F6 图的 `stream(stream_mode="updates")` 把 `plan / execute_step / synthesize`
    节点转成事件；图正常结束（含 `partial`、`clarify`）算 succeeded，抛异常才 failed。
- [`app.py`](./app.py)：FastAPI 工厂 `create_app`，路由见下；SSE 先回放历史再轮询增量，
  收到 `completed/failed` 结束帧后关闭。
- [`static/index.html`](./static/index.html)：原生 JS 单页（无 CDN、无构建），
  提交框、幂等键、事件时间线、Markdown 报告、最近任务列表，适配手机宽度。
- [`test_f7.py`](./test_f7.py)：10 个离线测试（假图 + TestClient，另含一条真实
  F6+M6 数据集成用例）。

## HTTP 接口

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/api/jobs` | 提交 `{request, idempotency_key?}`，返回 `job_id` 与 `created` |
| GET | `/api/jobs` | 最近任务列表（不内联大结果） |
| GET | `/api/jobs/{id}` | 任务状态、最终 `result.report` 或 `error` |
| GET | `/api/jobs/{id}/events?after_seq=` | 事件历史/增量 |
| GET | `/api/jobs/{id}/stream` | SSE 实时事件流 |
| GET | `/healthz` | 健康检查 |

## 关键设计取舍

- **业务任务库与图检查点分开**：`jobs/job_events` 面向“任务与进度”；
  F2 的 LangGraph checkpointer 面向“图内部断点续跑”。HTTP 层默认每个 job 独立
  `thread_id`，避免 F6 的 `findings` 累加 reducer 在同一线程的多次请求间串数据。
- **幂等分两层**：提交侧用 `idempotency_key` 防重复建任务；执行侧用 CAS 认领防并发重复跑。
  这与 F4 的发布幂等、租约锁是同一思想在服务层的落地。
- **进度靠事件表而非内存**：即使 SSE 断开、服务重启，前端都能用 `after_seq` 补齐；
  任务终态与最终报告持久化在 `jobs` 表。

## 测试

```bash
.venv/bin/python agent_flow/f7_service/test_f7.py
```

覆盖：提交→执行→事件序列、SSE 完成帧、幂等键只执行一次、图异常落 failed、
空请求/404 校验、CAS 认领、关闭重开持久化，以及真实 M6 数据报告含
`99999.90`（总资产）与 `0.868`（513050 最新价）。

## 离“真上线”还差什么（本阶段只列清单，不实施）

当前是单进程 + 本地 SQLite，适合自用/小范围演示。要对外提供服务，后续按需补：

1. **独立 worker 进程**：Web 与执行分离，`claim_and_run_next` 循环 + 多副本；
   长任务不再占用 Web 线程。
2. **容器化与进程守护**：Dockerfile、`docker compose`（web/worker/卷）、
   systemd 或进程管理器自动重启。
3. **部署与网络**：云主机、反向代理（Nginx）、HTTPS、域名；SSE 需关闭缓冲
   （响应已带 `X-Accel-Buffering: no`）。
4. **鉴权与限流**：多用户时加登录/Token、按用户隔离 `thread_id` 与数据、提交限流。
5. **数据备份**：定时备份 SQLite（WAL 下用 `.backup` 而非直接拷文件）与数据目录。
6. **可观测**：接 F5 的 trace/指标，健康检查区分存活与就绪（worker 积压、数据库可写）。
7. **定时与重试**：定时复盘用 cron/调度器触发；失败任务的退避重试（复用 F4）与死信标记。
