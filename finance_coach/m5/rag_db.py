"""RAG 知识库 SQLite 表结构。

docs 记录文件 hash 用于文件级幂等；chunks 保存切分结果和引用元数据。
"""
from __future__ import annotations

import sqlite3
from pathlib import Path

DEFAULT_RAG_DB_PATH = Path(__file__).resolve().parent / "data" / "rag.db"

RAG_SCHEMA = """
CREATE TABLE IF NOT EXISTS docs (
    doc_id      TEXT PRIMARY KEY,
    source_file TEXT NOT NULL,
    title       TEXT NOT NULL DEFAULT '',
    file_sha256 TEXT NOT NULL,
    updated_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS chunks (
    chunk_id   TEXT PRIMARY KEY,
    doc_id     TEXT NOT NULL,
    chunk_index INTEGER NOT NULL,
    title      TEXT NOT NULL DEFAULT '',
    section    TEXT NOT NULL DEFAULT '',
    content    TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    FOREIGN KEY (doc_id) REFERENCES docs(doc_id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_chunks_doc ON chunks(doc_id, chunk_index);
"""


def connect(db_path: Path | str = DEFAULT_RAG_DB_PATH) -> sqlite3.Connection:
    path = Path(db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def init_rag_db(conn: sqlite3.Connection) -> None:
    conn.executescript(RAG_SCHEMA)
    conn.commit()
