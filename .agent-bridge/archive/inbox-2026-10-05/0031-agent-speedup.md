# 0031 回执 — Agent 提速：remember 复合工具 / 收紧步数 / 基准脚本

状态: READY
（edit 档不能执行命令，测试由 Lead 代跑；robot/pc 下 `python -m unittest discover -s tests -v`；
基准：`python bench_agent.py [--reps 3] [--tasks all]`）

## A. 复合工具 remember（agent_brain.py）
- 新工具 `remember(index_path, label, description, title, reply_text, keywords, action, expression, notes)`，required 仅 `index_path`/`title`：
  1. 节点不存在 → label/description 必填（缺则回错误字符串），内部复用 `_tool_create_index_node`（父层自动补建、parent 校验、0028 空描述约束天然生效）；
  2. 节点已存在 → **不覆盖已有非空 description**（保持路由稳定）；**原描述为空时才用新描述补上**（0028：空描述破坏路由，补空是纯收益）——覆盖规则在此声明；
  3. 再复用 `_tool_create_memory`（action/expression 校验一致）写记忆；
  4. 返回 `{"ok": true, "memory_id", "path", "expression"}`；任一步失败回错误字符串（不抛）。注意：节点建好后若 create_memory 失败，节点保留（重试幂等）。
- `_handlers` 注册；主循环 changes 分支把 remember 与 create_memory 同权处理（memory_id/memory_created/changes/expression 回声）。
- prompt：AGENT_SYSTEM_PROMPT 追加节奏要求（能一步别分多步 / **不要重复调用同一个工具** / 不确定路径才调 list_index_tree / 建完**立刻 finish** / **建记忆优先用 remember**）；miss 指令改为"优先用 remember 一步完成建索引+写记忆（不要拆成 create_index_node+create_memory 两步）"。原两工具保留向后兼容。

## B. 步数收紧（agent_brain.py）
- 新常量 `DEFAULT_MAX_STEPS = 5`；`AgentBrain.__init__` 的 `max_steps` 默认 8→**5**，且未显式给定时读 `config.agent.max_steps`（畸形 config 容错：agent 段非 Mapping 时忽略）；`load_agent_config` 的 merged 默认表加 `"max_steps": 5`（config.json 的 agent 段可覆盖）。`steps_exhausted` 既有收尾行为不变。
- config.example.json：agent 段加 `"max_steps": 5`。

## C. 基准脚本 robot/pc/bench_agent.py（新建）
- CLI：`python bench_agent.py [--reps 3] [--tasks all]`（tasks 可逗号选 greet,spin,remember,organize）。
- 固定任务集：greet（你好呀）/ spin（转个圈）/ remember（记住我喜欢吃苹果）/ organize（预置 5 条记忆、含一对近似供合并）。
- 矩阵：thinking {disabled, enabled} × max_steps {4, 6} × model {deepseek-flash, deepseek-v4-pro}，每组合每任务跑 reps 轮；每轮**独立临时记忆库**（organize 预置种子，跑完 shutil 删除），不污染真实 memory.db。
- thinking/model 经 `client_factory` 覆盖（AgentBrain 硬编码 thinking=enabled，工厂把矩阵值注入 AgentLLMClient）。
- 输出逐行表格：组合 | 任务 | avg 耗时 | avg 步数 | ok% | steps_exhausted 次数 | 合法动作 ok 数（用 action_model.validate_action 判）；末尾汇总表 + **推荐组合**（成功率 100% 里平均耗时最短）。
- 失败处理：缺 llm.api_key / 未知任务 → stderr 明确报错退出码 2；单轮异常折算为一次失败并显示首个错误，不中断矩阵。stdlib only。

## 测试（新增 9 例 ≥6；test_tool_schema_names 集合同步加 "remember"——加工具的结构性必然，请复核）
- `TestRememberTool` 6 例：一次调用同时建出索引+记忆（memory_created/changes/回声断言）；已存在节点不覆盖 description 且不重复建；原描述为空时被补上；缺 index_path/title → 错误字符串不抛循环继续；新节点缺 label/description → 错误且不建出空描述节点；`find_memories` 可查到。
- `TestMaxStepsAndPrompt` 3 例：默认 `_max_steps==5` 且 `load_agent_config({})["max_steps"]==5`；config agent.max_steps=6 生效；system prompt 含"优先 remember"/"不要重复调用同一个工具"/"立刻 finish"。

## 证据
无（edit 档禁止执行命令）。静态自查：remember 复用既有 `_tool_create_index_node`/`_tool_create_memory`，无重复校验逻辑；pipeline 未动（agent 结果消费按 memory_id/changes 既有键，remember 分支新增对 pipeline 透明）；`load_agent_config` 的 llm 段回退元组不含 max_steps（不会从 llm 段误取）；bench 脚本无 CDN/npm、临时库即用即删；既有 prompt 断言（"工具返回"/"查重"/"合并"等）全部仍在。

阻塞: 无
疑问: 无
建议下一步: Lead 先跑全量 unittest，再跑 `python bench_agent.py --reps 1` 冒烟（全矩阵 reps=1 约 32 次 LLM 调用），确认表格与推荐组合输出正常后再放大 reps。
