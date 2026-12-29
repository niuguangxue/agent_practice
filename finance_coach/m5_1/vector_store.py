"""向量存储与索引同步。

教学数据量小，向量以 JSON 数组存在 SQLite，检索时全量加载做余弦相似度，
不依赖 sqlite-vec / faiss。chunk 内容变化或 embedding 模型变化时重新生成。
"""
from __future__ import annotations

import hashlib
import json
from datetime import datetime

import rag_db  # 复用 M5 的连接与 docs/chunks 表

EMBEDDING_SCHEMA = """
CREATE TABLE IF NOT EXISTS chunk_embeddings (
    chunk_id     TEXT PRIMARY KEY,
    model        TEXT NOT NULL,
    dim          INTEGER NOT NULL,
    content_hash TEXT NOT NULL,
    vector       TEXT NOT NULL,
    updated_at   TEXT NOT NULL,
    FOREIGN KEY (chunk_id) REFERENCES chunks(chunk_id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_embeddings_model ON chunk_embeddings(model);
"""


def init_vector_db(conn) -> None:
    rag_db.init_rag_db(conn)
    conn.executescript(EMBEDDING_SCHEMA)
    conn.commit()


def content_hash(content: str) -> str:
    return hashlib.sha256(content.encode("utf-8")).hexdigest()[:16]


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def ensure_embeddings(conn, embedder, batch_size: int = 10) -> dict:
    """为缺失/过期/模型不一致的 chunks 生成向量；返回本次新增/更新数量。"""
    init_vector_db(conn)

    rows = conn.execute(
        """
        SELECT c.chunk_id, c.content, e.model, e.content_hash
        FROM chunks c
        LEFT JOIN chunk_embeddings e ON e.chunk_id = c.chunk_id
        """
    ).fetchall()

    pending: list[tuple[str, str]] = []
    for row in rows:
        current_hash = content_hash(row["content"])
        needs_embed = (
            row["model"] != embedder.model
            or row["content_hash"] != current_hash
        )
        if needs_embed:
            pending.append((row["chunk_id"], row["content"]))

    embedded = 0
    for start in range(0, len(pending), batch_size):
        batch = pending[start:start + batch_size]
        vectors = embedder.embed_documents([text for _, text in batch])
        ts = _now()

        for (chunk_id, text), vector in zip(batch, vectors):
            conn.execute(
                """
                INSERT INTO chunk_embeddings
                    (chunk_id, model, dim, content_hash, vector, updated_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(chunk_id) DO UPDATE SET
                    model=excluded.model,
                    dim=excluded.dim,
                    content_hash=excluded.content_hash,
                    vector=excluded.vector,
                    updated_at=excluded.updated_at
                """,
                (
                    chunk_id,
                    embedder.model,
                    len(vector),
                    content_hash(text),
                    json.dumps(vector),
                    ts,
                ),
            )
            embedded += 1

    conn.commit()
    return {
        "model": embedder.model,
        "total_chunks": len(rows),
        "embedded": embedded,
        "dim": getattr(embedder, "dim", None),
    }


def _cosine(a: list[float], b: list[float]) -> float:
    # 入库向量已归一化时，点积即余弦；未归一化也做一次分母保护。
    dot = sum(x * y for x, y in zip(a, b))
    norm_a = math_sqrt(sum(x * x for x in a))
    norm_b = math_sqrt(sum(y * y for y in b))
    if norm_a <= 1e-12 or norm_b <= 1e-12:
        return 0.0
    return dot / (norm_a * norm_b)


def math_sqrt(value: float) -> float:
    import math
    return math.sqrt(value)


def vector_search(
    conn,
    query_vector: list[float],
    model: str,
    top_k: int = 10,
) -> list[dict]:
    """返回按余弦相似度排序的 chunk 字典（含元数据和 vector_score）。"""
    init_vector_db(conn)
    rows = conn.execute(
        """
        SELECT c.chunk_id, c.title, c.section, c.content, d.source_file,
               e.vector
        FROM chunk_embeddings e
        JOIN chunks c ON c.chunk_id = e.chunk_id
        JOIN docs d ON d.doc_id = c.doc_id
        WHERE e.model = ?
        """,
        (model,),
    ).fetchall()

    scored = []
    for row in rows:
        vector = json.loads(row["vector"])
        score = _cosine(query_vector, vector)
        item = {
            "chunk_id": row["chunk_id"],
            "source": row["source_file"],
            "title": row["title"],
            "section": row["section"],
            "content": row["content"],
            "vector_score": round(score, 6),
        }
        scored.append((score, item))

    scored.sort(key=lambda pair: pair[0], reverse=True)
    return [item for _, item in scored[:top_k]]
