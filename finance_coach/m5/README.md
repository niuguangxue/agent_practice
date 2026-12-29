# M5 · 金融文档 RAG 与来源引用

在 M3 账本工具之上增加文档检索工具，形成“数字查账本、规则查文档”的双轨 Agent。

## 运行

在 `agent_practice/` 根目录：

```bash
source ~/.zshrc

# 可选：单独把 knowledge/*.md 入库
.venv/bin/python finance_coach/m5/ingest.py

# 运行 Agent（启动时自动同步账本和知识库）
.venv/bin/python finance_coach/m5/agent.py "我的最大回撤和单票仓位上限是怎么规定的？"
```

离线测试：

```bash
.venv/bin/python -m unittest discover -s finance_coach/m5 -t finance_coach/m5 -v
```

## 文件

- [`chunking.py`](chunking.py)：按 Markdown 标题切分，超长章节滑窗，保留标题/章节路径。
- [`rag_db.py`](rag_db.py)：`docs` / `chunks` 表。
- [`ingest.py`](ingest.py)：知识库文件 hash、按文档重建切片、删除已移除文档。
- [`retriever.py`](retriever.py)：中文单字 + bigram、英文词、BM25 字段加权检索。
- [`agent.py`](agent.py)：复用 M3 账本工具，新增 `search_research_docs` 和引用约束。
- [`test_m5.py`](test_m5.py)：切分、幂等入库、检索、审计、假模型 loop 共 13 个用例。
- [`knowledge/`](knowledge/)：交易纪律、复盘流程、知识库边界三份教学示例文档。

## 设计要点

- **两类问题分流**：持仓/盈亏走 M3 确定性计算；制度/流程/规则走 RAG，模型不能用常识虚构条款。
- **可追溯引用**：检索结果返回 `source / section / chunk_id`，提示词要求答案末尾列“参考来源”，且不得伪造来源。
- **检索为空的处理**：`count=0` 时明确告知知识库未命中，而不是让模型自由发挥。
- **入库幂等**：文件 hash 未变跳过；文件变更在事务内重建该文档 chunks；删除文件会清理对应切片。
- **模块复用**：通过文件路径显式加载 M3 `agent.py`，避开两个同名 `agent` 模块冲突；账本仍同步到独立的 `m5/data/finance.db`，工具调用写入 `tool_calls` 审计。
- **检索基线可替换**：当前是零外部依赖的 BM25，`retrieve()` 是唯一替换点；后续可加入 embedding/向量召回，并用 RRF 融合两路排名，Agent 工具层和引用结构不用改。

## 局限与下一步

- BM25 对同义改写（如“亏多少会触发风控”对应“最大回撤”）召回有限，适合作为基线。
- 示例知识库只有 3 个短文档，尚未做向量检索、重排序和 RAG 答案忠实度评估。
- 下一步可把 M4 评估集扩展到文档问答：必须调用检索、引用来源存在、无依据拒答、跨章节综合。
