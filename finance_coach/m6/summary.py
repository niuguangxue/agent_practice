"""复盘摘要生成：优先 LLM，失败由工作流降级为确定性模板。

LLM 只允许复述/归纳 snapshot 中的数字与缺口，不生成交易建议。
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

M3_DIR = Path(__file__).resolve().parent.parent / "m3"
sys.path.insert(0, str(M3_DIR))

BASE_URL = "https://ark.cn-beijing.volces.com/api/v3"
MODEL = "doubao-seed-2-1-lite-260915"

SYSTEM_PROMPT = """你是持仓复盘报告生成器。只能根据输入的账户快照 JSON 写简短中文复盘：
1. 数字必须来自 JSON，不得估算或编造；缺价字段为 null 时明确写“未取到最新价”。
2. 区分已实现盈亏和浮动盈亏；is_complete=false 时不要给出完整总资产和总盈亏结论。
3. 不输出买入、卖出、加仓、减仓、目标价、止盈止损等交易建议。
4. 用 5 条以内要点，客观陈述持仓、现金、盈亏、数据缺口和当日成交。
"""


def _fmt_price(value) -> str:
    """价格动态精度，去掉多余尾零；与 daily_workflow 展示保持一致。"""
    if value is None:
        return "未取到"
    return f"{float(value):.4f}".rstrip("0").rstrip(".")


def template_summary(payload: dict) -> str:
    """无 LLM 或 LLM 失败时的确定性摘要。"""
    lines: list[str] = []
    date = payload.get("report_date", "")
    lines.append(f"{date} 复盘摘要（模板生成，未使用模型）")

    if payload.get("is_complete"):
        lines.append(
            f"- 现金 {payload['cash']:.2f} 元，总资产 {payload['total_assets']:.2f} 元。"
        )
        realized = payload.get("realized_total")
        unrealized = payload.get("unrealized_total")
        if realized is not None:
            lines.append(f"- 累计已实现盈亏 {realized:.2f} 元。")
        if unrealized is not None:
            lines.append(f"- 浮动盈亏合计 {unrealized:.2f} 元。")
    else:
        lines.append(
            f"- 现金 {payload['cash']:.2f} 元；存在缺价标的 "
            f"{', '.join(payload.get('missing_prices', [])) or '未知'}，"
            "完整总资产、仓位和浮动盈亏暂不可计算。"
        )

    positions = payload.get("positions", [])
    if positions:
        for p in positions:
            if p.get("last_price") is None:
                lines.append(
                    f"- {p['code']} {p.get('name', '')} 持有 {p['quantity']:g} 份，"
                    "最新价未取到。"
                )
            else:
                lines.append(
                    f"- {p['code']} {p.get('name', '')} 持有 {p['quantity']:g} 份，"
                    f"最新价 {_fmt_price(p['last_price'])}，浮动盈亏 "
                    f"{(p.get('unrealized_pnl') or 0):.2f}。"
                )
    else:
        lines.append("- 当前无未平仓持仓。")

    day_trades = payload.get("day_trades", [])
    if day_trades:
        lines.append(f"- 当日成交 {len(day_trades)} 笔。")
    else:
        lines.append("- 当日无成交记录。")

    return "\n".join(lines)


def llm_summary(payload: dict, *, client=None, model: str = MODEL) -> str:
    """调用模型生成摘要；调用方负责捕获异常并降级。"""
    if client is None:
        from openai import OpenAI

        if not os.environ.get("DOUBAO_API_KEY2"):
            raise RuntimeError("缺少 DOUBAO_API_KEY2")

        client = OpenAI(
            api_key=os.environ["DOUBAO_API_KEY2"],
            base_url=BASE_URL,
            timeout=30.0,
            max_retries=1,
        )

    response = client.chat.completions.create(
        model=model,
        messages=[
            {"role": "system", "content": SYSTEM_PROMPT},
            {
                "role": "user",
                "content": "账户快照如下：\n"
                + json.dumps(payload, ensure_ascii=False),
            },
        ],
        temperature=0,
    )
    text = (response.choices[0].message.content or "").strip()
    if not text:
        raise RuntimeError("模型返回空摘要")
    return text
