# 0008 — agent_brain.py（Agent：thinking ON + 工具调用循环）

- **编号**: 0008
- **权限档**: edit。**你不能执行命令**，不要跑 python；测试由 Lead 代跑。回执状态写 `READY`。
- **背景**: 设计见 `.agent-bridge/design/ROBOT-PROCESSING-STAGE.md` 第 6 节。三个触发点：**MISS 造记忆/动作**、**空闲整理**、**手动整理**，外加**不满意重生成**。
- **硬约束**: **thinking 必须 enabled**（与 0007 的普通回复相反）。

## 允许创建/修改这 2 个文件
1. `xiaozhitemp/pc/agent_brain.py`
2. `xiaozhitemp/pc/tests/test_agent_brain.py`

## 依赖（都是现成的，直接用，别改）
- `memory_store.MemoryStore`：`list_children/get_index/create_index/ensure_path/update_index/tree/all_paths`、`create_memory/get_memory/find_memories/search_memories/update_memory/delete_memory/touch_memory`、`start_agent_job/finish_agent_job`
- `action_model`：`validate_action(spec)->list[str]`、`builtin_actions()->dict`、`sample`
- `llm_cloud.CloudLLM` 只支持纯 chat、**不支持 tools** → 你需要自己写一个**非流式**的 tool-calling 客户端（见下）

## A. 非流式 tool-calling 客户端
`class AgentLLMClient`：`__init__(base_url, api_key, model, temperature=0.3, thinking="enabled", timeout=60.0, max_tokens=None)`
- `complete(messages: list[dict], tools: list[dict] | None = None) -> dict`：POST `{base_url}/chat/completions`，`stream=False`，带 `tools`/`tool_choice="auto"`，以及 `extra_body={"thinking":{"type":"enabled"}}`。
- 优先 `openai` 包，缺了就 stdlib `urllib` 兜底（照 `llm_cloud.py` 的写法）。用 `urllib` 时注意 `tools` 要进 JSON body、`extra_body` 的键要平铺进 body。
- 返回**规范化后的 assistant message dict**：`{"role":"assistant","content":str|None,"tool_calls":[{"id","type":"function","function":{"name","arguments"(JSON 字符串)}}]}`。
- 失败一律抛 `AgentLLMError(RuntimeError)`（自定义）。
- **必须在 tests 里可被替换**：`AgentBrain` 接受注入。

## B. 工具集（JSON schema，名字照用）
`list_index_tree()` / `search_memory(query, limit=5)` / `get_index_node(path)` / `create_index_node(path, label, description, parent_path=None)` / `update_index_node(path, label=None, description=None)` / `create_memory(index_path, title, reply_text="", keywords="", action=None, need_agent=0, notes="")` / `update_memory(memory_id, **patch)` / `delete_memory(memory_id)` / `build_action(description, name_hint=None)` / `finish(summary)`
- `build_action`：先用 `builtin_actions()` 里名字/语义最接近的做基底，允许按 description 改写关键帧；产出的 spec **必须过 `validate_action`**；不过就把错误列表当工具结果回给模型让它重试，**不要抛**。
- 所有工具的执行结果都以字符串（JSON 或短文本）回填成 `role="tool"` 消息；工具内部异常要捕获成错误字符串回给模型，**不能让循环崩**。
- 未知工具名 → 回 `{"error":"unknown tool: xxx"}`。

## C. AgentBrain
`class AgentBrain`：`__init__(self, store, *, client=None, config=None, client_factory=None, max_steps=8)`
- `run(user_text, *, trigger="miss", context=None, history=None) -> dict`：核心工具调用循环。→ 结束条件：模型调 `finish`、或没有再返回 tool_calls（用 content 收尾）、或达到 `max_steps`（达到就收尾并在结果里标 `steps_exhausted=True`）。
  - 返回 `{"reply_text": str, "action": dict|None, "memory_id": int|None, "index_path": str|None, "summary": str, "steps": int, "steps_exhausted": bool, "job_id": int}`
  - 循环每一步都要把 assistant/tool 消息追加进 messages（严格 OpenAI 协议顺序）。
- `handle_miss(user_text, *, history=None) -> dict`：trigger="miss"，system prompt 要求它"判断是否值得建新记忆；值得就建索引+记忆+动作+回复；不值得就直接回复"。
- `organize(trigger="idle") -> dict`：整理任务 —— 合并重复记忆、给空 description 的索引补描述、给缺 keywords 的记忆补关键词、删除明显重复的索引节点。返回 `{"summary":..., "changes":[{"op":"...","target":"..."}], ...}`。
- `regenerate(user_text, previous_action, feedback="", *, history=None) -> dict`：重生成动作，**必须把"上次被拒绝的动作 JSON + 拒绝原因"放进 user 消息**，并要求这次不一样。
- `should_run_idle(last_run_ts, now_ts, interval_sec) -> bool` 纯函数（放模块级）。
- 每次 `run`/`organize`/`regenerate` 都要写 `agent_job`：开始 `start_agent_job(trigger)`，结束 `finish_agent_job(job_id, "done"/"failed", summary, transcript)`；**异常路径也要落在 failed**。
- system prompt 要写清：你是机器人的决策 agent，可以调用工具改记忆库；回复要短；只依据工具返回的事实。

## D. 测试（`tests/test_agent_brain.py`，**不许真连网**）
用脚本化的 `FakeAgentClient`（按预设顺序返回 tool_calls / content），构造真 `MemoryStore`（`tempfile`）。
`unittest`，**至少 22 个**，覆盖：
未知工具名回 error；`build_action` 用内置动作成功；`build_action` 产出非法 spec 时把校验错误回给模型且模型重试成功；工具内部抛异常被转成错误字符串；`create_index_node`/`create_memory` 真的写进了 store（断言 DB 里查得到）；`update_memory` 生效；`delete_memory` 生效；`finish` 正常收尾；没有 tool_calls 时用 content 收尾；`max_steps` 耗尽时 `steps_exhausted=True`；消息顺序符合 OpenAI 协议（assistant 带 tool_calls 后必须跟对应 tool 消息）；`handle_miss` 端到端造出记忆；`organize` 的 changes 非空且真改了库；`regenerate` 的 prompt 里含上次动作与 feedback；`should_run_idle` 的边界；成功/失败都写了 `agent_job`（查 `recent_agent_jobs`）；`client_factory` 收到的构造参数里 `thinking=="enabled"`；`AgentLLMError` 传播并在 job 里记 failed。

## 约束
stdlib only（可 import 本仓库的 `memory_store`/`action_model`/`llm_cloud`）。风格对齐既有模块。不许改其它文件。

## 时间盒
30 分钟。做完就交，别润色。
