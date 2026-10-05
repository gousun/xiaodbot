# 0032 回执 — 修 remember 的动作解析（共用归一化 helper）

状态: READY
（edit 档不能执行命令，测试由 Lead 代跑；robot/pc 下 `python -m unittest discover -s tests -v`）

## 根因核对（与简报判断的出入，已按实际代码修）
- 实际代码里 `create_memory` **并不**支持内置动作名/简写——它要求 action 必须是 dict 否则回 `"action must be an ActionSpec object or null"`，dict 直接透传 `store.create_memory` 撞 `validate_action` 硬校验（{"name":"wave"} 缺 duration_ms/keyframes → 就是日志里那条 ValueError）。`remember` 经委托继承了同一问题。修复方向与简报一致：抽共用 helper，三工具共用，且顺带让 create_memory/update_memory 也获得宽松解析。

## 改动（robot/pc/agent_brain.py）
1. 新增私有 helper **`_resolve_action_arg(value) -> (spec | None, error | None)`**：
   - `None` → `(None, None)`（无动作）；
   - 完整 spec（dict 且 `validate_action` 通过）→ 原样深拷贝返回；
   - 内置动作名（str）→ `action_model.builtin_actions()[name]` 深拷贝；
   - `{"name": "wave"}` 名字简写 → 以同名内置动作补全成完整 spec（模型给的键覆盖基底），再校验；
   - 解析失败 → `(None, 错误字符串)`：含 `unknown action name` / `invalid action spec: <校验错误>`，并**列出全部可用内置动作名**（sorted），方便模型自纠；任何路径都不抛。
2. `_tool_create_memory` / `_tool_update_memory` 的 action 分支替换为该 helper（update_memory 的 `action=null` 清除语义不变）；`_tool_remember` 经委托给 `_tool_create_memory` 自动获得同一套解析（expression 亦同：remember 委托后与 create_memory 的 0012b `resolve_expression` 写法完全一致）。
3. `remember` 工具描述与 action 参数 schema 补充："action 可以是内置动作名（如 "wave"）、{"name": "wave"} 简写或完整 ActionSpec"，参数类型放宽为 `["string","object"]`。

## 测试（test_agent_brain.py 新增 8 例 ≥8，`TestActionArgResolution`）
1. `remember(action="wave")` → 写入完整合法 spec（`validate_action==[]`）且返回 memory_id 可查、动作正确；
2. `remember(action={"name":"nod"})` → 同样成功且合法；
3. `remember(action=<完整 spec>)` → 原样写入（相等断言）；
4. `remember(action="不存在的动作")` → 错误字符串含 `unknown action name` 与可用动作名（wave）、**不抛**循环继续、未写入；
5. 不带 action → 正常写记忆、action 为 None；
6. `create_memory(action="nod")` 与 `remember(action={"name":"nod"})` 解析结果**相等**（同一 helper）；
7. `update_memory(action="nod")` 简写生效且合法；
8. remember 返回的 memory_id 在 store 可查、action 为 wave 合法 spec。

## 证据
无（edit 档禁止执行命令）。静态自查：grep 确认旧文案 `"action must be an ActionSpec object or null"` 的两处实现点已全部替换、无既有测试锁定该文案；`_resolve_action_arg` 对 None/dict/str/其它类型全分支覆盖且不抛；`_tool_remember` 无自身 action 校验，解析完全经委托共享；过程中一次误编辑损伤了 AGENT_TOOLS 的 remember/search_memory 区段，已当场修复并通读 225-340 行核对 13 个工具定义完整（remember/search_memory/find_similar_memories/get/create/update_index_node/create_memory/update_memory/delete_memory/merge_memories/build_action/build_expression/finish）。另：test_agent_brain.py 检测到 Lead 轮间把 prompt 断言放宽为 `assertIn("remember", …)`，已保留其版本。

阻塞: 无
疑问: 无
建议下一步: Lead 代跑全量 unittest；重跑 `python bench_agent.py --reps 1 --tasks remember` 确认 "invalid action spec" 日志消失、remember 任务成功率 100%。
