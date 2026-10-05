# 0034 回执 — 逃生项阈值修正（两段判定，数据驱动）

状态: READY
（edit 档不能执行命令，测试由 Lead 代跑；robot/pc 下 `python -m unittest discover -s tests -v`）

## 改动（robot/pc/laya_client.py + config.example.json，仅 2 文件）
1. `DEFAULT_CONFIG["laya"]` 与 `config.example.json` 新增 **`none_override_min_prob`**（默认 **0.9**）；config.json 未动。
2. `route_text` 逃生项分支改为**两段判定**：
   - **段 1**：`p1(__none__) >= none_override_min_prob`（默认 0.9）→ 照旧 MISS，reason 文案不变（"选择了逃生项：不属于任何已有分类"）；缺概率（降级模式）视为未达阈值；
   - **段 2**：未达阈值 → `_pick_real_override(children, probabilities)` 从**真实子节点**里挑概率最高者改选，`chosen/choice/p1` 更新后**继续往下走**（下游层门槛与 judge_hit 守卫全部保留——入口放宽 ≠ 绕过校验）；probabilities 里没有任何真实节点有概率（含缺概率/只剩 __none__）→ 保持 MISS（reason 注明"没有真实候选有概率"），安全兜底。
   - trace 每层新增 `none_overridden`（是否被推翻）与 `none_p1`（逃生项概率，非逃生层为 None）。
3. 新增模块 helper `_pick_real_override(children, probabilities)`：跳过 `__none__`、非数值、不在本层子节点里的 label，取概率最大者；空 → None。stdlib only。

## 测试（test_laya_client.py 新增 7 例 ≥7，`TestNoneOverride`）
1. `__none__` p1=0.95 → MISS（阈值以上不推翻，reason 含"选择了逃生项"）；
2. p1=0.81 + forward 0.15 → 改选 forward 继续，trace[0] 记 `none_overridden=True`/`none_p1=0.81`，最终 HIT；
3. 同入口但输入「左转」→ 下游 judge_hit 反向覆盖守卫仍拦（MISS，reason 含 reverse_coverage_miss，且 none_overridden 仍 True）——证明改的是入口、没绕过守卫；
4. probabilities 只有 `__none__` → MISS（"没有真实候选有概率"）；
5. `none_override_min_prob=0.5` 可配置 → 0.81 也判 MISS；
6. **关键回归**：「再往前走一次」场景——root 上 motion 0.18 vs `__none__` 0.81，motion/forward 记忆 keywords=向前走,往前走,前进 → 改选 motion → 落 forward → keyword 子串放行 → 最终 **HIT**（path=motion/forward，修复前 MISS）；
7. 正常（非逃生）选择：trace 的 none_overridden=False、none_p1 为 None。

## 按新语义调整的既有断言
无——既有用例没有任何 `__none__` 场景；仅 `test_default_config_values` 结构快照加 `none_override_min_prob: 0.9` 一键（结构性必然）。

## 证据
无（edit 档禁止执行命令）。静态自查：门链改造后 `chosen/choice/p1` 在覆盖分支内更新，循环尾 `current = chosen["path"]` 语义不变；降级模式（缺概率）+ 逃生项 → 必 MISS（None 比较已防护）；`_merge_config` 白名单含新键；pipeline/agent_brain/memory_store/web 零改动。

阻塞: 无
疑问: 无
建议下一步: Lead 代跑全量 unittest；长程复测「再往前走一次」「转个圈给我看」两条例证——预期不再被 0.79~0.81 的逃生项抢走，且真正的新意图（0.95+）仍正确 MISS。
