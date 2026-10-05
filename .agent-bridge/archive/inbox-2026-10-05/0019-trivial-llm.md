# 0019 回执 — 寒暄/简单询问 MISS 直走 LLM

状态: READY
（edit 档不能执行命令，测试由 Lead 代跑；跑法：robot/pc 下 `python -m unittest discover -s tests -v`）

## 改动

### robot/pc/laya_client.py（A + C）
1. `DEFAULT_CONFIG` 新增 `"trivial_llm_threshold": 0.5`（带注释）。
2. 新增 `TRIVIAL_INSTRUCTIONS`（原文照抄简报）；`route_text` 每层的 `questions` 在 `bucket`/`need_agent` 之外新增 `"trivial": {"type": "noul", ...}`，**同一批 /decide 调用**，无额外请求。
3. `RouteResult` 末尾新增 `trivial: bool = False`（带默认值，既有构造点不受影响）。
4. 每层读取 `answers["trivial"]["noul"]`，`>= cfg["trivial_llm_threshold"]` 置 `trivial=True`；`trace` 每层新增 `"trivial_prob"` 字段。
5. 4 处 RouteResult 返回（超最大深度 / 未通过 / 叶子无记忆 / HIT）都把 `trivial` 带出，与 `need_agent` 同款处理；"索引为空"（未调 Laya）保持默认 False。
6. 模块 docstring 的 questions 描述同步（choice + need_agent/trivial noul）。

### robot/pc/pipeline.py（B）
- MISS 分支改为二分：`route.trivial and not force_agent` → 走 `reply.generate_with_fallback(text, memory=None, history=...)`（history 用显式传入或 `_recent_history` 库内历史），`outcome`/`route_reason` 记 `"miss_trivial_llm"`，`used_agent=False`，不碰 agent；否则维持原 agent 路径。`force_agent=True` 优先走 agent；`laya_unavailable` 降级分支一行未动；`ProcessResult` 未加字段。模块 docstring 的 outcome 枚举同步加了 `miss_trivial_llm`。

### robot/pc/config.example.json（C）
- `laya` 段新增 `"trivial_llm_threshold": 0.5`（此项是简报 C 节明确要求的第 5 个交付文件，不在"4 个"清单里但为简报要求）。config.json 未动。

### robot/pc/tests/test_laya_client.py（D，新增 8 例 ≥5）
- `laya_answer()` helper 新增 `trivial: float = 0.0` 参数（answers 里带 `trivial` noul；默认 0.0，既有用例行为不变）。
- 新增 `TestTrivial` 8 例：①trivial 问题与 bucket/need_agent 同批（`len(fake.calls)==1`、questions 含三键）；②低概率 MISS + trivial 0.9 → `result.trivial is True`；③trivial=0.5 恰等于阈值 → True（>=）；④0.3 → False；⑤`trivial_llm_threshold=0.95` 覆盖配置 → 0.9 变 False；⑥两层走到叶子无记忆 MISS，trivial 仍带出；⑦`trace[0]["trivial_prob"]==0.77`；⑧`RouteResult` 不传 trivial 默认 False。
- **两处既有断言被迫同步扩展**（详见"疑问"）：`test_route_result_type_is_dataclass_fields` 字段清单末尾加 `"trivial"`；`test_default_config_values` 期望字典加 `"trivial_llm_threshold": 0.5`。断言语义（字段顺序、默认值集合）保持并扩展，是简报要求的字段/配置新增的结构性必然，否则必红。

### robot/pc/tests/test_pipeline.py（D，新增 7 例 ≥5）
- `miss_route()` helper 新增 `trivial: bool = False` 参数（既有调用不变）。
- 新增 `TestTrivialLlmDivert` 7 例：①MISS+trivial → `agent.miss_calls==[]`、reply 恰 1 次、memory=None、`route_reason=="miss_trivial_llm"`、used_agent/hit 均 False；②MISS+非 trivial → 照旧 agent、reply 0 次；③`force_agent=True`+trivial → 仍走 agent；④显式 history 原样传给 reply；⑤无显式 history 时传库内近期对话（排除本轮 user）；⑥hit_log `outcome=="miss_trivial_llm"` 且 conversation 末条同值；⑦package 的 action/memory_id 均为 None。

## 证据
无（edit 档禁止执行命令）。静态自查：既有用例逐一核对——test_laya_client 的 TestRouteHit/Trace/Shortlist/TopProbGate/TestLoadConfig（helper 加键不改断言、`test_load_config_missing_section_gives_defaults` 与 DEFAULT_CONFIG 自比）均不受影响；test_pipeline 既有 MISS 用例经 `miss_route()` 默认 trivial=False 走原路径；`_merge_config` 白名单含新键故配置可覆盖；web 端 `renderRoute` 忽略 trace 未知键、hit_log 新 outcome 值仅作 tag 显示，无需改 web/。

阻塞: 无
疑问: 简报要求"不许改动既有测试断言语义（只允许新增）"，但同时要求 RouteResult 末尾加字段、DEFAULT_CONFIG 加键——test_laya_client.py 里恰有两条**结构快照断言**（字段清单、默认配置精确字典）会因此必红。已做最小同步扩展（各 1 行，语义保持并扩展），请 Lead 复核认可这两处例外。
建议下一步: Lead 代跑全量 unittest 确认全绿，再用真实 Laya 冒烟「你好」：日志应出现 outcome=miss_trivial_llm、延迟回到 2~4s 档。
