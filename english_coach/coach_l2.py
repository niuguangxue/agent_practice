"""
英语陪练 Agent · L2：第一个写工具 add_word
SQLite 持久化 + 幂等 upsert；Agent 主循环与 L0/L1 保持一致。
"""
import os
import json
import re
import sqlite3
from datetime import datetime
from pathlib import Path

from openai import OpenAI

# ---- 1. 模型连接 ----
API_KEY = os.environ.get("DOUBAO_API_KEY2")
BASE_URL = "https://ark.cn-beijing.volces.com/api/v3"
MODEL = "doubao-seed-2-1-lite-260915"
client = OpenAI(api_key=API_KEY, base_url=BASE_URL)

# ---- 2. 查词工具 ----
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

def log_query(word: str, found: bool):
    """记录一次查词流水；不去重，查一次写一条。"""
    word = (word or "").strip().lower()
    if not word:
        return
    now = datetime.now().isoformat(timespec="seconds")
    init_db()  # 保证只查词、没加过生词时表也存在
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            "INSERT INTO query_log(word, found, queried_at) VALUES (?, ?, ?)",
            (word, 1 if found else 0, now),
        )

def lookup_word(word: str) -> dict:
    key = (word or "").strip().lower()
    if key in WORDS:
        result = WORDS[key]
        found = True
    else:
        result = {
            "word": word,
            "found": False,
            "message": "本地词库未收录，请用你自己的知识解释。",
        }
        found = False

    log_query(key or word, found)
    return result



# ---- 3. 语法批改工具（内部再调一次模型，输出固定 JSON）----
def _parse_json_lenient(text: str) -> dict:
    """模型可能包 ```json 或加几句废话，截取第一个 { 到最后一个 }。"""
    text = text.strip()
    text = re.sub(r"^```(?:json)?|```$", "", text, flags=re.MULTILINE).strip()
    start, end = text.find("{"), text.rfind("}")
    if start != -1 and end != -1 and end > start:
        text = text[start:end + 1]
    return json.loads(text)


def check_grammar(sentence: str) -> dict:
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


# ---- 4. 生词本：SQLite 持久化 + 幂等写入 ----
DB_PATH = Path(__file__).resolve().parent / "data" / "coach.db"


def init_db():
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute("""
        CREATE TABLE IF NOT EXISTS words (
            word       TEXT PRIMARY KEY,
            note       TEXT DEFAULT '',
            add_count  INTEGER NOT NULL DEFAULT 1,
            first_seen TEXT NOT NULL,
            last_seen  TEXT NOT NULL
        )""")
        conn.execute("""
        CREATE TABLE IF NOT EXISTS query_log (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            word       TEXT NOT NULL,
            found      INTEGER NOT NULL,
            queried_at TEXT NOT NULL
        )""")



def add_word(word: str, note: str = "") -> dict:
    """加入生词本；同一单词（忽略大小写/首尾空格）重复添加只累加次数。"""
    word = (word or "").strip().lower()
    if not word:
        return {"ok": False, "error": "word 不能为空"}

    now = datetime.now().isoformat(timespec="seconds")
    init_db()
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute("""
            INSERT INTO words(word, note, add_count, first_seen, last_seen)
            VALUES (?, ?, 1, ?, ?)
            ON CONFLICT(word) DO UPDATE SET
                add_count = words.add_count + 1,
                last_seen = excluded.last_seen,
                note = CASE
                    WHEN excluded.note <> '' THEN excluded.note
                    ELSE words.note
                END
        """, (word, note, now, now))

        row = conn.execute(
            "SELECT note, add_count FROM words WHERE word=?", (word,)
        ).fetchone()

    return {
        "ok": True,
        "word": word,
        "note": row[0],
        "add_count": row[1],
        "status": "new" if row[1] == 1 else "already_exists",
    }

# ---- 5. 工具说明书 ----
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
    {
        "type": "function",
        "function": {
            "name": "add_word",
            "description": (
                "把用户明确要求记录的单词加入持久化生词本。"
                "仅当用户说“记一下 / 加入生词本 / 收藏这个词”时调用；"
                "同一单词重复添加不会产生重复行。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "word": {"type": "string", "description": "要记录的单词，例如 since"},
                    "note": {"type": "string", "description": "可选备注：释义、例句或错因"},
                },
                "required": ["word"],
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
    if name == "add_word":
        return add_word(**kwargs)
    return {"error": f"未知工具：{name}"}


# ---- 6. 手写 Agent 循环 ----
SYSTEM_PROMPT = (
    "你是简洁的英语陪练，用中文讲解。"
    "查单词释义、近义词辨析时调用 lookup_word；"
    "判断句子对错、批改或润色句子时必须调用 check_grammar，不要自己直接下批改结论；"
    "只有用户明确要求记录生词时才调用 add_word，不要在用户没要求时主动写入。"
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
    # 提示：add_word 的数据库逻辑可不经过模型单独测试，见 README / 对话说明。
    for q in [
        "I have been learning English since three years. 这句话对吗？",
        "since 和 for 怎么区分？",
        "hunts 加入我的单词本，备注：狩猎"
    ]:
        print("你：", q)
        print("-" * 60)
        print(run_once(q))
        print("=" * 70)
