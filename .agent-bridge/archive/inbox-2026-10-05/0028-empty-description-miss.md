# 0028 回执 — 修「写入记忆后仍然 MISS」：空 description 读时兜底 + 写入约束

状态: READY
（edit 档不能执行命令，测试由 Lead 代跑；robot/pc 下 `python -m unittest discover -s tests -v`）

## 修复 A（读时兜底）：robot/pc/laya_client.py
- `route_text` 每层构造 criteria 改为逐节点处理：description 非空原样用；**空/纯空白 → 调 `_fallback_node_description(store, child)` 生成兜底**，并记入该层 `trace["desc_fallbacks"]`（用了兜底的 label 列表）。
- 新增模块函数 `_fallback_node_description(store, node)`（只读，不写库）：
  - 组成：`label`（空则用 path 段）+ 子节点 label（最多 5 个，`store.list_children`）+ 其下记忆 title（最多 5 个，`store.find_memories(path, include_descendants=True)`）；
  - 形如 `movement（涉及：forward）；相关记忆：向前走`；只有子 → `x（涉及：a、b）`；只有记忆 → `x（相关记忆：t）`；全无 → `与 x 相关的内容`；
  - **绝不允许空字符串传给 Laya**。store 数据零修改（读时兜底）。
  - 注：记忆查找含子孙节点——简报示例里 movement 直接记忆数为 0、记忆挂在 movement/forward，但仍要求出现"相关记忆：向前走"，故按子孙语义实现。

## 修复 B（写入侧约束）：robot/pc/agent_brain.py
- `_tool_create_index_node`：description 为空/纯空白 → 回错误字符串（不抛、循环继续、不创建节点）：`"description is required: 每个索引节点都必须给出非空 description，否则路由会失败；请补一句中文描述后重试"`。
- `_tool_update_index_node`：把 description 更新成空/纯空白 → 回 `"description cannot be empty: 把 description 更新为空会让路由失败，请给出新的描述"`，store 不被改。
- prompt：miss 指令加"建索引节点时必须同时给出 description（空描述会让路由失败）"；idle/manual 的补描述条款改为"（description 不能留空，新建索引节点也必须同时给 description，否则路由会失败）"。

## 测试（新增 9 例）
- **test_laya_client.py** `TestEmptyDescriptionFallback` 6 例（≥6）：空根 criteria 非空且含 label；含「涉及：forward」与「相关记忆：向前走」；store 未被修改（读后 description 仍 ""）；全空节点（无子无记忆）→ `与 misc 相关的内容`；trace[0].desc_fallbacks==["movement"]、第二层为 []；**关键回归**——空描述根 + 3 个有描述兄弟根 + 记忆的树仍 HIT 到 movement/forward。
- **test_agent_brain.py** `TestIndexDescriptionRequired` 3 例（≥3）：create 缺 description → 错误字符串、不抛、循环继续、节点未建；带 description 正常创建；update 置空 → 错误且原描述保留。

## 证据
无（edit 档禁止执行命令）。静态自查：既有 criteria 断言（test_questions_carry_children_descriptions 等）用的树全部非空描述 → 不走兜底、不受影响；trace 新键 desc_fallbacks 对既有键循环断言无影响；`_tool_create_index_node` 的校验在 store 调用之前，错误路径零写入；auto-补建的祖先层仍写空描述（简报未授权改），由修复 A 读时兜底覆盖。另：test_agent_brain.py 检测到轮间被 Lead 修改（0024 的候选顺序断言放宽为 assertIn），已保留其修改并基于当前版本追加。

阻塞: 无
疑问: 无
建议下一步: Lead 代跑全量 unittest；用干净库复现原路径：建 movement（空描述）→ 多分支下说「向前走」→ 应 HIT 而非 MISS；trace 里看 desc_fallbacks 便于复盘。
