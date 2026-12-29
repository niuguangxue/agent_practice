"""
英语陪练 Agent · L3：跨会话记忆
- mistakes 表按 pattern 归并语法错点，error_count 累加
- check_grammar 批改后由代码自动落库（确定性副作用，不靠模型再调工具）
- get_mistakes 作为只读工具，让“今天练什么”基于历史错点
Agent 主循环与 L0/L1/L2 一致。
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
    init_db()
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


def _normalize_pattern(pattern: str) -> str:
    """把模型给的错点标签归一：小写、空白/标点转下划线，保留中英文与数字。"""
    p = (pattern or "").strip().lower()
    p = re.sub(r"[^a-z0-9一-鿿]+", "_", p).strip("_")
    return p or "uncategorized"


def check_grammar(sentence: str) -> dict:
    prompt = f"""你是英语语法老师。判断下面这句话是否有语法或用词错误。
只输出一个 JSON 对象，不要输出 JSON 以外的内容，格式：
{{
  "has_error": true 或 false,
  "corrections": [
    {{
      "original": "句中出错的片段",
      "correction": "修改后的片段",
      "reason": "中文原因",
      "pattern": "稳定的英文蛇形短标签，同一类错误必须用同一个，例如 since_with_duration"
    }}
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


# ---- 4. SQLite：生词本、查词流水、错题本 ----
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
        conn.execute("""
        CREATE TABLE IF NOT EXISTS mistakes (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            pattern     TEXT UNIQUE NOT NULL,
            sentence    TEXT,
            correction  TEXT,
            reason      TEXT,
            error_count INTEGER NOT NULL DEFAULT 1,
            first_seen  TEXT NOT NULL,
            last_seen   TEXT NOT NULL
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


def record_mistake(pattern: str, sentence: str, correction: str, reason: str) -> dict:
    """按 pattern 归并记录一次错题；同类错误 error_count +1，并更新为最近样例。"""
    pattern = _normalize_pattern(pattern)
    now = datetime.now().isoformat(timespec="seconds")
    init_db()
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute("""
            INSERT INTO mistakes(pattern, sentence, correction, reason, first_seen, last_seen)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(pattern) DO UPDATE SET
                error_count = mistakes.error_count + 1,
                sentence = excluded.sentence,
                correction = excluded.correction,
                reason = excluded.reason,
                last_seen = excluded.last_seen
        """, (pattern, sentence, correction, reason, now, now))

        count = conn.execute(
            "SELECT error_count FROM mistakes WHERE pattern=?", (pattern,)
        ).fetchone()[0]

    return {"ok": True, "pattern": pattern, "error_count": count}


def get_mistakes(limit: int = 5) -> dict:
    """读取高频错点，供 Agent 决定复习/出题内容。"""
    try:
        limit = max(1, min(int(limit), 20))
    except (TypeError, ValueError):
        limit = 5

    init_db()
    with sqlite3.connect(DB_PATH) as conn:
        rows = conn.execute("""
            SELECT pattern, reason, correction, error_count, last_seen
            FROM mistakes
            ORDER BY error_count DESC, last_seen DESC
            LIMIT ?
        """, (limit,)).fetchall()

    return {
        "count": len(rows),
        "mistakes": [
            {
                "pattern": p,
                "reason": r,
                "latest_correction": c,
                "error_count": n,
                "last_seen": t,
            }
            for p, r, c, n, t in rows
        ],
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
    {
        "type": "function",
        "function": {
            "name": "get_mistakes",
            "description": (
                "读取历史语法错点，按出现次数从高到低返回。"
                "当用户问“今天练什么 / 复习什么 / 出几道题”，或需要了解常犯错误时调用。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "limit": {"type": "integer", "description": "返回的错点条数，默认 5"}
                },
                "required": [],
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
        data = check_grammar(**kwargs)

        # 批改发现错误后由代码自动归并落库；落库失败不影响批改结果返回
        if not data.get("parse_error") and data.get("has_error"):
            sentence = kwargs.get("sentence", "")
            for corr in data.get("corrections", []) or []:
                try:
                    record_mistake(
                        corr.get("pattern", ""),
                        sentence,
                        corr.get("correction", ""),
                        corr.get("reason", ""),
                    )
                except sqlite3.Error as exc:
                    print(f"  [错题落库失败] {exc}")
        return data

    if name == "add_word":
        return add_word(**kwargs)

    if name == "get_mistakes":
        return get_mistakes(**kwargs)

    return {"error": f"未知工具：{name}"}


# ---- 6. 手写 Agent 循环 ----
# 你是谁，能做什么，不能做什么，输出格式是什么
SYSTEM_PROMPT = (
    "你是简洁的英语陪练，用中文讲解。"
    "查单词释义、近义词辨析时调用 lookup_word；"
    "判断句子对错、批改或润色句子时必须调用 check_grammar，不要自己直接下批改结论；"
    "只有用户明确要求记录生词时才调用 add_word，不要在用户没要求时主动写入；"
    "用户问今天练什么、复习什么或要出题时，必须先调用 get_mistakes，"
    "围绕返回的高频错点出题；如果没有历史错题，就如实说明并出基础题。"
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
    # 顺序演示：先批改（自动写错题），再问复习（读错题）。
    # 也可不经过模型，直接调用 record_mistake / get_mistakes 验证数据库。
    for q in [
        "I have been learning English since three years. 这句话对吗？",
        "今天我该练什么？",
    ]:
        print("你：", q)
        print("-" * 60)
        print(run_once(q))
        print("=" * 70)
