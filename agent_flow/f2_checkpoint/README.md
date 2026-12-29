# F2：检查点持久化与多轮记忆

给 F1 的 ReAct 图接上 SQLite checkpointer：同一 `thread_id` 的消息和工具轨迹在每个步骤后落库，支持跨多次命令行调用、跨进程重启继续对话，不同线程互相隔离。

## 运行

在 `agent_practice/` 根目录（真实模型需要 Key）：

```bash
source ~/.zshrc

# 多次调用使用相同 --thread，第二次能引用第一次的信息
.venv/bin/python agent_flow/f2_checkpoint/chat.py "我叫阿牛" --thread demo
.venv/bin/python agent_flow/f2_checkpoint/chat.py "我叫什么？" --thread demo

# 查看历史 / 进入 REPL
.venv/bin/python agent_flow/f2_checkpoint/chat.py --history --thread demo
.venv/bin/python agent_flow/f2_checkpoint/chat.py --thread demo
```

检查点默认存 `agent_flow/data/checkpoints.db`（已被 `.gitignore` 忽略），可用 `--db` 覆盖。

## 知识点

- `SqliteSaver` + `graph.compile(checkpointer=...)`：状态按 super-step 持久化。
- `thread_id` 作为会话主键；调用配置为 `{"configurable": {"thread_id": ...}}`。
- 多轮调用只传本轮新 `HumanMessage`，`MessagesState` 的 `add_messages` 会与检查点历史合并。
- `app.get_state(config)` 读取快照；关闭连接后用同一 db 和 thread 重新构图即可恢复。
- 工具调用产生的 `ToolMessage` 同样进检查点，为 F3 的暂停/恢复打基础。

## 边界

F2 解决“记得住、能恢复状态”，但还没有“跑到一半暂停等人确认再继续”。那是 F3 的 `interrupt` + `Command(resume=...)`。

## 源码

- 检查点与调用封装：[`memory_graph.py`](./memory_graph.py)
- 命令行 / REPL：[`chat.py`](./chat.py)
- 离线测试：[`test_f2.py`](./test_f2.py)

## 测试

```bash
.venv/bin/python agent_flow/f2_checkpoint/test_f2.py
```
