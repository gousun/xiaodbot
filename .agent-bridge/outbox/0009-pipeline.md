# 0009 — pipeline.py（处理阶段总装）+ protocol.py 新增下发类型

- **编号**: 0009
- **权限档**: edit。**不能执行命令**，测试由 Lead 代跑。回执状态写 `READY`。
- **背景**: 设计 `.agent-bridge/design/ROBOT-PROCESSING-STAGE.md` 的 §4.5（路由算法 v2）、§6、§7、§8（下发 JSON 包）。把前四个模块串成一条链路。

## 允许修改的文件（3 个）
1. `xiaozhitemp/pc/pipeline.py`（新建）
2. `xiaozhitemp/pc/tests/test_pipeline.py`（新建）
3. `xiaozhitemp/pc/protocol.py`（**只允许追加**一个新消息类型常量，不许改动任何既有常量/函数语义）

## 依赖（现成，直接用，别改）
- `laya_client.LayaClient.route_text(text, store, config) -> RouteResult`（字段 hit/path/memory/confidence/need_agent/trace/reason）；`LayaError`
- `memory_store.MemoryStore`
- `llm_reply.ReplyGenerator.generate_with_fallback(...) -> (text, fell_back)`
- `agent_brain.AgentBrain.handle_miss/regenerate/organize`、`should_run_idle(...)`
- `action_model.sample/validate_action`

## A. protocol.py 追加
- `TYPE_REPLY_PACKAGE = "reply.package"`，并加进 `ALL_TYPES`。**只加这一处**，既有 22 个协议测试必须全绿。

## B. pipeline.py
`@dataclass ProcessResult` 字段：
`input_text, hit, route_path, memory_id, reply_text, action, used_agent, need_agent, fallback_used, package, trace, route_reason, latency_ms`

`class ProcessingPipeline`：`__init__(self, store, *, laya=None, reply=None, agent=None, config=None, clock=None)`
- 四个依赖全部**可注入**（测试用假的）；`clock` 是可调用对象返回 epoch 秒，默认 `time.time`。
- `process(text, *, history=None, force_agent=False) -> ProcessResult`：
  1. 路由；`LayaError` 时按 `config["laya"]["unavailable_policy"]`（默认 `agent`，另一取值 `reply`）降级，**任何情况都不许抛**，route_reason 记 `laya_unavailable`。
  2. HIT 且（memory.need_agent 为真 或 force_agent 或 route.need_agent）→ 走 agent.handle_miss（把命中的记忆放进 context）。
  3. HIT 否则 → reply.generate_with_fallback(text, memory=memory, history=history)。
  4. MISS → agent.handle_miss。
  5. 组装 package 并写 hit_log，outcome 取 hit / miss / agent_created / laya_unavailable。
- `package_for_device(...) -> dict`：设计 §8 的 reply.package，含 type/proto/text/action/memory_id/ts/tts{format,sample_rate,channels}。
- `record_satisfaction(memory_id, ok, *, feedback='', user_text='') -> dict`：调 store.set_satisfaction；ok=False 时调 agent.regenerate 拿新动作并返回 regenerated=True；memory_id 不存在返回 error 不抛。
- `maybe_run_idle(now=None) -> dict|None`：用 agent_brain.should_run_idle(self._last_idle_ts, now, interval)；该跑就调 agent.organize('idle') 并更新 _last_idle_ts。
- `stats() -> dict`：store.stats() 加 last_idle_ts / processed。
- 配置缺省从 config.json 读 laya/memory/agent/llm 段；agent.idle_interval_sec 默认 600。

## C. 测试（`tests/test_pipeline.py`，**不许真连网/连 Laya**）
用假 laya/reply/agent + 真 MemoryStore（tempfile）。`unittest`，**至少 22 个**，覆盖：
HIT→reply（断言 reply 收到的 memory 就是命中那条）；MISS→agent；need_agent=1 走 agent；force_agent=True 走 agent；route.need_agent=True 走 agent；LayaError+policy=agent；LayaError+policy=reply；process 永不抛（空串/None memory/agent 返回缺字段）；package 结构逐字段（含 tts、action 为 None 的情形）；hit_log 的 outcome 四种取值；record_satisfaction(ok=True) 不调 regenerate；(ok=False) 调 regenerate 且返回新动作；不存在的 memory_id 返回 error 不抛；maybe_run_idle 未到间隔返回 None、到间隔调 organize 并更新 ts；stats 字段；latency_ms 被记录（注入 clock 断言）；trace 原样透传；history 透传；protocol 新类型已进 ALL_TYPES。

## 约束
stdlib only（dataclasses/json/time/logging/typing）。风格对齐既有模块。

## 时间盒
30 分钟。做完就交。
