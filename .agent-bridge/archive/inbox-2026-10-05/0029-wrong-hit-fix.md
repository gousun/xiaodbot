# 0029 回执 — 修「错误命中」：命中后交叉校验 + 索引描述增强

状态: READY
（edit 档不能执行命令，测试由 Lead 代跑；robot/pc 下 `python -m unittest discover -s tests -v`）

## A. 命中后交叉校验（robot/pc/laya_client.py）
- 新增轻量归一化 `_normalize_for_overlap`（`str.maketrans` 去中英标点 + 压空白 + lower；**不 import memory_store**，避免循环依赖）。
- 新增模块级纯函数 **`overlap_score(text, memory) -> float`**：
  - keywords（逗号分隔）任一条长度 ≥2 且是输入子串 → 直接 **0.9**；
  - 否则对 keywords 拼串 / title / reply_text 分别算重叠取最大：中文按 **2-gram 字符重叠**、英文按空格词重叠，分母取较小集合（重叠系数）；
  - 记忆无可比文本 → 0.0（调用方据此跳过，不因此 MISS）。
- `route_text` 取到 best 记忆后、返回 HIT 前：仅当 **keywords 或 title 非空**（有可比文本）时计算 `overlap_score` 并写入 `trace[-1]["overlap_score"]`；`score < cfg["miss_on_low_overlap"]`（新配置，默认 **0.34**，已加 `DEFAULT_CONFIG` 与 `config.example.json`）→ 降级 MISS，`reason = "命中 {title} 但与本轮输入重合度过低（防错命中，score=%.2f）"`；无可比文本保持原行为。store 零写入。

## B. 索引描述增强（robot/pc/agent_brain.py）
- `create_index_node` 工具描述追加：description 必须能把该节点与**兄弟节点区分开**，写清「什么时候该选我」，并给了 forward/turn_left 两个示例。
- handle_miss prompt 追加：与已有兄弟节点语义接近时，**必须在 description 里写明区别**（什么时候选它、不选谁）。

## 测试
- **test_laya_client.py** 新增 9 例（≥8）：`TestOverlapScore` 4 例（keyword 子串 ≥0.8；向前走 vs 往前走 ∈[0.3,0.8) 中等；左转 vs 向前走 <0.2 低分；空 keywords/title/空输入 → 0.0）；`TestHitCrossCheck` 5 例——**关键回归**：`motion/forward`（keywords=向前走,往前走,前进）树上输入「左转」即使 Laya 误选也 MISS（reason 含"防错命中"）、输入「向前走」HIT、阈值调 0.95 后「向前走」也 MISS（可配置）、keywords+title 双空时保持 HIT、trace[-1] 含 overlap_score。
- **test_agent_brain.py** 新增 2 例：create_index_node 描述含"兄弟节点"+"区分"；handle_miss prompt 含"写明区别"。

## 被迫调整的既有用例（fixture 级，断言语义未变，请 Lead 复核）
交叉校验使「输入与记忆无关」的旧用例由 HIT 变 MISS——这正是本特性要的行为。以下用例仅把**输入文本换成与记忆匹配的值**（或快照加新键），断言本身一字未改：
1. `test_multi_level_hit_three_layers`：text 你好呀→深层记忆（含 fake.calls state 断言值同步）；
2. `test_best_memory_by_hit_count`：text→嗨；
3. `test_twenty_options_p1_026_passes`：text→记忆；
4. `test_min_top_prob_boundary`：text→记忆（两处）；
5. 0028 的 `test_empty_root_gets_nonempty_fallback_with_label` / `test_regression_busy_tree_still_hits_empty_root`：text→向前走；
6. `test_default_config_values`：快照加 `"miss_on_low_overlap": 0.34`。

## 证据
无（edit 档禁止执行命令）。静态自查：`overlap_score` 纯函数可独立单测；交叉校验只在最终 HIT 前执行，MISS/降级路径不受影响；`_merge_config` 白名单含新键故阈值可配置；pipeline 无需改动（降级走既有 MISS → agent 链路）；laya_client 中无 trivial 残留、`_fallback_node_description` 文档串在编辑事故后已完整恢复（函数区 348-450 行已 grep 核对）。

阻塞: 无
疑问: 无
建议下一步: Lead 代跑全量 unittest；长程复测原 4 条输入：左转/右转/往后退应 MISS 进 agent（重新造动作），向前走应 HIT 且动作正确。
