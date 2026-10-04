# CONTRACT.md — DSH ⇄ ZCode 对接契约（已核验版 v1）

> 本文件是**权威接口契约**。来源：Worker(ZCode) 自述回执 `inbox/0002-zcode-integration.md`，
> 经独立 Monitor 逐帧复算（`inbox/0002-zcode-integration.verify.md`，200 行），判定 **ACCEPT + 7 条勘误**。
> 引用接口时以本文件为准；回执原文 §4 的两处错误已在此更正。
> 核验时间 2026-10-03 23:15~23:20 (+08)；CLI 版本 `0.16.9`（`config.json → expectedCliVersion`）。

## A. 推荐主通道：headless CLI

```powershell
node .agent-bridge/zcode-bridge.cjs --prompt-file <简报> --resume <sess> --mode yolo --json
node .agent-bridge/zcode-dispatch.cjs .agent-bridge/outbox/000N-x.md
```

| 参数 | 语义 |
|---|---|
| `-p, --prompt <text>` | 单轮 headless 执行（唯一入口） |
| `--resume <sess_id>` | 按 id 精确续会话 |
| `-c, --continue` | 续**当前 cwd** 最近会话 |
| `--json` | 结构化回包 `{sessionId, response, usage, projection}` |
| `--mode build/edit/plan/yolo` | 权限档；headless `-p` **默认 yolo** |
| `--attach <path>` | 附本地文件，可重复 |
| `--target / --target-replace` | 会话 goal |
| `--disallowed-tools` | **整工具粒度**：写成 "Bash(git *)" 也是移除整个 Bash，pattern 不匹配 |

运行时必须注入三个环境变量（逆向所得，bridge 已封装；升级 CLI 后须重新验证）：

```
ZCODE_BUILTIN_PROVIDER_CONFIG_FILE
ZCODE_BUILTIN_PROVIDER_BUNDLED_CONFIG_FILE
ZCODE_PERSONAL_PROVIDER_CONFIG_FILE
```

## B. 辅通道：ZCode Protocol（app-server --stdio）

### B1 传输与信封（逐帧实测 PASS）
- stdin/stdout 上的**换行分隔 JSON（NDJSON）**；无长度前缀、无分帧。
- **没有** `jsonrpc` 字段：带上会返回 `-32600 "Invalid ZCode Protocol message"`，
  而 "Unrecognized key" 位于 `error.data.issues[]`（**不在**顶层 message）。
- 三种信封：请求 `{id, method, params}` / 响应 `{id, result|error}` / 通知 `{method, params}`（无 id）。

### B2 启动（无需握手，服务端主动推）
约 1s 内连发 5 帧 `startup/storageState`：phase `checking → committing → ready`，
含 `migration.lastAppliedMigrationId = "0022_backfilled_session_reasoning"`。

### B3 双向性（最容易踩的坑）
- 服务端会发**反向请求**，id 形如 `"server-1"`、`"server-2"`，method 均为 `session/requestRuntimePreferences`。
- 触发点：`session/create`（scope runtime-materialization）与 `session/send`（scope user-execution）。
- 客户端**必须应答**：对任意以 `server-` 开头的 id 回
  `{"id":"server-N","result":{"nativeSearchEnhancementsEnabled":false}}`
- 不应答的后果：原始调用在 **+15023ms** 后返回 `-32022`，`data.timeoutMs = 15000`。

### B4 方法表（实测）
- `session/*` **22 个**（回执列了 20，漏 `cancelBackgroundTask`、`close`）：
  `create, send, stop, subscribe, events, event, messages, read, list, resume, fork, compact, goal, setModel, setMode, setThoughtLevel, usage, debug, subagents, requestRuntimePreferences, cancelBackgroundTask, close`
- 另有 `process/*` 5 个、`startup/*` 4 个、`v4/command` 1 个、`computer-use/operation-event` 1 个。
- `app-server --help` 只打印通用帮助页；**无公开 schema**，参数只能靠 zod 报错（`-32602` 的 `data.issues` 精确给出 path）反推。

### B5 最小可运行帧序列（Monitor 实测通过）
```text
C->S {"id":1,"method":"session/create","params":{"workspace":{"workspacePath":"E:/PROJECTS/spheribot","workspaceKey":"E__PROJECTS_spheribot"}}}
S->C {"id":"server-1","method":"session/requestRuntimePreferences","params":{"sessionId":"sess_x","scope":"runtime-materialization"}}
C->S {"id":"server-1","result":{"nativeSearchEnhancementsEnabled":false}}
S->C {"id":1,"result":{"projection":{...},"protocol":{"name":"ZCode Protocol","version":1},"session":{"model":{"modelId":"glm-5.3-flash"},"sessionId":"sess_x"}}}
C->S {"id":2,"method":"session/send","params":{"sessionId":"sess_x","content":"..."}}        <-- 字段是 content，不是 prompt
S->C {"id":"server-2","method":"session/requestRuntimePreferences","params":{"scope":"user-execution"}}
S->C {"method":"state.updated","params":{"patch":{"status":"running"},"reason":"prompt_started"}}
S->C {"id":2,"result":{"accepted":true,"sessionId":"sess_x","stateRevision":1}}
C->S {"id":3,"method":"session/stop","params":{"sessionId":"sess_x"}}
S->C {"id":3,"result":{}}
```

### B6 版本锚点（**契约里最强的一条，回执漏了**）
每个 `session/create` 的响应自带 `"protocol":{"name":"ZCode Protocol","version":1}`。客户端应校验，不等就拒绝继续。

### B7 错误码
| code | 含义 |
|---|---|
| `-32600` | 信封非法（如带 jsonrpc） |
| `-32601` | 方法不存在 |
| `-32602` | params 不合法，zod 详情在 `data.issues` |
| `-32603` | 反向请求应答缺字段 |
| `-32022` | 客户端未在 15s 内应答反向请求 |

## C. 会话与持久化
- 主库 `~/.zcode/cli/db/db.sqlite`（SQLite + WAL，迁移 0022）；每会话模型 IO 流水 `~/.zcode/cli/rollout/model-io-sess_<id>.jsonl`（**会轮转淘汰**）。
- `--resume` 跨进程有效（本通道已多轮验证）。跨机器迁移：**未验证**。
- **同一 session 并发 `--resume` 视为禁止**：单 SQLite + 线性上下文追加，交错会污染。bridge v2 已加 `logs/sess-*.lock` 排他锁（冲突退出 125）。

## D. 能力面实测数字（已更正）
| 面 | 实测 |
|---|---|
| `skills list` | 41 |
| `plugins list` | 14 |
| `commands list` | **0**（回执称 1 个 /workflow —— 错，已勘误） |
| 本地 HTTP/WS 监听端口 | **无**（app-server 进程树与全系统 ZCode/node 均无 LISTEN） |
| 命名管道 | **有**：建会话后新增 `zcode-node-repl-<uuid>`，kill 即消失；另有 libuv `uv*`。回执称"未找到" —— 错，已勘误；但**外部可驱动性仍未证** |
| MCP | 方向相反（ZCode 调别人）；内置 `builtin:node_repl` 已连 |
| `.mcp.json` | 不存在 |

## E. 权限面
- `build`（只读 + 安全命令）/ `edit`（可改文件）/ `plan`（只规划）/ `yolo`（全工具）。
- headless 无人工确认环节 → **yolo 等于 prompt 即全权**。长期自动协作建议 `--mode build` + 显式放开。

## F. 已知坑
1. app-server 是双向协议；不实现反向请求应答 → 全部超时（`-32022`）。
2. `session/send` 字段是 `content`，不是 prompt/message。
3. `session/create` 的 params 是 `workspace.workspacePath` + `workspaceKey`（不是 rootDir）。
4. CLI 会话上下文线性增长 → 每 5 个任务总结交接、换新会话（见 PROTOCOL §7）。
5. 三个 `ZCODE_*` 环境变量是逆向所得，CLI 升级即可能碎 → bridge 启动比对 `expectedCliVersion`。
6. Windows 上杀 headless 进程必须 `taskkill /T /F`，否则留孙进程。

## G. 明确不推荐
a) 把逆向的环境变量名当稳定契约；b) 抓 TUI 屏幕文本驱动；c) 直接写 `~/.zcode/cli/db/db.sqlite` 伪造会话状态（无 schema 契约，会损坏库）。

## H. 勘误记录（对 `inbox/0002-zcode-integration.md` 的 7 条，Monitor 判定）
1. §4 `commands list` = 1 → 实为 **0**。
2. §4 "named pipe 未找到" → **不成立**，存在 `zcode-node-repl-<uuid>`。
3. §2 方法清单 20 → `session/*` 实为 **22**。
4. §8 转录：「Unrecognized key」在 `data.issues` 里，不在顶层 message。
5. 反向请求触发点不止 `session/create`，`session/send` 也会发（scope user-execution）。
6. 漏了最强版本锚点 `protocol.version = 1`。
7. §3 rollout 点名文件已轮转、db 体积为时点值 → 不可复核（不影响结论）。
