"""
英语陪练 Agent · L1：两个工具，出现选择
lookup_word（读资料） + check_grammar（结构化语法判定）
主循环与 L0 一致，变化只在：新增函数、TOOLS、dispatch 分支、system prompt。
"""
import os
import json
import re

from openai import OpenAI

# ---- 1. 模型连接 ----
API_KEY = os.environ.get("DOUBAO_API_KEY2")
BASE_URL = "https://ark.cn-beijing.volces.com/api/v3"
MODEL = "doubao-seed-2-1-lite-260915"
client = OpenAI(api_key=API_KEY, base_url=BASE_URL)

# ---- 2. 工具数据与函数 ----
WORDS = {
    "since": {
        "word": "since",
        "pos": "介词 / 连词",
        "meaning": "后接【时间点】，表示从某个起点开始。",
        "examples": ["I have lived in Beijing since 2020."],
        "tip": "since + 时间点。",
    },
    "for": {
        "word": "for",
        "pos": "介词",
        "meaning": "后接【时间段】，表示动作持续多久。",
        "examples": ["I have lived in Beijing for five years."],
        "tip": "for + 时间段。",
    },
}


def lookup_word(word: str) -> dict:
    key = (word or "").strip().lower()
    if key in WORDS:
        return WORDS[key]
    return {
        "word": word,
        "found": False,
        "message": "本地词库未收录，请用你自己的知识解释。",
    }


def _parse_json_lenient(text: str) -> dict:
    """模型可能包 ```json 或加几句废话，截取第一个 { 到最后一个 }。"""
    text = text.strip()
    text = re.sub(r"^```(?:json)?|```$", "", text, flags=re.MULTILINE).strip()
    start, end = text.find("{"), text.rfind("}")
    if start != -1 and end != -1 and end > start:
        text = text[start:end + 1]
    return json.loads(text)


def check_grammar(sentence: str) -> dict:
    """
    语法批改：工具内部再调一次模型，强制返回固定 JSON。
    注意这次调用不传 tools，避免模型递归调用工具。
    """
    prompt = f"""你是英语语法老师。判断下面这句话是否有语法或用词错误。
只输出一个 JSON 对象，不要输出 JSON 以外的内容，格式：
{{
  "has_error": true 或 false,
  "corrections": [
    {{"original": "句中出错的片段", "correction": "修改后的片段", "reason": "中文原因"}}
  ],
  "summary": "一句话中文总结"
}}
如果没有错误，corrections 返回空数组。

句子：{sentence}"""

    resp = client.chat.completions.create(
        model=MODEL,
        messages=[{"role": "user", "content": prompt}],
        temperature=0,
    )
    raw = resp.choices[0].message.content or ""
    try:
        data = _parse_json_lenient(raw)
    except (json.JSONDecodeError, ValueError):
        # 解析失败也不让循环崩：把原始文本回填，主模型仍可回答
        return {"sentence": sentence, "parse_error": True, "raw": raw}

    data["sentence"] = sentence
    return data


# ---- 3. 工具说明书 ----
TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "lookup_word",
            "description": (
                "查询英语单词或近义词（如 since / for）的释义、用法和例句。"
                "仅用于“某个词是什么意思 / 怎么辨析”。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "word": {"type": "string", "description": "要查询的单词，例如 since"}
                },
                "required": ["word"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "check_grammar",
            "description": (
                "判断一整个英文句子是否有语法、时态或用词错误，并给出逐处修改和原因。"
                "用于“帮我改句子 / 这句话对不对 / 造句批改”，输入是完整句子而不是单个词。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "sentence": {"type": "string", "description": "要批改的完整英文句子"}
                },
                "required": ["sentence"],
            },
        },
    },
]


def dispatch(name: str, arguments: str) -> dict:
    try:
        kwargs = json.loads(arguments or "{}")
    except json.JSONDecodeError:
        return {"error": f"参数不是合法 JSON：{arguments}"}

    if name == "lookup_word":
        return lookup_word(**kwargs)
    if name == "check_grammar":
        return check_grammar(**kwargs)
    return {"error": f"未知工具：{name}"}


# ---- 4. 手写 Agent 循环 ----
SYSTEM_PROMPT = (
    "你是简洁的英语陪练，用中文讲解。"
    "查单词释义、近义词辨析时调用 lookup_word；"
    "判断句子对错、批改或润色句子时必须调用 check_grammar，不要自己直接下批改结论。"
    "拿到工具结果后再组织成易懂的回答。"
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

        if not msg.tool_calls:
            return msg.content or "（模型没有返回内容）"

        for call in msg.tool_calls:
            print(f"  [第{step + 1}轮] {call.function.name}({call.function.arguments})")
            result = dispatch(call.function.name, call.function.arguments)
            messages.append(
                {
                    "role": "tool",
                    "tool_call_id": call.id,
                    "content": json.dumps(result, ensure_ascii=False),
                }
            )

    return f"（达到最大轮次 {MAX_STEPS}，停止）"


if __name__ == "__main__":
    for q in [
        "I have been learning English since three years. 这句话对吗？",
        "since 和 for 怎么区分？",
    ]:
        print("你：", q)
        print("-" * 60)
        print(run_once(q))
        print("=" * 70)
