# 0033 回执 — Laya 前置分流（fail-safe：默认 agent，正面证据充分才走便宜路径）

状态: READY
（edit 档不能执行命令，测试由 Lead 代跑；robot/pc 下 `python -m unittest discover -s tests -v`）

## A. laya_client.py（同批 questions，零额外往返）
- 每层 `questions` 在 bucket/need_agent 之外新增 **`kind` choice 问题**（同一批 /decide），criteria 四项原文照抄简报：`answer_only` / `action` / `remember` / `other`。
- 每层读取 `answers["kind"]`：choice + 该 choice 的 p1（缺概率时回落 confidence；无 kind 键 → ""/0.0）；**最后一层的值生效**。
- `RouteResult` 末尾新增 `kind: str = ""` 与 `kind_p1: float = 0.0`（带默认值，既有构造点不受影响）；trace 每层记 `kind`/`kind_p1`；四个深层返回（超最大深度/未通过/叶子无记忆/HIT）都把 kind/kind_p1 带出，与 need_agent 同款；"索引为空"（未调 Laya）保持默认值。
- 遵守 R3 教训：kind 只作为**证据**交给 pipeline，不在本层做任何分流决策。

## B. pipeline.py（fail-safe 分流）
- 新增模块常量 `PREROUTE_ACTION_CUES`（19 词，逐字取自简报：挥手/挥挥/招招/招手/前进/往前/后退/往后/左转/右转/转圈/停下/抬手/抬头/点头/摇头/伸手/举起/外展）。
- MISS 分支：**四条同时成立**才走便宜直答——`use_preroute` 开（默认 true）∧ `route.kind == "answer_only"` ∧ `route.kind_p1 >= preroute_min_prob`（默认 0.75）∧ 文本不含任何动作词 ∧ 非 `force_agent`。成立 → `reply.generate_with_fallback(text, memory=None, history=…)`、`route_reason="preroute_answer_only"`、`used_agent=False`；否则照常 agent（**默认分支**）。outcome 保持 "miss"（简报未要求新 outcome，用 route_reason 区分）。
- Laya 不可用（route is None）分支一行未动 → 照旧降级 agent，无新增失败模式。
- config：`DEFAULT_CONFIG` 与 `config.example.json` 加 `use_preroute`（true）/`preroute_min_prob`（0.75）；config.json 未动。

## 测试
- **test_laya_client.py** 新增 `TestPreRoute` 5 例（≥5）：kind 与 bucket/need_agent 同批（calls==2、questions 含三键、criteria 恰 4 项）；hit 时 kind/kind_p1 带回且 trace[0] 记录；MISS 也带回；RouteResult 默认 `""`/`0.0`；答案无 kind 键时默认空。`laya_answer` helper 加 kind/kind_p1 可选参数（不给则答案无 kind 键，既有用例不受影响）。
- **test_pipeline.py** 新增 `TestPreRouteDivert` 9 例（≥8）：answer_only+0.9+无动作词 → 走 LLM 不调 agent、reason=preroute_answer_only；p1 0.6<0.75 → 仍 agent；**answer_only 但含「挥挥手」→ 仍走 agent（一票否决，关键回归）**；kind=action / remember / other → 全走 agent；`use_preroute=false` → 全走 agent；force_agent → 走 agent；Laya 不可用 → 走 agent 且不抛。`miss_route` helper 加 kind/kind_p1 参数（既有调用不变）。

## 按新语义调整的既有断言（结构快照级，请复核）
1. `test_default_config_values`：+`use_preroute`/`preroute_min_prob` 两键；
2. `test_route_result_type_is_dataclass_fields`：字段清单 +`kind`/`kind_p1`。
均为新增字段/配置的结构性必然（同 0019/0022/0029 先例）。

## 证据
无（edit 档禁止执行命令）。静态自查：kind 问题与 bucket/need_agent 在同一 questions dict → 调用次数不变（测试断言 calls==2 验证）；`_merge_config` 白名单含两新键；既有 MISS 用例经 `miss_route()` 默认 kind="" → 一律 agent，行为与 0027 版本一致；R3 教训落实——分流只在 pipeline 侧做且需正面证据（kind=answer_only + 高置信），动作词一票否决在最外层。另：本轮检测到 laya_client.py 被 Lead 轮间修改（judge_hit 空 keyword 过滤修复），已基于最新版本追加并保留其修复。

阻塞: 无
疑问: 无
建议下一步: Lead 代跑全量 unittest；真机冒烟「今天天气怎么样」（应 preroute 直答 ~2s）与「帮我挥挥手」（应走 agent 不被误判）。
