"""把 finance_coach/m2 的只读持仓工具适配成 LangChain tool。

设计：
- 不复制金融计算：按文件路径加载 M2 模块，直接调用它的三个函数（移动加权成本、
  代码归一化、歧义候选、统一 {ok,error} 信封都沿用 M2）。
- 默认读取 M6 收敛后的唯一数据集 finance_coach/m6/data；可用参数或环境变量
  FINANCE_DATA_DIR 覆盖（测试可指向 M0 夹具）。
- 工具内部兜底捕获异常并返回 JSON 错误，而不是抛断 LangGraph 的 ToolNode，
  让模型能看到错误并自纠（对应 M2 的“错误回填”）。

这些工具全部只读：没有任何下单、转账、改账能力。
"""
from __future__ import annotations

import importlib.util
import json
import os
from functools import lru_cache
from pathlib import Path

from langchain_core.tools import tool

AGENT_FLOW_ROOT = Path(__file__).resolve().parents[1]
PRACTICE_ROOT = AGENT_FLOW_ROOT.parent
M2_AGENT_PATH = PRACTICE_ROOT / "finance_coach" / "m2" / "agent.py"
M6_DATA_DIR = PRACTICE_ROOT / "finance_coach" / "m6" / "data"
M0_DATA_DIR = PRACTICE_ROOT / "finance_coach" / "m0" / "data"


@lru_cache(maxsize=1)
def load_m2():
    """按唯一模块名加载 M2 单文件，避免通用模块名 `agent` 冲突。"""
    if not M2_AGENT_PATH.exists():
        raise FileNotFoundError(f"找不到 M2 工具模块：{M2_AGENT_PATH}")
    spec = importlib.util.spec_from_file_location(
        "finance_m2_for_agent_flow", M2_AGENT_PATH
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def resolve_data_dir(data_dir: str | Path | None) -> str:
    if data_dir:
        return str(data_dir)
    env_dir = os.environ.get("FINANCE_DATA_DIR")
    if env_dir:
        return env_dir
    if M6_DATA_DIR.exists():
        return str(M6_DATA_DIR)
    return str(M0_DATA_DIR)


def _dump(result: object) -> str:
    return json.dumps(result, ensure_ascii=False, default=str)


def build_finance_tools(data_dir: str | Path | None = None):
    """构造绑定到指定数据目录的三个 LangChain 只读工具。"""
    m2 = load_m2()
    directory = resolve_data_dir(data_dir)

    def _safe(func_name: str, **kwargs) -> str:
        try:
            result = getattr(m2, func_name)(data_dir=directory, **kwargs)
            return _dump(result)
        except Exception as exc:  # 兜底：错误也作为工具结果回填给模型
            return _dump({
                "ok": False,
                "error": {
                    "type": "TOOL_EXCEPTION",
                    "message": f"{type(exc).__name__}: {exc}",
                },
            })

    @tool
    def get_account_snapshot() -> str:
        """查询整个账户的现金、持仓市值、累计已实现盈亏、浮动盈亏、总资产和仓位权重。无参数。"""
        return _safe("get_account_snapshot")

    @tool
    def get_position_detail(code: str) -> str:
        """按基金代码或名称查询单只持仓详情：数量、成本价、最新价、市值、浮动盈亏、状态。

        参数 code：代码或名称，例如 "513050"、"513050.SH"、"中概互联"。
        若返回 UNKNOWN_CODE/AMBIGUOUS_CODE，请按 available_codes/candidates 修正后最多重试一次。
        """
        return _safe("get_position_detail", code=code)

    @tool
    def get_realized_pnl(code: str | None = None) -> str:
        """查询累计已实现盈亏（已卖出落袋部分）及明细；可选按代码过滤。

        参数 code：可选，代码或名称；不传则返回全部已实现盈亏。
        """
        return _safe("get_realized_pnl", code=code)

    return [get_account_snapshot, get_position_detail, get_realized_pnl]
