# 0036 回执 — 单候选门槛修正（n=2 改用相对逃生项占优）

状态: READY
（edit 档不能执行命令，测试由 Lead 代跑；robot/pc 下 `python -m unittest discover -s tests -v`）

## 改动
### A. robot/pc/laya_client.py
1. `DEFAULT_CONFIG["laya"]` 新增 **`two_way_min_prob`**（默认 **0.55**）与 **`two_way_margin_ratio`**（默认 **1.2**）；删除模块常量 `TWO_WAY_MIN_PROB=0.75`；config.example.json 同步两键；config.json 未动。
2. 门链重排（NONE 两段判定 → chosen 无效 → degraded → **two_way** → p1<p_min → margin → pass）：
   - `two_way = len(children) == 1`；`p_none = probabilities.get(__none__)`（取不到 → None）；
   - **n=2 走 two_way 分支**：`p1 >= two_way_min_prob(0.55)` **且** `p1 >= two_way_margin_ratio(1.2) × p_none`（p_none 取不到按 0）才通过；不满足 → reason「仅一个真实候选且相对逃生项占优不足（p1=… < max(0.55, 1.2×p_none=…)）」；
   - **n>2 完全不变**：仍走 `p1 < p_min`（含 1.5/n 项）与 margin 检查；
   - degraded（缺概率）分支优先级在 two_way 之前，行为不变。
3. trace 每层新增 `two_way`（bool）与 `p_none`（float|None）。

### B. 明确未动（按简报 B）
反向覆盖 `reverse_coverage_miss`、重叠度 `low_overlap`、同义复核 `laya_same_intent_reject`、逃生项 `none_override_min_prob`/`none_fallback_min_prob` 两段判定——全部原样。

## 测试（test_laya_client.py 新增 8 例 ≥8，`TestTwoWayGate`）
1. p1=0.60/p_none=0.40 → 通过（0.60≥0.55 且 0.60≥0.48）→ HIT，trace 记 two_way=True/p_none=0.40；
2. p1=0.50/p_none=0.45 → 不通过（<0.55）；
3. p1=0.60/p_none=0.55 → 不通过（0.60<0.66 相对占优不足）；
4. 无逃生项概率 → 相对项按 0，只看 0.55 → 通过；
5. 阈值可配置：`two_way_min_prob=0.9` → 同样输入 0.60 变不通过；
6. **n>2 不受影响**：3 真实候选（n=4）下 0.40 过 floor（0.375）但 margin 不足 → 仍 MISS「差距不够」，且 trace two_way=False；
7. trace 含 `two_way` 与 `p_none`；
8. **关键回归**：单候选 motion/forward（keywords 含 向前走）+ 逃生项，p1=0.63/p_none=0.30，输入「向前走」→ 两层都过（0.63≥0.55 且 0.63≥0.36）→ 最终 **HIT**（修复前被 0.75 拦死）。

## 按新语义调整的既有用例（单候选相关，简报允许）
`test_single_option_skips_margin_check`：0.8 用例断言不变（仍 HIT，加 two_way/p_none 断言）；0.6 用例由「MISS+0.75 文案」改为「HIT」（新语义下无逃生概率→只看 0.55），相对占优不足的反例挪到 TestTwoWayGate。

## 证据
无（edit 档禁止执行命令）。静态自查：门链曾因编辑事故短暂丢失 margin 分支头，已当场修复并通读 300-326 行核对完整顺序（NONE→chosen→degraded→two_way→p_min→margin→pass）；two_way 分支只在 `len(children)==1` 触发，n>2 的 p_min/margin 行为零变化；下四道闸（reverse/low_overlap/同义复核/none 地板）零改动；`_merge_config` 白名单含两新键；pipeline/agent_brain/memory_store/web 零改动。

阻塞: 无
疑问: 无
建议下一步: Lead 代跑全量 unittest；重放诊断里 p1=0.62~0.68 的那些轮——预期单候选层不再报「概率不足 <0.75」，命中率回升且无新增错误命中（四道闸仍在）。
