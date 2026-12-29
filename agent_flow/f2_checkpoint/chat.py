"""F2 命令行：同一 thread 跨进程保留记忆。

在 agent_practice/ 根目录：
    source ~/.zshrc

    # 单次提问；多次运行只要 --thread 相同，就记得上文
    .venv/bin/python agent_flow/f2_checkpoint/chat.py "我叫阿牛"
    .venv/bin/python agent_flow/f2_checkpoint/chat.py "我叫什么？" --thread local

    # 查看该线程历史
    .venv/bin/python agent_flow/f2_checkpoint/chat.py --history --thread local

    # 不带问题进入简单多轮 REPL
    .venv/bin/python agent_flow/f2_checkpoint/chat.py
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

from langchain_core.messages import AIMessage, HumanMessage  # noqa: E402

from memory_graph import (  # noqa: E402
    DEFAULT_DB_PATH,
    DEFAULT_THREAD_ID,
    ask,
    build_agent,
    close,
    load_messages,
)


def print_history(app, thread_id: str) -> None:
    messages = load_messages(app, thread_id)
    if not messages:
        print(f"线程 {thread_id} 还没有历史。")
        return
    print(f"== 线程 {thread_id} 的历史（{len(messages)} 条消息） ==")
    for m in messages:
        if isinstance(m, HumanMessage):
            print(f"你：{m.content}")
        elif isinstance(m, AIMessage) and not getattr(m, "tool_calls", None):
            print(f"助手：{m.content}")


def print_result(result: dict) -> None:
    if result["error"]:
        print("运行出错：", result["error"])
        return
    calls = result.get("tool_calls") or []
    if calls:
        print("工具：", " -> ".join(c["name"] for c in calls))
    print("助手：", result["answer"] or "（无文本回答）")


def main() -> None:
    parser = argparse.ArgumentParser(description="F2 带检查点的多轮持仓助手")
    parser.add_argument("question", nargs="?", help="单次提问；省略则进入 REPL")
    parser.add_argument("--thread", default=DEFAULT_THREAD_ID, help="会话/线程 ID")
    parser.add_argument("--db", default=str(DEFAULT_DB_PATH), help="SQLite 检查点路径")
    parser.add_argument("--history", action="store_true", help="只打印该线程历史")
    parser.add_argument("--max-rounds", type=int, default=6)
    args = parser.parse_args()

    try:
        app, saver = build_agent(
            db_path=args.db,
            thread_id=args.thread,
            max_tool_rounds=args.max_rounds,
        )
    except RuntimeError as exc:
        print(f"启动失败：{exc}")
        return

    print(f"thread={args.thread} | db={args.db}")
    try:
        if args.history:
            print_history(app, args.thread)
            return

        if args.question:
            print_result(ask(app, args.question, args.thread,
                              max_tool_rounds=args.max_rounds))
            return

        print("进入多轮对话，输入 exit/quit 退出，history 查看历史。")
        while True:
            try:
                text = input("你> ").strip()
            except (EOFError, KeyboardInterrupt):
                print()
                break
            if not text:
                continue
            if text.lower() in {"exit", "quit"}:
                break
            if text.lower() == "history":
                print_history(app, args.thread)
                continue
            print_result(ask(app, text, args.thread,
                             max_tool_rounds=args.max_rounds))
    finally:
        close(saver)


if __name__ == "__main__":
    main()
