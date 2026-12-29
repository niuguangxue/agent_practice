"""聊天模型工厂：沿用 finance_coach 的火山方舟 OpenAI 兼容配置。

Key 从环境变量 DOUBAO_API_KEY2 读取；非交互终端先 `source ~/.zshrc`。
F1 之前的图不调用模型，因此导入本模块不会要求 Key，只有真正构建模型时才检查。
"""
from __future__ import annotations

import os

BASE_URL = "https://ark.cn-beijing.volces.com/api/v3"
MODEL = "doubao-seed-2-1-lite-260915"


def build_chat_model(*, temperature: float = 0.0, timeout: float = 30.0,
                     max_retries: int = 1):
    from langchain_openai import ChatOpenAI

    api_key = os.environ.get("DOUBAO_API_KEY2")
    if not api_key:
        raise RuntimeError(
            "未读到 DOUBAO_API_KEY2，请先 `source ~/.zshrc` 后再运行。"
        )

    return ChatOpenAI(
        model=MODEL,
        api_key=api_key,
        base_url=BASE_URL,
        temperature=temperature,
        timeout=timeout,
        max_retries=max_retries,
    )
