# 0006 回执 — laya_service.py + laya_client.py + 测试

状态: READY（代码就绪，待 Lead 跑测试；本轮未执行任何 python/unittest）

改动:
- `xiaozhitemp/pc/laya_service.py` — 300 行，新建。常驻服务（laya venv 里跑）：
  `build_router(preload=True, device=None)`（**函数体内**延迟 `import torch` / `from laya import Router`；device 缺省时 cuda 不可用自动回退 cpu；preload `["english","multilingual"]`）、`build_embed_fn`（用 `laya.shortlist.embed_fn_from_agent` 取 Laya 自带 encoder，不引第二个 embedding 模型）、`warmup`（中英各一次，触发双 checkpoint）、`handle_decide(payload, router, embed_fn=None)`（纯函数，router 只需 `predict(state, questions, **kw)`，便于假 router 单测；校验 state/questions/model/shortlist；返回 `ok/answers/routing/shortlist/latency_ms`）、`LayaService(ThreadingHTTPServer)` + handler（`GET /health`、`POST /decide`，400/500 返回 `{"ok":false,"error","error_type"}`，单请求异常不杀进程；日志带时间戳打 stdout）。
- `xiaozhitemp/pc/laya_client.py` — 248 行，新建。`LayaClient`（stdlib urllib；`health()`/`decide()`；不可达/超时/非 200/ok=false 统一抛 `LayaError`，非 200 时解析服务端 error 体拼进消息）；`RouteResult` dataclass（hit/path/memory/confidence/need_agent/trace/reason）；`route_text(text, store, config=None)` 多级路由：每层一次 decide 调用打包 `bucket`（choice，criteria=子节点 label→description）+ `need_agent`（noul）；子节点数 > `shortlist_k` 且 `use_shortlist` 才传 shortlist；MISS reason：`索引为空` / `第 N 层置信度不足` / `第 N 层未能选出有效子节点` / `叶子下没有记忆` / `超过最大深度`；叶子取 hit_count 最高记忆；need_agent 任一层 ≥ 阈值即置位且保持；`DEFAULT_CONFIG` 模块常量 + `load_config()` 读 config.json 的 laya 段。
- `xiaozhitemp/pc/tests/test_laya_client.py` — 443 行 / **32 个 test 函数**，新建。全不连网：HTTP 层 `mock.patch("urllib.request.urlopen")`（health 3 个、decide 5 个，含超时/ok=false/HTTP400 带错误体/请求体形状断言）；路由层手写 `FakeDecide` + tempfile 真 `MemoryStore`（单层 HIT、3 层 HIT、置信度不足、叶子无记忆、超 max_depth、索引为空断言 fake 调用次数为 0、need_agent 置位/不置位、trace 结构与层数、criteria 由 children description 组成、shortlist 开关与 k 传递、≤k 不启用、缺省值与覆盖、LayaError 不被吞掉等，共 24 个）。

证据:
- 只做过静态检查（按简报未跑 python）：
  - `wc -l laya_service.py laya_client.py tests/test_laya_client.py` → 300 / 248 / 443
  - `grep -c "def test_" tests/test_laya_client.py` → 32
  - `grep -n "import laya\|import torch" laya_service.py laya_client.py tests/test_laya_client.py` → 唯一命中 `laya_service.py:142`（build_router 函数体内，延迟 import）；laya_client.py 与测试文件 **0 命中**（无任何 laya/torch 引用）
- 静态阅读 `F:\laya\.venv\Lib\site-packages\laya\{router,shortlist,agent,common}.py` 核对真实 API 后才写调用代码：`Router.predict(state, questions, model=...)` 返回 system_one 结果 + `routing`；`answers[qid]` 形如 `{"type":"choice","choice","probabilities","confidence"}` / noul `{"noul": p_true}`；问题定义必需 `{"type","instructions"}`（choice/score 另带 `criteria`）；`predict_shortlist(agent, state, questions, embed_fn, k=20, **kw)` 通过 `getattr(predict/system_one)` 兼容 Router；`embed_fn_from_agent(agent)` 取 `agent.model.encoder`。

阻塞: 无

疑问（需要 Lead 注意的设计假设）:
1. 置信度门控用 Laya answers 自带的 `confidence`（归一化熵校准值，`common.confidence_from_probs`），**不是 top-1 概率**。你实测的 0.98/0.99 看着像 top-1 概率；若验收想按 top-1 门控，`route_text` 里一行可改（取 `probabilities[choice]`）。
2. 请求了 shortlist 但 embed_fn 不可用时，service **跳过预筛继续答**（响应 `shortlist={"skipped":true,"reason":"embed_fn unavailable"}`），不报错——把 shortlist 当增强而非依赖；要严格报错可改。
3. MISS 时 `RouteResult.path` 恒为 None，路径旅程全在 `trace`（UI 可视化用 trace）；`route_text` 对 store **只读**（不 touch_index/touch_memory、不 log_hit——归 pipeline 0009）。
4. need_agent 是"任一层 ≥ 阈值即置位并保持"，不只看最后一层。
5. trace 的 `criteria` 是该层子节点 label 列表，按 `list_children` 的 ORDER BY path，如 greeting 的孩子是 `["bye","hello"]`（路径序，非创建序）。
6. `--device` 显式传 cuda 而机器无 cuda 时，交给 Agent 自身的 CPU 回退逻辑；只有 --device 缺省才自动判断。

建议下一步: Lead 在 `xiaozhitemp/pc/` 下代跑 `python -m unittest discover -s tests -v`（test_laya_client 32 个应全绿），再用 `F:\laya\.venv\Scripts\python.exe laya_service.py --warmup` 实起服务验证 /health、/decide。
