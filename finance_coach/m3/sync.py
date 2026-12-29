"""CSV -> SQLite 幂等同步。

两层幂等：
1. 文件级：import_runs 记录最近一次文件 sha256，未变化直接 unchanged 跳过。
2. 行级：
   - trades 用业务字段指纹 trade_uid 作为主键，INSERT OR IGNORE；
   - prices 用 (code, price_date, source) 唯一键 upsert；
   - account 按币种主键比对后 insert/update/skip。

注意：没有券商成交编号时，trade_uid 是“日期+代码+方向+数量+价格+费用”的指纹，
两笔完全同字段的真实成交会被视为同一笔；接入真实券商数据后应优先使用成交编号。
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import sys
from datetime import datetime
from pathlib import Path

import db

FINANCE_ROOT = Path(__file__).resolve().parent.parent
M0_DIR = FINANCE_ROOT / "m0"
M0_DATA_DIR = M0_DIR / "data"
sys.path.insert(0, str(M0_DIR))

import calc as finance_calc  # noqa: E402

EPS = 1e-9
FILES = {
    "account": "account.csv",
    "trades": "trades_sample.csv",
    "prices": "prices_sample.csv",
}


def now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _num_key(value: float) -> str:
    """把浮点转成稳定的指纹文本，避免 5.0 / 5.0000000001 造成不同 hash。"""
    return f"{value:.10f}".rstrip("0").rstrip(".")


def trade_uid(trade: finance_calc.Trade) -> str:
    raw = "|".join([
        trade.trade_date,
        trade.code,
        trade.side,
        _num_key(trade.quantity),
        _num_key(trade.price),
        _num_key(trade.fee),
    ])
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()


def _latest_file_hash(conn, source_file: str, file_kind: str) -> str | None:
    row = conn.execute(
        """
        SELECT file_sha256 FROM import_runs
        WHERE source_file = ? AND file_kind = ?
        ORDER BY id DESC LIMIT 1
        """,
        (source_file, file_kind),
    ).fetchone()
    return row["file_sha256"] if row else None


def _record_run(
    conn,
    *,
    file_kind: str,
    source_file: str,
    file_hash: str,
    stats: dict,
) -> None:
    conn.execute(
        """
        INSERT INTO import_runs
            (file_kind, source_file, file_sha256, inserted, updated, skipped, imported_at)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (
            file_kind,
            source_file,
            file_hash,
            stats.get("inserted", 0),
            stats.get("updated", 0),
            stats.get("skipped", 0),
            now_iso(),
        ),
    )


def sync_account(conn, path: Path) -> dict:
    initial_cash = finance_calc.load_account(path)
    row = conn.execute(
        "SELECT initial_cash FROM account WHERE currency = 'CNY'"
    ).fetchone()

    if row is None:
        conn.execute(
            "INSERT INTO account (currency, initial_cash, updated_at) VALUES (?, ?, ?)",
            ("CNY", initial_cash, now_iso()),
        )
        return {"inserted": 1, "updated": 0, "skipped": 0}

    if abs(row["initial_cash"] - initial_cash) > EPS:
        conn.execute(
            "UPDATE account SET initial_cash = ?, updated_at = ? WHERE currency = 'CNY'",
            (initial_cash, now_iso()),
        )
        return {"inserted": 0, "updated": 1, "skipped": 0}

    return {"inserted": 0, "updated": 0, "skipped": 1}


def sync_trades(conn, path: Path, source_file: str | None = None) -> dict:
    trades = finance_calc.load_trades(path)
    source = source_file or path.name
    inserted = skipped = 0
    imported_at = now_iso()

    for row_order, trade in enumerate(trades):
        uid = trade_uid(trade)
        cur = conn.execute(
            """
            INSERT OR IGNORE INTO trades (
                trade_uid, row_order, trade_date, code, name, side,
                quantity, price, fee, currency, source_file, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                uid,
                row_order,
                trade.trade_date,
                trade.code,
                trade.name,
                trade.side,
                trade.quantity,
                trade.price,
                trade.fee,
                trade.currency,
                source,
                imported_at,
            ),
        )
        if cur.rowcount == 1:
            inserted += 1
        else:
            skipped += 1

    return {"inserted": inserted, "updated": 0, "skipped": skipped, "total": len(trades)}


def sync_prices(conn, path: Path) -> dict:
    # 先用 M0 校验器保证价格为正、日期合法、文件内 code 不重复。
    finance_calc.load_prices(path)

    inserted = updated = unchanged = 0
    updated_at = now_iso()

    with path.open("r", encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        for row in reader:
            code = (row.get("code") or "").strip()
            price = float((row.get("price") or "").strip())
            price_date = (row.get("price_date") or "").strip()
            source = (row.get("source") or "").strip()

            existing = conn.execute(
                """
                SELECT price FROM prices
                WHERE code = ? AND price_date = ? AND source = ?
                """,
                (code, price_date, source),
            ).fetchone()

            if existing is None:
                conn.execute(
                    """
                    INSERT INTO prices (code, price_date, source, price, updated_at)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (code, price_date, source, price, updated_at),
                )
                inserted += 1
            elif abs(existing["price"] - price) > EPS:
                conn.execute(
                    """
                    UPDATE prices SET price = ?, updated_at = ?
                    WHERE code = ? AND price_date = ? AND source = ?
                    """,
                    (price, updated_at, code, price_date, source),
                )
                updated += 1
            else:
                unchanged += 1

    return {"inserted": inserted, "updated": updated, "skipped": unchanged}


def sync_file(
    conn,
    file_kind: str,
    path: Path,
    *,
    force: bool = False,
) -> dict:
    if not path.exists():
        return {"status": "missing", "file": path.name}

    file_hash = sha256_file(path)

    if not force and _latest_file_hash(conn, path.name, file_kind) == file_hash:
        return {"status": "unchanged", "sha256": file_hash}

    if file_kind == "account":
        stats = sync_account(conn, path)
    elif file_kind == "trades":
        stats = sync_trades(conn, path)
    elif file_kind == "prices":
        stats = sync_prices(conn, path)
    else:
        raise ValueError(f"未知文件类型：{file_kind}")

    _record_run(
        conn,
        file_kind=file_kind,
        source_file=path.name,
        file_hash=file_hash,
        stats=stats,
    )
    conn.commit()

    return {"status": "synced", "sha256": file_hash, **stats}


def sync_all(
    data_dir: Path | str | None = None,
    db_path: Path | str | None = None,
    *,
    force: bool = False,
    reset: bool = False,
) -> dict:
    data_dir = Path(data_dir) if data_dir else M0_DATA_DIR
    db_path = Path(db_path) if db_path else db.DEFAULT_DB_PATH

    if reset and db_path.exists():
        db_path.unlink()

    conn = db.connect(db_path)
    summary: dict[str, dict] = {}
    try:
        db.init_db(conn)
        for kind, filename in FILES.items():
            summary[kind] = sync_file(
                conn, kind, data_dir / filename, force=force
            )
        return summary
    finally:
        conn.close()


def main() -> None:
    parser = argparse.ArgumentParser(description="M3 CSV -> SQLite 同步")
    parser.add_argument("--data-dir", type=Path, default=M0_DATA_DIR)
    parser.add_argument("--db", type=Path, default=db.DEFAULT_DB_PATH)
    parser.add_argument("--force", action="store_true", help="忽略文件 hash，强制行级重放")
    parser.add_argument("--reset", action="store_true", help="先删除数据库再重建")
    args = parser.parse_args()

    summary = sync_all(
        args.data_dir, args.db, force=args.force, reset=args.reset
    )
    print(json.dumps(summary, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
