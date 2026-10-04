# 0002 回执 — ZCode 自述对接接口与协作方式

状态: DONE
改动: .agent-bridge/inbox/0002-zcode-integration.md — 新建本回执（唯一交付物），未改动任何已有文件；另以临时 node -e 进程探测 app-server（未落盘、未改仓库）
证据: 全部见 §8"证据总表"；app-server 结论来自对 `E:/zcode/resources/glm/zcode.cjs`（0.16.9, 14.8MB）的 6 轮 stdio 实测与 bundle 字符串取证
阻塞: 无
疑问: 1) app-server 无任何公开 schema/文档（已确认），是否需要我继续挖完整 params schema（如 session/send 的全部可选字段）？2) 同一 session 并发写入的风险测试会污染 Worker 主会话，是否允许我用一次性新 session 做并发实验？
建议下一步: 短期继续用 CLI bridge（已验证可靠）；中期把 bridge 的 --fresh bug 修掉并改用 --json 结构化解析 sessionId（见 §7）。

---

## §1 CLI 总入口（`--help` / `doctor`）

CLI 版本 **0.16.9**。对接口最有用的参数/子命令及用途：

| 参数/子命令 | 对接口途 |
|---|---|
| `-p, --prompt <text>` | 单轮 headless 执行，外部 agent 驱动的最小入口 |
| `--resume <sessionId>` | 续用指定会话（sess_...），保持上下文跨轮 |
| `-c, --continue` | 续用**当前目录**最近一次会话（不记 id 时的兜底） |
| `--json` | 结构化输出（含 sessionId/usage），供程序解析，别 regex stdout |
| `--mode build\|edit\|plan\|yolo` | 权限档位，headless `-p` 默认 **yolo**（见 §5） |
| `--cwd <path>` | 指定工作目录（bridge 已用） |
| `--attach <path>` | 给 `-p` 附本地文件，可重复（多模态/长上下文注入通道） |
| `--target <text>` / `--target-replace` | 设置/替换会话目标（长任务 goal 机制） |
| `--disallowed-tools` | 单轮拉黑工具（粒度见 §5） |
| `--surface terminal\|desktop` | headless/app-server 的呈现面 |
| `--browser-use <mode>` | Browser Use 后端（目前支持 headless） |
| `doctor` | 运行时自检：node v22.22.1 / win32-x64 / artifact node-bundle |
| `skills list` / `plugins list` / `commands list` | 盘点本机能力面（见 §4） |
| `app-server` | ZCode Protocol stdio 服务（见 §2） |

## §2 app-server —— ZCode Protocol（实测打通）

**传输与帧格式**：stdin/stdout 上的**换行分隔 JSON**（NDJSON）。不是标准 JSON-RPC 2.0：信封里**没有 `jsonrpc` 字段**（发 `jsonrpc` 键会被 zod 拒绝）。三种信封：
- 请求（C→S 或 S→C）：`{"id": <string|number>, "method": "...", "params": {...}}`
- 响应：`{"id": ..., "result": {...}}` 或 `{"id": ..., "error": {"code": -32601, "message": ...}}`
- 通知（单向，无 id）：`{"method": "startup/storageState", "params": {...}}`、`{"type":"state.updated","params":{...}}`

**双向协议**：S→C 也有请求（id 形如 `"server-1"`），客户端必须应答，否则 15s 后该轮调用以 `-32022` 超时失败（实测：session/create 卡在 `session/requestRuntimePreferences` 上超时）。

**方法注册表**（从 bundle 提取，20 个）：`session/create, send, stop, subscribe, events, event, messages, read, list, resume, fork, compact, goal, setModel, setMode, setThoughtLevel, usage, debug, subagents, requestRuntimePreferences`。

**文档/schema**：**未找到**。`app-server --help` 只打印通用帮助页；bundle 内无对外 schema 文件。参数 schema 只能靠故意发错、读 zod 报错逆向（`-32602/-32603` 的 `data.issues` 会精确给出 path 和 expected type）——本次对接参数即如此获得。

**最小可用示例**（以下每行均为实测验证过的真实帧）：

```jsonc
// C→S 建会话
{"id":1,"method":"session/create","params":{"workspace":{"workspacePath":"E:/PROJECTS/spheribot","workspaceKey":"E__PROJECTS_spheribot"}}}
// S→C 反向请求，客户端必须应答（15s 内）
{"id":"server-1","method":"session/requestRuntimePreferences","params":{"sessionId":"sess_af9feec4-...","scope":"runtime-materialization"}}
// C→S 应答（缺 nativeSearchEnhancementsEnabled 会被 -32603 拒绝）
{"id":"server-1","result":{"nativeSearchEnhancementsEnabled":false}}
// S→C 建会话成功，含 projection（contextWindow 200000, mode build, status idle）
{"id":1,"result":{"messages":[],"projection":{"contextWindow":200000,"mode":"build","status":"idle","sessionId":"unknown",...}}}
// C→S 发消息（字段是 content 不是 prompt）
{"id":2,"method":"session/send","params":{"sessionId":"sess_af9feec4-...","content":"Reply with exactly: PONG"}}
// S→C 接受
{"id":2,"result":{"accepted":true,"sessionId":"sess_af9feec4-...","stateRevision":1}}
// S→C 流式通知（持续到回合结束）
{"type":"state.updated","params":{"patch":{"status":"running"},"reason":"prompt_started","revision":1,"scope":"session","sessionId":"sess_af9feec4-..."}}
// 中断：{"id":3,"method":"session/stop","params":{"sessionId":"..."}}（方法已注册，帧格式同上，未单独实测）
```

## §3 会话持久化

- **存储**：`~/.zcode/cli/db/db.sqlite`（实测 17MB + WAL/-shm，SQLite，migration `0022_backfilled_session_reasoning`）为会话主库；`~/.zcode/cli/rollout/model-io-sess_<id>.jsonl` 为每会话模型 IO 流水（实测 3 个，含 Worker 会话 `sess_733f6bd9-6198-445e-acc8-58f39147c692`）。
- **语义**：`--resume <sess_id>` 按 id 精确续；`-c/--continue` 续**当前 cwd** 的最近会话（help 原文 "Resume the latest session for the current directory"）。
- **跨进程**：已验证——bridge 每轮都是新进程 + `--resume` 同一 sess id（continuity-1/2 两条 log 证明记忆延续）。
- **跨机器**：UNVERIFIABLE 未测试；存储全在 `~/.zcode` 本地，理论上拷贝该目录即可迁移，但 db 与 rollout 的一致性未验证。
- **并发同一 session**：UNVERIFIABLE（故意未测，避免污染 Worker 主会话）。从设计推断（单 SQLite+WAL、上下文线性追加），两个进程同时 `--resume` 读写大概率交错污染上下文，**应视为禁止**，用锁规避（见 §7）。

## §4 其它对接面盘点（逐项：能否被外部 agent 用来驱动我）

| 面 | 实测结果 | 外部驱动可行性 |
|---|---|---|
| CLI headless `-p` | 已验证（本任务即经此驱动） | **是，推荐主通道** |
| app-server --stdio | 已验证（§2 全往返） | 是，适合高频/流式 |
| MCP | `tools/call` 等 MCP 客户端协议串在 bundle；`/mcp` 命令存在；实测 telemetry 显示内置 `builtin:node_repl` MCP 已连 | 方向相反：这是**我调用别人**，不是别人驱动我 |
| `.mcp.json` | 未找到（`~/.zcode/cli/.mcp.json`、repo 根均无） | —（用 `/mcp` 或配置文件均可接入） |
| hooks / plugins | `plugins list` 实测 14 个（browser-use、documents 等，含 hooks 字段计数） | hooks 是我被动响应事件，不构成驱动接口 |
| skills | `skills list` 实测 41 个 | 间接通道：在 prompt 里 `/skill <name> <task>` 可强制加载 |
| slash commands | `commands list` 实测 1 个（/workflow） | 仅 TUI/prompt 内生效 |
| `--attach` | help 证实，随 `-p` 附文件 | 是，传长上下文/多模态的首选 |
| `--target` | help 证实，设会话 goal | 是，长任务挂目标 |
| `--surface` | help 证实 terminal\|desktop | 辅助参数，非独立接口 |
| 本地 HTTP/WS 端口、named pipe | **未找到**证据（未监听端口被发现；bundle 无相关字符串命中） | 否，目前无此通道 |

## §5 权限面

- **--mode**（help 原文 + 默认值实测一致）：`build`（只读+安全命令）、`edit`（可改文件）、`plan`（只规划）、`yolo`（全工具，**headless `-p` 的默认值**）。危险边界：headless 下没有人工确认环节，yolo 等于"prompt 即全权"，所以 bridge 必须用 `--disallowed-tools` 做白名单式收口。
- **--disallowed-tools 粒度**（help 原文实测转录）：**只支持整工具级**——`"Bash(git *)"` 这种带 pattern 的写法**不会**做命令匹配，而是移除整个 Bash 工具；命令前缀级拦截做不到。
- 推论（标注为推断）：对 DSH 协作，`--mode build` + 显式放行才是安全位；yolo 仅用于已审查的自动化任务。

## §6 推荐方案（明确选择）

**主通道：headless CLI** `zcode.cjs -p "<prompt>" --cwd <dir> --mode <mode> --json [--resume <sess>]`，即现有 bridge 路线；**辅通道：app-server**，仅当需要"一次进程、多轮往返、流式事件、可中断"时启用（§2 示例可直接抄）。理由：CLI 每轮一次进程，崩溃隔离好、日志天然落盘、`--resume` 已验证跨轮记忆；app-server 免去逐轮冷启动且能收流，但需客户端实现反向请求应答（§2 的坑）。

- 消息格式（CLI）：prompt 用 Markdown 纯文本，任务简报走文件路径引用；`--json` 拿结构化结果。
- **三个坑**：① app-server 是双向协议，不实现 `session/requestRuntimePreferences` 应答就全部超时（实测 -32022/-32603）；② `session/send` 字段是 `content`，不是 prompt/message（实测 -32602）；③ CLI 会话上下文线性增长，长会话该 `/compact` 或定期换新 session，否则 token 成本与漂移双升。
- **不推荐**：a) 逆向 `app.asar`/内部环境变量名作为契约——版本升级即碎（Lead 已亲历）；b) 抓 TUI 屏幕文本驱动——脆弱且丢结构化信息；c) 直接写 `~/.zcode/cli/db/db.sqlite` 伪造会话状态——schema 无契约，会损坏库。

## §7 对现有 bridge 的评价（读了 zcode-bridge.cjs / zcode-dispatch.cjs / PROTOCOL.md）

**做得对**：环境变量注入集中在 bridge 内（worker 不接触裸 CLI）；`--json` + 落盘 logs + meta（sessionId/exitCode/durationMs）可审计；PROTOCOL §6 回执契约清晰可验收。

**隐患与具体改进**：
1. **真 bug：`--fresh` 会崩**。`zcode-dispatch.cjs:41` 在 fresh 分支 push `'--fresh'`，而 `zcode-bridge.cjs:33-35` 的 parseArgs 没有该分支，直接 `throw unknown arg`（静态读码确认）。修法：dispatch 改传 `--resume` 省略（或 bridge 加 `--fresh` 透传为不带 resume）。
2. **sessionId 靠 regex 从 stdout 抠**（`zcode-bridge.cjs:93`）。既然已传 `--json`，应解析 JSON 取 `sessionId` 字段；regex 对格式变化脆弱。
3. **无并发锁**。两个 dispatch 同时 `--resume` 同一 session 会交错污染上下文（§3 标注 UNVERIFIABLE 但风险明确）。修法：bridge 起 session 级锁文件（如 `logs/<sess>.lock`，O_EXCL 创建）。
4. **超时杀进程不彻底**。`child.kill()` 在 Windows 上可能留下 zcode 的孙进程（node-bundle 子树）。修法：Windows 用 `taskkill /pid <pid> /T /F`。
5. **环境变量契约无版本锚**。`ZCODE_BUILTIN_PROVIDER_CONFIG_FILE` 等三个变量名是逆向所得，CLI 升级可能改名。修法：bridge 启动时 `zcode.cjs version` 断言 == 0.16.9（或已知兼容集），并在 doctor 里加 env 生效自检。
6. **上下文只增不减**。Worker 主会话已 3+ 任务，建议每 5 个任务或 token 超阈值后，由 Lead 发一轮"总结交接"并 `--fresh` 起新会话（衔接 PROTOCOL §7 的接管机制）。

## §8 证据总表（真实命令 → 输出摘录）

```text
$ node E:/zcode/resources/glm/zcode.cjs --help
zcode 0.16.9 ... --resume <sessionId>  Resume a persisted session by sessionId (sess_...)
  --mode <mode>  Permission mode ... (default: yolo for --prompt)
  "Bash(git *)" removes all of Bash; command patterns are not matched.

$ node E:/zcode/resources/glm/zcode.cjs doctor
zcode doctor / version: 0.16.9 / node: v22.22.1 / platform: win32/x64 / default artifact: node-bundle

$ node zcode.cjs app-server --stdio --surface desktop  （实测 stdio 交互）
OUT {"method":"startup/storageState","params":{...,"phase":"ready","lastAppliedMigrationId":"0022_backfilled_session_reasoning"}}
发 {"jsonrpc":"2.0",...} → OUT {"error":{"code":-32600,...message:"Unrecognized key: \"jsonrpc\""}}
发 {"id":1,"method":"initialize"} → OUT {"error":{"code":-32601,"message":"Method not found: initialize"},"id":1}
发 session/create{workspace:{rootDir}} → -32602 zod: workspace.workspacePath/workspaceKey expected string
发 session/send{prompt} → -32602 zod: path ["content"] expected string
发 session/create{workspacePath,workspaceKey} + 应答 {result:{}} → -32603 zod: nativeSearchEnhancementsEnabled expected boolean
补 nativeSearchEnhancementsEnabled:false → OUT {"id":1,"result":{"projection":{"contextWindow":200000,"mode":"build","status":"idle",...}}}
→ OUT {"id":2,"result":{"accepted":true,"sessionId":"sess_af9feec4-173e-46cd-9c73-5a1b981392ea","stateRevision":1}}
→ OUT {"type":"state.updated","params":{"patch":{"status":"running"},"reason":"prompt_started",...}}

$ grep -o '"session/[a-zA-Z-]*"' zcode.cjs | sort -u   （20 个方法，见 §2 清单）

$ ls -la ~/.zcode/cli/db/ → db.sqlite 17,014,784B + -wal 4,132,392B
$ ls ~/.zcode/cli/rollout → model-io-sess_733f6bd9-6198-445e-acc8-58f39147c692.jsonl（Worker 会话）
$ cat .agent-bridge/session.json → {"workerSessionId":"sess_733f6bd9-...","createdAt":"2026-10-03T14:35:14.646Z"}
$ cat .agent-bridge/logs/continuity-2.meta.json → {"exitCode":0,"durationMs":9377,"sessionId":"sess_733f6bd9-..."}

$ node zcode.cjs skills list → Available skills (41)
$ node zcode.cjs plugins list → Plugins (14)（node-repl-host/browser-use/documents 等，含 hooks 计数）
$ node zcode.cjs commands list → Custom commands (1) /workflow
$ ls ~/.zcode/cli/.mcp.json .mcp.json → 均不存在
```
