import tempfile
import unittest
from pathlib import Path

from calc import (
    FinanceDataError,
    Trade,
    build_snapshot,
    load_account,
    load_prices,
    load_trades,
    max_drawdown,
    replay_trades,
)

DATA_DIR = Path(__file__).resolve().parent / "data"


def make_trade(
    date: str,
    code: str,
    side: str,
    quantity: float,
    price: float,
    fee: float = 0.0,
    name: str = "测试标的",
) -> Trade:
    return Trade(date, code, name, side, quantity, price, fee, "CNY")


class ReplayTradesTest(unittest.TestCase):
    def test_buy_sell_fee_avg_cost_and_realized_pnl(self):
        trades = [
            make_trade("2026-12-01", "518880", "BUY", 1000, 5.00, 5.00),
            make_trade("2026-12-10", "518880", "BUY", 500, 5.20, 5.00),
            make_trade("2026-12-15", "518880", "SELL", 600, 5.40, 5.00),
        ]

        positions, cash, realized_pnls = replay_trades(trades, 100000)

        self.assertEqual(len(positions), 1)
        pos = positions[0]

        self.assertAlmostEqual(pos.quantity, 900)
        self.assertAlmostEqual(pos.cost_amount, 4566.00, places=2)
        self.assertAlmostEqual(pos.avg_cost, 4566 / 900, places=6)
        self.assertAlmostEqual(cash, 95625.00, places=2)

        self.assertEqual(len(realized_pnls), 1)
        self.assertAlmostEqual(realized_pnls[0].realized_pnl, 191.00, places=2)

    def test_total_pnl_reconciles_with_asset_change(self):
        trades = [
            make_trade("2026-12-01", "518880", "BUY", 1000, 5.00, 5.00),
            make_trade("2026-12-10", "518880", "BUY", 500, 5.20, 5.00),
            make_trade("2026-12-15", "518880", "SELL", 600, 5.40, 5.00),
        ]
        positions, cash, realized_pnls = replay_trades(trades, 100000)
        snapshot = build_snapshot(positions, {"518880": 5.50}, cash)

        snap = snapshot.positions[0]
        realized_total = sum(item.realized_pnl for item in realized_pnls)
        unrealized_total = snap.unrealized_pnl

        self.assertAlmostEqual(snap.market_value, 4950.00, places=2)
        self.assertAlmostEqual(unrealized_total, 384.00, places=2)
        self.assertAlmostEqual(snapshot.total_assets, 100575.00, places=2)
        self.assertAlmostEqual(snap.weight, 4950 / 100575, places=6)

        total_pnl = realized_total + unrealized_total
        self.assertAlmostEqual(total_pnl, 575.00, places=2)
        self.assertAlmostEqual(
            snapshot.total_assets - 100000, total_pnl, places=6
        )

    def test_missing_price_is_marked_not_estimated(self):
        trades = [make_trade("2026-12-01", "513050", "BUY", 100, 1.0, 1.0)]
        positions, cash, _ = replay_trades(trades, 100000)

        snapshot = build_snapshot(positions, prices={}, cash=cash)
        snap = snapshot.positions[0]

        self.assertFalse(snapshot.is_complete)
        self.assertEqual(snapshot.missing_prices, ["513050"])
        self.assertIsNone(snap.last_price)
        self.assertIsNone(snap.market_value)
        self.assertIsNone(snap.unrealized_pnl)
        self.assertIsNone(snap.weight)
        self.assertIsNone(snapshot.total_assets)
        self.assertAlmostEqual(
            snapshot.known_total_assets, cash, places=2
        )

    def test_oversell_is_rejected(self):
        trades = [
            make_trade("2026-12-01", "518880", "BUY", 100, 5.0),
            make_trade("2026-12-02", "518880", "SELL", 200, 5.1),
        ]
        with self.assertRaises(FinanceDataError):
            replay_trades(trades, 100000)

    def test_unknown_side_is_rejected(self):
        trades = [make_trade("2026-12-01", "518880", "HOLD", 100, 5.0)]
        with self.assertRaises(FinanceDataError):
            replay_trades(trades, 100000)

    def test_negative_fee_in_csv_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "bad_trades.csv"
            path.write_text(
                "trade_date,code,name,side,quantity,price,fee,currency\n"
                "2026-12-01,518880,黄金ETF,BUY,100,5.0,-1,CNY\n",
                encoding="utf-8",
            )
            with self.assertRaises(FinanceDataError):
                load_trades(path)

    def test_max_drawdown(self):
        self.assertAlmostEqual(
            max_drawdown([1.0, 1.2, 1.1, 1.5, 1.3]),
            -0.1333333333,
            places=6,
        )
        self.assertEqual(max_drawdown([1.0, 1.1, 1.2]), 0.0)

    def test_sample_csv_files_match_expected_numbers(self):
        initial_cash = load_account(DATA_DIR / "account.csv")
        trades = load_trades(DATA_DIR / "trades_sample.csv")
        prices = load_prices(DATA_DIR / "prices_sample.csv")

        positions, cash, realized = replay_trades(trades, initial_cash)
        snapshot = build_snapshot(positions, prices, cash)

        self.assertEqual(initial_cash, 100000)
        self.assertAlmostEqual(cash, 95625.00, places=2)
        self.assertAlmostEqual(snapshot.total_assets, 100575.00, places=2)
        self.assertAlmostEqual(realized[0].realized_pnl, 191.00, places=2)


if __name__ == "__main__":
    unittest.main()
