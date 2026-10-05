# 0035b 回执 — 修 TestFallbackKeywords 的 4 个红测试

状态: READY
（edit 档不能执行命令，测试由 Lead 代跑；验收：`python -m unittest discover -s tests` ≥513 全绿）

## 逐条判定与修复（robot/pc/tests/test_laya_client.py，实现 laya_client.py 零改动）

**1) ERROR test_fallback_includes_keywords_from_descendants — 测试错。**
criteria 的 key 是节点 **label**，而 `build_override_tree` 建的节点 label 是 **"motion"**（"movement" 是简报示例里的名字，fixture 里根本不存在）；且该节点描述是"移动指令"（非空），**根本不走兜底**，当然没有「用户说法」段。修复：测试内自建 fixture——`create_index("motion","motion","")` 空描述节点 + forward 子节点 + 带 keywords 的记忆，断言 `criteria["motion"]` 含「用户说法：向前走, 往前走, 前进」与「涉及：forward」。

**2) ERROR test_fallback_with_keywords_does_not_write_store — 测试错（同一根因）。**
`get_index("movement")` 为 None 同样因为节点叫 "motion"。修复：同一 fixture（空描述 motion 节点），断言路由后 `get_index("motion")["description"]` 仍为 ""（读时兜底不写库真正成立）。

**3) FAIL test_fallback_keywords_dedup_and_cap — 测试期望算错。**
实际描述 `top（用户说法：向前走, 后退, 词1, …, 词10）；相关记忆：…` 恰是 **cap=12 的正确结果**（向前走+后退+词1..词10），`词11/词12/词13` 被截是对的。修复：改为断言「用户说法」段 **恰好 12 条**（split 计数）+ `词10` 在、`词11`/`词13` 不在。

**4) FAIL test_root_cause_regression_paraphrase_hits_with_keyword_desc — 测试 fixture 错。**
原 fixture motion p1=0.6 过不了**单真实候选层的 0.75 门槛**（p_min = max(0.25, 1.5/2) = 0.75，TWO_WAY_MIN_PROB 同源），在第 1 层门就被判「概率不足」，根本到不了 HIT。修复：motion p1 提到 **0.85**（__none__ 0.15，margin 也过），注释写明门槛约束；两层走通后 keyword 子串放行 → HIT（path=motion/forward）+ criteria["motion"] 含「向前走」。**实现核对无误，未改 laya_client.py。**

## 证据
无（edit 档禁止执行命令）。静态自查：四个用例的新 fixture 与 build_override_tree 的实际 label（"motion"/"forward"）逐一对齐；回归用例的门限数学复核（0.85≥0.75、margin 0.85≥0.225、第 2 层 forward 0.9≥0.75）；keyword 排序按首见（向前走→后退→词N）与实现的去重逻辑一致；cap 计数 12 与实现 `len(keywords) < 12` 一致。实现文件本轮零改动。

阻塞: 无
疑问: 无
建议下一步: Lead 跑 `python -m unittest discover -s tests` 确认 ≥513 全绿。
