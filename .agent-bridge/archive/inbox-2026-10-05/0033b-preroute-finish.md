# 0033b 回执 — 收尾 0033：修 2 个失败，回到全绿

状态: READY
（edit 档不能执行命令，测试由 Lead 代跑；验收：`python -m unittest discover -s tests` ≥496 全绿）

## 第 2 个失败的判定与修复（test_laya_client.py:899）
- **判定：实现没问题，是测试断言错**。读实现确认：`kind` 与 bucket/need_agent 在**同一个 questions dict、同一次 `self.decide()`** 里发送（route_text 每层只调一次 decide），没有额外调用。
- 实际 3 次调用的构成：**2 层路由（greeting→hello）+ 1 次 0030 同义复核探针**（judge_hit 放行后 `_same_intent_probe` 会再 decide 一次，脚本耗尽抛 AssertionError 被容错捕获 → 放行）。该树的 fixture 本来就会产生第 3 次调用，与 kind 无关。
- 修复：断言 `len(self.fake.calls) == 3`，注释改写为准确解释；并加强验证——前 2 次路由调用**各自同时携带** bucket/need_agent/kind 三键（这才是"同批"的证明），第 3 次调用 questions 只含 same_intent、不含 kind（证明它是探针而非 kind 调用）。

## 第 1 个失败的修复（test_pipeline.py:705）
- `test_action_word_vetoes_preroute` 里 `self.assertEqual(reply.calls, [])` 引用了未定义的 `reply`（FakeReply() 被内联传参）。修复：`reply = FakeReply()` 提出变量。同时把断言补完整，确保它真的在验证「含动作词 → 不走 LLM 直答」：agent.miss_calls==1（走了 agent）、reply.calls==[]（直答零调用）、hit=False、used_agent=True、route_reason=="索引为空"。

## 四道闸核对（0033 验收标准，均已实现且有对应测试）
实现位置：`pipeline.py` process() MISS 分支的 `use_answer_only` 布尔式（228-237 行附近）+ 模块常量 `PREROUTE_ACTION_CUES`（19 词）：
1. `route.kind == "answer_only"` → 测试 `test_kind_action/remember/other_goes_to_agent`（非 answer_only 一律 agent）；
2. `route.kind_p1 >= laya.preroute_min_prob`（默认 0.75）→ `test_answer_only_goes_to_llm_not_agent`（0.9 放行）+ `test_answer_only_low_prob_still_agent`（0.6 拦下）；
3. **动作词一票否决**（PREROUTE_ACTION_CUES 任一子串命中即否决）→ `test_action_word_vetoes_preroute`（本轮修复）；
4. `force_agent` 为假 → `test_force_agent_beats_preroute`。
附加两条 fail-safe：`use_preroute=false` → `test_use_preroute_false_always_agent`；Laya 不可用（route is None）→ 既有降级分支走 agent 且不抛 → `test_laya_unavailable_still_agent_no_raise`。
配置：`DEFAULT_CONFIG` 与 `config.example.json` 均已有 `use_preroute`（true）/`preroute_min_prob`（0.75）（0033 已落），config.json 未动。

## 改动文件
- `robot/pc/tests/test_pipeline.py`：修 NameError（1 处）+ 断言补强。
- `robot/pc/tests/test_laya_client.py`：calls 断言 2→3 + 注释改写 + 三键/探针逐调用验证（1 处）。
- `robot/pc/laya_client.py` / `robot/pc/pipeline.py`：**零改动**——读实现确认 kind 已同批、四道闸已接完，无需动。

## 证据
无（edit 档禁止执行命令）。静态自查：两个失败的原因均与当前代码逐行核对（NameError 变量名、FakeDecide 调用计数含探针）；kind 同批判断基于 laya_client.py 188-203 行（单一 questions dict + 单次 decide）与 252-269 行（trace 同批记录）；其余 494 个测试无涉及。

阻塞: 无
疑问: 无
建议下一步: Lead 跑 `python -m unittest discover -s tests` 确认 ≥496 全绿。
