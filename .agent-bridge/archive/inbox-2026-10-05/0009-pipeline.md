# 0009 回执 — pipeline.py（处理阶段总装）+ protocol.py 新增下发类型

状态: READY（代码就绪，待 Lead 跑测试；本轮未执行 python/unittest）

改动:
- `xiaozhitemp/pc/protocol.py` — **仅追加**：第 26 行 `TYPE_REPLY_PACKAGE = "reply.package"` 常量 + 第 40 行把它加进 `ALL_TYPES` frozenset；未动任何既有常量/函数（grep 证实 test_protocol.py 没有 pin ALL_TYPES 的精确断言，22 个既有协议测试不受影响）。
- `xiaozhitemp/pc/pipeline.py` — 365 行，新建。
  - `ProcessResult` dataclass：`input_text/hit/route_path/memory_id/reply_text/action/used_agent/need_agent/fallback_used/package/trace/route_reason/latency_ms`（简报字段全数在位）。
  - `ProcessingPipeline(store, *, laya, reply, agent, config, clock)`：四个依赖全部可注入 + `clock`（epoch 秒，默认 time.time）；未注入的依赖**惰性**构造真实现（LayaClient/ReplyGenerator/AgentBrain，用 config 对应段），纯路由测试不会碰到它们。config 缺省读 config.json 的 laya/memory/agent/llm/tts 段（文件缺失/坏 JSON 回落 {}），`laya.unavailable_policy` 默认 "agent"，`agent.idle_interval_sec` 默认 600。
  - `process(text, *, history, force_agent)` 五步语义：①路由（LayaError/未注入客户端 → 按 policy 降级，**永不抛**，route_reason=`laya_unavailable`）；②HIT 且 (memory.need_agent 或 force_agent 或 route.need_agent) → agent.handle_miss；③HIT 否则 → reply.generate_with_fallback(memory=命中那条)；④MISS → agent.handle_miss；⑤组 package + 写 hit_log。outcome 映射：HIT+reply=`hit`、HIT+agent=`agent_created`、MISS=`miss`、不可用=`laya_unavailable`。agent 返回缺字段/非 dict 全部容错（`_take_agent_result`）；store.log_hit 失败也只记日志。clock 恰好调 2 次（started/ended），latency_ms=(ended-started)*1000，package.ts 复用 ended。
  - `package_for_device(...)`：§8 reply.package，含 type/proto/text/action/memory_id/ts/tts{format,sample_rate,channels}（默认 pcm_s16le/16000/1）；**非法 ActionSpec 丢弃**（validate_action + warning）而不是发坏包。
  - `record_satisfaction(memory_id, ok, *, feedback, user_text)`：ok=True 记满意不调 regenerate；ok=False 调 agent.regenerate（user_text 空时用记忆 title 兜底）→ 拿到合法新动作就 update_memory 回写；id 非法/不存在返回 `{"error": ...}` 不抛。
  - `maybe_run_idle(now=None)`：`should_run_idle(self._last_idle_ts, now, interval)`；now 接受 epoch/ISO/datetime（内部归一成 ISO 串），到点调 `agent.organize('idle')` 并更新 `_last_idle_ts`，未到点返回 None。
  - `stats()`：store.stats() + `last_idle_ts` + `processed`。
- `xiaozhitemp/pc/tests/test_pipeline.py` — 408 行，**25 个 test**（≥22），全不连网（FakeLaya/FakeReply/FakeAgent + tempfile 真 MemoryStore + 可注入 clock）。覆盖：HIT→reply（断言 reply 收到的就是命中那条 memory、agent 零调用）、MISS→agent、memory.need_agent/force_agent/route.need_agent 三种走 agent、LayaError+policy=agent（默认 config={}）、LayaError+policy=reply、无 laya 客户端等同不可用、process 永不抛（空串/None 文本/agent 缺字段/agent 返回 None/命中 memory=None）、package 逐字段（type/proto/text/action=None/memory_id/ts/tts）、合法动作进包、非法动作被丢、hit_log 四种 outcome 各一测、trace 原样透传、history 透传、clock 注入断言 latency_ms=2500 与 package.ts、record_satisfaction 三分支（ok 不重生成/False 重生成且回写 wave_spec/未知 id 与非 int id 返回 error）、maybe_run_idle 间隔边界（1000 跑→1005 不跑→1600 跑）与 clock 路径、stats 字段、protocol 新类型进 ALL_TYPES。

证据:
- `wc -l pipeline.py protocol.py tests/test_pipeline.py` → 365 / 194 / 408；`grep -c "def test_" tests/test_pipeline.py` → 25；`grep -n TYPE_REPLY_PACKAGE protocol.py` → 第 26 行常量 + 第 40 行 ALL_TYPES 各一处。
- 自查中发现并修掉测试文件 3 处问题：两个脚手架残留类 `TestRouting/TestPackage(Agentless)`（未定义名会 import 即炸，已删）、`hit_route()` 里一段混乱的条件表达式（已清理）、`FakeAgent(result=None)` 会把 None 误当成"用默认结果"（改为哨兵 `_DEFAULT`，显式 None 表示测缺字段容错）。
- 证实既有协议测试没有 pin ALL_TYPES 的精确集合断言（grep test_protocol.py 无 ALL_TYPES 引用）。
- 未跑 python（按简报），测试由 Lead 代跑。

阻塞: 无

疑问（需要 Lead 注意的假设）:
1. **命中记忆没有传进 agent**：简报说 HIT+agent 时"把命中的记忆放进 context"，但 `AgentBrain.handle_miss(user_text, *, history)`（0008 定死的签名）没有 context 参数，本轮又不许改 agent_brain.py。目前 pipeline 只调 `handle_miss(text, history=...)`；HIT 记忆的 action 仅在 agent 没产出动作时作为回填。建议下一轮给 handle_miss 加 `context=None` 透传到 run()。
2. **HIT 时没有 touch_memory/touch_index**：hit_count 排名依赖它，但本简报未要求，没敢加；建议后续在 HIT+reply 分支补 touch（一行）。
3. outcome=miss 不区分"agent 是否真的建了记忆"（路由视角的 miss）；agent_created 仅表示"命中了但仍走了 agent"。
4. clock 约定：process 恰好调 2 次（started、ended），package.ts 复用 ended 值——写时钟桩时按 2 个值准备。
5. maybe_run_idle 用注入 clock（now=None 时）或 now 参数；_last_idle_ts 存 ISO 串（与 should_run_idle 的解析能力对齐），重启后从 None 开始（下轮该跑一次整理）。
6. package 对非法 ActionSpec 选择"丢弃并发 null"，不是报错——设备侧永远拿到合法包。

建议下一步: Lead 在 `xiaozhitemp/pc/` 下代跑 `python -m unittest discover -s tests -v`（本轮 25 个应全绿；0004-0009 累计新增 36+41+32+35+24+25 = 193 个）。
