# 0027 回执 — 带动作的回答必进记忆 + 取消寒暄判断

状态: READY
（edit 档不能执行命令，测试由 Lead 代跑；robot/pc 下 `python -m unittest discover -s tests -v`）

## ⑤ 取消寒暄判断（撤销 R3）
- **pipeline.py**：删除 `ACTION_CUES`/`GREETING_WORDS`/`MEMORY_CUES`/`GREETING_MAX_LEN`/`QUESTION_MAX_LEN` 常量与 `is_trivial_input()`；MISS 分支删掉分流逻辑，**恢复为 MISS 一律走 agent**（0019 之前语义，`need_agent` 行保留）；模块 docstring 的 outcome 枚举去掉 miss_trivial_llm。
- **laya_client.py**：删除 `TRIVIAL_INSTRUCTIONS`、`RouteResult.trivial` 字段、`DEFAULT_CONFIG` 的 `trivial_llm_threshold`/`use_laya_trivial` 两键、questions 里的 trivial 条件发问、trivial_prob 读取/trace 字段、4 处 RouteResult 返回的 trivial 实参；docstring 还原为"choice + need_agent noul"。
- **config.example.json**：删掉 `laya.trivial_llm_threshold`（简报正文明确要求清理 example；该文件不在"4 个"清单里，属简报点名交付）。config.json 未动。
- **测试删除**：test_pipeline.py 删 `TestTrivialLlmDivert`（7 例）/`TestIsTrivialInput`（8 例）/`TestTrivialDeterministicDivert`（7 例）整类与 `is_trivial_input` import、`miss_route` 的 trivial 参数；test_laya_client.py 删 `TestTrivial`（9 例）整类、`laya_answer` 的 trivial 参数与 answers 键、配置快照与 RouteResult 字段清单还原为不含 trivial。

## ④ 带动作的回答都进记忆（pipeline.py）
- 新增 `ProcessingPipeline._memorize_action(reply_text, action, expression, memory_id, route_path, outcome)`，在 `process()` 收尾（package_for_device **之前**，保证 package 的 memory_id 回填）调用，仅当 `action is not None`：
  1. `memory_id is None` → 补建：索引优先 `route_path`，节点不存在/为空 → `ensure_path(["action"])` 兜底；`title` = 回复前 20 字（空则动作 label，再空则"动作记忆"）；reply_text=本轮回复、keywords 留空、action/expression=本轮值；outcome 记 **`"action_memorized"`**；
  2. 有 memory_id 且记忆 action 与本轮**不同** → `update_memory` 更新 action/expression（非 None 才写）/reply_text（非空才写），**不新建**，outcome 不变；action 相同 → 原样返回不重写；
  3. 无动作 → 整段跳过，行为与之前完全一致；
  4. 调用点 `try/except Exception`：失败只 `log.warning` 并在 `route_reason` 追加 `；action_memorize_failed`，process 绝不抛、结果照常返回。

## 测试（test_pipeline.py）
- 新增 10 例（≥8）：`TestActionMemorized` 8 例——agent 给动作没建记忆 → 补建且 memory_id/package 同步、outcome=action_memorized、keywords 留空；兜底 `action` 索引被创建；标题取回复前 20 字且 `find_memories("action")` 可查；MISS 无动作不建（数量不变）；HIT+need_agent 带新动作 → 更新原记忆不新建（action/reply_text 已变、数量不变）；HIT 动作与记忆相同 → 不重写（outcome 仍 hit）；`mock.patch` 令 create_memory 抛错 → process 不抛、route_reason 含 `action_memorize_failed`、结果照常；force_agent 路径同样补建。`TestMissAlwaysAgent` 2 例——「你好呀」MISS 走 agent（FakeLaya 与 laya=None 空索引两路），route_reason 为「索引为空」不再有 miss_trivial_llm。
- 既有用例核对：AGENT_RESULT/各 HIT 用例的 action 均为 None 或与记忆相同 → 补建逻辑零触发，断言不受影响；`test_no_laya_client_still_degrades_to_agent`（讲个笑话）本就期望 agent ✓。

## 证据
无（edit 档禁止执行命令）。静态自查：laya_client/pipeline 全文已无 `trivial` 字样（grep 语义核对）；web/robot.js、ui_server、agent_brain 从未引用 trivial ✓；`_memorize_action` 在 package 下发前执行，补建失败时 package.memory_id 为 null 与既有行为一致；hit_log 历史 `miss_trivial_llm` 行不影响任何查询。

阻塞: 无
疑问: 无
建议下一步: Lead 代跑全量 unittest；真机冒烟「教我挥手」（MISS）确认 agent 回复带动作且记忆库出现 action 分支新记忆、满意度按钮可点（memory_id 非空）。
