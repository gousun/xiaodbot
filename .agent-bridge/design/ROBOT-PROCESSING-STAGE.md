# 处理阶段设计（ROBOT-PROCESSING-STAGE v1）

> Lead 出品，2026-10-04。本期范围：**只做上位机**，不管实物、不管图像/YOLO。
> 所有实现任务按 §13 拆成编号小任务下发 Worker(ZCode)，每项由 Monitor 独立复核。

## 1. 一期目标

把"听得见、答得出"升级成"有记忆、会决策、能出动作"：

```text
ESP32(麦克风/喇叭)  ←WebSocket(局域网)→  PC bridge  ←→  处理阶段(本期核心)
                                                          ├── Laya 索引路由（本地，26ms）
                                                          ├── 记忆库（SQLite）
                                                          ├── 普通 LLM（thinking OFF）→ 语音回复
                                                          └── Agent（thinking ON）→ 造动作/造记忆/整理
                                                          ↓
                                                     UI 仿真（2D 机器人演示动作+语音）
```

## 2. 运行拓扑与进程边界（已实测确认）

| 进程 | 解释器 | 说明 |
|---|---|---|
| PC 应用（bridge + 处理阶段 + UI 服务） | **系统 Python 3.12.7**（`C:\Users\gousun\AppData\Local\Programs\Python\Python312\python.exe`，已装 `websockets 13.1`） | 现有 9 个模块所在环境 |
| **Laya 服务** | **`F:\laya\.venv\Scripts\python.exe`**（torch 2.14.0+cu126，RTX 4060） | 系统 Python **import 不到 laya**，所以必须独立进程 |
| Clash Verge | 已在跑（mixed `:7897`） | **本期不需要**：ARK(volces.com)、xiaomimimo.com 均国内直连；Laya 本地 |

**Laya 实测数据**（Lead 亲测，2026-10-04）：
- 首次加载两个 checkpoint 69173ms；**预热后单次推理 26–27ms**
- 中文自动路由到 `multilingual`（mmBERT-base），英文走 `english`
- 样本："你好呀，今天心情不太好" → emotion 0.98；"往前开一点然后左转" → move 0.99；"挥手跟我打个招呼" → greeting 0.94
- 结论：**Laya 适合当"索引路由器"，不适合当生成器**（它不生成文本）

→ 因此做成 **常驻微服务**：`laya_service.py` 用 laya venv 跑，`HTTP 127.0.0.1:7861`，开机预加载；PC 应用用 `laya_client.py` 调它。避免把 torch 装进主环境，也避免每次 69s 冷启动。

## 3. 记忆模型（SQLite：`memory.db`）

```sql
CREATE TABLE IF NOT EXISTS index_node (        -- 记忆索引树
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  path TEXT NOT NULL UNIQUE,                   -- /greeting/hello
  parent_path TEXT,                            -- NULL = 根
  label TEXT NOT NULL,                         -- 给 Laya 的 choice key（英文/拼音短标识）
  description TEXT NOT NULL,                   -- 给 Laya 的 criteria 描述（中文自然语言）
  hit_count INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL, updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS memory (            -- 记忆条目
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  index_path TEXT NOT NULL,
  title TEXT NOT NULL,
  keywords TEXT NOT NULL DEFAULT '',           -- 逗号分隔，辅助召回
  reply_text TEXT NOT NULL DEFAULT '',         -- 上次回复（可复用）
  action_json TEXT,                            -- ActionSpec；**可为 NULL**（记忆不一定有动作）
  need_agent INTEGER NOT NULL DEFAULT 0,       -- 该条记忆是否强制走 agent
  notes TEXT NOT NULL DEFAULT '',              -- 要记住的东西
  hit_count INTEGER NOT NULL DEFAULT 0,
  satisfaction INTEGER,                        -- 1 满意 / 0 不满意 / NULL 未评
  created_at TEXT NOT NULL, updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS hit_log (
  id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT NOT NULL, input_text TEXT NOT NULL,
  route_path TEXT, confidence REAL, memory_id INTEGER,
  outcome TEXT NOT NULL,                       -- hit/miss/agent_created/regenerate
  detail TEXT
);
CREATE TABLE IF NOT EXISTS agent_job (
  id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT NOT NULL,
  trigger TEXT NOT NULL,                       -- idle/manual/miss
  status TEXT NOT NULL,                        -- running/done/failed
  summary TEXT, transcript TEXT
);
```

## 4. 多级 Laya 路由（核心算法）

```text
输入文本 + 当前索引树
  ↓ 从根开始
  level 1: 把根的 children 作为 choice.criteria → Laya 选一个 → 置信度 ≥ 阈值(默认0.45)?
  level 2: 把该节点的 children 作为 criteria → 再选 → ...
  直到：① 到达叶子，且该叶子下 ≥1 条 memory → **HIT**
        ② 置信度低于阈值 / 选不出来 / 叶子下没有记忆 → **MISS**
同时跑一个 noul 问题：need_agent = 是否超出已有记忆
```

- 每层一次 Laya 调用 → "多级多次调用"天然成立；层数上限默认 4。
- 每层的 `criteria` 描述文本 = 子节点的 `description` 拼接；节点描述质量直接决定路由质量 → **agent 整理的核心工作就是维护这些描述**。
- 阈值、层数上限、need_agent 门限都进 `config.json`。

## 4.5 Laya 能力清单与路由算法 v2（Lead 实测更新，2026-10-04）

读完 `F:\laya\.venv\Lib\site-packages\laya\` 全部源码后确认，Laya 不止 `Router.predict` 一个入口：

| 能力 | 位置 | 对本项目的意义 |
|---|---|---|
| `Agent.system_one(state, questions)` | `agent.py` | 一次前向**同时回答多个问题**（实测 bucket + need_agent 同批返回）→ 一次调用同时拿到"路由 + 是否要 agent" |
| `shortlist.predict_shortlist(agent, state, questions, embed_fn, k=20)` | `shortlist.py` | **关键**：criteria 太多（索引有几百个节点）时，先用 embedding 粗排到 top-k，再让 Laya 精挑。这正是"记忆索引库"规模化的答案 |
| `shortlist.embed_fn_from_agent(agent)` | `shortlist.py` | 直接从 Laya 自己的 encoder 取句向量，**不用再引入第二个 embedding 模型** |
| `presets.*`（triage / guard / moderation / router_questions） | `presets.py` | 现成问题模板；`router_questions()` 里的 `needs_tools`（noul）就是我们的 need_agent，可直接借鉴措辞 |
| `Router.route/preload/attach/loaded` | `router.py` | 多 checkpoint 常驻与语言路由；服务端预加载 `["english","multilingual"]` |
| 问题类型 `choice` / `score` / `noul` | `common.py` | choice=选索引；score=强度（如动作幅度、紧急度）；noul=是/否（如 need_agent、要不要动作） |
| `lang.detect_script / script_profile` | `lang.py` | 语言判定，可用于中英混合输入分流 |

**路由算法 v2**（在 §4 基础上增强）：

```text
输入文本
 └─ 单次 Laya 调用（questions 打包）:
      q1 "bucket"      type=choice  → 当前层选哪个子节点
      q2 "need_agent"  type=noul    → 是否超出记忆、必须叫 agent
      q3 "want_action" type=noul    → 这句话是否要求做动作（可选）
      q4 "emotion"     type=choice  → 情绪（给 UI 表情用，可选）
    ↓ 每层一次调用，最多 max_depth 层；层内子节点数 > shortlist_k 时先走 predict_shortlist
    ↓ 到叶子且该叶子下 ≥1 条 memory → HIT（取最高分那条）
      否则 → MISS → 交给 agent（§6）
```

- `config.json → laya` 新增 `shortlist_k`（默认 20）、`use_shortlist`（默认 true）。
- 角色分工明确：**Laya 只做"选"，不生成文本**；生成文本的活全部交给 LLM/agent。

### 4.6 判定语义修正（Lead 端到端实测后定，2026-10-04）

Laya 在 `choice` 选项数 ≥ 11 时会给未校准的 `confidence`（服务 stderr 原文：
`RuntimeWarning: ... clamping choice:11+=0.1006. Treat confidence from the affected buckets as uncalibrated.`），
且实测 3 选项时 top 概率 0.8648 而 `confidence` 仅 0.5546 —— 两者不是一回事。

**规则（覆盖 §4 里的"confidence ≥ 阈值"）**：

- 判定一律用 **top 原始概率** `p1 = answers[qid].probabilities[choice]`，`confidence` 只作展示/日志。
- 阈值随选项数缩放：`p_min = max(0.25, 1.5 / n_options)`（n=3 → 0.50；n=10 → 0.25；n=20 → 0.25）。
- 且要求与次高项拉开：`p1 >= 1.5 * p2`（避免二选一都 0.5 的模糊情形被当成命中）。
- 任一条件不满足 → 该层判 MISS。
- `config.json → laya` 中 `confidence_threshold` 改名并改用 `min_top_prob`（默认 0.25）与 `min_margin_ratio`（默认 1.5）；旧键保留兼容读取。

## 5. 动作模型 ActionSpec（5 关节 + 履带）

关节（转角 0–180，90 = 中位）：`left_arm_abduct`、`left_arm_lift`、`right_arm_abduct`、`right_arm_lift`、`head_lift`（左臂外展/上下、右臂外展/上下、抬头 = 5 个）
履带：`linear`（前进后退）、`turn`（转向），归一化 −1..1 速度指令

```json
{
  "name": "wave",
  "label": "挥手打招呼",
  "duration_ms": 1800,
  "loop": false,
  "speech": "你好呀！",
  "keyframes": [
    {"t": 0,    "joints": {"right_arm_lift": 90,  "right_arm_abduct": 30, "head_lift": 45}},
    {"t": 500,  "joints": {"right_arm_lift": 140, "right_arm_abduct": 60, "head_lift": 60}},
    {"t": 1100, "joints": {"right_arm_lift": 130, "right_arm_abduct": 40}},
    {"t": 1800, "joints": {"right_arm_lift": 90,  "right_arm_abduct": 30, "head_lift": 45}}
  ]
}
```

- 校验：时间轴递增且 ≤ duration_ms；关节名白名单；角度 0–180；`tracks` 值 −1..1。
- 线性插值由 `action_model.sample(spec, t_ms)` 提供，UI 仿真与未来固件共用同一份语义。
- 附带一批**内置动作**（standby / nod / wave / look_around / forward / backward / turn_left / turn_right / stop / happy / sad…）供 agent 组合与兜底。

## 6. Agent（thinking **ON**）

- 实现：LLM function-calling 循环（默认复用 ARK 那套 OpenAI 兼容端点，`thinking=enabled`，与 §7 的普通 LLM 分开配置）。
- 工具集（初版）：
  `list_index_tree`、`search_memory`、`create_index_node`、`update_index_node`、`create_memory`、`update_memory`、`delete_memory`、`build_action`（自然语言→ActionSpec，含内置动作组合）、`finish`
- 三个触发点：
  1. **MISS**：路由没命中 → agent 造动作 + 造回复 + 建索引 + 写记忆；
  2. **空闲**：定时（默认 10 分钟）整理记忆与索引——合并重复、补全 description、给弱索引加关键词；
  3. **手动**：UI 按钮触发。
- 每次运行写 `agent_job` 表；UI 可看历史与 transcript。
- **满意度/重生成**：新动作生成后 UI 弹"满意 / 不满意"，不满意 → 追加一次 agent 调用（带上"上次被拒绝的动作 + 拒绝原因"）重生成，最多 N 次（默认 3）。

## 7. 普通 LLM（thinking **OFF**）

- 命中记忆时：把**该单块记忆**作为上下文（title/keywords/reply_text/notes/action.label）喂给普通 LLM，产出简短口语化回复；`thinking=disabled` 保证速度。
- 回复 + 记忆里的动作（可为空）一起打包。
- 若该记忆 `need_agent=1` → 跳过普通 LLM，直接走 agent。

## 8. 下发 JSON 包（PC → ESP32）

在现有 `protocol.py` 上**新增**一种消息（不动既有类型语义）：

```json
{"type": "reply.package", "proto": 1, "text": "好呀，我这就过去",
 "action": { ...ActionSpec 或 null... },
 "memory_id": 42,
 "tts": {"format": "pcm_s16le", "sample_rate": 16000, "channels": 1}}
```

音频仍走既有 `tts.start` / 二进制 PCM / `tts.end` 流程；动作随包先发，设备侧只管执行。

## 9. UI（Lead 定：**本地 Web UI**，不引入重框架）

- `ui_server.py`：标准库 `http.server` 提供静态页 + JSON API（复用已有的 `websockets` 推送事件）；默认 `http://127.0.0.1:8080`。
- `web/`：`index.html` + `robot.svg` + `robot.js` + `style.css`
- **2D 机器人形象**（SVG，瓦力式履带造型）：5 个关节 + 履带都可动；`requestAnimationFrame` 按 `action_model.sample()` 插值播放；履带用滚动纹理表现位移/转向。
- 面板：对话日志、当前动作名/进度、**满意 / 不满意（重生成）**按钮、记忆树浏览 + 搜索、**手动触发 agent 整理**按钮、agent 任务历史、Laya 路由可视化（每层选择 + 置信度）。
- 无实物时的完整演示路径：文本或麦克风输入 → 路由 → 回复 → 动作播放 + TTS 播放。

### 9.1 脸 = 240×240 圆形屏（用户确认）

机器人**脸部是 240×240 的圆形屏**（对应 GC9A01 1.28" 圆屏）。硬约束：

- UI 里的脸必须是**直径 240 px 的正圆**（可在页面上放大显示，但设计坐标系以 240×240 为准，导出资源按 1:1）。
- 表情状态机与 §5 的 `ActionSpec` 联动：`head_lift` 改变脸的朝向/位置，`speech` 播放时嘴部动画，情绪（§4.5 的 emotion）驱动眼睛/嘴形。
- 表情**只画在圆内**：所有元素必须 clip 到圆，边角留安全区（建议直径内缩 8 px），避免真屏切边。
- 资源输出为纯 SVG/Canvas 绘制指令（不依赖位图），便于将来直接移植到固件侧。

## 10. 一键启动

`启动机器人.bat`（或扩展现有 `一键启动.bat`）：① 起 Laya 服务（若无）→ ② 起 PC 应用 → ③ 起 UI 服务 → ④ 打开浏览器。要求幂等：已在跑的不重复起。

## 11. 配置扩充（`config.json` 新增段，向后兼容）

```json
{
  "laya":     {"enabled": true, "base_url": "http://127.0.0.1:7861", "timeout": 10,
               "max_depth": 4, "confidence_threshold": 0.45, "need_agent_threshold": 0.5},
  "memory":   {"db_path": "memory.db"},
  "agent":    {"base_url": "...", "api_key": "...", "model": "...", "thinking": "enabled",
               "idle_interval_sec": 600, "max_regenerate": 3},
  "ui":       {"host": "127.0.0.1", "port": 8080, "open_browser": true}
}
```

## 12. 文件落位（全部在 `xiaozhitemp/pc/` 下，与现有 9 个模块同栈）

```text
xiaozhitemp/pc/
  action_model.py     # ActionSpec：schema/校验/插值/内置动作库      ← 任务 0004
  memory_store.py     # SQLite 记忆库 + 索引树 CRUD                  ← 任务 0005
  laya_service.py     # 常驻服务（用 F:\laya\.venv 跑，:7861）        ← 任务 0006
  laya_client.py      # 主环境 HTTP 客户端 + 多级路由算法             ← 任务 0006
  llm_reply.py        # 普通 LLM（thinking OFF）                     ← 任务 0007
  agent_brain.py      # function-calling agent（thinking ON）         ← 任务 0008
  pipeline.py         # 处理阶段总装：文本进 → 回复+动作+记忆出        ← 任务 0009
  ui_server.py        # 本地 Web UI 服务                             ← 任务 0010
  web/                # index.html / robot.svg / robot.js / style.css ← 任务 0010
  tests/              # 每个模块都要有 unittest（追加到现有 40 个之上）
  启动机器人.bat       # 一键启动                                    ← 任务 0011
```

## 13. 任务拆分（每项 = 一个 outbox 简报，一项一次下发）

| # | 范围 | 依赖 | 验收要点 |
|---|---|---|---|
| 0004 | `action_model.py` + 测试 | 无 | schema 校验、插值单调、内置动作 ≥ 8 个、测试全绿 |
| 0005 | `memory_store.py` + 测试 | 0004 | 建树/CRUD/命中计数/agent_job 落库；并发打开安全 |
| 0006 | `laya_service.py` + `laya_client.py` + 测试 | 无 | 服务真起得来（laya venv）；多级路由含 MISS/阈值；客户端用**假服务**做单测 |
| 0007 | `llm_reply.py` + 测试 | 0005 | thinking OFF；注入式客户端可测；超时/降级 |
| 0008 | `agent_brain.py` + 工具集 + 测试 | 0005,0004 | 工具调用循环、MISS 造记忆、空闲整理入口、重生成 |
| 0009 | `pipeline.py` + 测试 | 所有 | 文本→路线→HIT/MISS→回复/agent→JSON 包；全链路假实现可测 |
| 0010 | `ui_server.py` + `web/` | 0009 | 2D 机器人动起来、满意度重生成、记忆浏览、手动整理 |
| 0011 | 一键启动 + 集成进 `bridge.py` | 0010 | 双进程幂等启动；WS 全链路打通 |

## 14. 纪律

- Worker 默认只读档；**写代码任务必须由 Lead 用 `--write` 显式放开**。
- 每个任务只允许碰自己那几个文件（brief 里列死），改别的文件视为越界。
- 每个任务必须带 unittest；Monitor 独立复核（跑测试 + 读 diff + 证伪）。
- 落盘回执：只读轮由 Lead 落盘，写轮由 Worker 自己写。

## 15. 待用户确认（不阻塞开工）

1. 机器人形象的细节（配色/尺寸/是否有屏幕显示脸）——先用中性默认，UI 可改。
2. 记忆库规模预期（几百条 vs 几万条）——先按几百条设计，够用再说。
3. 是否允许把 `F:\laya` 的服务脚本放进本仓库（当前设计是脚本放仓库、venv 留原地）。
