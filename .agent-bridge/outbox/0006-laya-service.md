# 0006 — laya_service.py + laya_client.py（Laya 常驻服务与多级索引路由）

- **编号**: 0006
- **权限档**: edit。**你不能执行命令**（实测），所以：不要尝试跑 python；测试由 Lead 代跑。回执状态写 `READY（代码就绪，待 Lead 跑测试）`，不许写"已验证"。
- **背景**: 先读 `.agent-bridge/design/ROBOT-PROCESSING-STAGE.md` 的 **§2、§4、§4.5**（Lead 已实测更新，含 Laya 的真实 API 清单）。
- **依赖**: `memory_store.py`（0005 交付，索引树 CRUD + tree()）。若其 API 与你预期不一致，以文件里的实际签名为准，不要改它。
- **关键事实（Lead 亲测，别推翻）**：
  - 系统 Python **import 不到 laya**；laya 只存在于 `F:\laya\.venv`（torch 2.14.0+cu126，RTX 4060）。
  - 因此 Laya 必须做成**独立常驻服务**（用 laya venv 跑），主环境用 HTTP 调它。
  - 首次加载两个 checkpoint 约 69s；**预热后单次决策 26ms**。
  - Laya 的 API：`from laya import Router; r = Router(device="cuda"); r.preload(["english","multilingual"]); r.predict(state, questions)`
  - 还有 `laya.shortlist.predict_shortlist(agent, state, questions, embed_fn, k=20)` 与 `laya.shortlist.embed_fn_from_agent(agent)`（索引节点多时用它预筛），以及 `laya.presets` 里的现成问题模板。
  - 问题类型只有三种：`choice`（criteria 是 label→描述 的 dict）、`score`（criteria 是列表）、`noul`（是/否概率）。

## 只允许创建/修改这 3 个文件
1. `xiaozhitemp/pc/laya_service.py`
2. `xiaozhitemp/pc/laya_client.py`
3. `xiaozhitemp/pc/tests/test_laya_client.py`

## A. laya_service.py（在 laya venv 里跑）

- **顶层绝对不能 `import laya` 或 `import torch`**：必须在 `build_router()` / `main()` 内部延迟 import。这样系统 Python 也能 import 本模块做单测（这是硬性设计要求）。
- 用 **stdlib `http.server.ThreadingHTTPServer`**，监听 `127.0.0.1:7861`（端口可 `--port` 覆盖）。
- 端点：
  - `GET /health` → `{"ok": true, "loaded": [...], "device": "...", "pid": n}`
  - `POST /decide`，请求体 `{"state": <str|dict>, "questions": {...}, "model": null|"english"|"multilingual"|"typed-decisions", "shortlist": {"enabled": bool, "k": int}}`
    响应 `{"ok": true, "answers": {...}, "routing": {...}, "shortlist": {...}|null, "latency_ms": n}`；出错返回 `{"ok": false, "error": "...", "error_type": "..."}` + 恰当 HTTP 状态码（400/500），**绝不因单次请求异常而退出进程**。
- 抽出纯函数 `handle_decide(payload, router, embed_fn=None) -> dict`：不依赖具体 Router 实现，传进来的 `router` 只要有 `predict(state, questions, **kw)` 即可 → 便于用假 router 做单测。
- `build_router(preload=True)` 内部完成 `Router(device="cuda")` + `preload(["english","multilingual"])`，device 不可用时回退 cpu。
- 支持 `--warmup`：启动后自动跑一次空问题，把首调用预热掉。
- 日志打到 stdout（带时间戳），不要写文件。

## B. laya_client.py（主环境，系统 Python）

- `class LayaClient`：`__init__(base_url="http://127.0.0.1:7861", timeout=10.0)`，`health()`、`decide(state, questions, shortlist=None, model=None) -> dict`（用 `urllib.request`，stdlib only）。网络异常/超时/非 200/ok=false 统一抛 `LayaError`（自定义异常，带 message）。
- **多级索引路由**（本文档的核心）：`route_text(text, store, config=None) -> RouteResult`
  - `RouteResult` 是 dataclass：`hit: bool`、`path: str|None`、`memory: dict|None`、`confidence: float`、`need_agent: bool`、`trace: list[dict]`、`reason: str`
  - 算法（照设计 §4.5）：
    1. 从根开始，每层把 `store.list_children(current)` 的 `label → description` 组成 `choice` 的 criteria；同时每层都带上 `need_agent`（noul）问题，**同一批 questions 一次调用**。
    2. 该层子节点数 > `config["shortlist_k"]`（默认 20）且 `config["use_shortlist"]` 为真 → 走 shortlist 预筛。
    3. 选中的子节点 confidence < `config["confidence_threshold"]`（默认 0.45）→ 立即 MISS，reason 写清"第 N 层置信度不足"。
    4. 到叶子：`store.find_memories(leaf)` 为空 → MISS（reason="叶子下没有记忆"）；否则取 hit_count 最高的那条 → HIT。
    5. 层数到 `max_depth`（默认 4）仍未到叶子 → MISS（reason="超过最大深度"）。
    6. `need_agent` 的 noul 概率 ≥ `config["need_agent_threshold"]`（默认 0.5）→ `need_agent=True`（即使 HIT 也置位，交由 pipeline 决定）。
    7. `trace` 每层记 `{"level": n, "parent": path, "criteria": [...], "choice": label, "confidence": x, "probabilities": {...}}`，供 UI 可视化。
  - 索引树为空（没有任何节点）→ 直接 MISS，reason="索引为空"，**不要**调 Laya。
  - Laya 服务不可用 → 抛 `LayaError`（由 pipeline 决定降级），不要静默返回 MISS。
  - `config` 从 `config.json` 的 `laya` 段读，缺省值写在模块常量里。

## C. 测试（`tests/test_laya_client.py`，主环境跑，**不许真的连网/连 Laya**）
- 用 `unittest.mock` 或手写 FakeClient 替换 `decide`：**必须能 import laya_client**（它不 import laya）。
- `unittest`，**至少 18 个 test 函数**，覆盖：health 正常/异常；decide 超时抛 LayaError；decide 返回 ok=false 抛错；单层 HIT；多层 HIT（3 层）；置信度不足 MISS（reason 正确）；叶子无记忆 MISS；超 max_depth MISS；索引为空时不调用 Laya（断言 fake 调用次数为 0）；need_agent 阈值置位/不置位；trace 每层结构正确且长度等于层数；criteria 由 children description 组成（断言传进 decide 的 questions 内容）；shortlist 开关与 k 传递正确；子节点数 ≤ k 时不启用 shortlist；config 缺省值生效；LayaError 不被吞掉。
- 用 `tempfile` 建真 `MemoryStore` 来铺索引树（memory_store 是 stdlib，主环境能 import）。

## 硬性约束
- 两个模块都 **stdlib only**（http.server / urllib / json / dataclasses / threading / argparse）。
- 风格对齐 `protocol.py` / `action_model.py`。
- 不许改 `memory_store.py`、`action_model.py` 或其它任何文件。

## 时间盒
25 分钟。
