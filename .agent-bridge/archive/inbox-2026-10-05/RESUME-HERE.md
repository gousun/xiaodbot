# 等待 zcode：当前精确状态（Lead 交接）

- 恢复点时间: 2026-10-05（zcode 额度 04:05:38 恢复后继续）
- 单测: **565 tests — OK**；提交 `(见 git log 最新)`

## 本轮已完成的（含验证）

1. **重启 Laya 服务成功**（48s 起来，`/health` ok）；
2. **修好 `/embed` 的编码器调用**（原实现把 numpy 数组误判成 non-list vector → 400）：
   `laya_service.py` 里先 `.tolist()` 归一化再校验；
   **验证**: `ok=True dim=1024`，`cos(往前走, 往前挪一点)=0.881`；
3. **发现编码器没有区分度（关键）** —— 实测余弦全挤在 0.80~0.93：

```text
往前走(正确)         vs 移动记忆 = 0.886
往前挪一点(正确)      vs 移动记忆 = 0.912
今天天气怎么样(无关)   vs 移动记忆 = 0.877   ← 和正确答案一样高
完全无关的一句话测试(无关) vs 移动记忆 = 0.901   ← 比正确答案还高
```
   → **绝对分数不能做命中决定**，只能排序取候选；
4. 已把 `semantic_hit_score` 默认改为 **1.01**（不可达）强制走 LLM 精排，并在 `pipeline.py` 写了详细原因注释；3 个依赖 0.86 默认值的测试改为**显式传参**（保留对该捷径的覆盖）；
5. 效果: **误命中已修复**（今天天气怎么样 → 正确走 agent）；

## 当前卡点（下一件事）

- 「往前挪一点」**仍未命中**，原因在 LLM 精排层，不在召回层：
  - 召回层正常：`shortlist_memories("往前挪一点")` 返回 1 个候选，score=0.9117（title=向前走）✅
  - 精排层：Lead 探针报 `TypeError: judge_same_intent() got an unexpected keyword argument 'config'`
    → **说明该函数的签名与文档/预期不符**，pipeline 里的调用方式可能也有问题，需要先读它的真实签名；
- 排查脚本: `.agent-bridge/tmp/layer_probe.py`（已写好，改掉 config 参数即可直接跑）；

## 恢复后的顺序

1. 读 `llm_reply.judge_same_intent` 的真实签名与 pipeline 的调用点，修通精排层；
2. 跑 `layer_probe.py`：期望「往前挪一点」被 LLM 判为 same、「今天天气怎么样」判为 none；
3. 跑 `semantic_probe.py`：期望前者命中、后者不命中（**两者都对才算通过**）；
4. 跑 `multirep.py` 三轮重复出对比表；
5. 额度恢复后把可并行任务交回 zcode。
