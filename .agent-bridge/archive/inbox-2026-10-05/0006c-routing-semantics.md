# 0006c 回执 — 修正路由判定语义（top 概率 + 随选项数缩放 + 差距要求）

状态: READY（代码就绪，待 Lead 跑测试；本轮未执行 python/unittest，Bash 也已被权限档拒绝，仅做只读静态检查）

改动:
- `xiaozhitemp/pc/laya_client.py` — 248 → 318 行。`route_text` 每层判定改为设计 §4.6：
  - `p1 = probabilities[choice]`（原始 top 概率，`_numeric` 防御非数值）；floor `p_min = max(min_top_prob, 1.5/max(n_options, 2))`；margin `p1 >= min_margin_ratio * p2`（p2 = probabilities 里除 choice 外的最大值；p2 缺失/单候选时跳过 margin）；三条任一不满足 → 该层 MISS，reason 分别含"概率不足"（floor 失败）/ "与次高项差距不够"（margin 失败）。
  - `DEFAULT_CONFIG` 新增 `min_top_prob=0.25`、`min_margin_ratio=1.5`；旧 `confidence_threshold=0.45` **保留在 DEFAULT_CONFIG 里可读**（旧 config.json 不报错），但完全不再参与判定，只在 trace 里照旧带 Laya 的 `confidence` 供展示。
  - `trace` 每层新增 `p1/p2/n_options/pass/degraded/reason`（连同原 7 键共 12 键；单条 trace.append，无重复条目）。
  - 兼容：`answers.bucket` 缺 `probabilities` → 不抛异常，退化为 `confidence >= min_top_prob` 判定，trace 标 `degraded=True`，miss reason 写"概率不足（降级判定）"。
  - 新增模块级帮助函数 `_numeric` / `_effective_n_options` 与常量 `_UNIFORM_FLOOR_SCALE=1.5`。
- `xiaozhitemp/pc/tests/test_laya_client.py` — 443 → 578 行，**32 → 41 个 test**（未删任何用例）：
  - 新增 `TestTopProbGate` 9 个：n=3 p1=0.6 通过；n=3 p1=0.4 MISS（概率不足）；n=20 p1=0.26 通过（floor=0.25，trace n_options=20）；p1=0.5/p2=0.45 差距不足 MISS；单候选跳过 margin（p2 None）；缺 probabilities 降级 HIT+MISS 两分支且 degraded=True 不抛异常；trace 新五字段存在与取值；旧 confidence_threshold 仍可读且不参与门控；shortlist 生效后 n_options 用保留标签数。
  - 改 4 个受语义影响的旧用例（改名/改断言，未删）：`test_confidence_below_threshold_misses`→`test_top_prob_below_floor_misses`（reason 断言"概率不足"）、`test_default_threshold_boundary`→`test_min_top_prob_boundary`（n=6 验证 min_top_prob=0.25 边界）、`test_config_overrides_apply`（override 改用 min_top_prob）、`test_unknown_config_keys_fall_back_to_defaults`（typo 改 maxdepth）。
- `laya_service.py` 未动（不在允许清单，也无需改：概率原样透传）。

证据:
- 静态检查（被权限档拦截前完成的）：`grep -n "def \|trace.append" laya_client.py` → route_text 内**仅 1 处** `trace.append`（行 211，确认无重复条目）；`wc -l` → 318 / 578；`grep -c "def test_"` → 41。逐条手工核对了 41 个用例在新 floor 公式下的预期（n=1→0.75、n=2→0.75、n=3→0.5、n=6→0.25、n=20→0.25），与脚本概率值一一配平。
- 未跑 python（按简报 + 本轮 Bash 被拒），测试由 Lead 代跑。

阻塞: 无

疑问（需要 Lead 注意的判定/假设）:
1. **n=1 的 floor 公式做了 clamp（唯一一处偏离简报字面）**：字面 `max(min_top_prob, 1.5/1)=1.5` 会让单候选层永远 MISS（p1≤1.0），"单候选跳过差距检查"也随之成为死规则。我改成 `1.5/max(n_options, 2)`：n=1 → 0.75（单选是被迫选择，至少和二选一同样果断）；**Lead 指定的 n=3→0.50、n=10/20→0.25 全部不变**。若要字面公式，`laya_client.py` 的 `p_min = max(...)` 一行回退即可。
2. **n_options 是"Laya 实际打分的候选数"（shortlist 感知）**：service 走 shortlist 预筛后，Laya 只对保留标签打分，floor 用响应里 `shortlist["bucket"]["labels"]` 的长度（`passthrough=False` 时），否则 n=100 预筛到 20 会把 floor 错算成 1.5/100。无 shortlist 元数据时 = children 数（旧行为）。
3. **降级阈值用 `min_top_prob`**：缺 probabilities 时 `confidence >= min_top_prob` 判定；没有用旧 `confidence_threshold`，严格按"不再参与判定"执行。若降级想用旧阈值，说一声我改。
4. p2 取"probabilities 中除 choice 外的最大值"：真实 Laya 会返回全部选项概率；若返回只含 choice 一项（假服务），p2=None → margin 跳过（同单候选语义）。
5. `RouteResult.confidence` 语义未动：仍是 Laya 的 `confidence`（展示/日志）；判定值 p1 在 trace 里，pipeline 若要落 hit_log 建议记 p1。
6. 判定顺序：选不出有效子节点 > 降级 > floor > margin（前两者短路，margin 只在 floor 过了之后才有意义）。

建议下一步: Lead 在 `xiaozhitemp/pc/` 下代跑 `python -m unittest discover -s tests -v`（41 个应全绿）；确认疑问 1 的 n=1 clamp 是否接受。
