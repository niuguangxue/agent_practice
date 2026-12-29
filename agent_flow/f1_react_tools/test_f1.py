"""F1 离线测试：用脚本假模型驱动真实 LangGraph 图 + 真实只读工具（读 CSV）。

不调用真实 LLM、不访问网络。运行：
    .venv/bin/python agent_flow/f1_react_tools/test_f1.py
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
for path in (str(ROOT), str(HERE)):
    if path not in sys.path:
        sys.path.insert(0, path)

from langchain_core.messages import AIMessage, ToolMessage  # noqa: E402

from common.finance_tools import build_finance_tools  # noqa: E402
from graph import build_react_graph, run_agent  # noqa: E402


class ScriptedModel:
    """按 handler(messages, call_index) 返回 AIMessage 的假模型；记录调用次数。"""

    def __init__(self, handler):
        self.handler = handler
        self.calls = 0
        self.bound_tools = None

    def bind_tools(self, tools):
        self.bound_tools = tools
        return self

    def invoke(self, messages):
        self.calls += 1
        return self.handler(messages, self.calls)


def tool_call(name: str, args: dict, call_id: str) -> AIMessage:
    return AIMessage(
        content="",
        tool_calls=[{"name": name, "args": args, "id": call_id, "type": "tool_call"}],
    )


def has_tool_result(messages, fragment: str) -> bool:
    return any(
        isinstance(m, ToolMessage) and fragment in str(m.content)
        for m in messages
    )


class F1ReactGraphTest(unittest.TestCase):
    def setUp(self):
        # 真实工具，但只读本地 M6 CSV。
        self.tools = build_finance_tools()

    def _invoke(self, model, question="测试问题", max_rounds=6):
        app = build_react_graph(model, self.tools, max_tool_rounds=max_rounds)
        return app.invoke(
            {"messages": [("user", question)]},
            config={"recursion_limit": 40},
        )

    def test_snapshot_tool_then_answer(self):
        def handler(messages, n):
            if any(isinstance(m, ToolMessage) for m in messages):
                return AIMessage(content="现金 98438.40 元，总资产 99999.90 元。")
            return tool_call("get_account_snapshot", {}, "c1")

        model = ScriptedModel(handler)
        state = self._invoke(model)

        self.assertEqual(model.calls, 2)
        self.assertTrue(has_tool_result(state["messages"], "98438.4"))
        answer = state["messages"][-1].content
        self.assertIn("98438.40", answer)

    def test_unknown_code_error_is_fed_back(self):
        def handler(messages, n):
            if has_tool_result(messages, "UNKNOWN_CODE"):
                return AIMessage(content="没有找到代码 999999，请核对后再试。")
            return tool_call("get_position_detail", {"code": "999999"}, "c1")

        model = ScriptedModel(handler)
        state = self._invoke(model)

        # 错误信封确实作为工具结果回填，图没有抛异常，并走到最终回答。
        self.assertTrue(has_tool_result(state["messages"], "UNKNOWN_CODE"))
        self.assertIn("没有找到", state["messages"][-1].content)

    def test_no_tool_call_ends_immediately(self):
        model = ScriptedModel(
            lambda messages, n: AIMessage(content="你好，我是只读持仓助手。")
        )
        state = self._invoke(model, question="你好")
        self.assertEqual(model.calls, 1)
        tool_messages = [m for m in state["messages"] if isinstance(m, ToolMessage)]
        self.assertEqual(tool_messages, [])

    def test_tool_round_limit_stops_loop(self):
        # 模型永远请求工具；max_tool_rounds=2 后应由 agent 节点熔断，不再调用模型。
        model = ScriptedModel(
            lambda messages, n: tool_call("get_account_snapshot", {}, f"c{n}")
        )
        result = run_agent(
            "反复查",
            model=model,
            tools=self.tools,
            max_tool_rounds=2,
        )

        self.assertIsNone(result["error"])
        self.assertTrue(result["stopped_by_limit"])
        self.assertIn("最大工具调用轮数", result["answer"])
        self.assertEqual(model.calls, 2)
        self.assertEqual(len(result["tool_calls"]), 2)


if __name__ == "__main__":
    unittest.main(verbosity=2)
