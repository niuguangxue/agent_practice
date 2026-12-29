"""M1 离线测试：用假模型验证 tool loop，不发起真实 API 请求。"""
import json
import unittest
from types import SimpleNamespace

import agent


def make_tool_call_response(call_id="call_1"):
    function = SimpleNamespace(
        name="get_account_snapshot",
        arguments="{}",
    )
    call = SimpleNamespace(id=call_id, function=function)
    message = SimpleNamespace(content=None, tool_calls=[call])
    choice = SimpleNamespace(message=message)
    return SimpleNamespace(choices=[choice])


def make_text_response(text):
    message = SimpleNamespace(content=text, tool_calls=None)
    choice = SimpleNamespace(message=message)
    return SimpleNamespace(choices=[choice])


class FakeCompletions:
    def __init__(self):
        self.last_messages = None
        self.request_count = 0

    def create(self, **kwargs):
        self.request_count += 1
        self.last_messages = kwargs["messages"]

        # 最后一条是工具回填 -> 给最终答案；否则第一轮要求调用工具。
        if self.last_messages[-1]["role"] == "tool":
            return make_text_response(
                "你持有 900 份 518880，总资产 100575.00 元。"
            )
        return make_tool_call_response()


class FakeClient:
    def __init__(self):
        self.chat = SimpleNamespace(completions=FakeCompletions())


class AgentLoopTest(unittest.TestCase):
    def setUp(self):
        self.fake_client = FakeClient()
        agent.client = self.fake_client

    def test_tool_call_executed_and_fed_back(self):
        result = agent.run_agent("我现在持有什么？")

        self.assertIsNone(result["error"])
        self.assertEqual(len(result["trace"]), 1)
        self.assertEqual(
            result["trace"][0]["name"], "get_account_snapshot"
        )

        tool_result = result["trace"][0]["result"]
        self.assertEqual(tool_result["currency"], "CNY")
        self.assertAlmostEqual(tool_result["total_assets"], 100575.00, places=2)
        self.assertAlmostEqual(
            tool_result["realized_pnl_total"], 191.00, places=2
        )
        self.assertTrue(tool_result["is_complete"])

        # 回填给模型的消息必须 role=tool 且 tool_call_id 对齐。
        messages = self.fake_client.chat.completions.last_messages
        tool_messages = [m for m in messages if m["role"] == "tool"]
        self.assertEqual(len(tool_messages), 1)
        self.assertEqual(tool_messages[0]["tool_call_id"], "call_1")

        payload = json.loads(tool_messages[0]["content"])
        self.assertAlmostEqual(payload["total_assets"], 100575.00, places=2)

        self.assertIn("900", result["answer"])
        self.assertIn("100575", result["answer"])

    def test_dispatch_unknown_tool_returns_error_dict(self):
        result = agent.dispatch("not_a_tool", "{}")
        self.assertIn("error", result)

    def test_dispatch_bad_arguments_returns_error_dict(self):
        result = agent.dispatch("get_account_snapshot", "{not-json")
        self.assertIn("error", result)

    def test_snapshot_is_json_serializable(self):
        # 回填消息必须能 json.dumps，dataclass/None/浮点都要可序列化。
        payload = agent.get_account_snapshot()
        text = json.dumps(payload, ensure_ascii=False)
        self.assertIn("518880", text)


if __name__ == "__main__":
    unittest.main()
