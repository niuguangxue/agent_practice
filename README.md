# english_coach

英语陪练 Agent 练习，按 L0 → L3 递进，手写 tool loop，不接 Agent 框架。

- L0：[`coach_l0.py`](english_coach/coach_l0.py) —— 单工具 `lookup_word` 跑通最小闭环。
- L1：[`coach_l1.py`](english_coach/coach_l1.py) —— 新增 `check_grammar`，练习双工具选择。
- L2：[`coach_l2.py`](english_coach/coach_l2.py) —— 新增写工具 `add_word`，SQLite 持久化、幂等与查词流水。
- L3：[`coach_l3.py`](english_coach/coach_l3.py) —— 新增错题归并 `mistakes` 与 `get_mistakes`，跨会话记忆。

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
