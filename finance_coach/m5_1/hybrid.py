"""BM25 + 向量的 RRF 混合检索。

RRF（Reciprocal Rank Fusion）只依赖排名、不依赖两路分数量纲：
    score(chunk) = Σ 1 / (k + rank_i)，k 常用 60。
因此不需要把 BM25 分数和余弦相似度强行归一化到同一刻度。
"""
from __future__ import annotations

import sys
from pathlib import Path

M5_DIR = Path(__file__).resolve().parent.parent / "m5"
sys.path.insert(0, str(M5_DIR))

import retriever as bm25_retriever  # noqa: E402
import vector_store  # noqa: E402

RRF_K = 60


def rrf_fuse(
    bm25_ids: list[str],
    vector_ids: list[str],
    k: int = RRF_K,
) -> tuple[dict[str, float], dict[str, dict[str, int]]]:
    """返回每个 chunk 的 RRF 分数和各路排名（排名从 1 开始）。"""
    scores: dict[str, float] = {}
    ranks: dict[str, dict[str, int]] = {}

    for rank, chunk_id in enumerate(bm25_ids, start=1):
        scores[chunk_id] = scores.get(chunk_id, 0.0) + 1.0 / (k + rank)
        ranks.setdefault(chunk_id, {})["bm25_rank"] = rank

    for rank, chunk_id in enumerate(vector_ids, start=1):
        scores[chunk_id] = scores.get(chunk_id, 0.0) + 1.0 / (k + rank)
        ranks.setdefault(chunk_id, {})["vector_rank"] = rank

    return scores, ranks


def _snippet(content: str, query: str) -> str:
    tokens = bm25_retriever.tokenize(query)
    return bm25_retriever._snippet(content, tokens)


def search(
    conn,
    query: str,
    *,
    top_k: int = 4,
    mode: str = "hybrid",
    embedder=None,
) -> dict:
    query = (query or "").strip()
    if not query:
        return {
            "ok": False,
            "error": {"type": "INVALID_ARGUMENT", "message": "缺少必填参数 query。"},
        }

    top_k = max(1, min(8, int(top_k or 4)))
    candidate_n = max(top_k * 3, 10)
    mode = (mode or "hybrid").lower()

    bm25_hits = bm25_retriever.retrieve(conn, query, top_k=candidate_n)
    bm25_by_id = {h.chunk_id: h for h in bm25_hits}

    vector_hits: list[dict] = []
    vector_status = "skipped"
    vector_error: str | None = None

    if mode in {"hybrid", "vector"} and embedder is not None:
        try:
            query_vector = embedder.embed_query(query)
            vector_hits = vector_store.vector_search(
                conn,
                query_vector,
                model=embedder.model,
                top_k=candidate_n,
            )
            vector_status = "ok"
        except Exception as exc:  # 真实 embedding 不可用时降级，不让 Agent 整体失败
            vector_status = "error_fallback_bm25"
            vector_error = f"{type(exc).__name__}: {str(exc)[:200]}"

    vector_by_id = {item["chunk_id"]: item for item in vector_hits}

    vector_ok = vector_status == "ok"

    if mode == "bm25":
        effective_mode = "bm25"
        ordered_ids = [h.chunk_id for h in bm25_hits][:top_k]
    elif mode == "vector" and vector_ok:
        effective_mode = "vector"
        ordered_ids = [item["chunk_id"] for item in vector_hits][:top_k]
    elif mode == "hybrid" and vector_ok:
        effective_mode = "hybrid"
        scores, _ranks = rrf_fuse(
            [h.chunk_id for h in bm25_hits],
            [item["chunk_id"] for item in vector_hits],
        )
        ordered_ids = [
            cid for cid, _ in sorted(
                scores.items(), key=lambda pair: pair[1], reverse=True
            )
        ][:top_k]
    else:
        # 请求了向量/混合但向量不可用：降级为 BM25。
        effective_mode = "bm25_fallback"
        ordered_ids = [h.chunk_id for h in bm25_hits][:top_k]

    chunks: list[dict] = []
    for chunk_id in ordered_ids:
        bm25_hit = bm25_by_id.get(chunk_id)
        vector_hit = vector_by_id.get(chunk_id)

        if bm25_hit is not None:
            item = bm25_hit.to_dict()
        elif vector_hit is not None:
            item = {
                "chunk_id": chunk_id,
                "source": vector_hit["source"],
                "title": vector_hit["title"],
                "section": vector_hit["section"],
                "content": _snippet(vector_hit["content"], query),
            }
        else:
            continue

        if bm25_hit is not None:
            item["bm25_score"] = round(bm25_hit.score, 4)
        if vector_hit is not None:
            item["vector_score"] = vector_hit["vector_score"]

        chunks.append(item)

    # 排名/RRF 分数单独补齐，便于在 trace 里观察融合过程。
    if effective_mode == "hybrid":
        rrf_scores, ranks = rrf_fuse(
            [h.chunk_id for h in bm25_hits],
            [v["chunk_id"] for v in vector_hits],
        )
        for item in chunks:
            cid = item["chunk_id"]
            item["rrf_score"] = round(rrf_scores.get(cid, 0.0), 6)
            item.update(ranks.get(cid, {}))

    citations = [
        {
            "chunk_id": c["chunk_id"],
            "source": c["source"],
            "section": c["section"],
        }
        for c in chunks
    ]

    return {
        "ok": True,
        "query": query,
        "count": len(chunks),
        "retrieval": {
            "mode": mode,
            "effective_mode": effective_mode,
            "rrf_k": RRF_K,
            "vector_status": vector_status,
            "vector_error": vector_error,
            "embedding_model": getattr(embedder, "model", None),
            "candidate_n": candidate_n,
        },
        "chunks": chunks,
        "citations": citations,
        "note": None if chunks else "知识库未检索到相关内容；应明确告知未找到。",
    }
