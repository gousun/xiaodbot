# 0036b 回执 — 修 TestTwoWayGate 的 3 个红测试（全为 fixture 问题）

状态: READY
（edit 档不能执行命令，测试由 Lead 代跑；验收：`python -m unittest discover -s tests` ≥521 全绿）

## 逐条判定与修复（robot/pc/tests/test_laya_client.py，实现 laya_client.py 零改动）

**1) FAIL test_multi_candidate_unaffected — 测试错（少算一层树）。**
fixture 建的是两层树：root→top（单候选，n=2，**走 two_way**）→ top 下的 a/b/c（3 真实候选，n=4，**走原 p_min+margin**）。原脚本只在第 1 层给了 `choice="a"`，而第 1 层的真实子节点是 `top` → "未能选出有效子节点"，根本没进到差距检查。修复：补第 1 层答案 `top 0.9`（过 two_way），第 2 层 `a 0.40`（p2=0.35 → 差距不足 MISS）；断言改为 trace[0].two_way=True（单候选层）、trace[1].two_way=False（n=4 原逻辑），验证意图不变。

**2) FAIL test_no_escape_prob_only_absolute_floor — 测试错（脚本不足树层数）。**
`build_single_child_tree` 是两层（motion→forward），脚本只给 1 条 → 第 2 层 decide 时 `FakeDecide ran out of scripted results`。修复：补第 2 层 `forward 0.60`；两层的 p_none 都是 None（相对项按 0）→ 只按 0.55 绝对门槛判 → HIT，`trace[0].p_none is None` 断言保留。

**3) FAIL test_trace_has_two_way_and_p_none — 测试错（同上）。**
同一棵两层树只给 1 条脚本。修复：补第 2 层 `forward 0.63`（p_none=0.30）；断言 `trace[0]` 含 two_way/p_none 且 p_none==0.30 不变。

## 实现核对结论
Lead 已自行修掉 0036 的真 bug（two_way 分支缺 else 导致 passed 未赋值），当前实现门链完整：NONE 两段判定 → chosen 无效 → degraded → two_way（n=2）→ p_min（n>2）→ margin → pass；本轮 **laya_client.py 零改动**。

## 证据
无（edit 档禁止执行命令）。静态自查：三个用例的脚本层数与各自 fixture 的实际树深逐一对齐（2 层树 = 2 条路由答案；第 1 层失败的用例只需 1 条）；test_multi_candidate 的两层数学分别复核（0.9≥0.55/0.12 与 0.40≥0.375 但 0.40<0.525）；其余 TestTwoWayGate 用例（fail 两例、thresholds、key_regression、pass_relative）脚本层数本已匹配，未动。

阻塞: 无
疑问: 无
建议下一步: Lead 跑 `python -m unittest discover -s tests` 确认 ≥521 全绿。
