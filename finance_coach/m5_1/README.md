# M5.1 · BM25 + 向量 RRF 混合检索

在 M5 的 BM25 文档检索上增加向量召回，并用 RRF 融合两路排名。Agent 工具层和引用结构保持不变。

## 运行

在 `agent_practice/` 根目录：

```bash
source ~/.zshrc

# 默认使用离线哈希向量（无需 embedding 权限）
.venv/bin/python finance_coach/m5_1/agent.py "盘后数据取不到时怎么处理？"

# 切换真实语义向量（需要该 key 已开通对应 embedding 模型）
export FINANCE_EMBEDDING_PROVIDER=ark
export FINANCE_EMBEDDING_MODEL=<你的 embedding 模型 ID>
.venv/bin/python finance_coach/m5_1/agent.py "亏多少会触发风控？"
```

离线测试：

```bash
.venv/bin/python -m unittest discover -s finance_coach/m5_1 -t finance_coach/m5_1 -v
```

## 文件

- [`embeddings.py`](embeddings.py)：`HashEmbedder` 离线词面向量与 `ArkEmbedder` 接口、provider 工厂。
- [`vector_store.py`](vector_store.py)：`chunk_embeddings` 表、按内容 hash/模型增量嵌入、纯 Python 余弦检索。
- [`hybrid.py`](hybrid.py)：BM25/向量排名与 RRF 融合、模式切换和失败降级。
- [`agent.py`](agent.py)：复用 M3 账本工具与 M5 文档切分/入库，接入混合检索和审计。
- [`test_m51.py`](test_m51.py)：15 个离线用例。

## 关键设计

- **RRF 公式**：`score = Σ 1/(60 + rank)`，只看排名，不需要把 BM25 分数和余弦相似度归一化到同一刻度。
- **候选池**：两路各取 `max(top_k*3, 10)` 个候选，融合后截取 `top_k`；结果带 `bm25_rank / vector_rank / rrf_score`，便于观察为什么命中。
- **增量向量索引**：`chunk_embeddings` 记录 `model` 和 `content_hash`；文档未变、模型未换时不重复嵌入，内容更新或切换模型才重建对应向量。
- **降级**：真实 embedding 服务异常时，`retrieval.vector_status=error_fallback_bm25`，自动退回 BM25，不让整个工具失败。
- **零原生依赖**：向量以 JSON 存 SQLite，教学数据量下全量余弦计算足够；不依赖 `faiss` 或 `sqlite-vec`。
- 账本仍走 M3 确定性工具，调用写入 `tool_calls`；运行库在独立的 `m5_1/data/`。

## 局限

- 默认 `HashEmbedder` 只按 token 哈希，解决的是“向量存储、索引同步、RRF 融合、降级”的工程闭环，**不具备真正的语义泛化能力**；要验证同义词/改写召回，需配置真实 embedding 模型并用评估集对比。
- 数据量增大后应换成专用向量索引（sqlite-vec / FAISS / 向量数据库），当前全量扫描不适合大规模知识库。
- 尚未做 cross-encoder 重排序和 RAG 答案忠实度评分；下一步可把 M4 评估集扩展为 BM25-only vs hybrid 的命中率/引用准确率对比。
