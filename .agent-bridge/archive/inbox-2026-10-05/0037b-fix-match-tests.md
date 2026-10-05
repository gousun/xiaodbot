# 0037b 回执 — 修 TestMatchMemoryExact 的 2 个红测试（fixture 自相矛盾）

状态: READY
（edit 档不能执行命令，测试由 Lead 代跑；验收：`python -m unittest discover -s tests` ≥540 全绿）

## 逐条判定与修复（robot/pc/tests/test_memory_store.py，实现 memory_store.py 零改动）

**1) FAIL test_input_equals_title_hits — 测试错（fixture 与断言矛盾）。**
用例意图是「输入与 title 完全相等 → 以 **title** 命中」，但 setUp 的 forward 记忆 keywords 里也有「向前走」——输入「向前走」时 keyword 与 title **同分（3=3）**，实现按"keyword 先占位、严格大于才替换"返回 `source="keyword"`，`source=="title"` 断言必红。实现行为正确（brief 规则：多候选取最高分、同分稳定），错在 fixture 让 keyword 搭了便车。修复：改用**无 keywords** 的独立记忆（title「向前走呀」，4 字 > forward keyword 的 3 字）→ title 以更高分胜出，四个断言（id/source=title/matched）全部成立且意图不变。

**2) FAIL test_empty_keywords_and_title_mismatch_returns_none — 测试错（fixture 建反）。**
用例意图是「keywords 为空 + title 不匹配 → None」，但输入用了「向前走」——setUp 的 forward 记忆 title/keywords 恰恰就是「向前走」，匹配成功是完全正确的行为。修复：输入改为「你好呀」（与 forward 的 title/keywords 都不匹配），并保留 keywords 为空的闲聊记忆（title 问好也不含输入）——两条记忆都必须 None，验证意图不变。

## 实现核对结论
两个失败均非实现问题：返回值与 0037 规则逐条吻合（keyword/title 打分、同分稳定、无匹配 None），**memory_store.py 零改动**。

## 证据
无（edit 档禁止执行命令）。静态自查：修复后的打分推演——用例 1：forward keyword 3 分先占位、greeting title 4 分严格更大替换（同分稳定逻辑未被破坏）；用例 2：两条记忆对「你好呀」的全部匹配路径（keyword 子串 / title 相等 / 双向包含）逐一排除。其余 9 个 TestMatchMemoryExact 用例未动。

阻塞: 无
疑问: 无
建议下一步: Lead 跑 `python -m unittest discover -s tests` 确认 ≥540 全绿。
