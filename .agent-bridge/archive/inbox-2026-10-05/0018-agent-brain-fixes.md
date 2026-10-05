# 0018 回执 — agent_brain：空闲整理路径 bug + finish 回归测试

状态: READY
（edit 档不能执行命令，测试由 Lead 代跑；跑法：在 robot/pc 下 `python -m unittest discover -s tests -v`）

## 改动

### robot/pc/agent_brain.py（A：索引路径 bug，4 处）
1. **`_tool_list_index_tree` 不再返回合成根**：返回 `{"ok":true,"roots":[<真实顶层节点>],"memory_count":N}`，`store.tree()` 里 `path=""` 的虚拟根不再出现在模型可见输出里；每个 path 都是可直接 get/update 的真实路径。
2. **工具描述写清路径规则**：`update_index_node` 描述改为「path 必须是 list_index_tree 返回里出现过的真实路径（形如 greeting/hello；没有 root 这种节点，也不能为空）」；`list_index_tree` 描述说明 roots 不含虚拟根。
3. **system prompt 追加路径规则**：AGENT_SYSTEM_PROMPT 末尾加「索引路径形如 greeting/hello（斜杠分层），没有 root 这种节点，也不能为空；改动或查看索引前必须先调 list_index_tree，只能使用其返回里出现过的 path。」
4. **organize 收尾统计工具失败**：`_run_loop` 新增 `tool_failures` 计数（工具结果含 `error` 键即 +1，含校验错误与异常两种）；`trigger∈{idle,manual}` 且有失败时 summary 追加「（本次 N 次工具调用失败）」，无失败时 summary 原样（不破坏既有断言）；run() 结果新增 `tool_failures` 字段便于复核。
5. 工具错误字符串不抛、循环继续：**未改 `_execute_tool`**（原实现已满足），只补了回归测试。

### robot/pc/tests/test_agent_brain.py（B：finish 回归 + A 回归，共 10 个新用例）
- import 行新增 `DEFAULT_MISS_REPLY`（纯新增，未动既有断言）。
- 新增 `TestIndexPathHygiene`（4 例）：
  1. `list_index_tree` 输出递归收集全部 path，断言无 `""`、含 `greeting`/`greeting/hello`；
  2. `update_index_node(path="")` → 工具回 `{"error":"path is required"}`、不抛、循环继续（下轮 assistant 内容成为 reply）；
  3. `update_index_node(path="root")` → 工具回 `ValueError: index node does not exist` 错误字符串、不抛、循环继续；
  4. organize(idle) 脚本含 1 次失败 + 1 次成功 + finish → `result["tool_failures"]==1`、summary == `"补了 1 条描述（本次 1 次工具调用失败）"`、agent_job summary 同样含失败数、成功修改照常落库。
- 新增 `TestFinishReplyContract`（6 例，对应简报 B-1~6）：
  1. finish 同时给 reply_text+summary → 各取各的，`assertNotEqual`；
  2. 只给 summary → reply 回落 `DEFAULT_MISS_REPLY`（"好呀，我在呢。"），绝不等于 summary；
  3. 只给 summary 但收尾 assistant 消息带 content → 用 content 当回复；
  4. 无 reply_text 且 content=None → 回落 `DEFAULT_MISS_REPLY`；
  5. finish schema 的 required 列表含 `reply_text`（且不含 summary）；
  6. regenerate 路径 reply_text 取 finish.reply_text 而非 summary。

## 证据
无（edit 档禁止执行命令）。静态自查：pipeline.py 全文确认只消费 run() 的 reply_text/action/expression/memory_id/index_path，`list_index_tree` 返回形状与 `tool_failures` 新字段无其他消费者；既有 24 个用例逐一核对——`test_list_index_tree_tool`（断言 memory_count/greeting，新形状仍满足）、`test_organize_changes_and_store_mutations`（0 失败 → summary 不变）、`test_message_protocol_order`（"工具返回"仍在 system prompt）、`test_tool_schema_names`（工具名单未变）均不受影响。

阻塞: 无
疑问: 简报 A2 提到要改 **delete_index_node** 的工具描述，但 AGENT_TOOLS 里**没有**这个工具（idle/manual 指令还让模型"删除明显重复的索引节点"，模型实际只能 delete_memory）。本轮没加新工具（避免扩范围）；是否补 `delete_index_node` 请 Lead 决策。
建议下一步: Lead 代跑 `python -m unittest discover -s tests -v`（robot/pc 下）确认 34 例全绿，再观察一轮 idle 日志确认不再刷路径报错。
