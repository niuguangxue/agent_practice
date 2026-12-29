"""Embedding 提供方。

默认 HashEmbedder 是离线确定性的“词面向量”：
- 用 token 哈希到固定维度并做 L2 归一化；
- 不需要网络、模型权限或原生向量库扩展，适合跑通索引/检索/RRF 机制和测试。
注意：它不是语义 embedding，同义词和改写无法靠向量空间拉近。

需要真实语义向量时，设置：
  FINANCE_EMBEDDING_PROVIDER=ark
  FINANCE_EMBEDDING_MODEL=<已开通的 embedding 模型 ID>
  DOUBAO_API_KEY2 与聊天模型共用（需该 key 有 embedding 权限）。
"""
from __future__ import annotations

import hashlib
import math
import os
from collections import Counter

import sys
from pathlib import Path

M5_DIR = Path(__file__).resolve().parent.parent / "m5"
sys.path.insert(0, str(M5_DIR))

from retriever import tokenize  # noqa: E402

DEFAULT_DIM = 256


class HashEmbedder:
    model = "hash-bigram-v1"
    dim = DEFAULT_DIM

    def _embed_one(self, text: str) -> list[float]:
        counts = Counter(tokenize(text))
        vector = [0.0] * self.dim

        for token, freq in counts.items():
            digest = hashlib.md5(token.encode("utf-8")).hexdigest()
            bucket = int(digest[:8], 16) % self.dim
            sign = 1.0 if int(digest[8:10], 16) % 2 == 0 else -1.0
            vector[bucket] += sign * (1.0 + math.log(1 + freq))

        norm = math.sqrt(sum(v * v for v in vector))
        if norm > 0:
            vector = [v / norm for v in vector]
        return vector

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        return [self._embed_one(text) for text in texts]

    def embed_query(self, text: str) -> list[float]:
        return self._embed_one(text)


class ArkEmbedder:
    """火山方舟 OpenAI 兼容 embedding 接口；仅在显式选择时初始化。"""

    def __init__(self, model: str, client=None):
        self.model = model
        self.dim = None  # 由首次返回向量长度确定
        if client is None:
            from openai import OpenAI

            client = OpenAI(
                api_key=os.environ.get("DOUBAO_API_KEY2") or "not-configured",
                base_url="https://ark.cn-beijing.volces.com/api/v3",
                timeout=30.0,
                max_retries=1,
            )
        self.client = client

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        response = self.client.embeddings.create(model=self.model, input=texts)
        ordered = sorted(response.data, key=lambda item: item.index)
        vectors = [list(item.embedding) for item in ordered]
        if vectors:
            self.dim = len(vectors[0])
        return vectors

    def embed_query(self, text: str) -> list[float]:
        return self.embed_documents([text])[0]


def get_embedder():
    provider = os.environ.get("FINANCE_EMBEDDING_PROVIDER", "hash").strip().lower()
    if provider == "ark":
        model = os.environ.get(
            "FINANCE_EMBEDDING_MODEL", "doubao-embedding-text-240715"
        )
        return ArkEmbedder(model)
    if provider in {"hash", "local"}:
        return HashEmbedder()
    raise ValueError(f"未知 embedding provider：{provider}")
