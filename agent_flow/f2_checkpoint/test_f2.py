"""F2 离线测试：检查点记忆、线程隔离、跨连接（模拟重启）恢复。

使用临时 SQLite 文件和脚本假模型，不调用真实 LLM。
运行：
    .venv/bin/python agent_flow/f2_checkpoint/test_f2.py
"""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
for path in (str(ROOT), str(HERE)):
    if path not in sys.path:
        sys.path.insert(0, path)

from langchain_core.messages import AIMessage, HumanMessage  # noqa: E402

from common.finance_tools import build_finance_tools  # noqa: E402
from memory_graph import ask, build_agent, close, load_messages  # noqa: E402


class MemoryModel:
    """记录每次调用收到的完整消息列表，并按用户消息条数生成确定回复。"""

    def __init__(self):
        self.calls = 0
        self.seen: list[list] = []
        self.bound_tools = None

    def bind_tools(self, tools):
        self.bound_tools = tools
        return self

    def invoke(self, messages):
        self.calls += 1
        self.seen.append(list(messages))
        humans = [m for m in messages if isinstance(m, HumanMessage)]
        last = humans[-1].content if humans else ""
        return AIMessage(content=f"收到第 {len(humans)} 条：{last}")


class F2CheckpointTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / "checkpoints.db"
        self.tools = build_finance_tools()

    def tearDown(self):
        self.tmp.cleanup()

    def test_multi_turn_history_is_sent_to_model(self):
        model = MemoryModel()
        app, saver = build_agent(db_path=self.db, model=model, tools=self.tools)
        try:
            r1 = ask(app, "我叫阿牛", "t1")
            r2 = ask(app, "我叫什么？", "t1")
            self.assertIsNone(r1["error"])
            self.assertIsNone(r2["error"])

            # 第二次调用时，模型应在 state 中看到第一轮的问与答。
            second_input = model.seen[1]
            human_texts = [m.content for m in second_input
                           if isinstance(m, HumanMessage)]
            self.assertIn("我叫阿牛", human_texts)
            self.assertIn("我叫什么？", human_texts)
            self.assertTrue(any(
                isinstance(m, AIMessage) and "阿牛" in str(m.content)
                for m in second_input
            ))

            stored = load_messages(app, "t1")
            self.assertEqual(
                len([m for m in stored if isinstance(m, HumanMessage)]), 2
            )
        finally:
            close(saver)

    def test_threads_are_isolated(self):
        model = MemoryModel()
        app, saver = build_agent(db_path=self.db, model=model, tools=self.tools)
        try:
            ask(app, "线程A的问题", "A")
            self.assertEqual(len(load_messages(app, "B")), 0)

            ask(app, "线程B的问题", "B")
            a_humans = [m.content for m in load_messages(app, "A")
                        if isinstance(m, HumanMessage)]
            b_humans = [m.content for m in load_messages(app, "B")
                        if isinstance(m, HumanMessage)]
            self.assertEqual(a_humans, ["线程A的问题"])
            self.assertEqual(b_humans, ["线程B的问题"])
        finally:
            close(saver)

    def test_history_survives_new_connection(self):
        model1 = MemoryModel()
        app1, saver1 = build_agent(db_path=self.db, model=model1,
                                  tools=self.tools)
        ask(app1, "重启前的问题", "persist")
        close(saver1)  # 关闭连接，模拟进程退出

        # 新进程：新连接、新图、新模型，但指向同一个 db 文件和 thread_id。
        model2 = MemoryModel()
        app2, saver2 = build_agent(db_path=self.db, model=model2,
                                  tools=self.tools)
        try:
            old_messages = load_messages(app2, "persist")
            self.assertTrue(any(
                isinstance(m, HumanMessage) and m.content == "重启前的问题"
                for m in old_messages
            ))

            ask(app2, "重启后的问题", "persist")
            # 新模型第一次被调用时就应拿到上一进程的历史。
            first_input = model2.seen[0]
            self.assertTrue(any(
                isinstance(m, HumanMessage) and "重启前的问题" in m.content
                for m in first_input
            ))
            self.assertTrue(any(
                isinstance(m, HumanMessage) and "重启后的问题" in m.content
                for m in first_input
            ))
        finally:
            close(saver2)


if __name__ == "__main__":
    unittest.main(verbosity=2)
