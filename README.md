# english_coach

英语陪练 Agent 练习，按 L0 → L4 递进，手写 tool loop，不接 Agent 框架。

- L0：[`coach_l0.py`](english_coach/coach_l0.py) —— 单工具 `lookup_word` 跑通最小闭环。
- L1：[`coach_l1.py`](english_coach/coach_l1.py) —— 新增 `check_grammar`，练习双工具选择。
- L2：[`coach_l2.py`](english_coach/coach_l2.py) —— 新增写工具 `add_word`，SQLite 持久化、幂等与查词流水。
- L3：[`coach_l3.py`](english_coach/coach_l3.py) —— 新增错题归并 `mistakes` 与 `get_mistakes`，跨会话记忆。
- L4：[`eval_l4.py`](english_coach/eval_l4.py) —— 固定测试集评估：工具选择、语法判分、越界拒答信号。
- L5：[`coach_l5_web.py`](english_coach/coach_l5_web.py) —— 本地 Web 聊天界面 + 工具调用时间轴，支持多轮对话。

主流程：用户问题 → 模型选工具 → 本地执行 → 结果回填 → 模型作答。

## L0 知识点

- OpenAI 兼容 SDK 连豆包，密钥走环境变量，`temperature=0`。
- 四种消息角色：`system` / `user` / `assistant` / `tool`。
- 工具由 `name`、`description`、`parameters`（JSON Schema）描述；模型只决定调用，不真正执行。
- 有 `tool_calls` 就执行并以 `role="tool"` 回填（`tool_call_id` 对齐、结果转字符串），无调用即答案；`MAX_STEPS` 熔断。
- 一轮可能有多个并行调用，需逐个回填；异常转成错误结果，不让循环崩溃。

## L1 新增

- 工具路由：`description` 要划清边界（查“单词” vs 批改“整句”），否则模型会选错。
- 工具内部可以再调一次模型，用固定 JSON 作为输出契约；这次内部调用不传 `tools`，避免递归。
- 模型返回的 JSON 可能带代码块或废话，需宽松截取解析；解析失败时回填原文而非中断。
- 用一组固定句子统计“工具选择准确率”，作为第一个评估指标。

## L2 新增

- 用 SQLite 落库（`english_coach/data/coach.db`），生词重启不丢。
- `word` 主键 + `INSERT ... ON CONFLICT DO UPDATE` 实现幂等：大小写/空格归一，重复添加只累加 `add_count`，不产生重复行。
- 幂等做在数据库层，不依赖模型不重复调用；写工具仅在用户明确要求时触发。
- `add_count`（添加次数）与错题的 `error_count` 分开，语义不混。
- 查词流水 `query_log`：`lookup_word` 每次自动留痕、不去重（含未收录词），供夜间任务聚合；与去重的 `words` 分开。
- DB 逻辑可脱离模型直接调用测试，不消耗 token。

## L3 新增

- `mistakes` 表按稳定标签 `pattern` 归并同类错点，`ON CONFLICT` 累加 `error_count`，并保留最近例句与改法。
- 批改后的错题由代码在 `check_grammar` 分支自动落库（确定性副作用），不靠模型再调一次记录工具；落库异常不影响批改结果。
- `get_mistakes` 是只读工具；系统提示词要求“练什么/复习/出题”必须先读历史，让出题基于高频错点而非随机生成。
- 跨进程持久化：退出重开后 `get_mistakes` 仍能读到数据，才算长期记忆。
- 最大坑：模型可能跳过 `get_mistakes` 直接编题且回答很像，必须看终端是否真的打印工具调用。
- 已知噪声：模型生成的 `pattern` 可能同义不同名（如 `since_duration` / `since_with_duration`），后续可用别名归一表合并；间隔重复（next_review）留待下一步。

## L4 新增

- 评估脚本 [`eval_l4.py`](english_coach/eval_l4.py) 复用 L3 的工具与提示词，但自带 trace 循环记录“第一个选中的工具 / 语法 `has_error` / 是否误调工具”。
- 三组固定用例：`routing`（10 条工具选择）、`grammar`（10 条已知对错句）、`refusal`（5 条越界请求）。
- 工具选择与语法判分可自动算准确率；拒答质量无法靠关键词可靠判定，只给“误调工具 / 疑似编造 / 待人工复核”信号，逐条看回答，不把规则命中当成确定结论。
- 评估写库隔离到 `data/eval_l4.db` 并默认重建，不污染真实 `coach.db`；单条 429/超时记为 `ERROR`，不中断整组。
- 报告 JSON 存 `data/eval_reports/`（已被 `.gitignore` 忽略）；`--selftest` 离线校验判定函数，`--only/--limit` 分组限量运行。
- 用例串行调用模型，首轮可能 20s 以上，全量较慢属正常；脚本实时打印每轮耗时，单请求 30s 超时即记为 `ERROR`，避免长时间无输出。建议先 `--limit 3` 冒烟。

## L5 新增

- [`coach_l5_web.py`](english_coach/coach_l5_web.py) 用标准库 `http.server` 起 Web 服务（无额外依赖）：`.venv/bin/python english_coach/coach_l5_web.py`，打开 `http://127.0.0.1:8765`。
- 页面结构/样式/脚本独立在 [`static/index.html`](english_coach/static/index.html)，后端只负责会话与 `/api/chat`、`/api/reset`；改前端后刷新浏览器即生效，无需重启。
- 浏览器聊天，每轮展示工具调用时间轴：模型轮次、工具名、参数摘要、完整返回 JSON、各步耗时；面试演示不用看终端代码。
- 服务端按 `session_id` 维护短期多轮历史（支持“把它记下来”的指代），按 user 边界只保留最近 10 轮，避免拆散 `tool_calls`/`tool` 配对；跨进程长期记忆仍是 L2/L3 的 SQLite。
- 本轮模型请求失败时不把半成品消息写入历史，防止下一轮因消息配对缺失报 400。
- 默认绑定 `127.0.0.1` 仅本机访问；需要手机局域网访问时把 `HOST` 改为 `0.0.0.0` 并自行评估风险。
