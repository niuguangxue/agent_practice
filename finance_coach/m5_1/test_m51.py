"""M5.1 离线测试：哈希向量、RRF、向量索引、混合检索、降级和 agent loop。"""
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

import agent as m51_agent
import embeddings
import hybrid
import ingest as doc_ingest
import rag_db
import vector_store
from sync import sync_all as sync_finance
import db as finance_db

M0_DATA = Path(__file__).resolve().parent.parent / "m0" / "data"
KNOWLEDGE_DIR = Path(__file__).resolve().parent.parent / "m5" / "knowledge"


class HashEmbedderTest(unittest.TestCase):
    def setUp(self):
        self.embedder = embeddings.HashEmbedder()

    def test_dim_and_l2_normalized(self):
        vec = self.embedder.embed_query("最大回撤")
        self.assertEqual(len(vec), embeddings.DEFAULT_DIM)
        norm = sum(x * x for x in vec) ** 0.5
        self.assertAlmostEqual(norm, 1.0, places=5)

    def test_lexically_similar_is_closer(self):
        query = self.embedder.embed_query("最大回撤 仓位上限")
        related = self.embedder.embed_query("最大回撤约束和单票仓位上限")
        unrelated = self.embedder.embed_query("盘后复盘网页发布流程")

        def cos(a, b):
            return sum(x * y for x, y in zip(a, b))

        self.assertGreater(cos(query, related), cos(query, unrelated))


class RrfTest(unittest.TestCase):
    def test_consensus_item_ranks_first(self):
        bm25 = ["a", "b", "c"]
        vector = ["a", "d", "b"]
        scores, ranks = hybrid.rrf_fuse(bm25, vector, k=60)

        ordered = sorted(scores, key=scores.get, reverse=True)
        self.assertEqual(ordered[0], "a")
        self.assertEqual(ranks["a"], {"bm25_rank": 1, "vector_rank": 1})
        self.assertIn("bm25_rank", ranks["b"])

    def test_single_list_score(self):
        scores, _ = hybrid.rrf_fuse(["x"], [], k=60)
        self.assertAlmostEqual(scores["x"], 1 / 61)


class VectorStoreTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.conn = rag_db.connect(Path(self._tmp.name) / "rag.db")
        doc_ingest.ingest_knowledge(self.conn, KNOWLEDGE_DIR)
        self.embedder = embeddings.HashEmbedder()

    def tearDown(self):
        self.conn.close()
        self._tmp.cleanup()

    def test_index_idempotent(self):
        first = vector_store.ensure_embeddings(self.conn, self.embedder)
        self.assertGreater(first["embedded"], 0)
        total = first["total_chunks"]

        class CountingEmbedder(embeddings.HashEmbedder):
            def __init__(self):
                super().__init__()
                self.calls = 0

            def embed_documents(self, texts):
                self.calls += len(texts)
                return super().embed_documents(texts)

        counter = CountingEmbedder()
        second = vector_store.ensure_embeddings(self.conn, counter)
        self.assertEqual(second["embedded"], 0)
        self.assertEqual(counter.calls, 0)
        self.assertEqual(second["total_chunks"], total)

    def test_content_change_reembeds(self):
        vector_store.ensure_embeddings(self.conn, self.embedder)
        chunk_id = self.conn.execute(
            "SELECT chunk_id FROM chunks LIMIT 1"
        ).fetchone()[0]

        self.conn.execute(
            "UPDATE chunks SET content = ? WHERE chunk_id = ?",
            ("完全更新后的内容：融资融券与期权策略。", chunk_id),
        )
        self.conn.commit()

        result = vector_store.ensure_embeddings(self.conn, self.embedder)
        self.assertEqual(result["embedded"], 1)

    def test_vector_search_returns_ranked(self):
        vector_store.ensure_embeddings(self.conn, self.embedder)
        qv = self.embedder.embed_query("最大回撤 仓位")
        hits = vector_store.vector_search(
            self.conn, qv, self.embedder.model, top_k=3
        )
        self.assertTrue(hits)
        self.assertIn("vector_score", hits[0])
        self.assertIn("source", hits[0])


class HybridSearchTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.conn = rag_db.connect(Path(self._tmp.name) / "rag.db")
        doc_ingest.ingest_knowledge(self.conn, KNOWLEDGE_DIR)
        self.embedder = embeddings.HashEmbedder()
        vector_store.ensure_embeddings(self.conn, self.embedder)

    def tearDown(self):
        self.conn.close()
        self._tmp.cleanup()

    def test_hybrid_returns_rrf_metadata(self):
        result = hybrid.search(
            self.conn, "最大回撤限制", mode="hybrid", embedder=self.embedder
        )
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["retrieval"]["effective_mode"], "hybrid")
        self.assertEqual(result["retrieval"]["vector_status"], "ok")
        self.assertTrue(result["chunks"])
        top = result["chunks"][0]
        self.assertIn("rrf_score", top)
        self.assertTrue(top["source"].endswith(".md"))

    def test_bm25_only_mode(self):
        result = hybrid.search(
            self.conn, "盘后复盘", mode="bm25", embedder=self.embedder
        )
        self.assertEqual(result["retrieval"]["effective_mode"], "bm25")
        self.assertNotIn("rrf_score", result["chunks"][0])

    def test_vector_only_mode(self):
        result = hybrid.search(
            self.conn, "仓位上限", mode="vector", embedder=self.embedder
        )
        self.assertEqual(result["retrieval"]["effective_mode"], "vector")
        self.assertIn("vector_score", result["chunks"][0])

    def test_empty_query(self):
        result = hybrid.search(self.conn, "  ", embedder=self.embedder)
        self.assertFalse(result["ok"])

    def test_vector_failure_falls_back_to_bm25(self):
        class FailingEmbedder:
            model = "failing-v1"

            def embed_query(self, text):
                raise RuntimeError("embedding service unavailable")

            def embed_documents(self, texts):
                raise RuntimeError("embedding service unavailable")

        result = hybrid.search(
            self.conn, "最大回撤", mode="hybrid", embedder=FailingEmbedder()
        )
        self.assertTrue(result["ok"])
        self.assertEqual(result["retrieval"]["effective_mode"], "bm25_fallback")
        self.assertEqual(
            result["retrieval"]["vector_status"], "error_fallback_bm25"
        )
        self.assertIsNotNone(result["retrieval"]["vector_error"])
        self.assertTrue(result["chunks"])


class DispatchLoopTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        root = Path(self._tmp.name)
        self.finance_path = root / "finance.db"
        self.rag_path = root / "rag.db"

        sync_finance(data_dir=M0_DATA, db_path=self.finance_path, reset=True)

        rag_conn = rag_db.connect(self.rag_path)
        doc_ingest.ingest_knowledge(rag_conn, KNOWLEDGE_DIR)
        self.embedder = embeddings.HashEmbedder()
        vector_store.ensure_embeddings(rag_conn, self.embedder)
        rag_conn.close()

    def tearDown(self):
        self._tmp.cleanup()

    def test_dispatch_hybrid_and_audit(self):
        result = m51_agent.dispatch(
            "search_research_docs",
            json.dumps({"query": "单票仓位上限", "mode": "hybrid"}),
            step=1,
            finance_db_path=self.finance_path,
            rag_db_path=self.rag_path,
            embedder=self.embedder,
        )
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["retrieval"]["effective_mode"], "hybrid")
        self.assertTrue(result["citations"])

        conn = finance_db.connect(self.finance_path)
        row = conn.execute(
            "SELECT ok FROM tool_calls WHERE tool_name='search_research_docs'"
        ).fetchone()
        conn.close()
        self.assertEqual(row["ok"], 1)

    def test_ledger_tool_reused(self):
        result = m51_agent.dispatch(
            "get_account_snapshot",
            "{}",
            finance_db_path=self.finance_path,
            rag_db_path=self.rag_path,
            embedder=self.embedder,
        )
        self.assertTrue(result["ok"])
        self.assertAlmostEqual(result["total_assets"], 100575.0, places=2)

    def test_agent_loop(self):
        call = SimpleNamespace(
            id="c1",
            function=SimpleNamespace(
                name="search_research_docs",
                arguments=json.dumps({"query": "最大回撤"}),
            ),
        )
        responses = [
            SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(
                content=None, tool_calls=[call]
            ))]),
            SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(
                content="最大回撤 10%。参考来源：01_交易纪律_教学示例.md · 风险预算",
                tool_calls=None,
            ))]),
        ]

        class FakeCompletions:
            def __init__(self):
                self.n = 0

            def create(self, **kwargs):
                resp = responses[min(self.n, 1)]
                self.n += 1
                return resp

        m51_agent.client = SimpleNamespace(
            chat=SimpleNamespace(completions=FakeCompletions())
        )

        result = m51_agent.run_agent(
            "回撤约束？",
            finance_db_path=self.finance_path,
            rag_db_path=self.rag_path,
            embedder=self.embedder,
        )
        self.assertIsNone(result["error"])
        self.assertEqual(result["trace"][0]["result"]["retrieval"]["mode"], "hybrid")
        self.assertIn("参考来源", result["answer"])


if __name__ == "__main__":
    unittest.main()
