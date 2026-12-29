"""M5 离线测试：切分、幂等入库、BM25 检索、工具分发、审计与 agent loop。"""
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

import agent as m5_agent
import db as finance_db
import ingest
import rag_db
import retriever
import sync as finance_sync
from chunking import split_markdown

M0_DATA = Path(__file__).resolve().parent.parent / "m0" / "data"
KNOWLEDGE_DIR = Path(__file__).resolve().parent / "knowledge"


class ChunkingTest(unittest.TestCase):
    def test_sections_preserved(self):
        text = "# 标题\n\n开头说明。\n\n## 风险\n最大回撤 10%。\n\n## 执行\n不要恐慌决策。\n"
        chunks = split_markdown(text)

        sections = [c.section for c in chunks]
        self.assertIn("风险", sections)
        self.assertIn("执行", sections)
        self.assertTrue(all(c.title == "标题" for c in chunks))

    def test_long_section_split_with_overlap(self):
        paragraph = "这是一段用于测试的中文内容。" * 40
        text = "# 长文档\n\n## 长章节\n" + paragraph
        chunks = split_markdown(text, max_chars=200, overlap=30)

        self.assertGreater(len(chunks), 1)
        self.assertTrue(all(len(c.content) <= 260 for c in chunks))
        self.assertEqual([c.index for c in chunks], list(range(len(chunks))))


class IngestTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.rag_path = self.root / "rag.db"
        self.knowledge = self.root / "knowledge"
        self.knowledge.mkdir()
        (self.knowledge / "a.md").write_text(
            "# 规则\n\n## 仓位\n单票上限 2.5%。\n", encoding="utf-8"
        )
        self.conn = rag_db.connect(self.rag_path)

    def tearDown(self):
        self.conn.close()
        self._tmp.cleanup()

    def test_idempotent_and_update(self):
        first = ingest.ingest_knowledge(self.conn, self.knowledge)
        self.assertEqual(first["total_chunks"], 1)

        second = ingest.ingest_knowledge(self.conn, self.knowledge)
        self.assertEqual(second["files"][0]["status"], "unchanged")
        self.assertEqual(second["total_chunks"], 1)

        (self.knowledge / "a.md").write_text(
            "# 规则\n\n## 仓位\n单票上限 2.5%。\n\n"
            "## 回撤\n最大回撤 10%。\n",
            encoding="utf-8",
        )
        third = ingest.ingest_knowledge(self.conn, self.knowledge)
        self.assertEqual(third["files"][0]["status"], "updated")
        self.assertEqual(third["total_chunks"], 2)

    def test_prune_removed_file(self):
        ingest.ingest_knowledge(self.conn, self.knowledge)
        (self.knowledge / "a.md").unlink()
        result = ingest.ingest_knowledge(self.conn, self.knowledge)

        self.assertIn("a.md", result["removed"])
        self.assertEqual(result["total_chunks"], 0)


class RetrievalTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory()
        cls.rag_path = Path(cls._tmp.name) / "rag.db"
        cls.conn = rag_db.connect(cls.rag_path)
        ingest.ingest_knowledge(cls.conn, KNOWLEDGE_DIR)

    @classmethod
    def tearDownClass(cls):
        cls.conn.close()
        cls._tmp.cleanup()

    def test_find_drawdown_rule(self):
        results = retriever.retrieve(self.conn, "最大回撤限制是多少", top_k=3)
        self.assertTrue(results)
        self.assertIn("交易纪律", results[0].source)
        self.assertIn("10%", results[0].content)

    def test_find_postmarket_flow(self):
        results = retriever.retrieve(self.conn, "盘后复盘数据获取顺序", top_k=3)
        self.assertTrue(results)
        self.assertIn("盘后复盘流程", results[0].source)

    def test_empty_query(self):
        self.assertEqual(retriever.retrieve(self.conn, "   "), [])

    def test_search_tool_envelope(self):
        result = retriever.search_knowledge("仓位上限", db_path=self.rag_path)
        self.assertTrue(result["ok"])
        self.assertGreaterEqual(result["count"], 1)
        citation = result["citations"][0]
        self.assertIn("source", citation)
        self.assertIn("section", citation)

    def test_search_missing_query(self):
        result = retriever.search_knowledge("", db_path=self.rag_path)
        self.assertFalse(result["ok"])
        self.assertEqual(result["error"]["type"], "INVALID_ARGUMENT")


class DispatchAndLoopTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        root = Path(self._tmp.name)
        self.finance_path = root / "finance.db"
        self.rag_path = root / "rag.db"

        finance_sync.sync_all(
            data_dir=M0_DATA, db_path=self.finance_path, reset=True
        )
        rag_conn = rag_db.connect(self.rag_path)
        ingest.ingest_knowledge(rag_conn, KNOWLEDGE_DIR)
        rag_conn.close()

    def tearDown(self):
        self._tmp.cleanup()

    def test_search_dispatch_and_audit(self):
        result = m5_agent.dispatch(
            "search_research_docs",
            json.dumps({"query": "最大回撤"}),
            step=1,
            finance_db_path=self.finance_path,
            rag_db_path=self.rag_path,
        )
        self.assertTrue(result["ok"], result)
        self.assertGreater(result["count"], 0)
        self.assertTrue(result["citations"][0]["source"].endswith(".md"))

        conn = finance_db.connect(self.finance_path)
        row = conn.execute(
            "SELECT tool_name, ok FROM tool_calls WHERE tool_name='search_research_docs'"
        ).fetchone()
        conn.close()
        self.assertIsNotNone(row)
        self.assertEqual(row["ok"], 1)

    def test_ledger_tool_still_works(self):
        result = m5_agent.dispatch(
            "get_account_snapshot",
            "{}",
            step=1,
            finance_db_path=self.finance_path,
            rag_db_path=self.rag_path,
        )
        self.assertTrue(result["ok"])
        self.assertAlmostEqual(result["total_assets"], 100575.0, places=2)

    def test_bad_search_arguments(self):
        result = m5_agent.dispatch(
            "search_research_docs",
            "{bad json",
            finance_db_path=self.finance_path,
            rag_db_path=self.rag_path,
        )
        self.assertFalse(result["ok"])
        self.assertEqual(result["error"]["type"], "INVALID_ARGUMENT")

    def test_agent_loop_calls_rag(self):
        call = SimpleNamespace(
            id="c1",
            function=SimpleNamespace(
                name="search_research_docs",
                arguments=json.dumps({"query": "单票仓位上限"}),
            ),
        )
        tool_message = SimpleNamespace(content=None, tool_calls=[call])
        final_message = SimpleNamespace(
            content="单票不超过 2.5%。参考来源：01_交易纪律_教学示例.md · 风险预算",
            tool_calls=None,
        )
        responses = [tool_message, final_message]

        class FakeCompletions:
            def __init__(self):
                self.n = 0

            def create(self, **kwargs):
                msg = responses[min(self.n, len(responses) - 1)]
                self.n += 1
                return SimpleNamespace(
                    choices=[SimpleNamespace(message=msg)]
                )

        m5_agent.client = SimpleNamespace(
            chat=SimpleNamespace(completions=FakeCompletions())
        )

        result = m5_agent.run_agent(
            "仓位上限是多少？",
            finance_db_path=self.finance_path,
            rag_db_path=self.rag_path,
        )

        self.assertIsNone(result["error"])
        self.assertEqual(result["trace"][0]["name"], "search_research_docs")
        self.assertTrue(result["trace"][0]["result"]["ok"])
        self.assertIn("参考来源", result["answer"])


if __name__ == "__main__":
    unittest.main()
