# M7：持仓复盘 Web 台（FastAPI + SSE）

把 M6 的跨天复盘工作流包成一个本地网页：左侧选日期/看历史运行，右侧看 Markdown 报告，点按钮后通过 SSE 实时显示“同步 → 计算 → 落库 → 摘要”每一步。

> 教学项目，仅本地运行、只读行情与本地 CSV/SQLite；不接券商、不下单、不做确定性买卖建议。

## 运行

在 `agent_practice/` 根目录：

```bash
.venv/bin/python finance_coach/m7/web_app.py
# 打开 http://127.0.0.1:8770
```

依赖（uvicorn、httpx 通常已随环境安装）：

```bash
.venv/bin/python -m pip install -r finance_coach/m7/requirements.txt
```

数据与 M6 共用同一套默认目录：`finance_coach/m6/data/`（CSV、`finance.db`、`reports/`），M7 不另建库。

## 接口

| 方法 | 路径 | 作用 |
| --- | --- | --- |
| GET | `/` | 单页前端 `static/index.html` |
| GET | `/api/config` | 默认日期、步骤/状态中文文案 |
| GET | `/api/reports` | 已生成报告列表 |
| GET | `/api/reports/{date}` | 某日报告详情（含 `report_md`） |
| GET | `/api/runs?limit=20` | 工作流运行历史与每步状态 |
| POST | `/api/run` | 同步触发一次复盘，body：`{"date":"2026-12-29","use_llm":false}` |
| GET | `/api/run/stream?date=&use_llm=0` | SSE 流式触发，事件为 `step` / `done` / `fatal` |

## 关键实现思路

- **不重写金融逻辑**：Web 层只调用 M6 的 `run_daily()`、`list_reports()`、`get_report()`，数字口径、幂等、降级全部沿用 M6。
- **SSE 步骤推送**：M6 的 `steps` 改成可观察列表 `_ObservableList`，每追加一个步骤就回调 `on_event`；Web 层用后台线程跑工作流、`queue.Queue` 中转，`StreamingResponse` 按 `event:/data:` 协议推给浏览器。回调异常被吞掉，不影响主流程。
- **并发保护**：同一日期在同一进程内用内存锁禁止重复运行，重复触发返回 `409`。这是教学版锁，多进程/重启不互斥；生产可换成数据库唯一任务或 Redis 锁。
- **失败降级可见**：LLM 摘要失败、行情缺失等不会让任务消失，步骤状态会显示 `degraded/failed`，最终状态与警告通过 `done` 事件和运行历史返回。
- **前端零构建**：原生 JS + `EventSource`，无 npm/CDN；报告用 `textContent` 渲染，避免把报告内容当 HTML 注入。

## 测试

```bash
.venv/bin/python finance_coach/m7/test_m7.py
```

覆盖：空列表、同步运行并取报告、SSE 事件序列、404/400、运行历史、`on_event` 回调、首页加载。测试用 M0 标准夹具复制到临时目录，不碰默认数据库，也不调用真实 LLM。

## 边界与后续（M8）

- 没有用户体系与鉴权，默认只绑定 `127.0.0.1`，不要直接暴露公网。
- 运行任务在后台线程执行，浏览器关闭不会取消已在跑的同步工作流（M6 计算本身很快）。
- M8 再做：Docker 打包、云主机定时任务与进程守护、数据库/报告备份、（可选）把内存任务锁换成持久化任务表。

## 源码

- 后端：[`web_app.py`](./web_app.py)
- 前端：[`static/index.html`](./static/index.html)
- 测试：[`test_m7.py`](./test_m7.py)
- 复用的工作流：[`../m6/daily_workflow.py`](../m6/daily_workflow.py)
