"""F2：SqliteSaver 检查点、thread_id 多轮记忆与跨进程恢复。

相比 F1：
- 编译图时传入 SQLite checkpointer，每个 thread 的消息状态在每个 super-step 后落库；
- 多次调用只传“本轮新消息”，LangGraph 按 thread_id 自动合并历史；
- 进程退出/重开后，用同一个 db 文件和 thread_id 即可 get_state / 继续对话。

注意：F2 只做“状态持久与记忆”。真正的“暂停等待人工审批再恢复”是 F3 的 interrupt。
"""
from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
F1_DIR = ROOT / "f1_react_tools"
for path in (str(ROOT), str(F1_DIR)):
    if path not in sys.path:
        sys.path.insert(0, path)

from langchain_core.messages import AIMessage  # noqa: E402
from langgraph.checkpoint.sqlite import SqliteSaver  # noqa: E402

from common.finance_tools import build_finance_tools  # noqa: E402
from common.model import build_chat_model  # noqa: E402
from graph import (  # noqa: E402
    build_react_graph,
    extract_tool_calls,
    last_ai_answer,
)

DEFAULT_DB_PATH = ROOT / "data" / "checkpoints.db"
DEFAULT_THREAD_ID = "local"


def make_saver(db_path: str | Path = DEFAULT_DB_PATH) -> SqliteSaver:
    """创建（必要时初始化）SQLite checkpointer。"""
    db_path = Path(db_path)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path), check_same_thread=False)
    saver = SqliteSaver(conn)
    # 不同小版本初始化方法一致地做幂等建表；存在则调用，不存在则跳过。
    setup = getattr(saver, "setup", None)
    if callable(setup):
        setup()
    return saver


def thread_config(thread_id: str, max_tool_rounds: int = 6) -> dict:
    return {
        "configurable": {"thread_id": str(thread_id)},
        "recursion_limit": max_tool_rounds * 2 + 6,
    }


def build_agent(
    *,
    db_path: str | Path = DEFAULT_DB_PATH,
    thread_id: str = DEFAULT_THREAD_ID,
    model=None,
    tools=None,
    max_tool_rounds: int = 6,
):
    """返回 (compiled_graph, saver)。测试可注入假 model/tools 和临时 db。"""
    if model is None:
        model = build_chat_model()
    if tools is None:
        tools = build_finance_tools()

    saver = make_saver(db_path)
    app = build_react_graph(
        model,
        tools,
        max_tool_rounds=max_tool_rounds,
        checkpointer=saver,
    )
    return app, saver


def ask(
    app,
    question: str,
    thread_id: str = DEFAULT_THREAD_ID,
    *,
    max_tool_rounds: int = 6,
) -> dict:
    """在指定线程追加一轮用户消息并运行。"""
    try:
        final_state = app.invoke(
            {"messages": [("user", question)]},
            config=thread_config(thread_id, max_tool_rounds),
        )
    except Exception as exc:
        return {
            "answer": "",
            "tool_calls": [],
            "error": f"{type(exc).__name__}: {exc}",
        }

    messages = final_state["messages"]
    return {
        "answer": last_ai_answer(messages),
        "tool_calls": extract_tool_calls(messages),
        "error": None,
        "messages": messages,
    }


def load_messages(app, thread_id: str = DEFAULT_THREAD_ID) -> list:
    """读取某线程已持久化的消息；线程不存在时返回空列表。"""
    snapshot = app.get_state({"configurable": {"thread_id": str(thread_id)}})
    if snapshot is None or not getattr(snapshot, "values", None):
        return []
    return snapshot.values.get("messages", [])


def close(saver: SqliteSaver) -> None:
    conn = getattr(saver, "conn", None)
    if conn is not None:
        conn.close()
