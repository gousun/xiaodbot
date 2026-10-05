# 0038 回执 — 让 agent 建记忆时写更丰富的 keywords

状态: READY
（edit 档不能执行命令，测试由 Lead 代跑；robot/pc 下 `python -m unittest discover -s tests -v`）

## 改动（robot/pc/agent_brain.py，纯 prompt 与工具描述文本）
1. 新增模块常量 **`KEYWORDS_GUIDE`**（miss/idle/manual 三条 prompt 共用，避免三处漂移），内容逐条落实简报规则：
   - **至少 5~8 个**、用**英文逗号**分隔；
   - 必须包含：**用户原话本身**、去掉修饰语的**核心动词短语**、**同义说法**、**口语变体**；
   - 每个 keyword **长度 ≥ 2**（注明"单字会被匹配忽略"）；
   - **不要写标点、不要写整句长句**（注明"匹配按子串进行，长句反而匹配不到"）；
   - 两个示例照抄简报：用户说「跟我转个圈」→ `转个圈,转圈,转一圈,旋转,转一下,原地转圈`；用户说「往前走」→ `往前走,向前走,前进,往前,向前,往前走一点`。
2. TRIGGER_INSTRUCTIONS：miss 尾部拼接 KEYWORDS_GUIDE；idle/manual 的"给缺 keywords 的记忆补关键词"条款改为拼入同一份指南（整理时补关键词同样按覆盖要求）。
3. `remember` / `create_memory` / `update_memory` 三个工具的 **keywords 参数描述**同步补上：至少 5~8 个、用户原话/核心动词短语/同义说法/口语变体、长度 ≥ 2、无标点无整句 + 转圈示例。
4. **未加清洗**（按简报第 3 条说明）：模型若仍写单字/超长 keyword，工具不报错——确定性匹配（`match_memory_exact` 的 `min_len=2`）与 laya 侧 judge 本就按长度过滤，无需在写入侧拒绝。

## 测试（test_agent_brain.py 新增 6 例 ≥5，`TestKeywordsGuidance`）
1. miss prompt 含数量与覆盖要求（5~8 / 英文逗号 / 同义说法 / 口语变体）；
2. miss prompt 含 keywords 示例（转个圈、往前走）；
3. miss prompt 含单字与标点禁令（长度 ≥ 2、不要写标点）；
4. organize（idle）prompt 含同样指南；
5. remember / create_memory / update_memory 三工具的 keywords 参数描述含「同义说法」与「5~8」；
6. `test_tool_schema_names_unchanged`：工具集合与 0031 后完全一致（14 个，本轮零增删）。

## 证据
无（edit 档禁止执行命令）。静态自查：三处 prompt 为纯拼接（KEYWORDS_GUIDE 常量），既有 prompt 断言（"工具返回"/"查重"/"合并"/"写明区别"/"用户可能说的例子"/"优先 remember"/"立刻 finish" 等）逐条仍在；工具 schema 仅 description 文本变化，参数名/类型/required 未动 → test_tool_schema_names 与调用方零影响；laya_client/memory_store/pipeline/web 零改动。

阻塞: 无
疑问: 无
建议下一步: Lead 代跑全量 unittest；复测 20 轮对话看命中率是否从 4.0/20 继续上升（keywords 覆盖面扩大直接喂给确定性匹配）。
