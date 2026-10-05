# 0022 回执 — 确定性寒暄判定替换 Laya noul

状态: READY
（edit 档不能执行命令，测试由 Lead 代跑；robot/pc 下 `python -m unittest discover -s tests -v`）

## 改动

### robot/pc/pipeline.py（A + B）
1. 新增模块常量 `ACTION_CUES`（26 词，简报清单去重——"停下"原文重复）/`GREETING_WORDS`（14 中文 + hi/hello/hey）/`MEMORY_CUES`（6 词）与 `GREETING_MAX_LEN=12`、`QUESTION_MAX_LEN=30`。
2. 新增纯函数 `is_trivial_input(text) -> (bool, rule)`，按序：动作线索词一票否决 →(False,"action_cue")；招呼词且去空白 ≤12 字 →(True,"greeting")；？/? 结尾 ≤30 字且无记忆线索 →(True,"simple_question")；其余/空串/纯空白 →(False,"default_agent")。子串匹配不分词，英文统一 lower。
3. MISS 分支改用 `is_trivial_input(text)` 分流：真 → `reply.generate_with_fallback(text, memory=None, history=…)`，`outcome="miss_trivial_llm"`、`route_reason="miss_trivial_llm:"+rule`、`used_agent=False`；假 → 走 agent（原状）。`force_agent=True` 仍优先 agent；laya_unavailable 分支未动。
4. **空索引短路同步修掉**：判定不依赖 Laya，空索引 MISS（"索引为空"）同样按规则分流——「你好呀」不再 13.8s 走 agent。
5. `use_laya_trivial`（config `laya` 段，pipeline 侧 `.get()` 读取）：为真时 Laya 判定作**二次确认**——确定性判寒暄但 `route.trivial=False` → 仍走 agent；两者都真才算寒暄。

### robot/pc/laya_client.py
1. `DEFAULT_CONFIG` 新增 `"use_laya_trivial": False`（带 0022 注释）。
2. `route_text` 仅当 `cfg["use_laya_trivial"]` 为真才把 `trivial` noul 问题**随同一批** questions 发出（无额外调用）；关闭时不发也不读答案——`RouteResult.trivial` 恒 False、`trace.trivial_prob` 记 0.0。`TRIVIAL_INSTRUCTIONS`、阈值逻辑保留。

### robot/pc/tests/test_pipeline.py（新增 15 例 ≥14）
- `TestIsTrivialInput` 8 例：动作线索否决（挥挥手/往前开/左转/抬头 4 词）；纯招呼（你好/在吗/早上好/您好呀）；招呼词超 12 字 → default_agent；简单提问（今天天气怎么样？/你叫什么名字？）；问句含"我叫" → default_agent；无标点陈述 → agent；空串/纯空白 → agent；英文 lower（Hi/HELLO → greeting）。
- `TestTrivialDeterministicDivert` 7 例：**空索引+"你好呀"→ 走 LLM 不调 agent（route_reason=miss_trivial_llm:greeting）**；**空索引+"往前开"→ 走 agent**；route_reason 带规则名（greeting/simple_question 各一）；force_agent 优先；`use_laya_trivial=true` 二次确认（Laya 否→agent，Laya 是→LLM）；默认关闭时确定性单独生效；hit_log outcome 仍为 miss_trivial_llm。

### robot/pc/tests/test_laya_client.py
- `TestTrivial` 按新语义调整（全部 trivial 相关，简报明示允许）：Laya 侧用例统一加 `config={"use_laya_trivial": True}`；新增 `test_laya_trivial_disabled_by_default`（默认不发 trivial 问题、答案给 0.9 也恒 False、trivial_prob=0.0）；类内其余 8 例语义不变。
- `test_default_config_values` 结构快照加 `"use_laya_trivial": False`。

## 被迫调整的既有断言（全部 trivial 相关，请 Lead 复核）
1. `test_default_config_values`：DEFAULT_CONFIG 新键的结构性快照，必须同步（同 0019 先例）。
2. 0019 的 `test_miss_trivial_routes_to_reply_not_agent`：`route_reason` 断言 "miss_trivial_llm" → "miss_trivial_llm:greeting"（B 节明确 route_reason 要带规则名）。
3. `test_no_laya_client_still_degrades_to_agent`：原用「你好」+空索引断言走 agent——**这正是 0022 要改掉的行为**；输入换成非寒暄「讲个笑话」，保留其本意（无 laya 客户端也能降级、不抛、到达 agent）。
4. `TestTrivial` 各用例补 `use_laya_trivial=True`（新语义下 Laya 侧默认关闭）。

## 证据
无（edit 档禁止执行命令）。静态自查：`is_trivial_input` 无状态纯函数可独立单测；既有非 trivial 用例全部核对——「讲个笑话」「往前开」类输入仍走 agent，HIT 路径不受影响（分流只在 MISS 分支），test_laya_client 其余类（RouteHit/Trace/Shortlist/TopProbGate）不受 trivial 开关影响；pipeline `_normalize_config` 原样透传 laya 段新键。

阻塞: 无
疑问: `use_laya_trivial` 未加进 config.example.json（本轮允许文件清单没有它）；是否补录请 Lead 定。
建议下一步: Lead 代跑全量 unittest；真机冒烟「你好呀」（索引空/非空各一次）确认走 LLM、延迟 2~4s，再冒烟「跟我挥挥手」确认仍走 agent 建动作。
