"""
M0：离线持仓计算内核（不接 LLM、不接行情 API）。

职责：
- 读取 account / trades / prices 三个 CSV；
- 按成交重放持仓、现金和已实现盈亏；
- 结合最新价计算市值、浮动盈亏和仓位；
- 缺价格时显式标记，不用成本价冒充最新价。

口径：
- 仅支持 CNY、现货多头，不支持做空、分红、拆分和融资融券。
- 买入费用资本化进持仓成本；卖出费用减少卖出净收入。
- 卖出不改变剩余持仓的单位均价，按当前均价结转成本。
"""
from __future__ import annotations

import argparse
import csv
import sys
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

CNY = "CNY"
EPS = 1e-9


class FinanceDataError(ValueError):
    """输入数据不合法；错误信息尽量带文件名、行号和字段名。"""


@dataclass(frozen=True)
class Trade:
    trade_date: str
    code: str
    name: str
    side: str
    quantity: float
    price: float
    fee: float
    currency: str


@dataclass
class Position:
    code: str
    name: str
    quantity: float = 0.0
    avg_cost: float = 0.0
    cost_amount: float = 0.0


@dataclass(frozen=True)
class RealizedPnl:
    code: str
    trade_date: str
    realized_pnl: float


@dataclass(frozen=True)
class PositionSnapshot:
    code: str
    name: str
    quantity: float
    avg_cost: float
    cost_amount: float
    last_price: float | None
    market_value: float | None
    unrealized_pnl: float | None
    weight: float | None


@dataclass(frozen=True)
class AccountSnapshot:
    cash: float
    positions: list[PositionSnapshot]
    market_value_known: float
    known_total_assets: float
    total_assets: float | None
    missing_prices: list[str]
    is_complete: bool


def _parse_date(raw: str, source: str, line_no: int, field: str = "trade_date") -> str:
    value = (raw or "").strip()
    if not value:
        raise FinanceDataError(f"{source} 第 {line_no} 行 {field} 不能为空")
    try:
        datetime.strptime(value, "%Y-%m-%d")
    except ValueError as exc:
        raise FinanceDataError(
            f"{source} 第 {line_no} 行 {field} 日期格式应为 YYYY-MM-DD：{value!r}"
        ) from exc
    return value


def _parse_float(
    row: dict,
    field: str,
    source: str,
    line_no: int,
    *,
    positive: bool = False,
    minimum: float | None = None,
) -> float:
    raw = (row.get(field) or "").strip()
    if raw == "":
        raise FinanceDataError(f"{source} 第 {line_no} 行 {field} 不能为空")
    try:
        value = float(raw)
    except ValueError as exc:
        raise FinanceDataError(
            f"{source} 第 {line_no} 行 {field} 不是数字：{raw!r}"
        ) from exc

    if positive and value <= 0:
        raise FinanceDataError(f"{source} 第 {line_no} 行 {field} 必须大于 0")
    if minimum is not None and value < minimum:
        raise FinanceDataError(
            f"{source} 第 {line_no} 行 {field} 不能小于 {minimum}"
        )
    return value


def _require_columns(reader: csv.DictReader, required: set[str], source: str) -> None:
    fields = set(reader.fieldnames or [])
    missing = required - fields
    if missing:
        raise FinanceDataError(f"{source} 缺少必需列：{sorted(missing)}")


def load_account(path: Path) -> float:
    source = path.name
    with path.open("r", encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        _require_columns(reader, {"initial_cash", "currency"}, source)
        row = next(reader, None)
        if row is None:
            raise FinanceDataError(f"{source} 没有账户数据行")

        initial_cash = _parse_float(row, "initial_cash", source, 2, minimum=0)
        currency = (row.get("currency") or "").strip().upper()
        if currency != CNY:
            raise FinanceDataError(f"{source} 暂只支持 {CNY}，当前为 {currency!r}")
        return initial_cash


def load_trades(path: Path) -> list[Trade]:
    source = path.name
    required = {
        "trade_date", "code", "name", "side",
        "quantity", "price", "fee", "currency",
    }
    trades: list[Trade] = []

    with path.open("r", encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        _require_columns(reader, required, source)

        for line_no, row in enumerate(reader, start=2):
            code = (row.get("code") or "").strip()
            if not code:
                raise FinanceDataError(f"{source} 第 {line_no} 行 code 不能为空")

            trade_date = _parse_date(row.get("trade_date", ""), source, line_no)
            quantity = _parse_float(
                row, "quantity", source, line_no, positive=True
            )
            price = _parse_float(row, "price", source, line_no, minimum=0)
            fee = _parse_float(row, "fee", source, line_no, minimum=0)

            side = (row.get("side") or "").strip().upper()
            if side not in {"BUY", "SELL"}:
                raise FinanceDataError(
                    f"{source} 第 {line_no} 行 side 只能是 BUY/SELL：{side!r}"
                )

            currency = (row.get("currency") or "").strip().upper()
            if currency != CNY:
                raise FinanceDataError(
                    f"{source} 第 {line_no} 行暂只支持 {CNY}，当前为 {currency!r}"
                )

            trades.append(
                Trade(
                    trade_date=trade_date,
                    code=code,
                    name=(row.get("name") or "").strip(),
                    side=side,
                    quantity=quantity,
                    price=price,
                    fee=fee,
                    currency=currency,
                )
            )

    return trades


def load_prices(path: Path) -> dict[str, float]:
    source = path.name
    prices: dict[str, float] = {}

    with path.open("r", encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        _require_columns(reader, {"code", "price"}, source)

        for line_no, row in enumerate(reader, start=2):
            code = (row.get("code") or "").strip()
            if not code:
                raise FinanceDataError(f"{source} 第 {line_no} 行 code 不能为空")

            price = _parse_float(row, "price", source, line_no, positive=True)

            raw_date = (row.get("price_date") or "").strip()
            if raw_date:
                _parse_date(raw_date, source, line_no, field="price_date")

            if code in prices:
                raise FinanceDataError(
                    f"{source} 第 {line_no} 行 code={code} 重复，最新价快照每个代码只能有一行"
                )
            prices[code] = price

    return prices


def replay_trades(
    trades: list[Trade], initial_cash: float
) -> tuple[list[Position], float, list[RealizedPnl]]:
    """按日期稳定排序后重放成交，返回未清仓持仓、现金和已实现盈亏明细。"""
    cash = float(initial_cash)
    positions: dict[str, Position] = {}
    realized_pnls: list[RealizedPnl] = []

    ordered = sorted(enumerate(trades), key=lambda item: (item[1].trade_date, item[0]))

    for _, trade in ordered:
        pos = positions.setdefault(trade.code, Position(trade.code, trade.name))
        if trade.name:
            pos.name = trade.name

        if trade.side == "BUY":
            buy_cost = trade.quantity * trade.price + trade.fee
            cash -= buy_cost

            total_quantity = pos.quantity + trade.quantity
            pos.cost_amount += buy_cost
            pos.quantity = total_quantity
            pos.avg_cost = (
                pos.cost_amount / total_quantity if total_quantity > EPS else 0.0
            )

        elif trade.side == "SELL":
            if trade.quantity > pos.quantity + EPS:
                raise FinanceDataError(
                    f"{trade.trade_date} {trade.code} 卖出 {trade.quantity:g} 份，"
                    f"超过当前持仓 {pos.quantity:g} 份；M0 不支持做空"
                )

            net_proceeds = trade.quantity * trade.price - trade.fee
            cost_removed = trade.quantity * pos.avg_cost
            realized_pnl = net_proceeds - cost_removed

            cash += net_proceeds
            pos.quantity -= trade.quantity
            realized_pnls.append(
                RealizedPnl(
                    code=trade.code,
                    trade_date=trade.trade_date,
                    realized_pnl=realized_pnl,
                )
            )

            if abs(pos.quantity) <= EPS:
                pos.quantity = 0.0
                pos.avg_cost = 0.0
                pos.cost_amount = 0.0
            else:
                # 卖出不改变单位均价，用剩余数量 * 均价回写，避免浮点累计漂移。
                pos.cost_amount = pos.quantity * pos.avg_cost

        else:
            # 正常情况下 load_trades 已拦截，保留防御性分支。
            raise FinanceDataError(f"未知 side：{trade.side!r}")

    open_positions = [p for p in positions.values() if p.quantity > EPS]
    return open_positions, cash, realized_pnls


def build_snapshot(
    positions: list[Position], prices: dict[str, float], cash: float
) -> AccountSnapshot:
    """结合最新价生成持仓快照；缺价标的的市值、浮盈和仓位均为 None。"""
    snapshots: list[PositionSnapshot] = []
    missing_prices: list[str] = []
    market_value_known = 0.0

    for pos in positions:
        last_price = prices.get(pos.code)

        if last_price is None:
            missing_prices.append(pos.code)
            snapshots.append(
                PositionSnapshot(
                    code=pos.code,
                    name=pos.name,
                    quantity=pos.quantity,
                    avg_cost=pos.avg_cost,
                    cost_amount=pos.cost_amount,
                    last_price=None,
                    market_value=None,
                    unrealized_pnl=None,
                    weight=None,
                )
            )
            continue

        market_value = pos.quantity * last_price
        unrealized_pnl = market_value - pos.cost_amount
        market_value_known += market_value

        snapshots.append(
            PositionSnapshot(
                code=pos.code,
                name=pos.name,
                quantity=pos.quantity,
                avg_cost=pos.avg_cost,
                cost_amount=pos.cost_amount,
                last_price=last_price,
                market_value=market_value,
                unrealized_pnl=unrealized_pnl,
                weight=None,  # 等总资产口径确定后再计算
            )
        )

    known_total_assets = cash + market_value_known
    is_complete = not missing_prices

    if is_complete and known_total_assets > EPS:
        snapshots = [
            PositionSnapshot(
                **{**snap.__dict__, "weight": (
                    snap.market_value / known_total_assets
                    if snap.market_value is not None
                    else None
                )}
            )
            for snap in snapshots
        ]
        total_assets: float | None = known_total_assets
    else:
        # 有缺价时不输出看似精确的仓位和完整总资产。
        total_assets = None

    return AccountSnapshot(
        cash=cash,
        positions=snapshots,
        market_value_known=market_value_known,
        known_total_assets=known_total_assets,
        total_assets=total_assets,
        missing_prices=missing_prices,
        is_complete=is_complete,
    )


def max_drawdown(nav: list[float]) -> float:
    """输入净值序列，返回负数形式的最大回撤比例，例如 -0.1333。"""
    if not nav:
        raise FinanceDataError("净值序列不能为空")

    peak = nav[0]
    worst = 0.0

    for value in nav:
        peak = max(peak, value)
        if peak > EPS:
            drawdown = value / peak - 1.0
            worst = min(worst, drawdown)

    return worst


def _money(value: float | None) -> str:
    if value is None:
        return "未取到"
    return f"{value:,.2f}"


def run(data_dir: Path) -> None:
    initial_cash = load_account(data_dir / "account.csv")
    trades = load_trades(data_dir / "trades_sample.csv")
    prices = load_prices(data_dir / "prices_sample.csv")

    positions, cash, realized_pnls = replay_trades(trades, initial_cash)
    snapshot = build_snapshot(positions, prices, cash)

    realized_total = sum(item.realized_pnl for item in realized_pnls)
    unrealized_total = sum(
        snap.unrealized_pnl
        for snap in snapshot.positions
        if snap.unrealized_pnl is not None
    )

    print("== 已实现盈亏 ==")
    if not realized_pnls:
        print("无卖出成交")
    for item in realized_pnls:
        print(
            f"{item.trade_date} {item.code}: "
            f"已实现盈亏 {item.realized_pnl:,.2f}"
        )
    print(f"合计：{realized_total:,.2f}")

    print("\n== 持仓快照 ==")
    if not snapshot.positions:
        print("当前空仓")
    for snap in snapshot.positions:
        weight = "未取到" if snap.weight is None else f"{snap.weight * 100:.2f}%"
        print(
            f"{snap.code} {snap.name} | "
            f"数量 {snap.quantity:g} | "
            f"均价 {snap.avg_cost:.4f} | "
            f"成本 {_money(snap.cost_amount)} | "
            f"最新价 {_money(snap.last_price)} | "
            f"市值 {_money(snap.market_value)} | "
            f"浮动盈亏 {_money(snap.unrealized_pnl)} | "
            f"仓位 {weight}"
        )

    print("\n== 账户汇总 ==")
    print(f"现金：{_money(snapshot.cash)}")
    print(f"已计价市值合计：{_money(snapshot.market_value_known)}")

    if snapshot.is_complete:
        print(f"总资产：{_money(snapshot.total_assets)}")
        print(f"浮动盈亏合计：{unrealized_total:,.2f}")
        print(f"总盈亏（已实现 + 浮动）：{realized_total + unrealized_total:,.2f}")
        print(
            "勾稽差异（总资产 - 本金 - 总盈亏）："
            f"{(snapshot.total_assets - initial_cash) - (realized_total + unrealized_total):.6f}"
        )
    else:
        print(
            "⚠ 缺少最新价："
            f"{', '.join(snapshot.missing_prices)}；"
            "完整总资产、仓位和浮动盈亏暂不可计算。"
        )
        print(f"仅按已计价持仓估算的资产合计：{_money(snapshot.known_total_assets)}")


def main() -> None:
    default_data_dir = Path(__file__).resolve().parent / "data"
    parser = argparse.ArgumentParser(description="M0 离线持仓计算内核")
    parser.add_argument("--data-dir", type=Path, default=default_data_dir)
    args = parser.parse_args()

    try:
        run(args.data_dir)
    except FinanceDataError as exc:
        print(f"输入数据有误：{exc}", file=sys.stderr)
        raise SystemExit(1) from exc
    except FileNotFoundError as exc:
        print(f"找不到数据文件：{exc.filename}", file=sys.stderr)
        raise SystemExit(1) from exc


if __name__ == "__main__":
    main()
