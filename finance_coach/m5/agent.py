"""
M5：结构化账本工具 + 文档 RAG 检索的双轨 Agent。

- 持仓/盈亏数字：复用 M3 的 SQLite 工具、同步和审计。
- 制度/流程/规则：新增 search_research_docs，从本地 Markdown 知识库检索并返回引用。
- 回答文档性问题必须基于检索片段并给出来源；检索为空时明确说未找到。

运行（在 agent_practice/ 根目录）：
  .venv/bin/python finance_coach/m5/agent.py "我的最大回撤和单票仓位上限是怎么规定的？"
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import sys
import time
from pathlib import Path

M5_DIR = Path(__file__).resolve().parent
FINANCE_ROOT = M5_DIR.parent
M3_DIR = FINANCE_ROOT / "m3"

# M3 内部使用 import db/repository/sync，需要把 m3 目录加入模块搜索路径。
sys.path.insert(0, str(M3_DIR))
sys.path.insert(0, str(M5_DIR))


def _load_m3_agent():
    """M3/M5 入口都叫 agent.py，用文件路径显式加载，避免 import agent 冲突。"""
    spec = importlib.util.spec_from_file_location(
        "finance_m3_agent", M3_DIR / "agent.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


ledger_agent = _load_m3_agent()

import db as finance_db  # noqa: E402
import repository as finance_repository  # noqa: E402
import sync as finance_sync  # noqa: E402

import ingest  # noqa: E402
import rag_db  # noqa: E402
import retriever  # noqa: E402

DATA_DIR = M5_DIR / "data"
FINANCE_DB_PATH = DATA_DIR / "finance.db"
RAG_DB_PATH = DATA_DIR / "rag.db"
KNOWLEDGE_DIR = M5_DIR / "knowledge"

client = ledger_agent.client
MODEL = ledger_agent.MODEL
BASE_URL = ledger_agent.BASE_URL
MAX_STEPS = ledger_agent.MAX_STEPS

RAG_INSTRUCTIONS = """

【文档知识库工具】
- 涉及交易纪律、风控规则、复盘流程、制度说明等定性内容时，调用 search_research_docs。
- 只能依据该工具返回的 chunks 回答，不得用模型常识虚构本项目的制度条款或具体数字。
- 回答末尾用“参考来源：文件名 · 章节”列出实际使用的 citations；没有使用文档片段时不要伪造来源。
- 当 count=0 或 chunks 为空时，明确说明“知识库未检索到相关内容”，并建议补充文档或核对关键词。
- 持仓、现金、盈亏等数字问题仍使用账本工具；不要用知识库中的示例规则替代实时账本数字。
"""

SYSTEM_PROMPT = ledger_agent.SYSTEM_PROMPT + RAG_INSTRUCTIONS

SEARCH_TOOL = {
    "type": "function",
    "function": {
        "name": "search_research_docs",
        "description": (
            "检索本地金融研究/交易纪律/复盘流程知识库，返回相关文档片段、"
            "来源文件和章节。适合问规则、流程、制度和文档性说明；"
            "不适合查询具体持仓金额或盈亏数字。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "检索关键词或完整问题，例如“最大回撤 仓位上限”",
                },
                "top_k": {
                    "type": "integer",
                    "description": "返回片段数量，默认 4，范围 1-8",
                },
            },
            "required": ["query"],
        },
    },
}

TOOLS = ledger_agent.TOOLS + [SEARCH_TOOL]


def _audit_search(
    finance_db_path: Path,
    *,
    step: int | None,
    arguments: str,
    result: dict,
    duration_ms: int,
) -> None:
    conn = finance_db.connect(finance_db_path)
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
) -> dict:
    finance_path = Path(finance_db_path or FINANCE_DB_PATH)
    rag_path = Path(rag_db_path or RAG_DB_PATH)
    raw_arguments = arguments if isinstance(arguments, str) else json.dumps(
        arguments, ensure_ascii=False
    )
    started = time.perf_counter()

    if name != "search_research_docs":
        # M3 工具自带参数解析、异常兜底和 tool_calls 审计。
        return ledger_agent.dispatch(
            name, raw_arguments, step=step, db_path=finance_path
        )

    result: dict
    try:
        try:
            kwargs = json.loads(raw_arguments or "{}")
            if not isinstance(kwargs, dict):
                result = ledger_agent._error(
                    "INVALID_ARGUMENT", "工具参数必须是 JSON 对象。"
                )
                kwargs = {}
        except json.JSONDecodeError as exc:
            result = ledger_agent._error(
                "INVALID_ARGUMENT", f"工具参数不是合法 JSON：{exc}"
            )
            kwargs = {}

        if "result" not in locals():
            query = kwargs.get("query")
            top_k = kwargs.get("top_k", 4)

            if query is None or not str(query).strip():
                result = ledger_agent._error(
                    "INVALID_ARGUMENT", "缺少必填参数 query。"
                )
            else:
                try:
                    top_k = max(1, min(8, int(top_k)))
                except (TypeError, ValueError):
                    top_k = 4

                result = retriever.search_knowledge(
                    str(query), top_k=top_k, db_path=rag_path
                )
    except Exception as exc:
        result = ledger_agent._error(
            "TOOL_EXECUTION_ERROR", f"{type(exc).__name__}: {exc}"
        )

    duration_ms = int((time.perf_counter() - started) * 1000)
    _audit_search(
        finance_path,
        step=step,
        arguments=raw_arguments,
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
            error = f"{type(exc).__name__}: {str(exc)[:300]}"
            return {"answer": "", "trace": trace, "error": error}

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
    reset_finance: bool = False,
) -> dict:
    finance_path = Path(finance_db_path or FINANCE_DB_PATH)
    rag_path = Path(rag_db_path or RAG_DB_PATH)

    finance_summary = finance_sync.sync_all(
        db_path=finance_path, reset=reset_finance
    )

    rag_conn = rag_db.connect(rag_path)
    try:
        rag_summary = ingest.ingest_knowledge(
            rag_conn, knowledge_dir or KNOWLEDGE_DIR
        )
    finally:
        rag_conn.close()

    return {"finance": finance_summary, "rag": rag_summary}


def main() -> None:
    parser = argparse.ArgumentParser(description="M5 账本 + RAG 持仓 Agent")
    parser.add_argument("question", nargs="*")
    parser.add_argument("--reset-finance", action="store_true")
    args = parser.parse_args()

    question = " ".join(args.question).strip() or (
        "我的最大回撤约束和单票仓位上限是怎么规定的？"
    )

    import os
    if not os.environ.get("DOUBAO_API_KEY2"):
        print("未读到 DOUBAO_API_KEY2，请先执行：source ~/.zshrc")
        raise SystemExit(1)

    summary = ensure_data(reset_finance=args.reset_finance)
    rag = summary["rag"]
    print(
        f"[知识库] {len(rag['files'])} 个文档，{rag['total_chunks']} 个片段；"
        f"账本已同步。"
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
