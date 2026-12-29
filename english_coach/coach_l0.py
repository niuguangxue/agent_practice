"""
英语陪练 Agent · L0 最小闭环
一个工具 lookup_word + 手写 tool loop。
"""
import os
import json

from openai import OpenAI

# ---- 1. 模型连接
API_KEY = os.environ.get("DOUBAO_API_KEY1")
BASE_URL = "https://ark.cn-beijing.volces.com/api/v3"
MODEL = "doubao-seed-2-1-lite-260915"

client = OpenAI(api_key=API_KEY, base_url=BASE_URL)

# ---- 2. 工具的真实数据（L0 先写死，不接外部 API）----
WORDS = {
    "since": {
        "word": "since",
        "pos": "介词 / 连词",
        "meaning": "后接一个【时间点】，表示“从某个起点开始”，例如 2020 年、上周、我小时候。",
        "examples": [
            "I have lived in Beijing since 2020.",
            "She has been learning English since last September.",
        ],
        "tip": "since + 时间点；接从句时从句常用一般过去时。",
    },
    "for": {
        "word": "for",
        "pos": "介词",
        "meaning": "后接一个【时间段】，表示动作持续了多久，例如 three years、two hours。",
        "examples": [
            "I have lived in Beijing for five years.",
            "He studied English for two hours yesterday.",
        ],
        "tip": "for + 时间段。",
    },
}


def lookup_word(word: str) -> dict:
    """查词函数：模型不能直接调用它，必须由我们的循环代为执行。"""
    key = (word or "").strip().lower()
    if key in WORDS:
        return WORDS[key]
    return {
        "word": word,
        "found": False,
        "message": "本地词库暂未收录该词，请直接用你自己的知识简要解释。",
    }


# ---- 3. 给模型看的工具说明书 ----
TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "lookup_word",
            "description": (
                "查询英语单词或易混词（如 since / for）的词性、中文释义、"
                "用法提示和例句。当用户询问某个词的含义、用法或近义词区别时调用。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "word": {
                        "type": "string",
                        "description": "要查询的英文单词，例如 since",
                    }
                },
                "required": ["word"],
            },
        },
    }
]


def dispatch(name: str, arguments: str) -> dict:
    """按模型给的名字分发到真正的 Python 函数。"""
    try:
        kwargs = json.loads(arguments or "{}")
    except json.JSONDecodeError:
        return {"error": f"工具参数不是合法 JSON：{arguments}"}

    if name == "lookup_word":
        return lookup_word(**kwargs)
    return {"error": f"未知工具：{name}"}


# ---- 4. 手写 Agent 循环 ----
SYSTEM_PROMPT = (
    "你是一个简洁的英语陪练，用中文讲解。"
    "涉及具体单词的释义、用法或例句时，优先调用 lookup_word 获取资料，"
    "再结合返回内容回答；工具未收录时直接用你自己的知识回答，不要编造例句来源。"
)

MAX_STEPS = 6


def run_once(user_text: str) -> str:
    messages = [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": user_text},
    ]

    for step in range(MAX_STEPS):
        resp = client.chat.completions.create(
            model=MODEL,
            messages=messages,
            tools=TOOLS,
            temperature=0,
        )
        msg = resp.choices[0].message

        # 只回传协议需要的字段，避免把模型额外字段原样塞回接口
        assistant_msg = {"role": "assistant", "content": msg.content or ""}
        if msg.tool_calls:
            assistant_msg["tool_calls"] = [
                {
                    "id": c.id,
                    "type": "function",
                    "function": {
                        "name": c.function.name,
                        "arguments": c.function.arguments,
                    },
                }
                for c in msg.tool_calls
            ]
        messages.append(assistant_msg)

        # 没有工具调用 -> 这就是最终答案
        if not msg.tool_calls:
            return msg.content or "（模型没有返回内容）"

        # 有工具调用 -> 逐个执行，以 role=tool 回填，id 必须对上
        for call in msg.tool_calls:
            print(f"  [第{step + 1}轮] 模型选择工具："
                  f"{call.function.name}({call.function.arguments})")

            result = dispatch(call.function.name, call.function.arguments)

            messages.append(
                {
                    "role": "tool",
                    "tool_call_id": call.id,
                    "content": json.dumps(result, ensure_ascii=False),
                }
            )

    return f"（已达到最大轮次 {MAX_STEPS}，强制停止，防止无限循环）"


if __name__ == "__main__":
    question = "since 和 for 怎么区分？各给我一个例句。"
    print("你：", question)
    print("-" * 60)
    answer = run_once(question)
    print("-" * 60)
    print("Agent：", answer)
