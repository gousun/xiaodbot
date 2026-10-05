# 0024 回执 — 记忆去重：创建前查重 + idle 合并同义条目

状态: READY
（edit 档不能执行命令，测试由 Lead 代跑；robot/pc 下 `python -m unittest discover -s tests -v`）

## 改动

### robot/pc/memory_store.py（A，既有接口零改动）
1. 新增导入 `difflib` / `re` / `string`（stdlib）。
2. 模块级 `normalize_text(text)`：标点（ASCII `string.punctuation` + 常用中文全角标点）替换为空格 → 压缩连续空白 → 去首尾 → lower；非 str 返回 ""。
3. 模块级 `similarity(a, b)`：归一化后 `difflib.SequenceMatcher.ratio()`（0..1）；任一为空 → 0.0。
4. `MemoryStore.find_similar_memories(text, *, index_path=None, threshold=0.75, limit=10, exclude_id=None)`：比较每条 `title` 与 `reply_text` 取较大 score；`index_path` 限定该节点**含子孙**（复用 `_like_prefix` 的 `ESCAPE '\'` LIKE 模式），None 全库；只返回 score≥threshold；score 降序截 limit；返回 `[{"memory","score"}]`；非法 index_path 抛 ValueError；只读。
5. `MemoryStore.merge_memories(keep_id, merge_ids)`：校验（keep/merge 存在、keep 不在 merge_ids、类型不对）抛 `ValueError`；hit_count **求和**；keywords **并集去重保持首见顺序**；keep 的 reply_text/notes/action/expression 为空时用被合并条目**第一个非空值**补；satisfaction 取第一个非空；删除被合并条目；**hit_log 的 memory_id UPDATE 改指 keep**；单次 `with self._lock` 内裸 SQL 完成（刻意不嵌套调用 update_memory/delete_memory——Lock 不可重入，避免死锁）；返回 `{"kept","merged","hit_count","keywords"}`。

### robot/pc/agent_brain.py（B）
1. `AGENT_TOOLS` 新增 `find_similar_memories`（text 必填 + index_path/threshold 可选）与 `merge_memories`（keep_id + merge_ids 数组）两个 schema；`_handlers` 注册；实现均为"错误回字符串不抛"（merge 的 ValueError、find 的空 text/非法 index_path）。
2. 成功 merge 进 run() 的 `changes`（`{"op":"merge_memories","target":"memory:<keep>->[ids]"}`），UI 可见。
3. TRIGGER_INSTRUCTIONS：**miss**——"值得建就先用 find_similar_memories 查重，已有相似度 ≥ 0.75 就 update_memory 更新（补 keywords/notes/更好的 reply_text）不要新建；没有才建索引+记忆+动作"；**idle/manual**——"合并同义或近似的记忆条目（先 find_similar_memories 找 ≥0.75 候选，再 merge_memories 合并，summary 里报告合并了几条）"。

### 测试
- **test_memory_store.py** 新增 19 例（≥12）：`TestNormalizeAndSimilarity` 5（标点/大小写/多空格、相同=1.0、"转个圈"vs"往前走"低分、"打个招呼"vs"打个招呼呀"≥0.75、空侧=0）；`TestFindSimilarMemories` 7（同节点含子孙命中、默认全库、index_path 限定、threshold 过滤、exclude_id、降序+limit、非法 path 抛错）；`TestMergeMemories` 7（hit 求和、keywords 并集去重保持首见序、空字段补齐+keep 保留+被并删除、hit_log 改指、三类非法输入抛 ValueError）。
- **test_agent_brain.py** 新增 8 例（≥8）：两工具在 schema 且调度端到端真合并（库里只剩 keep + changes 记录）；find 返回结构（ok/threshold/candidates/score）；merge 非法 id 回错误字符串**不抛**循环继续且不误删；find 空 text 报错；organize prompt 含"合并"+find_similar_memories+merge_memories；miss prompt 含"查重"+find_similar_memories；find 的 index_path/threshold 传参生效；"先查重→update 不新建"流程 memories 数量不变。
- **既有断言改动仅 1 处**（简报点明允许）：`test_tool_schema_names` 期望集合加入两个新工具名。

## 证据
无（edit 档禁止执行命令）。静态自查：既有用例核对——无任何测试断言旧版 miss/idle prompt 措辞（0018 断的是 summary 非触发词）；`find_memories`/`update_memory`/`delete_memory` 未动故 TestTools/TestRunLoop 全部不受影响；merge 用裸 SQL 单锁实现，规避了 threading.Lock 不可重入下的嵌套死锁；UI 的 memoryCard 渲染与 /api/memory/* 不涉新接口，web/ 未动。

阻塞: 无
疑问: 无
建议下一步: Lead 代跑全量 unittest；真机冒烟：连续说「转个圈」「帮我转个圈」→ 第二次应走 update_memory 不新建；再手动整理一次看 summary 里"合并了几条"。
