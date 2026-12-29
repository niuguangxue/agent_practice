"""F1：手写 ReAct 工具循环（LangGraph 1.x）。

图结构：

    START -> agent --(有 tool_calls)--> tools -> agent
                    \\--(无 tool_calls)--> END

和 finance_coach/m1~m3 手写 while 循环是同一件事，只是把“模型决策 / 工具执行 /
条件跳转”显式画成图节点和边。

护栏：
- 只绑定三个只读工具，没有写操作；
- 工具异常在 common 适配层已转成 {ok:false} 文本回填，不炸图；
- 用“带 tool_calls 的 AIMessage 数”统计工具轮数，超限由 agent 节点直接给出
  终止回复；另有 recursion_limit 作为图引擎层兜底。
"""
from __future__ import annotations

from typing import Any

from langchain_core.messages import AIMessage, SystemMessage, ToolMessage
from langgraph.graph import END, START, MessagesState, StateGraph
from langgraph.prebuilt import ToolNode, tools_condition

SYSTEM_PROMPT = """你是一个只读的持仓研究助手，基于本地账本工具返回的确定性数据回答。

工具选择：
- 问整体现金、总资产、总盈亏、仓位：调用 get_account_snapshot。
- 问某一只标的的数量、成本、最新价、市值、浮盈：调用 get_position_detail。
- 问已卖出落袋的已实现盈亏：调用 get_realized_pnl。

错误处理：
- 工具返回 ok=false 时阅读 error.type/message；UNKNOWN_CODE/AMBIGUOUS_CODE 时
  参考 available_codes/candidates 修正参数后最多重试一次，不要用相同错误参数反复调用。
- 无法确定指哪只标的时，直接列出候选请用户确认，不要猜代码继续。

数字与安全边界：
1. 持仓、现金、盈亏、总资产必须来自工具结果，禁止凭记忆或猜测编造数字。
2. 缺价（last_price=null）时明确说“未取到最新价”，不能用成本价冒充。
3. 不输出买入、卖出、加仓、减仓、目标价、止盈止损等交易指令或确定性投资建议。
4. 用简洁中文回答，金额保留两位小数，区分“已实现盈亏”和“浮动盈亏”。
"""

DEFAULT_MAX_TOOL_ROUNDS = 6


def _message_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for block in content:
            if isinstance(block, dict):
                parts.append(str(block.get("text", "")))
            else:
                parts.append(str(block))
        return "".join(parts)
    return "" if content is None else str(content)


def count_tool_rounds(messages: list) -> int:
    """已发生的“模型请求工具”轮数（一次往返算一轮）。"""
    return sum(
        1
        for m in messages
        if isinstance(m, AIMessage) and getattr(m, "tool_calls", None)
    )


def build_react_graph(
    model,
    tools,
    *,
    max_tool_rounds: int = DEFAULT_MAX_TOOL_ROUNDS,
    checkpointer=None,
):
    bound_model = model.bind_tools(tools)

    def agent_node(state: MessagesState) -> dict:
        messages = state["messages"]

        # 显式轮数熔断：超限后不再调用模型，直接生成终止性 AIMessage 走向 END。
        if count_tool_rounds(messages) >= max_tool_rounds:
            return {
                "messages": [AIMessage(content=(
                    f"已达到最大工具调用轮数（{max_tool_rounds} 轮），"
                    "为避免反复调用，先停止查询。请基于以上已返回的数据回答，"
                    "或建议用户缩小问题范围。"
                ))]
            }

        # SystemMessage 只在调用时临时前置，不写回 state，避免每轮重复累积。
        response = bound_model.invoke([
            SystemMessage(content=SYSTEM_PROMPT),
            *messages,
        ])
        return {"messages": [response]}

    graph = StateGraph(MessagesState)
    graph.add_node("agent", agent_node)
    graph.add_node("tools", ToolNode(tools))

    graph.add_edge(START, "agent")
    graph.add_conditional_edges(
        "agent",
        tools_condition,
        {"tools": "tools", END: END},
    )
    graph.add_edge("tools", "agent")

    # F2 起可传入 SqliteSaver；不传时行为与 F1 完全一致（无持久化）。
    return graph.compile(checkpointer=checkpointer)


def extract_tool_calls(messages: list) -> list[dict]:
    calls: list[dict] = []
    for m in messages:
        if isinstance(m, AIMessage) and getattr(m, "tool_calls", None):
            for call in m.tool_calls:
                calls.append({
                    "name": call.get("name"),
                    "args": call.get("args", {}),
                })
    return calls


def last_ai_answer(messages: list) -> str:
    for m in reversed(messages):
        if isinstance(m, AIMessage) and not getattr(m, "tool_calls", None):
            text = _message_text(m.content).strip()
            if text:
                return text
    return ""


def run_agent(
    question: str,
    *,
    model=None,
    tools=None,
    data_dir: str | None = None,
    max_tool_rounds: int = DEFAULT_MAX_TOOL_ROUNDS,
    callbacks=None,
) -> dict:
    """运行单次问答。model/tools 可注入（测试用脚本模型和离线工具）。

    callbacks 会透传给 LangGraph（F5 用于 token/耗时观测），默认无。
    """
    if model is None:
        from common.model import build_chat_model
        model = build_chat_model()
    if tools is None:
        from common.finance_tools import build_finance_tools
        tools = build_finance_tools(data_dir)

    app = build_react_graph(model, tools, max_tool_rounds=max_tool_rounds)
    # 图引擎层兜底：每轮约 2 个 super-step，再加 agent 熔断消息的余量。
    recursion_limit = max_tool_rounds * 2 + 6

    config = {"recursion_limit": recursion_limit}
    if callbacks:
        config["callbacks"] = callbacks

    try:
        final_state = app.invoke(
            {"messages": [("user", question)]},
            config=config,
        )
    except Exception as exc:  # 含 GraphRecursionError 等，统一结构化返回
        return {
            "answer": "",
            "tool_calls": [],
            "stopped_by_limit": False,
            "error": f"{type(exc).__name__}: {exc}",
        }

    messages = final_state["messages"]
    answer = last_ai_answer(messages)
    stopped_by_limit = any(
        "最大工具调用轮数" in _message_text(getattr(m, "content", ""))
        for m in messages
    )
    return {
        "answer": answer,
        "tool_calls": extract_tool_calls(messages),
        "stopped_by_limit": stopped_by_limit,
        "error": None,
        "messages": messages,
    }
