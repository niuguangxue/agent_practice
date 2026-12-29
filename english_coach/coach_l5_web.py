"""
英语陪练 Agent · L5：可演示的 Web 界面 + 工具调用时间轴。

- 零第三方 Web 框架：标准库 http.server；页面在 static/index.html，本文件只管会话与 API。
- 复用 coach_l3 的 MODEL / TOOLS / SYSTEM_PROMPT / dispatch（真实读写 coach.db）。
- 服务端按 session 维护【短期对话历史】（支持“把它记下来”这类指代）；
  跨进程的长期记忆仍是 L2/L3 的 SQLite，两者分开。
- 每轮返回 events 时间轴：模型第几轮、调用了什么工具、参数摘要、结果、耗时。
- 本轮若模型请求失败，不把半成品消息写回历史，避免下一轮因 tool 消息不配对报 400。

运行：
  source ~/.zshrc
  .venv/bin/python english_coach/coach_l5_web.py
  浏览器打开 http://127.0.0.1:8765
  --port 8800 换端口；--no-browser 不自动开浏览器。
"""
import argparse
import json
import time
import uuid
from pathlib import Path
import webbrowser
from collections import OrderedDict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

import coach_l3 as coach

HOST = "127.0.0.1"
DEFAULT_PORT = 8765
MAX_USER_TURNS = 10          # 每个会话最多保留最近 10 个 user 轮
MAX_SESSIONS = 50           # 内存中最多保留多少个会话
RESULT_LIMIT = 3000         # 时间轴里单个工具结果最多展示字符（不影响回填给模型的完整结果）

# sid -> 完整 messages（含 system）。本地单用户演示，进程重启即清空短期历史。
SESSIONS: "OrderedDict[str, list]" = OrderedDict()


# ---------------- 历史管理 ----------------
def _trim_history(history: list, max_turns: int = MAX_USER_TURNS):
    """按 user 轮次边界截断，保证不会把 assistant(tool_calls) 和 tool 响应拆散。"""
    user_positions = [i for i, m in enumerate(history) if m.get("role") == "user"]
    if len(user_positions) <= max_turns:
        return
    keep_from = user_positions[-max_turns]
    # history[0] 是 system；删除 system 与保留起点之间的旧轮次。
    if history and history[0].get("role") == "system":
        del history[1:keep_from]
    else:
        del history[:keep_from]


def reset_session(sid: str):
    SESSIONS.pop(sid, None)


# ---------------- 展示用格式化（只用于前端，不影响发给模型的数据） ----------------
def _args_summary(args) -> str:
    if isinstance(args, dict):
        parts = []
        for k, v in args.items():
            text = str(v).replace("\n", " ").strip()
            if len(text) > 46:
                text = text[:46] + "…"
            parts.append(f"{k}={text}")
        return ", ".join(parts)
    return str(args)[:120]


def _result_display(result) -> str:
    try:
        text = json.dumps(result, ensure_ascii=False, indent=2)
    except (TypeError, ValueError):
        text = str(result)
    if len(text) > RESULT_LIMIT:
        text = text[:RESULT_LIMIT] + f"\n…[结果过长，已截断展示，完整长度 {len(text)} 字符]"
    return text


# ---------------- 带 trace 的一轮 Agent ----------------
def run_turn(sid: str, user_text: str) -> dict:
    history = SESSIONS.setdefault(
        sid, [{"role": "system", "content": coach.SYSTEM_PROMPT}]
    )
    SESSIONS.move_to_end(sid)

    # 用副本跑本轮；只有完整拿到最终回答，才把新增消息提交进历史。
    messages = list(history)
    messages.append({"role": "user", "content": user_text})

    events = []
    final_answer = ""
    error = None
    t_total = time.time()

    for step in range(coach.MAX_STEPS):
        t_req = time.time()
        try:
            resp = coach.client.chat.completions.create(
                model=coach.MODEL,
                messages=messages,
                tools=coach.TOOLS,
                temperature=0,
            )
        except Exception as exc:  # 429 / 超时 / key / 网络
            error = f"{type(exc).__name__}: {str(exc)[:300]}"
            events.append({
                "type": "model", "round": step + 1,
                "duration_ms": int((time.time() - t_req) * 1000),
                "tool_count": 0, "failed": True,
            })
            break

        duration_ms = int((time.time() - t_req) * 1000)
        msg = resp.choices[0].message

        assistant_msg = {"role": "assistant", "content": msg.content or ""}
        raw_tool_calls = msg.tool_calls or []
        if raw_tool_calls:
            assistant_msg["tool_calls"] = [
                {
                    "id": c.id,
                    "type": "function",
                    "function": {
                        "name": c.function.name,
                        "arguments": c.function.arguments,
                    },
                }
                for c in raw_tool_calls
            ]
        messages.append(assistant_msg)
        events.append({
            "type": "model", "round": step + 1,
            "duration_ms": duration_ms,
            "tool_count": len(raw_tool_calls), "failed": False,
        })

        if not raw_tool_calls:
            final_answer = msg.content or ""
            break

        for call in raw_tool_calls:
            name = call.function.name
            raw_args = call.function.arguments or "{}"
            try:
                parsed_args = json.loads(raw_args)
            except (json.JSONDecodeError, TypeError):
                parsed_args = {"_raw": raw_args}

            t_tool = time.time()
            try:
                # dispatch 接收 JSON 字符串，与终端版 coach_l3 完全一致。
                result = coach.dispatch(name, raw_args)
                is_error = isinstance(result, dict) and "error" in result
            except Exception as exc:  # 工具内部异常也转成结果，不让整轮崩
                result = {"error": f"{type(exc).__name__}: {str(exc)[:300]}"}
                is_error = True
            tool_ms = int((time.time() - t_tool) * 1000)

            events.append({
                "type": "tool",
                "name": name,
                "arguments": _args_summary(parsed_args),
                "result": _result_display(result),
                "duration_ms": tool_ms,
                "is_error": is_error,
            })

            # 回填给模型的必须是完整结果（不是截断后的展示文本）。
            messages.append({
                "role": "tool",
                "tool_call_id": call.id,
                "content": json.dumps(result, ensure_ascii=False),
            })

    # 只有无错误地走完，才提交本轮消息，保持历史里 tool_call/tool 配对完整。
    if error is None:
        history.extend(messages[len(history):])
        _trim_history(history)

    # 会话数上限：淘汰最旧的（system-only 空会话也会被自然淘汰）。
    while len(SESSIONS) > MAX_SESSIONS:
        SESSIONS.popitem(last=False)

    return {
        "reply": final_answer,
        "events": events,
        "error": error,
        "total_ms": int((time.time() - t_total) * 1000),
    }


# ---------------- 静态页面 ----------------
STATIC_DIR = Path(__file__).resolve().parent / "static"
INDEX_FILE = STATIC_DIR / "index.html"


def load_index_html() -> str:
    """每次请求读取页面；改完 static/index.html 刷新浏览器即可生效，无需重启服务。"""
    try:
        return INDEX_FILE.read_text(encoding="utf-8")
    except FileNotFoundError:
        return "<h1>缺少 english_coach/static/index.html</h1>"


# ---------------- HTTP 服务 ----------------
class Handler(BaseHTTPRequestHandler):
    def _send_json(self, code: int, payload):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if urlparse(self.path).path == "/":
            body = load_index_html().encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        else:
            self._send_json(404, {"error": "not found"})

    def do_POST(self):
        path = urlparse(self.path).path
        try:
            length = int(self.headers.get("Content-Length", 0) or 0)
            raw = self.rfile.read(length) if length > 0 else b"{}"
            data = json.loads(raw.decode("utf-8") or "{}")
        except (json.JSONDecodeError, UnicodeDecodeError):
            self._send_json(400, {"error": "请求体不是合法 JSON"})
            return

        if path == "/api/chat":
            message = (data.get("message") or "").strip()
            if not message:
                self._send_json(400, {"error": "message 不能为空"})
                return
            sid = (data.get("session_id") or "").strip() or uuid.uuid4().hex
            try:
                out = run_turn(sid, message)
            except Exception as exc:  # 兜底：不让连接无响应
                out = {"reply": "", "events": [],
                       "error": f"服务器异常: {type(exc).__name__}: {exc}",
                       "total_ms": 0}
            out["session_id"] = sid
            self._send_json(200, out)

        elif path == "/api/reset":
            sid = (data.get("session_id") or "").strip()
            if sid:
                reset_session(sid)
            self._send_json(200, {"ok": True})
        else:
            self._send_json(404, {"error": "not found"})

    def log_message(self, fmt, *args):
        # 静默常规访问日志；需要调试时可注释掉本方法。
        return


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    parser.add_argument("--no-browser", action="store_true")
    args = parser.parse_args()

    if not getattr(coach, "API_KEY", None):
        print("⚠ 未读到 DOUBAO_API_KEY2，请先 source ~/.zshrc 再启动（页面仍可打开，但请求会报错）。")

    url = f"http://{HOST}:{args.port}"
    try:
        server = ThreadingHTTPServer((HOST, args.port), Handler)
    except OSError as exc:
        print(f"端口 {args.port} 启动失败：{exc}")
        print(f"可换端口重试：.venv/bin/python english_coach/coach_l5_web.py --port 8800")
        return

    print(f"英语陪练 L5 已启动：{url}")
    print("Ctrl+C 停止服务。")
    if not args.no_browser:
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止。")


if __name__ == "__main__":
    main()
