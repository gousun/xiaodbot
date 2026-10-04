# 0008 回执 — agent_brain.py（Agent：thinking ON + 工具调用循环）

状态: READY（代码就绪，待 Lead 跑测试；本轮未执行 python/unittest）

改动:
- `xiaozhitemp/pc/agent_brain.py` — 726 行，新建。
  - **A. `AgentLLMClient`**（非流式 tool-calling）：`complete(messages, tools)` POST `/chat/completions`，`stream=False`，`tools`+`tool_choice="auto"`；优先 `openai` 包（sync `OpenAI`，`extra_body={"thinking":{"type":"enabled"}}`），缺包走 stdlib urllib（`thinking` 键平铺进 body，照 llm_cloud 的兜底写法）；返回规范化 assistant dict `{"role","content","tool_calls":[{id,type,function{name,arguments}}]}`（无调用时 tool_calls=[]）；一切失败抛 `AgentLLMError`。
  - **B. 工具集**：`AGENT_TOOLS` 10 个 schema（list_index_tree / search_memory / get_index_node / create_index_node / update_index_node / create_memory / update_memory / delete_memory / build_action / finish）。`_execute_tool` 把**一切结果（含异常）转成 JSON 字符串**回给模型（compact JSON），未知工具回 `{"error":"unknown tool: xxx"}`，坏 JSON 参数回 error，循环永不崩。`build_action`：`_pick_builtin` 按 name_hint 或描述字符重合度选内置动作做基底（不命中→standby），产出必过 `validate_action`，不过就回 `{"error":"invalid action spec","validation_errors":[...]}` 让模型重试，**不抛**。
  - **C. `AgentBrain(store, *, client, config, client_factory, max_steps=8)`**：`run()` 工具调用循环——system prompt（通用人设+按 trigger 的指令）+ user；每轮 assistant 消息严格 OpenAI 顺序（带 tool_calls 后必须跟对应 tool 消息，tool_call_id 一致）；结束条件 = finish / 无 tool_calls 用 content 收尾 / max_steps（标 `steps_exhausted=True`）；返回 `{"reply_text","action","memory_id","index_path","summary","steps","steps_exhausted","changes","job_id"}`；`handle_miss` / `organize(trigger="idle"|"manual")` / `regenerate`（user 消息含上次动作 JSON + 拒绝原因 + "要不一样"）；`run/organize/regenerate` 全部写 agent_job（`start_agent_job` → done/failed，**异常路径也落 failed 再原样重抛**，transcript=完整 messages JSON）；mutation 工具成功时记 `changes=[{op,target}]`。模块级 `should_run_idle(last, now, interval)`（None/坏时间戳/interval≤0 → True，>= 即 True）与 `load_agent_config`（读 config.json 的 `agent` 段，缺省回落，**thinking 键被无视、强制 enabled**）。
- `xiaozhitemp/pc/tests/test_agent_brain.py` — 404 行，**24 个 test**（≥22），全不连网：脚本化 `FakeAgentClient`（记录每次 complete 收到的 messages）+ tempfile 真 MemoryStore。覆盖：未知工具 error、list/search 工具、create_index_node 连父层自动补建并写库、create_memory/update_memory/delete_memory/update_index_node 真改库（查 DB 断言）、工具异常转错误字符串（store ValueError）、build_action 内置成功（validate_action==[]）、按描述挑中 forward、非法 spec 回 validation_errors 后重试成功、finish 收尾（finish 后不再调模型）、content 收尾、max_steps 耗尽 steps_exhausted=True、消息协议顺序（system/user 首两位 + assistant.tool_calls 后必须跟同 id 的 tool 消息）、handle_miss 端到端建记忆、organize changes 非空且真改库（trigger=manual）、regenerate prompt 含上次动作 JSON+feedback+“不一样”、agent_job 成功 done/失败 failed（查 recent_agent_jobs，失败 summary 含 AgentLLMError）、client_factory 收到 thinking=="enabled"、schema 名单齐全、should_run_idle 六个边界。

证据:
- `wc -l agent_brain.py tests/test_agent_brain.py` → 726 / 404；`grep -c "def test_" tests/test_agent_brain.py` → 24；`grep -n "^import\|^from"` → 仅 stdlib + action_model/memory_store（openai 在 complete() 内 lazy import，第 88 行）。
- 自查中发现并修掉 1 个测试自身 bug：`test_build_action_picks_builtin_by_description` 里误用 `fake.calls[-2]`（那是第一轮的输入 messages，没有 tool 消息），改为 `fake.calls[1]`（第二轮输入，能看到第一轮的工具结果）。
- 未跑 python（按简报），测试由 Lead 代跑。

阻塞: 无

疑问（需要 Lead 注意的假设）:
1. **create_index_node 会自动补建缺失父层**（label=段名、description 留空）：MISS 流程里模型经常直接建 "greeting/wave" 而父节点不存在，按 store 严格要求会反复失败；空 description 正好留给 organize 整理。若你想严格"父必须已存在"，把 `_tool_create_index_node` 里的补建段删掉即可。
2. **build_action 的 schema 比简报签名多一个可选 `spec` 参数**（完整 ActionSpec 覆盖）：一是"允许按 description 改写关键帧"需要一条模型直改关键帧的通道，二是"非法 spec → 校验错误回给模型 → 重试成功"这条必测用例需要一个能造出非法产出的入口（内置基底永远合法）。description 会写入 `label`。不想要可从 schema 删掉 `spec`，实现逻辑仍兼容。
3. **reply_text 取"最后一条非空 assistant content"**（finish summary 作回落）：常见模型行为是把给用户的话放在 content 里、同一条消息里顺手调 finish。summary 优先级 = finish.summary > 最后 content > "达到最大步数上限"。
4. **`load_agent_config` 是我加的**（简报只给了 config 参数）：镜像 llm_reply 的模式读 config.json 的 `agent` 段（设计 §11），`thinking` 键被无视、强制 "enabled"——与 0007 相反的硬约束锁死在 `_ensure_client`。
5. update_memory 工具对 memory_id 做 int() 宽容转换，未知 patch 字段被过滤，satisfaction 原样交给 store 校验（坏值→错误字符串回模型）。
6. run() 用 `except BaseException` 关账（job 落 failed）后**原样重抛**，KeyboardInterrupt 也不会留下 running 状态的 job；transcript 存完整 messages JSON，可能较大（max_steps=8 时几十 KB 内），UI 展示时注意。
7. changes 只记"真改库"的 5 个 mutation 工具；build_action/list/search/get/finish 不算 change。

建议下一步: Lead 在 `xiaozhitemp/pc/` 下代跑 `python -m unittest discover -s tests -v`（本轮 24 个应全绿；目前 0004-0008 累计新增 36+41+32+35+24 = 168 个 + 原有 111 个）。
