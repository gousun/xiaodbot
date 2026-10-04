# 0011 — Lead 验收记录（端到端跑出 2 个真 bug，已修）

- 时间: 2026-10-04 03:35 (+08)
- 单测: 首跑 15 ERROR + 1 FAIL → Lead 修 3 处测试缺陷 → `Ran 282 tests → OK`
- 端到端: 真起 `run_robot.py --no-browser --port 8099` → **通过**
- 真 API 冒烟: 普通回复 + Agent 造记忆 **均通过**

## 端到端证据

```text
$ python run_robot.py --no-browser --port 8099
[run_robot] step 2/5 检查/启动 Laya 服务...
  Laya 服务已拉起（pid=40008），等待 health 就绪
  Laya: Laya 就绪（pid=38476）
   [laya_service] preloaded [english, multilingual] in 66.4s
   [laya_service] warmup done in 24ms (model=multilingual)
   [laya_service] listening on http://127.0.0.1:7861 (device=cuda)
[run_robot] step 4/5 Web UI: http://127.0.0.1:8099

GET /api/state -> 200 {"laya":{"ok":true,"loaded":["english","multilingual"],"device":"cuda"},
                      "builtin_actions":14, ...}
GET /          -> 200, html 5553B, 含 240（圆形脸尺寸）
退出后残留监听端口: 0
```

## 真 API 冒烟（真 ARK key）

```text
1) 普通 LLM 回复（thinking 必须 disabled）
   REPLY_OK 3.74s: 你好呀，我是小 S，有什么我能帮你的吗？

2) Agent handle_miss（thinking enabled + tools）
   AGENT_OK 17.77s
   reply: 好嘞！你好呀～👋 我挥挥手跟你打招呼，很高兴认识你！
   action: wave | 关键帧 4 个
   memory_id: 1 | steps: 4 | steps_exhausted: False
   stats: {index_nodes: 2, memories: 1, agent_jobs: 1}
```
**MISS → agent 造动作 + 造回复 + 建索引 + 写记忆** 这条核心链路，真模型跑通了。

## Lead 修的问题

### 测试侧（3 处）
1. `test_wiring.py` 只 `import run_robot` 却用裸名调 `build_context/ensure_laya_service/IdleScheduler/main` → 15 个 NameError。补 import。
2. `FakeProc` 少了 `returncode` 属性（真 Popen 一定有）→ 补上。
3. `test_stt_frame_still_sent_with_pipeline` 把 hello 握手后的 `ready` 帧当成本轮首帧 → 改为断言"本轮 stt 仍先于 tts.start"。

### 实现侧（2 个真 bug，只有端到端/真 API 才暴露）
4. **`HF_HOME` 默认值错**：`run_robot.py` 把 Laya 的模型缓存指到 `~/.laya/hf-cache`，而真实缓存在 `F:\laya\.hf_cache` → 子进程找不到权重去联网下载，撞 HF xet `401 Unauthorized` 直接崩，Laya 起不来（应用会降级继续跑，但路由全程不可用）。
   → 改为常量 `DEFAULT_LAYA_HF_HOME = F:\laya\.hf_cache`（与 `F:\laya\run.bat` 一致）。
5. **`ctx` 缺键**：`run_robot.build_context` 返回的 ctx 没有 `builtins / laya_health / idle_interval_sec`，导致 `/api/state` 里 `builtin_actions` 恒为 0、Laya 健康显示 unknown。→ 补齐（与 `ui_server.build_ctx` 对齐）。
6. **Agent 拿不到凭证**：`agent_brain` 只读 `config.json` 的 `agent` 段，而真实 config.json 里**没有**这段 → `AgentLLMError: Missing credentials`。→ 加凭证回退：`agent` 段缺 base_url/api_key/model 时沿用 `llm` 段（同一个方舟账号）。

## 判定

`0011 = DONE`。至此目标里的 8 项全部落地并通过验证。
