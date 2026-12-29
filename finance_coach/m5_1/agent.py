"""
M5.1：BM25 + 向量 RRF 混合检索 Agent。

账本工具与 M3/M5 一致；文档工具升级为 search_research_docs，支持：
- mode=hybrid（默认）：BM25 与向量召回后用 RRF 融合；
- mode=bm25：仅词法基线；
- mode=vector：仅向量；embedding 不可用时自动降级 BM25 并在结果中标注。

默认使用离线 HashEmbedder 跑通机制；配置 FINANCE_EMBEDDING_PROVIDER=ark
和 FINANCE_EMBEDDING_MODEL 后切换真实语义向量。
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import os
import sys
import time
from pathlib import Path

M51_DIR = Path(__file__).resolve().parent
FINANCE_ROOT = M51_DIR.parent
M3_DIR = FINANCE_ROOT / "m3"
M5_DIR = FINANCE_ROOT / "m5"

for path in (M3_DIR, M5_DIR, M51_DIR):
    sys.path.insert(0, str(path))


def _load_m3_agent():
    spec = importlib.util.spec_from_file_location(
        "finance_m3_agent_for_m51", M3_DIR / "agent.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


ledger_agent = _load_m3_agent()

import db as finance_db  # noqa: E402
import ingest as doc_ingest  # noqa: E402  (M5 文档入库)
import rag_db  # noqa: E402
import repository as finance_repository  # noqa: E402
import sync as finance_sync  # noqa: E402

import embeddings  # noqa: E402
import hybrid  # noqa: E402
import vector_store  # noqa: E402

DATA_DIR = M51_DIR / "data"
FINANCE_DB_PATH = DATA_DIR / "finance.db"
RAG_DB_PATH = DATA_DIR / "rag.db"
KNOWLEDGE_DIR = M5_DIR / "knowledge"

client = ledger_agent.client
MODEL = ledger_agent.MODEL
MAX_STEPS = ledger_agent.MAX_STEPS

SYSTEM_PROMPT = ledger_agent.SYSTEM_PROMPT + """

【混合文档检索】
- 规则、流程、制度类问题调用 search_research_docs；默认 hybrid 即可，无需自行选择检索算法。
- 只能依据返回 chunks 回答并在末尾列出“参考来源：文件名 · 章节”；检索为空时明确说明未找到。
- retrieval.vector_status 为 error_fallback_bm25 时，表示语义向量暂不可用、已用词法检索兜底，
  不要向用户编造向量检索结果。
"""

SEARCH_TOOL = {
    "type": "function",
    "function": {
        "name": "search_research_docs",
        "description": (
            "混合检索本地交易纪律、复盘流程和制度知识库（BM25 + 向量 RRF）。"
            "适合规则/流程/制度类问题，不适合查询具体持仓金额。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "检索问题或关键词"},
                "top_k": {"type": "integer", "description": "返回片段数，默认 4，范围 1-8"},
                "mode": {
                    "type": "string",
                    "enum": ["hybrid", "bm25", "vector"],
                    "description": "检索模式，默认 hybrid",
                },
            },
            "required": ["query"],
        },
    },
}

TOOLS = ledger_agent.TOOLS + [SEARCH_TOOL]


def _audit_search(finance_path, *, step, arguments, result, duration_ms):
    conn = finance_db.connect(finance_path)
    try:
        finance_repository.log_tool_call(
            conn,
            step=step,
            tool_name="search_research_docs",
            arguments=arguments,
            result=result,
            duration_ms=duration_ms,
        )
    finally:
        conn.close()


def dispatch(
    name: str,
    arguments: str,
    step: int | None = None,
    *,
    finance_db_path: Path | None = None,
    rag_db_path: Path | None = None,
    embedder=None,
) -> dict:
    finance_path = Path(finance_db_path or FINANCE_DB_PATH)
    rag_path = Path(rag_db_path or RAG_DB_PATH)
    raw = arguments if isinstance(arguments, str) else json.dumps(
        arguments, ensure_ascii=False
    )
    started = time.perf_counter()

    if name != "search_research_docs":
        return ledger_agent.dispatch(
            name, raw, step=step, db_path=finance_path
        )

    result: dict
    try:
        try:
            kwargs = json.loads(raw or "{}")
            if not isinstance(kwargs, dict):
                result = ledger_agent._error("INVALID_ARGUMENT", "参数必须是 JSON 对象。")
                kwargs = {}
        except json.JSONDecodeError as exc:
            result = ledger_agent._error("INVALID_ARGUMENT", f"参数不是合法 JSON：{exc}")
            kwargs = {}

        if "result" not in locals():
            query = kwargs.get("query")
            if query is None or not str(query).strip():
                result = ledger_agent._error("INVALID_ARGUMENT", "缺少必填参数 query。")
            else:
                conn = rag_db.connect(rag_path)
                try:
                    result = hybrid.search(
                        conn,
                        str(query),
                        top_k=kwargs.get("top_k", 4),
                        mode=kwargs.get("mode", "hybrid"),
                        embedder=embedder or embeddings.get_embedder(),
                    )
                finally:
                    conn.close()
    except Exception as exc:
        result = ledger_agent._error(
            "TOOL_EXECUTION_ERROR", f"{type(exc).__name__}: {exc}"
        )

    duration_ms = int((time.perf_counter() - started) * 1000)
    _audit_search(
        finance_path,
        step=step,
        arguments=raw,
        result=result,
        duration_ms=duration_ms,
    )
    return result


def run_agent(
    user_text: str,
    verbose: bool = False,
    *,
    finance_db_path: Path | None = None,
    rag_db_path: Path | None = None,
    embedder=None,
) -> dict:
    messages = [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": user_text},
    ]
    trace: list[dict] = []

    for step in range(1, MAX_STEPS + 1):
        try:
            response = client.chat.completions.create(
                model=MODEL, messages=messages, tools=TOOLS, temperature=0
            )
        except Exception as exc:
            return {
                "answer": "",
                "trace": trace,
                "error": f"{type(exc).__name__}: {str(exc)[:300]}",
            }

        msg = response.choices[0].message
        assistant_message = {"role": "assistant", "content": msg.content or ""}
        raw_calls = msg.tool_calls or []

        if raw_calls:
            assistant_message["tool_calls"] = [
                {
                    "id": call.id,
                    "type": "function",
                    "function": {
                        "name": call.function.name,
                        "arguments": call.function.arguments,
                    },
                }
                for call in raw_calls
            ]
        messages.append(assistant_message)

        if not raw_calls:
            return {"answer": msg.content or "", "trace": trace, "error": None}

        for call in raw_calls:
            name = call.function.name
            arguments = call.function.arguments or "{}"
            if verbose:
                print(f"  [第{step}轮] {name}({arguments})")

            result = dispatch(
                name,
                arguments,
                step=step,
                finance_db_path=finance_db_path,
                rag_db_path=rag_db_path,
                embedder=embedder,
            )
            trace.append({
                "step": step,
                "name": name,
                "arguments": arguments,
                "result": result,
            })
            messages.append({
                "role": "tool",
                "tool_call_id": call.id,
                "content": json.dumps(result, ensure_ascii=False),
            })

    return {
        "answer": "",
        "trace": trace,
        "error": f"达到最大工具调用轮数 {MAX_STEPS}，已熔断",
    }


def ensure_data(
    *,
    finance_db_path: Path | None = None,
    rag_db_path: Path | None = None,
    knowledge_dir: Path | None = None,
    embedder=None,
    reset_finance: bool = False,
) -> dict:
    finance_path = Path(finance_db_path or FINANCE_DB_PATH)
    rag_path = Path(rag_db_path or RAG_DB_PATH)
    embedder = embedder or embeddings.get_embedder()

    finance_summary = finance_sync.sync_all(
        db_path=finance_path, reset=reset_finance
    )

    conn = rag_db.connect(rag_path)
    try:
        doc_summary = doc_ingest.ingest_knowledge(
            conn, knowledge_dir or KNOWLEDGE_DIR
        )
        vector_summary = vector_store.ensure_embeddings(conn, embedder)
    finally:
        conn.close()

    return {
        "finance": finance_summary,
        "docs": doc_summary,
        "vectors": vector_summary,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="M5.1 混合检索 Agent")
    parser.add_argument("question", nargs="*")
    parser.add_argument("--reset-finance", action="store_true")
    args = parser.parse_args()

    question = " ".join(args.question).strip() or (
        "我的最大回撤和单票仓位上限是怎么规定的？"
    )

    if not os.environ.get("DOUBAO_API_KEY2"):
        print("未读到 DOUBAO_API_KEY2，请先执行：source ~/.zshrc")
        raise SystemExit(1)

    summary = ensure_data(reset_finance=args.reset_finance)
    print(
        f"[知识库] {summary['docs']['total_chunks']} 片段，"
        f"向量模型 {summary['vectors']['model']}，"
        f"本次嵌入 {summary['vectors']['embedded']} 条。"
    )

    print(f"你：{question}")
    print("-" * 60)
    result = run_agent(question, verbose=True)

    if result["error"]:
        print(f"\n请求失败：{result['error']}")
        raise SystemExit(1)

    print("-" * 60)
    print(result["answer"])


if __name__ == "__main__":
    main()
