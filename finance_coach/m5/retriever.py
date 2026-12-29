"""最小词法检索：英文/数字词 + 中文单字/bigram，BM25 评分。

M5 不依赖 embedding 或外部搜索服务，全部计算可离线复算。
检索接口刻意保持简单：输入 query 和 top_k，输出带引用元数据的 chunks。
后续可在这里增加向量召回，并与本路结果用 RRF 融合，Agent 层无需改动。
"""
from __future__ import annotations

import math
import re
from collections import Counter
from dataclasses import dataclass

import rag_db

ASCII_TOKEN_RE = re.compile(r"[a-z0-9]+(?:\.\d+)?")
HAN_RUN_RE = re.compile(r"[\u4e00-\u9fff]+")

BM25_K1 = 1.5
BM25_B = 0.75
HEADING_REPEAT = 2  # 标题/章节词权重：拼进索引文本时重复的次数


def tokenize(text: str) -> list[str]:
    text = (text or "").lower()
    tokens = ASCII_TOKEN_RE.findall(text)

    for run in HAN_RUN_RE.findall(text):
        chars = list(run)
        tokens.extend(chars)  # 单字，保证短查询召回
        tokens.extend(
            chars[i] + chars[i + 1] for i in range(len(chars) - 1)
        )  # 相邻 bigram，提高中文区分度

    return tokens


@dataclass(frozen=True)
class RetrievedChunk:
    chunk_id: str
    source: str
    title: str
    section: str
    content: str
    score: float

    def to_dict(self) -> dict:
        return {
            "chunk_id": self.chunk_id,
            "source": self.source,
            "title": self.title,
            "section": self.section,
            "content": self.content,
            "score": round(self.score, 4),
        }


def _snippet(content: str, query_tokens: list[str], width: int = 160) -> str:
    content = " ".join(content.split())
    if len(content) <= width:
        return content

    positions = [content.find(t) for t in query_tokens if len(t) >= 2 and t in content]
    if not positions:
        return content[:width] + "…"

    center = positions[0]
    start = max(0, center - width // 3)
    end = min(len(content), start + width)
    prefix = "…" if start > 0 else ""
    suffix = "…" if end < len(content) else ""
    return prefix + content[start:end] + suffix


def retrieve(
    conn,
    query: str,
    top_k: int = 4,
) -> list[RetrievedChunk]:
    query_tokens = tokenize(query)
    if not query_tokens:
        return []

    rows = conn.execute(
        """
        SELECT c.chunk_id, c.title, c.section, c.content, d.source_file
        FROM chunks c
        JOIN docs d ON d.doc_id = c.doc_id
        """
    ).fetchall()

    if not rows:
        return []

    documents: list[dict] = []
    doc_freq: Counter[str] = Counter()

    for row in rows:
        # 标题和章节重复 HEADING_REPEAT 次，相当于字段加权。
        heading_text = f"{row['title']} {row['section']}"
        indexed_text = " ".join([heading_text] * HEADING_REPEAT) + "\n" + row["content"]
        tokens = tokenize(indexed_text)
        term_freq = Counter(tokens)
        length = len(tokens)

        documents.append({
            "row": row,
            "tf": term_freq,
            "length": length,
        })
        doc_freq.update(term_freq.keys())

    total_docs = len(documents)
    avg_length = sum(d["length"] for d in documents) / max(total_docs, 1)

    scores: list[tuple[float, dict]] = []
    query_terms = set(query_tokens)

    for doc in documents:
        score = 0.0
        tf = doc["tf"]
        length = doc["length"]
        norm = 1 - BM25_B + BM25_B * (length / max(avg_length, 1e-9))

        for term in query_terms:
            if term not in tf:
                continue

            df = doc_freq[term]
            idf = math.log(1 + (total_docs - df + 0.5) / (df + 0.5))
            freq = tf[term]
            score += idf * (freq * (BM25_K1 + 1)) / (
                freq + BM25_K1 * norm
            )

        if score > 0:
            scores.append((score, doc))

    scores.sort(key=lambda item: item[0], reverse=True)

    results: list[RetrievedChunk] = []
    for score, doc in scores[:top_k]:
        row = doc["row"]
        results.append(RetrievedChunk(
            chunk_id=row["chunk_id"],
            source=row["source_file"],
            title=row["title"],
            section=row["section"],
            content=_snippet(row["content"], query_tokens),
            score=score,
        ))

    return results


def search_knowledge(
    query: str,
    top_k: int = 4,
    db_path=None,
) -> dict:
    """供 Agent 调用的工具入口：自管连接，返回可 JSON 序列化结果。"""
    query = (query or "").strip()
    if not query:
        return {
            "ok": False,
            "error": {
                "type": "INVALID_ARGUMENT",
                "message": "缺少必填参数 query。",
            },
        }

    conn = rag_db.connect(db_path or rag_db.DEFAULT_RAG_DB_PATH)
    try:
        chunks = retrieve(conn, query, top_k=top_k)
    finally:
        conn.close()

    if not chunks:
        return {
            "ok": True,
            "query": query,
            "count": 0,
            "chunks": [],
            "note": "知识库中没有检索到相关内容；应明确告知未找到，不能用常识补全制度条款。",
        }

    return {
        "ok": True,
        "query": query,
        "count": len(chunks),
        "chunks": [c.to_dict() for c in chunks],
        "citations": [
            {
                "chunk_id": c.chunk_id,
                "source": c.source,
                "section": c.section,
            }
            for c in chunks
        ],
    }
