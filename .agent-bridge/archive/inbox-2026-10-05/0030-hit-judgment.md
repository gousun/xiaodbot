# 0030 回执 — 命中判别升级：双向覆盖 + 互斥守卫 + Laya 同义复核

状态: READY
（edit 档不能执行命令，测试由 Lead 代跑；robot/pc 下 `python -m unittest discover -s tests -v`）

## A. 确定性判别（robot/pc/laya_client.py）
- 新增 `_HIT_GUARD_GROUPS`（11 个互斥组）：方向 前/后/左/右 4 组、部位 手/头 2 组、动作 停/转圈/挥手/点头/抬头 5 组，同组内近义、跨组互斥。
- 新增 **`judge_hit(text, memory, *, overlap_threshold=0.34) -> (bool, reason)`**，规则按序：
  1. **正向覆盖**：keywords 任一条（≥2 字）是输入子串 → `(True, "keyword_substring")`；
  2. **反向覆盖**（仅当记忆有 keywords）：输入命中某互斥组的词而记忆 keywords+title+reply 文本里一个同组词都没有 → `(False, "reverse_coverage_miss")`——部位互斥覆盖"把头抬起来 vs 抬手/举手"这类跨部位串线；keywords 为空则跳过此条退回兜底（按简报）；
  3. **兜底**：`overlap_score < overlap_threshold` → `(False, "low_overlap")`，否则 `(True, "overlap_pass")`；空输入放行（`"empty_input"`）。
- `overlap_score`/归一化函数原样保留（成为第 3 层兜底）。

## B. Laya 同义二次复核（laya_client.py）
- `route_text`：judge_hit 放行后调 `_same_intent_probe(text, memory, cfg)`——`/decide` 单问题 `same_intent`（same/not_same），state 拼「用户这句话/记忆标题/记忆关键词/记忆动作(label)」；same 侧概率 < `cfg["same_intent_min_prob"]`（默认 0.6）→ MISS `reason="laya_same_intent_reject"`；**复核抛异常/关闭/判不出 → 返回 None 按放行**（服务挂了不废命中）。
- 配置：`DEFAULT_CONFIG` 与 `config.example.json` 新增 `use_same_intent_check`（true）、`same_intent_min_prob`（0.6）；config.json 未动。
- trace：命中级新增 `judge_reason`（判别原因）与 `same_intent_p1`（复核运行时）。
- **laya_service.py 未改**：复核走既有 `/decide` 端点，无需新端点。

## 测试（新增 15 例 ≥14）
- `TestJudgeHit` 9 例：keyword_substring 放行（向前走）；左转 → reverse（方向组）；后退 对"后退"放行/对"前进"拒绝；**部位互斥**（把头抬起来 vs 抬手/举手）；**0029 误伤修复**（跟我挥挥手 → keyword_substring）；无已知动作词走 overlap_pass；keywords 空 → low_overlap（非 reverse）；停下 vs 前进拒绝；空输入放行。
- `TestSameIntentProbe` 6 例：same 0.9 → HIT 且 trace.same_intent_p1=0.9；not_same 0.85 → MISS laya_same_intent_reject；复核抛 LayaError → 仍 HIT；`use_same_intent_check=false` → 不调用（calls==2 且 trace 无键）；probe state 携带输入/标题/关键词上下文；判不出 → 容错放行。

## 按新语义调整的既有用例（fixture/理由字段级，断言意图未变，请复核）
1. `test_wrong_input_misses_even_when_laya_picks_forward`（0029）：左转的拒绝理由从 low_overlap 变 **reverse_coverage_miss**（互斥守卫先于 overlap 命中），断言同步 + 加 judge_reason 断言；
2. `test_trace_records_overlap_score` → 更名 `test_trace_records_judge_reason`（trace 记 judge_reason）；
3. `test_threshold_configurable`：keyword 子串现在先于阈值放行，改用无子串的「朝前走」验证阈值可调；
4. `test_memory_without_comparable_text_not_missed` → 更名 `test_memory_without_keywords_falls_back_not_reverse_rejected`（keywords 空时仍可能被兜底拦，但理由不是 reverse）；
5. `test_single_level_hit`/`test_multi_level_hit_three_layers`：HIT 前多一次探针调用，calls 1→2、3→4（脚本耗尽抛 AssertionError 被探针容错捕获）；
6. `test_default_config_values`：快照加 `use_same_intent_check`/`same_intent_min_prob`。

## 证据
无（edit 档禁止执行命令）。静态自查：`_merge_config` 白名单含两新键；探针在 judge 放行后才调用、拒绝路径零额外调用；探针 `except Exception` 覆盖 FakeDecide 的 AssertionError（脚本耗尽），既有 HIT 用例全部安全放行；pipeline/agent_brain/memory_store/web 零改动；laya_service.py 无需新端点。

阻塞: 无
疑问: 无
建议下一步: Lead 代跑全量 unittest；长程复测 24 轮对话，重点看：左转/右转/往后退不再串线、跟我挥挥手恢复命中、命中率是否从 2/24 回升。
