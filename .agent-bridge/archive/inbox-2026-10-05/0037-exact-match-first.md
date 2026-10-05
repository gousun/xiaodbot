# 0037 回执 — 确定性记忆匹配优先（架构改动）

状态: READY
（edit 档不能执行命令，测试由 Lead 代跑；robot/pc 下 `python -m unittest discover -s tests -v`）

## A. memory_store.py：新增 `match_memory_exact(text, *, min_len=2)`
- 归一化小函数 `_normalize_exact`：去全部空白（含内部）、去标点（复用本模块 0024 的 `_PUNCT_RE`，未 import 任何外部模块）、转小写。
- 遍历全部记忆（`ORDER BY id`）算匹配分：
  - keywords 拆分后任一条（归一化长度 ≥ min_len）是**输入的子串** → 候选，分 = 该词长度，source="keyword"；
  - title 与输入**完全相等 / 输入含 title / title 含输入**（长度 ≥ min_len）→ 候选，分 = title 长度，source="title"；
  - 单条取最高分；全库取最高分，**同分按 id 升序取第一条**（严格大于比较实现稳定）。
- 返回 `{"memory", "score", "matched", "source"}`；无匹配/空输入/任何内部异常（含库已关闭）→ None。**纯读**：SELECT 与库内其它读方法一致地走短临界区 `self._lock`，不写库、不加写锁、不抛。

## B. pipeline.py：路由之前插入
- `process()` 在调用 Laya **之前**先 `match_memory_exact(text)`；命中且记忆非 need_agent → **直接走 HIT 路径**：复用记忆的 reply_text（经 `generate_with_fallback`，带 history）/action/expression，`hit=True`、`route_reason="确定性匹配：source=matched"`、`memory_id` 回填 ProcessResult 与 package，**不调 Laya、不调 agent**（路由调用与三分派都用 `if exact_hit: … elif …` 守卫跳过）；`touch_memory` 累加 hit_count（失败仅记日志）；hit_log outcome="hit"、detail.route_reason 带确定性匹配（与现有 HIT 行为一致）。
- `force_agent=True`、`memory.exact_match_enabled=false`、命中的记忆带 `need_agent=1` 三种情况**跳过捷径**照常走原路由（need_agent 记忆保持"命中也走 agent"的既有语义）。
- 未命中 → 原 Laya 路由（前置分流/命中判别等）全部不变。
- 配置：`_normalize_config` 给 memory 段 `setdefault("exact_match_enabled", True)`（即 DEFAULT 语义）；config.example.json 的 memory 段加该键；config.json 未动。

## 测试（新增 19 例）
- **test_memory_store.py** `TestMatchMemoryExact` 11 例（≥10）：title 相等命中；含 keyword 命中（source=keyword）；最长 keyword 胜；大小写/标点/多空格归一化命中；无关输入 None；keywords 空且 title 不匹配 None；1 字 keyword 默认不计；title 含输入命中；同分按 id 稳定；min_len 可调（=1 时 1 字词计入）；None/非字符串/库关闭 → None 不抛。
- **test_pipeline.py** `TestExactMatchFirst` 8 例（≥7）：「向前走」→ HIT、used_agent=False、**laya.calls==0 且 agent 零调用**、reason 含确定性匹配、package.memory_id 回填；「往前走」同义也 HIT；无关输入照常调 Laya+agent；命中用记忆的 action/expression（package 同步）；hit_count 自增 + hit_log outcome=hit 且 detail 含确定性匹配；`exact_match_enabled=false` → 走 Laya；force_agent → 跳过；need_agent 记忆不被捷径抢走。

## 证据
无（edit 档禁止执行命令）。静态自查：确定性命中走 `if exact_hit:` 分支后，Laya 调用、三分派、memorize（case 2 等值不重写）、package/log_hit 尾部全部正常衔接；`laya.calls==0` 由 FakeLaya 计数断言兜底；`_normalize_config` 的 memory 段对 tests 传入的 config 同样生效；laya_client/agent_brain/web 零改动；config.json 未动。

阻塞: 无
疑问: 无
建议下一步: Lead 代跑全量 unittest；复测用户原始诉求：同库连说「向前走」两次——第二次应确定性 HIT（≈2s、动作正确），不再进 Laya/agent。
