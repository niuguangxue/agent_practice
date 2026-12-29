"""M2 离线测试：代码归一化、参数校验、多工具分发、错误自纠 loop。"""
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

import agent


ACCOUNT_CSV = "initial_cash,currency\n100000,CNY\n"
PRICES_CSV = "code,price,price_date,source\n518880,5.50,2026-12-26,sample\n"


def write_data(tmp: str, trades_csv: str, prices_csv: str = PRICES_CSV) -> Path:
    d = Path(tmp)
    (d / "account.csv").write_text(ACCOUNT_CSV, encoding="utf-8")
    (d / "trades_sample.csv").write_text(trades_csv, encoding="utf-8")
    (d / "prices_sample.csv").write_text(prices_csv, encoding="utf-8")
    return d


OPEN_TRADES = """trade_date,code,name,side,quantity,price,fee,currency
2026-12-01,518880,黄金ETF,BUY,1000,5.00,5.00,CNY
2026-12-10,518880,黄金ETF,BUY,1000,5.20,5.00,CNY
2026-12-15,518880,黄金ETF,SELL,1100,5.40,5.00,CNY
"""

CLOSED_TRADES = """trade_date,code,name,side,quantity,price,fee,currency
2026-12-01,518880,黄金ETF,BUY,100,10.00,5.00,CNY
2026-12-15,518880,黄金ETF,SELL,100,12.00,5.00,CNY
"""


class NormalizeTest(unittest.TestCase):
    def test_exchange_variants(self):
        self.assertEqual(agent.normalize_code("sh518880"), "518880")
        self.assertEqual(agent.normalize_code("518880.SH"), "518880")
        self.assertEqual(agent.normalize_code(" 518880 "), "518880")
        self.assertEqual(agent.normalize_code("SH518880"), "518880")

    def test_keep_leading_zero(self):
        self.assertEqual(agent.normalize_code("09985.HK"), "09985")

    def test_numeric_input(self):
        self.assertEqual(agent.normalize_code(518880), "518880")
        self.assertEqual(agent.normalize_code(518880.0), "518880")

    def test_empty(self):
        self.assertEqual(agent.normalize_code(None), "")
        self.assertEqual(agent.normalize_code("   "), "")


class PositionDetailTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.data_dir = write_data(self._tmp.name, OPEN_TRADES)

    def tearDown(self):
        self._tmp.cleanup()

    def test_open_position_by_code(self):
        result = agent.get_position_detail("sh518880", self.data_dir)
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["code"], "518880")
        self.assertEqual(result["status"], "open")
        self.assertEqual(result["quantity"], 900)
        # 买入总成本 5005+5205=10210，均价 5.105；
        # 卖出净收入 5935，结转成本 1100*5.105=5615.5，已实现 319.5。
        self.assertAlmostEqual(result["realized_pnl_total"], 319.5, places=2)

    def test_match_by_name(self):
        result = agent.get_position_detail("黄金ETF", self.data_dir)
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["code"], "518880")
        self.assertIn(result["match_by"], {"name_exact", "name_fuzzy"})

    def test_missing_code_is_invalid_argument(self):
        result = agent.get_position_detail("  ", self.data_dir)
        self.assertFalse(result["ok"])
        self.assertEqual(result["error"]["type"], "INVALID_ARGUMENT")

    def test_unknown_code_returns_candidates(self):
        result = agent.get_position_detail("999999", self.data_dir)
        self.assertFalse(result["ok"])
        err = result["error"]
        self.assertEqual(err["type"], "UNKNOWN_CODE")
        self.assertTrue(
            any(c["code"] == "518880" for c in err["available_codes"])
        )

    def test_closed_position(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = write_data(tmp, CLOSED_TRADES)
            result = agent.get_position_detail("518880", d)
            self.assertTrue(result["ok"], result)
            self.assertEqual(result["status"], "closed")
            self.assertEqual(result["quantity"], 0)
            # 净收入 1195 - 成本 1005 = 190
            self.assertAlmostEqual(result["realized_pnl_total"], 190.0, places=2)


class RealizedPnlTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.data_dir = write_data(self._tmp.name, OPEN_TRADES)

    def tearDown(self):
        self._tmp.cleanup()

    def test_all(self):
        result = agent.get_realized_pnl(data_dir=self.data_dir)
        self.assertTrue(result["ok"])
        self.assertEqual(result["scope"], "all")
        self.assertEqual(result["count"], 1)
        self.assertAlmostEqual(result["total"], 319.5, places=2)

    def test_filter_by_code(self):
        result = agent.get_realized_pnl("518880", self.data_dir)
        self.assertTrue(result["ok"])
        self.assertEqual(result["count"], 1)

    def test_unknown_code(self):
        result = agent.get_realized_pnl("000000", self.data_dir)
        self.assertFalse(result["ok"])
        self.assertEqual(result["error"]["type"], "UNKNOWN_CODE")

    def test_held_but_never_sold_is_empty_not_error(self):
        trades = """trade_date,code,name,side,quantity,price,fee,currency
2026-12-01,518880,黄金ETF,BUY,100,5.00,5.00,CNY
"""
        with tempfile.TemporaryDirectory() as tmp:
            d = write_data(tmp, trades)
            result = agent.get_realized_pnl("518880", d)
            self.assertTrue(result["ok"])
            self.assertEqual(result["count"], 0)
            self.assertIsNotNone(result["note"])


class DispatchTest(unittest.TestCase):
    def test_bad_json(self):
        result = agent.dispatch("get_position_detail", "{bad")
        self.assertFalse(result["ok"])
        self.assertEqual(result["error"]["type"], "INVALID_ARGUMENT")

    def test_unknown_tool(self):
        result = agent.dispatch("place_order", "{}")
        self.assertFalse(result["ok"])
        self.assertEqual(result["error"]["type"], "UNKNOWN_TOOL")

    def test_snapshot_envelope(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = write_data(tmp, OPEN_TRADES)
            result = agent.dispatch(
                "get_account_snapshot", "{}", data_dir=d
            )
            self.assertTrue(result["ok"])
            # 现金 95725 + 剩余 900 份市值 4950。
            self.assertAlmostEqual(result["total_assets"], 100675.0, places=2)

    def test_tool_schemas(self):
        names = {t["function"]["name"] for t in agent.TOOLS}
        self.assertEqual(
            names,
            {
                "get_account_snapshot",
                "get_position_detail",
                "get_realized_pnl",
            },
        )
        detail = next(
            t for t in agent.TOOLS
            if t["function"]["name"] == "get_position_detail"
        )
        self.assertEqual(
            detail["function"]["parameters"]["required"], ["code"]
        )


def _call(call_id: str, name: str, arguments: str):
    function = SimpleNamespace(name=name, arguments=arguments)
    return SimpleNamespace(id=call_id, function=function)


def _tool_response(calls):
    message = SimpleNamespace(content=None, tool_calls=calls)
    return SimpleNamespace(choices=[SimpleNamespace(message=message)])


def _text_response(text):
    message = SimpleNamespace(content=text, tool_calls=None)
    return SimpleNamespace(choices=[SimpleNamespace(message=message)])


class ScriptedCompletions:
    """按脚本依次返回 tool_call；收到工具回填后的下一次请求进入下一脚本步。"""

    def __init__(self, script):
        self.script = script
        self.request_count = 0
        self.tool_messages = []

    def create(self, **kwargs):
        self.request_count += 1
        messages = kwargs["messages"]
        self.tool_messages = [m for m in messages if m["role"] == "tool"]

        step = min(self.request_count - 1, len(self.script) - 1)
        action = self.script[step]
        if action == "final":
            return _text_response("已为你查到正确标的。")
        return _tool_response([_call(**action)])


class AgentLoopCorrectionTest(unittest.TestCase):
    def test_model_self_corrects_unknown_code(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = write_data(tmp, OPEN_TRADES)
            # 让 dispatch 默认读临时数据：直接 monkeypatch DATA_DIR。
            original = agent.DATA_DIR
            agent.DATA_DIR = d
            try:
                fake = SimpleNamespace(chat=SimpleNamespace(completions=ScriptedCompletions([
                    {"call_id": "c1", "name": "get_position_detail",
                     "arguments": json.dumps({"code": "999999"})},
                    {"call_id": "c2", "name": "get_position_detail",
                     "arguments": json.dumps({"code": "518880"})},
                    "final",
                ])))
                agent.client = fake

                result = agent.run_agent("999999 怎么样？")
            finally:
                agent.DATA_DIR = original

        self.assertIsNone(result["error"])
        self.assertEqual(len(result["trace"]), 2)
        self.assertFalse(result["trace"][0]["result"]["ok"])
        self.assertEqual(
            result["trace"][0]["result"]["error"]["type"], "UNKNOWN_CODE"
        )
        self.assertTrue(result["trace"][1]["result"]["ok"])
        self.assertEqual(
            result["trace"][1]["result"]["code"], "518880"
        )

        # 两次工具结果都按各自 tool_call_id 回填。
        tool_messages = fake.chat.completions.tool_messages
        self.assertEqual([m["tool_call_id"] for m in tool_messages], ["c1", "c2"])


if __name__ == "__main__":
    unittest.main()
