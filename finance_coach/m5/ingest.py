"""把 knowledge/*.md 幂等同步进 RAG SQLite。

文件 hash 未变则跳过；文件变化时在一个事务内重建该文档的 chunks，
避免旧切片残留。删除知识库中已不存在的文档及其 chunks。
"""
from __future__ import annotations

import argparse
import hashlib
from datetime import datetime
from pathlib import Path

import rag_db
from chunking import split_markdown

KNOWLEDGE_DIR = Path(__file__).resolve().parent / "knowledge"


def now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def doc_id_for(path: Path) -> str:
    return hashlib.sha1(path.name.encode("utf-8")).hexdigest()[:12]


def ingest_file(conn, path: Path) -> dict:
    text = path.read_text(encoding="utf-8")
    file_hash = sha256_text(text)
    doc_id = doc_id_for(path)

    row = conn.execute(
        "SELECT file_sha256 FROM docs WHERE doc_id = ?", (doc_id,)
    ).fetchone()
    if row and row["file_sha256"] == file_hash:
        chunk_count = conn.execute(
            "SELECT COUNT(*) FROM chunks WHERE doc_id = ?", (doc_id,)
        ).fetchone()[0]
        return {"file": path.name, "status": "unchanged", "chunks": chunk_count}

    chunks = split_markdown(text)
    title = chunks[0].title if chunks else path.stem
    ts = now_iso()

    try:
        conn.execute("DELETE FROM chunks WHERE doc_id = ?", (doc_id,))
        conn.execute(
            """
            INSERT INTO docs (doc_id, source_file, title, file_sha256, updated_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(doc_id) DO UPDATE SET
                source_file=excluded.source_file,
                title=excluded.title,
                file_sha256=excluded.file_sha256,
                updated_at=excluded.updated_at
            """,
            (doc_id, path.name, title, file_hash, ts),
        )

        for chunk in chunks:
            conn.execute(
                """
                INSERT INTO chunks
                    (chunk_id, doc_id, chunk_index, title, section, content, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    f"{doc_id}#{chunk.index}",
                    doc_id,
                    chunk.index,
                    chunk.title,
                    chunk.section,
                    chunk.content,
                    ts,
                ),
            )
        conn.commit()
    except Exception:
        conn.rollback()
        raise

    return {"file": path.name, "status": "updated", "chunks": len(chunks)}


def prune_missing(conn, existing_ids: set[str]) -> list[str]:
    rows = conn.execute("SELECT doc_id, source_file FROM docs").fetchall()
    removed = []
    for row in rows:
        if row["doc_id"] not in existing_ids:
            conn.execute("DELETE FROM chunks WHERE doc_id = ?", (row["doc_id"],))
            conn.execute("DELETE FROM docs WHERE doc_id = ?", (row["doc_id"],))
            removed.append(row["source_file"])
    conn.commit()
    return removed


def ingest_knowledge(
    conn,
    knowledge_dir: Path | str | None = None,
) -> dict:
    directory = Path(knowledge_dir) if knowledge_dir else KNOWLEDGE_DIR
    rag_db.init_rag_db(conn)

    files = sorted(directory.glob("*.md")) if directory.exists() else []
    results = []
    existing_ids: set[str] = set()

    for path in files:
        doc_id = doc_id_for(path)
        existing_ids.add(doc_id)
        results.append(ingest_file(conn, path))

    removed = prune_missing(conn, existing_ids)

    total_chunks = conn.execute("SELECT COUNT(*) FROM chunks").fetchone()[0]
    return {
        "files": results,
        "removed": removed,
        "total_chunks": total_chunks,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="M5 知识库入库")
    parser.add_argument("--knowledge-dir", type=Path, default=KNOWLEDGE_DIR)
    parser.add_argument("--db", type=Path, default=rag_db.DEFAULT_RAG_DB_PATH)
    args = parser.parse_args()

    conn = rag_db.connect(args.db)
    try:
        summary = ingest_knowledge(conn, args.knowledge_dir)
    finally:
        conn.close()

    for item in summary["files"]:
        print(f"{item['status']:9s} {item['file']} ({item['chunks']} chunks)")
    if summary["removed"]:
        print("removed:", ", ".join(summary["removed"]))
    print(f"total_chunks={summary['total_chunks']}")


if __name__ == "__main__":
    main()
