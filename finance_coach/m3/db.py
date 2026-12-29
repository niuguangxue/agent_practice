"""M3 SQLite 连接与表结构。

表分工：
- account：账户本金（当前仅 CNY 单行）。
- trades：成交流水，trade_uid 做业务指纹幂等，row_order 保留 CSV 内顺序。
- prices：行情快照历史，同一 (code, price_date, source) 幂等 upsert。
- import_runs：每次文件级同步的审计记录（文件 hash、新增/更新/跳过数）。
- tool_calls：Agent 每次工具调用的入参、成败、错误类型和耗时。
"""
from __future__ import annotations

import sqlite3
from pathlib import Path

DEFAULT_DB_PATH = Path(__file__).resolve().parent / "data" / "finance.db"

SCHEMA = """
CREATE TABLE IF NOT EXISTS account (
    currency       TEXT PRIMARY KEY,
    initial_cash   REAL NOT NULL,
    updated_at     TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS trades (
    trade_uid   TEXT PRIMARY KEY,
    row_order   INTEGER NOT NULL,
    trade_date  TEXT NOT NULL,
    code        TEXT NOT NULL,
    name        TEXT NOT NULL DEFAULT '',
    side        TEXT NOT NULL,
    quantity    REAL NOT NULL,
    price       REAL NOT NULL,
    fee         REAL NOT NULL,
    currency    TEXT NOT NULL,
    source_file TEXT NOT NULL,
    created_at  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_trades_code ON trades(code);
CREATE INDEX IF NOT EXISTS idx_trades_date ON trades(trade_date);

CREATE TABLE IF NOT EXISTS prices (
    code       TEXT NOT NULL,
    price_date TEXT NOT NULL,
    source     TEXT NOT NULL DEFAULT '',
    price      REAL NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (code, price_date, source)
);
CREATE INDEX IF NOT EXISTS idx_prices_code_date
    ON prices(code, price_date DESC);

CREATE TABLE IF NOT EXISTS import_runs (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    file_kind   TEXT NOT NULL,
    source_file TEXT NOT NULL,
    file_sha256 TEXT NOT NULL,
    inserted    INTEGER NOT NULL DEFAULT 0,
    updated     INTEGER NOT NULL DEFAULT 0,
    skipped     INTEGER NOT NULL DEFAULT 0,
    imported_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS tool_calls (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at  TEXT NOT NULL,
    step        INTEGER,
    tool_name   TEXT NOT NULL,
    arguments   TEXT,
    ok          INTEGER NOT NULL,
    error_type  TEXT,
    duration_ms INTEGER
);
CREATE INDEX IF NOT EXISTS idx_tool_calls_name ON tool_calls(tool_name, created_at);
"""


def connect(db_path: Path | str = DEFAULT_DB_PATH) -> sqlite3.Connection:
    path = Path(db_path)
    path.parent.mkdir(parents=True, exist_ok=True)

    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def init_db(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA)
    conn.commit()
