# 0024 — 记忆去重（Lead 验收）

- 时间: 2026-10-04 20:05 (+08)
- `Ran 451 tests — OK`（424 + 0024 新增 27）

## 交付

- `memory_store.py`：`normalize_text` / `similarity`（difflib.SequenceMatcher）/ `find_similar_memories` / `merge_memories`；
- `agent_brain.py`：新工具 `find_similar_memories` 与 `merge_memories`；organize 的 prompt 要求**合并同义条目**；handle_miss 的 prompt 要求**建之前先查重，相似度 ≥ 0.75 就更新而不是新建**。

## Lead 修的一处

- `test_find_similar_returns_candidates_structure` 把候选顺序写死成第 0 位，而顺序由相似度得分决定 → 改为断言**包含关系**。实现无问题。

## 效果（待真链路复验）

- 单测覆盖了"创建前查重→不新建"与"合并同义条目"两条路径；
- **真链路复验待做**：跑一段闲聊，看记忆条数是否不再无界增长（此前实测：打个招呼 / 转个圈 ×3 / 过来 / 几点了 全部各建一条）。
