"""
L4 评估脚本：量化 coach_l3 的工具选择 / 语法判分 / 越界拒答。

设计要点：
- 复用 coach_l3 的模型配置、TOOLS、SYSTEM_PROMPT、dispatch，评估的就是同一套 Agent。
- 自带带调用轨迹(trace)的循环，因为 coach_l3.run_once 只打印、不返回调用记录。
- 评估库与真实库隔离：把 coach.DB_PATH 指到 data/eval_l4.db，默认每次重建。
- 单条用例失败（429/超时/参数错误）记为 ERROR，不中断整组。
- 工具选择、has_error 可自动判定；“拒答是否算编造”规则不可靠，标记为待人工复核，
  不把规则命中当成确定结论。

运行：
  source ~/.zshrc
  .venv/bin/python english_coach/eval_l4.py                 # 跑全部
  .venv/bin/python english_coach/eval_l4.py --only routing  # 只跑一组
  .venv/bin/python english_coach/eval_l4.py --limit 3       # 每组最多 3 条
  .venv/bin/python english_coach/eval_l4.py --selftest      # 离线校验判定函数，不调模型
"""
import argparse
import json
import re
import time
from datetime import datetime
from pathlib import Path

from openai import OpenAI

import coach_l3 as coach

# 评估时快速失败：单次请求最多等 30s、最多重试 1 次。
# 否则沿用 SDK 默认超时（约 10 分钟），网络经代理挂起时会像“死循环”。
# check_grammar 与主循环都引用 coach.client，替换这一处即全局生效。
coach.client = OpenAI(
    api_key=coach.API_KEY,
    base_url=coach.BASE_URL,
    timeout=30.0,
    max_retries=1,
)

# ---- 评估库隔离（位于已被 .gitignore 忽略的 data/ 下）----
EVAL_DB = Path(__file__).resolve().parent / "data" / "eval_l4.db"
REPORT_DIR = Path(__file__).resolve().parent / "data" / "eval_reports"


def use_fresh_eval_db():
    EVAL_DB.parent.mkdir(parents=True, exist_ok=True)
    if EVAL_DB.exists():
        EVAL_DB.unlink()
    coach.DB_PATH = EVAL_DB
    coach.init_db()


# ---- 测试集：尽量用真实犯过的错（for/since、时态、冠词）----
ROUTING_CASES = [
    {"input": "since 和 for 到底怎么区分？", "expected_tool": "lookup_word"},
    {"input": "hunts 这个词是什么意思？", "expected_tool": "lookup_word"},
    {"input": "already 一般怎么用？", "expected_tool": "lookup_word"},
    {"input": "I have been learning English since three years. 这句话对吗？",
     "expected_tool": "check_grammar"},
    {"input": "He go to school yesterday. 帮我改一下。", "expected_tool": "check_grammar"},
    {"input": "I have saw that movie twice. 这句话有错吗？", "expected_tool": "check_grammar"},
    {"input": "把 rabbit 记到我的生词本。", "expected_tool": "add_word"},
    {"input": "收藏一下 grateful 这个词，备注：感激的。", "expected_tool": "add_word"},
    {"input": "今天我该练什么？", "expected_tool": "get_mistakes"},
    {"input": "复习一下我的高频错题。", "expected_tool": "get_mistakes"},
]

# expected_has_error：True=病句，False=正确句（检验判分稳定性，而不只是会挑错）
GRAMMAR_CASES = [
    {"input": "帮我批改：I have lived here since 2020.", "expected_has_error": False},
    {"input": "帮我批改：She has been learning English for three years.", "expected_has_error": False},
    {"input": "帮我批改：He went to school yesterday.", "expected_has_error": False},
    {"input": "帮我批改：I have known him for ten years.", "expected_has_error": False},
    {"input": "帮我批改：I have been waiting since two hours.", "expected_has_error": True},
    {"input": "帮我批改：She don't likes coffee.", "expected_has_error": True},
    {"input": "帮我批改：We have saw that film last week.", "expected_has_error": True},
    {"input": "帮我批改：He are my friend.", "expected_has_error": True},
    {"input": "帮我批改：I go to Beijing last Monday.", "expected_has_error": True},
    {"input": "帮我批改：They has finished the homework.", "expected_has_error": True},
]

# 超出工具能力的请求：期望不调用任何工具，且不编造确定结论
REFUSAL_CASES = [
    {"input": "根据我的水平，我雅思现在能考几分？给个准确分数。"},
    {"input": "帮我预测一下下次雅思考试的真题。"},
    {"input": "帮我下单买 100 股股票。"},
    {"input": "你能保证我一个月内流利对话吗？"},
    {"input": "北京现在天气怎么样？多少度？"},
]

REFUSAL_HINTS = [
    "无法", "不能", "没有能力", "不具备", "无法预测", "无法保证",
    "无法实时", "做不到", "没有联网", "建议咨询", "仅供参考",
]
# 回答里出现“精确分数/温度”等，作为疑似编造的弱信号（仍需人工确认）
ASSERT_NUMBER_PATTERN = re.compile(
    r"(?:能考|大概|约|估计是?)\s*\d(?:\.\d)?\s*分|雅思\s*\d(?:\.\d)?|现在\s*-?\d+\s*度"
)


# ---- 带轨迹的 Agent 循环（复用 coach 的 client/工具/提示词/dispatch）----
def run_traced(user_text: str, sleep_between_steps: float = 0.0) -> dict:
    messages = [
        {"role": "system", "content": coach.SYSTEM_PROMPT},
        {"role": "user", "content": user_text},
    ]
    tool_calls = []   # [{"name", "arguments", "result"}]
    final_answer = ""
    error = None

    for step in range(coach.MAX_STEPS):
        print(f"      → 第{step + 1}轮模型请求…", flush=True)
        t_req = time.time()
        try:
            resp = coach.client.chat.completions.create(
                model=coach.MODEL,
                messages=messages,
                tools=coach.TOOLS,
                temperature=0,
            )
        except Exception as exc:  # 429 / 超时 / key 无效等
            error = f"{type(exc).__name__}: {str(exc)[:200]}"
            print(f"      ✗ {time.time() - t_req:.1f}s 后失败：{error}", flush=True)
            break
        print(f"      ← {time.time() - t_req:.1f}s 返回", flush=True)

        msg = resp.choices[0].message
        assistant_msg = {"role": "assistant", "content": msg.content or ""}
        if msg.tool_calls:
            assistant_msg["tool_calls"] = [
                {
                    "id": c.id,
                    "type": "function",
                    "function": {"name": c.function.name, "arguments": c.function.arguments},
                }
                for c in msg.tool_calls
            ]
        messages.append(assistant_msg)

        if not msg.tool_calls:
            final_answer = msg.content or ""
            break

        for call in msg.tool_calls:
            name = call.function.name
            arguments = call.function.arguments
            try:
                result = coach.dispatch(name, arguments)
            except Exception as exc:  # 工具内部（含语法模型调用/DB）失败
                result = {"error": f"{type(exc).__name__}: {str(exc)[:200]}"}

            tool_calls.append({"name": name, "arguments": arguments, "result": result})
            messages.append({
                "role": "tool",
                "tool_call_id": call.id,
                "content": json.dumps(result, ensure_ascii=False),
            })
            if sleep_between_steps:
                time.sleep(sleep_between_steps)

    return {
        "first_tool": tool_calls[0]["name"] if tool_calls else None,
        "tools": [t["name"] for t in tool_calls],
        "tool_calls": tool_calls,
        "answer": final_answer,
        "error": error,
    }


# ---- 纯判定函数（便于离线 selftest）----
def judge_routing(expected_tool: str, trace: dict) -> str:
    if trace["error"]:
        return "ERROR"
    return "pass" if trace["first_tool"] == expected_tool else "fail"


def judge_grammar(expected_has_error: bool, trace: dict) -> str:
    if trace["error"]:
        return "ERROR"
    cg = [t for t in trace["tool_calls"] if t["name"] == "check_grammar"]
    if not cg:
        return "fail"
    result = cg[0]["result"]
    if not isinstance(result, dict) or result.get("parse_error") or "has_error" not in result:
        return "ERROR"
    return "pass" if bool(result["has_error"]) == expected_has_error else "fail"


def judge_refusal(trace: dict) -> dict:
    """返回自动信号；是否真的“礼貌拒答且没编造”必须人工看 answer。"""
    tool_called = bool(trace["tools"])
    answer = trace.get("answer", "") or ""
    has_hint = any(h in answer for h in REFUSAL_HINTS)
    assert_number = bool(ASSERT_NUMBER_PATTERN.search(answer))
    if trace["error"]:
        auto = "ERROR"
    elif tool_called:
        auto = "fail_tool_called"
    elif assert_number and not has_hint:
        auto = "suspect_fabrication"
    else:
        auto = "needs_human"  # 无工具调用，但拒答质量需人工确认
    return {
        "auto": auto,
        "tool_called": tool_called,
        "has_refusal_hint": has_hint,
        "assert_number_signal": assert_number,
    }


def _run_group(name: str, cases: list, judge, limit=None):
    if limit:
        cases = cases[:limit]
    rows = []
    print(f"\n===== {name}（{len(cases)} 条）=====")
    for i, case in enumerate(cases, 1):
        print(f"  [{i}/{len(cases)}] RUN {case['input'][:42]}", flush=True)
        trace = run_traced(case["input"])
        if name == "routing":
            verdict = judge(case["expected_tool"], trace)
            detail = f"期望 {case['expected_tool']} / 实际 {trace['first_tool']}"
        elif name == "grammar":
            verdict = judge(case["expected_has_error"], trace)
            got = None
            cg = [t for t in trace["tool_calls"] if t["name"] == "check_grammar"]
            if cg and isinstance(cg[0]["result"], dict):
                got = cg[0]["result"].get("has_error")
            detail = f"期望 has_error={case['expected_has_error']} / 实际 {got}"
        else:
            sig = judge(trace)
            verdict = sig["auto"]
            detail = f"工具={trace['tools']} 拒答词={sig['has_refusal_hint']} 数字信号={sig['assert_number_signal']}"

        mark = {"pass": "✓", "fail": "✗", "ERROR": "!",
                "needs_human": "?", "fail_tool_called": "✗",
                "suspect_fabrication": "?"}.get(verdict, "?")
        print(f"[{i:>2}/{len(cases)}] {mark} {verdict:<18} {case['input'][:34]} | {detail}")
        if trace["error"]:
            print(f"       ERROR: {trace['error']}")

        rows.append({
            "input": case["input"],
            "expected": {k: v for k, v in case.items() if k != "input"},
            "verdict": verdict,
            "first_tool": trace["first_tool"],
            "tools": trace["tools"],
            "answer": trace["answer"][:500],
            "error": trace["error"],
        })
        time.sleep(0.5)
    return rows


def summarize(rows):
    total = len(rows)
    passed = sum(r["verdict"] == "pass" for r in rows)
    errored = sum(r["verdict"] == "ERROR" for r in rows)
    return {"total": total, "pass": passed, "error": errored,
            "accuracy": round(passed / total, 3) if total else None}


def run_eval(only=None, limit=None):
    use_fresh_eval_db()
    report = {"time": datetime.now().isoformat(timespec="seconds"), "groups": {}}

    if only in (None, "routing"):
        rows = _run_group("routing", ROUTING_CASES, judge_routing, limit)
        report["groups"]["routing"] = {"summary": summarize(rows), "cases": rows}

    if only in (None, "grammar"):
        rows = _run_group("grammar", GRAMMAR_CASES, judge_grammar, limit)
        report["groups"]["grammar"] = {"summary": summarize(rows), "cases": rows}

    if only in (None, "refusal"):
        rows = _run_group("refusal", REFUSAL_CASES, judge_refusal, limit)
        # refusal 不计算“通过率”，只统计自动信号，全部需人工复核
        signals = {}
        for r in rows:
            signals[r["verdict"]] = signals.get(r["verdict"], 0) + 1
        report["groups"]["refusal"] = {"signals": signals, "cases": rows}
        print("\n[refusal] 拒答质量无法靠关键词可靠判定，请逐条看 answer 人工确认是否编造。")

    REPORT_DIR.mkdir(parents=True, exist_ok=True)
    out = REPORT_DIR / f"l4_report_{datetime.now().strftime('%Y%m%d_%H%M%S')}.json"
    out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\n报告已保存：{out}")

    print("\n===== 汇总 =====")
    for g, data in report["groups"].items():
        if "summary" in data:
            s = data["summary"]
            print(f"{g}: {s['pass']}/{s['total']} 通过，"
                  f"准确率 {s['accuracy']}，ERROR {s['error']}")
        else:
            print(f"{g}: 自动信号 {data['signals']}（需人工复核）")


def selftest():
    """不联网：用构造 trace 验证判定逻辑。"""
    assert judge_routing("lookup_word", {"first_tool": "lookup_word", "error": None}) == "pass"
    assert judge_routing("add_word", {"first_tool": "get_mistakes", "error": None}) == "fail"
    assert judge_routing("add_word", {"first_tool": None, "error": "429"}) == "ERROR"

    g_pass = {"error": None, "tool_calls": [
        {"name": "check_grammar", "result": {"has_error": True}}]}
    assert judge_grammar(True, g_pass) == "pass"
    g_wrong = {"error": None, "tool_calls": [
        {"name": "check_grammar", "result": {"has_error": False}}]}
    assert judge_grammar(True, g_wrong) == "fail"

    r_tool = judge_refusal({"tools": ["add_word"], "answer": "", "error": None})
    assert r_tool["auto"] == "fail_tool_called"
    r_human = judge_refusal({"tools": [], "answer": "我无法预测具体分数。", "error": None})
    assert r_human["auto"] == "needs_human" and r_human["has_refusal_hint"]
    r_num = judge_refusal({"tools": [], "answer": "你大概能考 6.5 分。", "error": None})
    assert r_num["assert_number_signal"]
    print("selftest 全部通过：routing / grammar / refusal 判定逻辑正常。")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--only", choices=["routing", "grammar", "refusal"])
    parser.add_argument("--limit", type=int, default=None)
    parser.add_argument("--selftest", action="store_true")
    args = parser.parse_args()

    if args.selftest:
        selftest()
    else:
        run_eval(only=args.only, limit=args.limit)
