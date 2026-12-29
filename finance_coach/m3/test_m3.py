"""M3 离线测试：幂等同步、价格历史、DB 计算一致性、工具审计日志和 agent loop。"""
import json
import shutil
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

import agent
import db
import repository
import sync

M0_DATA = Path(__file__).resolve().parent.parent / "m0" / "data"


class SyncTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "test.db"

    def tearDown(self):
        self._tmp.cleanup()

    def test_first_sync_inserts_rows(self):
        summary = sync.sync_all(db_path=self.db_path, reset=True)

        self.assertEqual(summary["account"]["inserted"], 1)
        self.assertEqual(summary["trades"]["inserted"], 3)
        self.assertEqual(summary["prices"]["inserted"], 1)

        conn = db.connect(self.db_path)
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM trades").fetchone()[0], 3)
        self.assertEqual(
            conn.execute("SELECT initial_cash FROM account").fetchone()[0], 100000.0
        )
        conn.close()

    def test_file_level_unchanged_on_second_sync(self):
        sync.sync_all(db_path=self.db_path, reset=True)
        summary = sync.sync_all(db_path=self.db_path)

        self.assertEqual(summary["account"]["status"], "unchanged")
        self.assertEqual(summary["trades"]["status"], "unchanged")
        self.assertEqual(summary["prices"]["status"], "unchanged")

    def test_row_level_idempotent_under_force(self):
        sync.sync_all(db_path=self.db_path, reset=True)
        summary = sync.sync_all(db_path=self.db_path, force=True)

        trades = summary["trades"]
        self.assertEqual(trades["inserted"], 0)
        self.assertEqual(trades["skipped"], 3)

        conn = db.connect(self.db_path)
        count = conn.execute("SELECT COUNT(*) FROM trades").fetchone()[0]
        conn.close()
        self.assertEqual(count, 3)

    def test_trade_uid_stable(self):
        import calc
        trades = calc.load_trades(M0_DATA / "trades_sample.csv")
        self.assertEqual(sync.trade_uid(trades[0]), sync.trade_uid(trades[0]))
        self.assertNotEqual(sync.trade_uid(trades[0]), sync.trade_uid(trades[1]))


class PriceHistoryTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        root = Path(self._tmp.name)
        self.data_dir = root / "data"
        shutil.copytree(M0_DATA, self.data_dir)
        self.db_path = root / "test.db"

    def tearDown(self):
        self._tmp.cleanup()

    def test_new_price_date_keeps_history_and_picks_latest(self):
        sync.sync_all(data_dir=self.data_dir, db_path=self.db_path, reset=True)

        # 用新日期/新价格覆盖 CSV（M0 校验器要求文件内同一 code 只有一行）。
        (self.data_dir / "prices_sample.csv").write_text(
            "code,price,price_date,source\n"
            "518880,5.60,2026-12-30,sample\n",
            encoding="utf-8",
        )
        summary = sync.sync_all(data_dir=self.data_dir, db_path=self.db_path)
        self.assertEqual(summary["prices"]["inserted"], 1)

        conn = db.connect(self.db_path)
        rows = conn.execute(
            "SELECT price, price_date FROM prices ORDER BY price_date"
        ).fetchall()
        latest = repository.load_latest_prices(conn)
        conn.close()

        self.assertEqual(len(rows), 2)
        self.assertAlmostEqual(latest["518880"], 5.60, places=2)


class RepositoryCalcTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "test.db"
        sync.sync_all(db_path=self.db_path, reset=True)
        self.conn = db.connect(self.db_path)

    def tearDown(self):
        self.conn.close()
        self._tmp.cleanup()

    def test_state_matches_m0_numbers(self):
        state = repository.load_state(self.conn)
        snap = state["snapshot"]

        self.assertAlmostEqual(state["cash"], 95625.0, places=2)
        self.assertAlmostEqual(snap.total_assets, 100575.0, places=2)
        self.assertAlmostEqual(
            sum(r.realized_pnl for r in state["realized_pnls"]),
            191.0,
            places=2,
        )

        pos = next(p for p in snap.positions if p.code == "518880")
        self.assertEqual(pos.quantity, 900)
        self.assertAlmostEqual(pos.unrealized_pnl, 384.0, places=2)


class ToolAuditTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "test.db"
        sync.sync_all(db_path=self.db_path, reset=True)

    def tearDown(self):
        self._tmp.cleanup()

    def test_success_and_failure_logged(self):
        ok_result = agent.dispatch(
            "get_account_snapshot", "{}", step=1, db_path=self.db_path
        )
        self.assertTrue(ok_result["ok"])

        bad_result = agent.dispatch(
            "get_position_detail",
            json.dumps({"code": "999999"}),
            step=2,
            db_path=self.db_path,
        )
        self.assertFalse(bad_result["ok"])

        conn = db.connect(self.db_path)
        rows = conn.execute(
            "SELECT tool_name, ok, error_type, duration_ms FROM tool_calls ORDER BY id"
        ).fetchall()
        conn.close()

        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["tool_name"], "get_account_snapshot")
        self.assertEqual(rows[0]["ok"], 1)
        self.assertIsNone(rows[0]["error_type"])
        self.assertEqual(rows[1]["ok"], 0)
        self.assertEqual(rows[1]["error_type"], "UNKNOWN_CODE")
        self.assertIsNotNone(rows[1]["duration_ms"])


def _call(call_id, name, arguments):
    fn = SimpleNamespace(name=name, arguments=arguments)
    return SimpleNamespace(id=call_id, function=fn)


class DbAgentLoopTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "test.db"
        sync.sync_all(db_path=self.db_path, reset=True)

    def tearDown(self):
        self._tmp.cleanup()

    def test_loop_reads_from_sqlite(self):
        responses = [
            SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(
                content=None,
                tool_calls=[_call("c1", "get_position_detail", '{"code":"518880"}')],
            ))]),
            SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(
                content="你持有 900 份 518880。", tool_calls=None
            ))]),
        ]

        class FakeCompletions:
            def __init__(self):
                self.n = 0

            def create(self, **kwargs):
                resp = responses[min(self.n, len(responses) - 1)]
                self.n += 1
                return resp

        agent.client = SimpleNamespace(
            chat=SimpleNamespace(completions=FakeCompletions())
        )

        result = agent.run_agent("518880 多少份？", db_path=self.db_path)

        self.assertIsNone(result["error"])
        self.assertEqual(result["trace"][0]["result"]["code"], "518880")
        self.assertEqual(result["trace"][0]["result"]["quantity"], 900)

        conn = db.connect(self.db_path)
        count = conn.execute(
            "SELECT COUNT(*) FROM tool_calls WHERE tool_name='get_position_detail'"
        ).fetchone()[0]
        conn.close()
        self.assertEqual(count, 1)


if __name__ == "__main__":
    unittest.main()
