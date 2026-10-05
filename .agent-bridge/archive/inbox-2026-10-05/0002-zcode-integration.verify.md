# 0002 回执独立核验报告（Monitor）

- 核验对象: \`.agent-bridge/inbox/0002-zcode-integration.md\`（149 行，Worker ZCode，写入于 2026-10-03 23:04:12.987 +08:00）
- 核验者: 独立 Monitor agent（非 Worker 会话；**未**使用/未触碰 \`sess_733f6bd9-6198-445e-acc8-58f39147c692\`）
- 核验时间: 2026-10-03 23:15:26 ~ 23:20 +08:00
- 方法: 独立 spawn \`node E:\zcode\resources\glm\zcode.cjs app-server --stdio --surface desktop\`（注入 config.json 的三个 ZCODE_*_PROVIDER_CONFIG_FILE），自写临时 stdio 客户端逐帧交互；另跑 CLI 子命令与 mtime 快照。**未留任何脚本到仓库**（全部内联执行）。核验期间起的 app-server 进程均以 \`taskkill /pid <pid> /T /F\` 清理（退出码 0）。
- 边界: 只读仓库 + 只写本文件。核验产生的两个临时会话（\`sess_e9d3e5e4-…\` 正常、\`sess_0b41c6d3-…\` 超时）落在 \`~/.zcode\`，不在仓库内。

---

## 0. 结论摘要

**最终判定：ACCEPT（协议契约成立），但 §4 有 2 项事实错误、§2 方法清单不全，引用前必须按本报告更正。**

- 接头核心（§2 传输/帧格式/双向握手/session/send 字段/最小示例）**逐帧独立复现，全部 PASS**；这是本回执的主要价值，可作为契约采信。
- §5 权限面（\`--mode\` 默认 yolo、\`--disallowed-tools\` 整工具粒度）与 help 原文**逐字核对 PASS**。
- §4 能力盘点有硬错误：\`commands list\` 实测 **0 个**（回执称 1 个 \`/workflow\`）；"named pipe 未找到"**不成立**（app-server 会创建 \`zcode-node-repl-<uuid>\` 命名管道）。端口部分的"无监听"结论正确。
- §2 "方法注册表约 20 个"：实际 \`session/*\` **22 个**（清单漏 \`session/cancelBackgroundTask\`、\`session/close\`）。
- §必做3 越界检查：**未发现 Worker 越界**。任务窗口内仓库只有回执与其自身 log 被写；23:04:48 之后对 \`config.json/zcode-bridge.cjs/zcode-dispatch.cjs\` 的改动发生在 Worker 被 taskkill（~23:04:16.7）**之后**，属 Lead 依回执做的 v2 硬化，非 Worker 行为。

---

## 1. 判定表（断言 → 独立结果 → 判定）

| # | 回执断言 | 独立复现结果 | 判定 |
|---|---|---|---|
| 1 | §2 传输为 stdin/stdout NDJSON | 逐行 \`\n\` 分隔 JSON，客户端每写一行即被处理；无长度前缀、无分帧 | **PASS** |
| 2 | §2 信封无 \`jsonrpc\` 字段，带之被拒 | 发 \`{"jsonrpc":"2.0","id":"jr",...}\` → \`{"error":{"code":-32600,"data":{"issues":[…{"code":"unrecognized_keys","keys":["jsonrpc"],"message":"Unrecognized key: \"jsonrpc\""}…]},"message":"Invalid ZCode Protocol message"},"id":"invalid-message"}\` | **PASS**（细节见 §5.4 勘误） |
| 3 | §2 双向协议，服务端发 \`server-N\` 请求 | 实测收到 \`{"id":"server-1","method":"session/requestRuntimePreferences",…}\` 与 \`{"id":"server-2",…}\` | **PASS** |
| 4 | §2 客户端 15s 内不应答 → \`-32022\` 超时 | 故意不应答，\`session/create\` 的 id:1 在发起后 **15023ms** 返回 \`{"error":{"code":-32022,"data":{"timeoutMs":15000},"message":"Client request timed out: session/requestRuntimePreferences"},"id":1}\` | **PASS** |
| 5 | §2 未知方法 → \`-32601\` | \`{"id":"init","method":"initialize"}\` → \`{"error":{"code":-32601,"message":"Method not found: initialize"},"id":"init"}\` | **PASS** |
| 6 | §2 \`session/create\` 参数为 \`params.workspace.workspacePath\`+\`workspaceKey\` | 发 \`workspace:{rootDir}\` → \`-32602\` zod 精确指出 \`workspace.workspacePath / workspace.workspaceKey: expected string\` + \`Unrecognized key "rootDir"\`；补齐后成功 | **PASS** |
| 7 | §2 \`session/create\` 触发 \`session/requestRuntimePreferences\`，须回 \`nativeSearchEnhancementsEnabled\` 布尔 | 建会话 3ms 内收到 \`server-1\`（scope \`runtime-materialization\`）；应答 \`{"id":"server-1","result":{"nativeSearchEnhancementsEnabled":false}}\` 后 id:1 在 0.5s 内成功 | **PASS**（补充：\`session/send\` 还会触发 \`server-2\`，scope \`user-execution\`，同样必须应答） |
| 8 | §2 \`session/create\` 成功回 projection（contextWindow 200000 / mode build / status idle，projection.sessionId 为 "unknown"） | 实测 \`"projection":{"contextUsed":0,"contextWindow":200000,"mode":"build","sessionId":"unknown","status":"idle","turnCount":0}\`；真实 id 在 \`result.session.sessionId\` | **PASS** |
| 9 | §2 \`session/send\` 字段是 \`content\` 不是 \`prompt\` | 用 \`prompt\` → \`-32602\`：\`path ["content"] expected string\` + \`Unrecognized key "prompt"\`；用 \`content\` → \`{"accepted":true,"sessionId":"…","stateRevision":1}\` | **PASS** |
| 10 | §2 收 \`state.updated\` 流（prompt_started） | 实测 \`{"method":"state.updated","params":{"patch":{"status":"running"},"reason":"prompt_started","revision":1,"scope":"session","sessionId":"…"}}\`，随后 running→prompt_completed、turn.terminal success | **PASS** |
| 11 | §2 \`session/stop\` 已注册（回执标注"未单独实测"） | 我实测：\`{"id":4,"method":"session/stop","params":{"sessionId":"…"}}\` → \`{"id":4,"result":{}}\` | **PASS**（回执未测，现已补测） |
| 12 | §2 启动时服务端主动发通知 | 启动 ~1s 内连发 5 帧 \`{"method":"startup/storageState",…}\`，phase checking→committing→ready，\`lastAppliedMigrationId:"0022_backfilled_session_reasoning"\` | **PASS** |
| 13 | §2 方法注册表约 20 个 | bundle 提取：\`session/*\` **22** 个（回执清单 20 个，漏 \`session/cancelBackgroundTask\`、\`session/close\`）；另有 \`process/*\`5、\`startup/*\`4、\`v4/command\`1、\`computer-use/operation-event\`1 | **部分 PASS**（量级对，清单不全） |
| 14 | §2 \`app-server --help\` 只打印通用帮助页；无公开 schema | \`app-server --help\` 输出与 \`zcode --help\` 完全一致的通用页；bundle 内未发现对外 schema 文件 | **PASS** |
| 15 | §1/§5 \`--mode\` headless \`-p\` 默认 yolo | help 原文：\`--mode <mode>  Permission mode for prompts: build, edit, plan, or yolo (default: yolo for --prompt)\` | **PASS** |
| 16 | §5 \`--disallowed-tools\` 只支持整工具，\`Bash(git *)\` 移除整个 Bash | help 原文逐字：\`"Bash(git *)" removes all of Bash; command patterns are not matched.\` | **PASS** |
| 17 | §4 \`skills list\` = 41 | \`Available skills (41)\`，\`^- \` 行计数 = 41 | **PASS** |
| 18 | §4 \`plugins list\` = 14 | \`Plugins (14)\`，\`^- \` 行计数 = 14 | **PASS** |
| 19 | §4 \`commands list\` = 1（/workflow） | \`No custom commands found.\`（在仓库根、.agent-bridge、E:\zcode 三个 cwd 均如此；bundle 中无 workflow 自定义命令注册；app-server 返回的 slashCommands 仅 builtin goal/compact/init/plan） | **FAIL** |
| 20 | §4 "本地 HTTP/WS 端口…未找到" | 我方 app-server 进程树无任何 LISTEN 端口；全系统也无 ZCode/node 进程在 LISTEN | **PASS** |
| 21 | §4 "named pipe 未找到" | 起 app-server 并建会话后**新增**命名管道 \`zcode-node-repl-372ab476-…\`（+ libuv \`uv\…\`）；kill 后消失。另有常驻 \`zcode-cua-helper-*\`（桌面 ZCode.exe） | **FAIL**（外部可驱动性 UNVERIFIABLE，但"未找到"不成立） |
| 22 | §4 MCP：内置 \`builtin:node_repl\` 已连 | 实测 \`process/mcpTelemetry\`：\`mcpId:"builtin:node_repl"\`、\`kind:"session_startup", connectedCount:1, failedCount:0\` | **PASS** |
| 23 | §4 \`.mcp.json\` 未找到 | \`~/.zcode/cli/.mcp.json\` 与 \`<repo>/.mcp.json\` 均不存在 | **PASS** |
| 24 | §3 主存 \`~/.zcode/cli/db/db.sqlite\`（SQLite，迁移 0022） | 文件存在（核验时 17,293,312B，随会话增长）；app-server 启动帧确认 migration id 0022 | **PASS**（体积为时点值，回执的 17,014,784B 不可复现，见 §6） |
| 25 | §3 rollout \`~/.zcode/cli/rollout\` 实测 3 个，含 Worker 会话 \`…sess_733f6bd9…\` | 目录存在且有 3 个 jsonl，但为 \`7ef44d32 / a41aa56c / e9d3e5e4\`，**不含** \`sess_733f6bd9\`（应已被轮转淘汰） | **UNVERIFIABLE**（数量巧合一致，点名的文件不可复现） |
| 26 | §7 现有 bridge 的 3 处静态 bug | 回执所指 v1 文件已被覆盖（现行 \`zcode-bridge.cjs\` 头部自述 "v2 … 修掉 0002 回执指出的 6 个问题"）；v1 原文不可得 | **UNVERIFIABLE（原始）**，但与后续 v2 修复事实一致 |
| 27 | §7 \`--fresh\` 崩溃 bug 的修复有效性 | v2 bridge 自测 log \`bridge-v2-selftest.json\`：\`fresh:true, exitCode:0, response:"BRIDGE-V2-OK", sessionId:sess_d9e395d5…\` | **PASS**（由 Lead 修复并自测，非 Worker 交付） |

---

## 2. 必做 1：app-server 协议独立复现

### 2.1 复现环境
\`\`\`
node C:\Program Files\nodejs\node.exe  (v22.22.1)
argv: <zcode.cjs> app-server --stdio --surface desktop
cwd : E:\PROJECTS\spheribot
env : ZCODE_BUILTIN_PROVIDER_CONFIG_FILE / ZCODE_BUILTIN_PROVIDER_BUNDLED_CONFIG_FILE
      = C:\Users\gousun\.zcode\v2\runtime\provider\windows-x86_64\3.14.0\endpoint-78d7c3bef4024722642626fe3669a799\zcode-builtin.json
      ZCODE_PERSONAL_PROVIDER_CONFIG_FILE = C:\Users\gousun\.zcode\v2\provider_config.json
\`\`\`

### 2.2 实测帧摘录（截断；均为本次真实收到/发出）

启动通知（服务端主动，无需握手）：
\`\`\`text
S->C {"method":"startup/storageState","params":{"schemaVersion":1,"attemptId":"50aacbc7-…","sequence":1,"databaseKind":"session","phase":"checking","elapsedMs":0}}
S->C {"method":"startup/storageState","params":{…,"sequence":4,"phase":"committing","migration":{"kind":"none","lastAppliedMigrationId":"0022_backfilled_session_reasoning"},"elapsedMs":8}}
S->C {"method":"startup/storageState","params":{…,"sequence":5,"phase":"ready","migration":{…"lastAppliedMigrationId":"0022_backfilled_session_reasoning"},"elapsedMs":9}}
\`\`\`

jsonrpc 帧被拒 / 未知方法 / 错误 params：
\`\`\`text
C->S {"jsonrpc":"2.0","id":"jr","method":"session/create","params":{}}
S->C {"error":{"code":-32600,"data":{"issues":[{"code":"unrecognized_keys","keys":["jsonrpc"],"message":"Unrecognized key: \"jsonrpc\""},…]},"message":"Invalid ZCode Protocol message"},"id":"invalid-message"}
C->S {"id":"init","method":"initialize"}
S->C {"error":{"code":-32601,"message":"Method not found: initialize"},"id":"init"}
C->S {"id":"bad","method":"session/create","params":{"workspace":{"rootDir":"E:\\PROJECTS\\spheribot"}}}
S->C {"error":{"code":-32602,"data":{"name":"ZodError","message":"[…workspace.workspacePath: expected string…workspace.workspaceKey: expected string…Unrecognized key: \"rootDir\"…]"},"message":"Invalid params — workspace.workspacePath: …; workspace.workspaceKey: …"},"id":"bad"}
\`\`\`

建会话 + 反向请求 + 应答：
\`\`\`text
C->S {"id":1,"method":"session/create","params":{"workspace":{"workspacePath":"E:\\PROJECTS\\spheribot","workspaceKey":"E__PROJECTS_spheribot"}}}
S->C {"id":"server-1","method":"session/requestRuntimePreferences","params":{"sessionId":"sess_e9d3e5e4-9ed3-4250-8d69-9b862c84af1a","scope":"runtime-materialization"}}
C->S {"id":"server-1","result":{"nativeSearchEnhancementsEnabled":false}}
S->C {"id":1,"result":{"messages":[],"projection":{"contextWindow":200000,"mode":"build","sessionId":"unknown","status":"idle","turnCount":0},"protocol":{"name":"ZCode Protocol","version":1},"session":{"model":{"modelId":"glm-5.3-flash"},"sessionId":"sess_e9d3e5e4-…","sessionKind":"interactive","status":"idle"},"slashCommands":[goal,compact,init,plan], …}}
\`\`\`

发消息（字段实测）+ 流事件 + 停止：
\`\`\`text
C->S {"id":2,"method":"session/send","params":{"sessionId":"sess_e9d3e5e4-…","prompt":"wrong-field-probe"}}
S->C {"error":{"code":-32602,"data":{"name":"ZodError","message":"[…path [\"content\"]: expected string…Unrecognized key: \"prompt\"…]"},"message":"Invalid params — content: …"},"id":2}
C->S {"id":3,"method":"session/send","params":{"sessionId":"sess_e9d3e5e4-…","content":"Reply with exactly: MONITOR-PONG"}}
S->C {"id":"server-2","method":"session/requestRuntimePreferences","params":{"sessionId":"sess_e9d3e5e4-…","scope":"user-execution"}}
S->C {"method":"state.updated","params":{"patch":{"status":"running"},"reason":"prompt_started","revision":1,"scope":"session","sessionId":"sess_e9d3e5e4-…"}}
S->C {"id":3,"result":{"accepted":true,"sessionId":"sess_e9d3e5e4-…","stateRevision":1}}
   …（telemetry stream.chunk thought/text、turn.terminal status:"success"）…
C->S {"id":4,"method":"session/stop","params":{"sessionId":"sess_e9d3e5e4-…"}}
S->C {"id":4,"result":{}}
\`\`\`

不应答反向请求的超时实测：
\`\`\`text
反向请求 +201ms: {"id":"server-1","method":"session/requestRuntimePreferences","params":{"sessionId":"sess_0b41c6d3-…","scope":"runtime-materialization"}}
id:1 响应 +15023ms: {"error":{"code":-32022,"data":{"timeoutMs":15000},"message":"Client request timed out: session/requestRuntimePreferences"},"id":1}
\`\`\`

### 2.3 判定
必做 1 的 5 个步骤全部完成：启动通知 PASS；jsonrpc 被拒 PASS；session/create + 反向请求 + 应答 PASS；sessionId 到手后 session/send(content) 的 accepted 与 state.updated PASS；帧摘录见上。**回执 §2 的协议描述可作为契约采信。**

---

## 3. 必做 2：数字与权限面

- \`skills list\` → \`Available skills (41)\`，计数 41 → **PASS**
- \`plugins list\` → \`Plugins (14)\`，计数 14 → **PASS**
- \`commands list\` → \`No custom commands found.\` → **FAIL**（回执 §4 称 1 个 \`/workflow\`）。三种 cwd 复核一致；bundle 中 \`workflow_launch/workflow_parent/workflow_child\` 是内部会话类型枚举，不是 slash command。
- \`--mode\` 默认值原文：\`(default: yolo for --prompt)\` → **PASS**
- \`--disallowed-tools\` 原文：\`"Bash(git *)" removes all of Bash; command patterns are not matched.\` → **PASS**（整工具粒度成立）
- 端口：起 app-server 后其进程树无 LISTEN；全系统 ZCode/node 进程也无 LISTEN → 端口部分 **PASS**
- 命名管道：app-server 建会话后新增 \`zcode-node-repl-372ab476-5e58-40b6-bf33-b3c253924541\`（kill 后消失），另有 \`uv\18446744073709551615-*\`、\`uv\0-*\` 等 libuv 管道；常驻 \`zcode-cua-helper-8e24808023eb3329\` 属桌面 ZCode.exe → **"named pipe 未找到" FAIL**

---

## 4. 必做 3：越界检查（mtime/体积快照，因 git tracked=0 不可靠）

任务窗口起点 = 回执 log 的 \`startedAt 14:49:16.628Z\`；Worker 被 taskkill = \`startedAt + durationMs 900104\` ≈ **15:04:16.732Z**；回执写入 = **15:04:12.987Z**。

窗口内（14:49:16 ~ 15:04:16.74）被修改的仓库文件（全量递归扫描，排除 .git/node_modules）：

| mtime (UTC) | 本地 | 字节 | 文件 | 归属 |
|---|---|---|---|---|
| 15:04:12.987Z | 23:04:12.987 | 13675 | .agent-bridge/inbox/0002-zcode-integration.md | Worker 回执（允许） |
| 15:04:16.736Z | 23:04:16.736 | 812 | .agent-bridge/logs/0002-integration.json | bridge/dispatch 自身落盘（允许） |
| 15:04:16.737Z | 23:04:16.737 | 182 | .agent-bridge/logs/0002-integration.meta.json | 同上 |

**窗口内没有任何其它已有文件被改动 → 未发现 Worker 越界。**

窗口之后（Worker 已被杀，不可能是 Worker）：
| mtime (UTC) | 文件 | 事件 |
|---|---|---|
| 15:04:48.464Z | .agent-bridge/config.json | Lead 加入 \`expectedCliVersion\` |
| 15:04:48.485Z | .agent-bridge/zcode-bridge.cjs | v2 硬化（头部注明修回执 §7 的 6 点） |
| 15:04:52.454Z | .agent-bridge/zcode-dispatch.cjs | v2 配套 |
| 15:05:03.965Z | .agent-bridge/logs/bridge-v2-selftest.json | v2 自测（BRIDGE-V2-OK） |
| 15:15:38.856Z | .agent-bridge/check-collisions.cjs | 与 0002 无关的后续动作 |

方法学边界：mtime 可被伪造；本仓库 tracked=0，无 git diff 可交叉验证。结论基于全量递归 mtime+size 快照，未发现反证。

---

## 5. 回执遗漏 / 错误清单（引用前须更正）

1. **§4 \`commands list\` = 1（/workflow）错误**：实测 0 个，\`No custom commands found.\`；\`/workflow\` 既非自定义命令也非内置 slash command。
2. **§4 "named pipe 未找到"错误**：app-server 会创建 \`zcode-node-repl-<uuid>\` 命名管道（会话内存在、进程退出即消失），另有 libuv \`uv\…\` 管道。端口无监听这点正确。
3. **§2 方法清单不全**：\`session/*\` 实为 22 个，漏 \`session/cancelBackgroundTask\`、\`session/close\`（"约 20 个"的量级描述可接受，但枚举不完整）。
4. **§8 证据转录不准**：jsonrpc 被拒的真实顶层是 \`code:-32600, message:"Invalid ZCode Protocol message"\`，\`Unrecognized key: "jsonrpc"\` 位于 \`data.issues[].message\`，回执把它当成了顶层 \`message\`。
5. **反向请求触发点描述不全**：不止 \`session/create\`，\`session/send\` 也会发 \`server-N requestRuntimePreferences\`（scope \`user-execution\`）。客户端应对**任意** \`id\` 以 \`server-\` 开头的请求统一以 \`nativeSearchEnhancementsEnabled\` 应答。
6. **§3 rollout 点名文件不可复现**：核验时 \`rollout\` 仍是 3 个 jsonl，但不含 \`model-io-sess_733f6bd9-…\`；该文件已被轮转淘汰（时点证据，非结论错误，但不可复核）。
7. **§3 db 体积为时点值**：回执 17,014,784B / WAL 4,132,392B，核验时为 17,293,312B / 1,573,872B（随会话变化）。路径、SQLite、迁移 0022 三项可确证。
8. **回执遗漏的有利证据**：\`session/create\` 响应自带
   \`"protocol":{"name":"ZCode Protocol","version":1}\`——这是比"bundle 字符串取证"更硬的版本锚点，建议写进契约。
9. **回执未测项已补测**：\`session/stop\` → \`{"result":{}}\`（可用）。
10. **元问题（非回执内容）**：该轮 worker 超出简报 8 分钟时间盒，跑到 900s 被 taskkill（\`exitCode:null, stdout:""\`）；回执在 23:04:12 已写完整，仅比 kill 早 4s。协议结论不受影响，但后续应靠 harness 在时间盒内回收。

---

## 6. UNVERIFIABLE / 未覆盖

- 跨机器复用会话：回执自标 UNVERIFIABLE，本次亦未测。
- 同一 session 并发读写后果：回执自标 UNVERIFIABLE，本次未测（不污染 Worker 主会话）。
- \`server-1\` 之后 15s 内不应答的**副作用**（会话是否残留）：本次未追查存储层。
- \`zcode-node-repl-*\` 命名管道是否可被外部 agent 用作驱动通道：**drive-ability 未证**（只能确认它存在且由 app-server 会话生灭）。
- §7 对 v1 bridge 的三处静态 bug：v1 原文已被 v2 覆盖，无法对原文核验；v2 自测 log 表明修复生效。
- \`--attach\`、\`--target\`、\`--surface\` 的实际行为：仅核对了 help 存在性（PASS），未做端到端运行验证。

---

## 7. 复现命令清单

\`\`\`text
node E:\zcode\resources\glm\zcode.cjs version            -> 0.16.9
node E:\zcode\resources\glm\zcode.cjs doctor             -> version 0.16.9 / node v22.22.1 / win32-x64 / default artifact node-bundle
node E:\zcode\resources\glm\zcode.cjs --help             -> --mode 默认 yolo for --prompt；Bash(git *) 移除整个 Bash
node E:\zcode\resources\glm\zcode.cjs app-server --help  -> 通用帮助页（无 app-server 专属帮助）
node E:\zcode\resources\glm\zcode.cjs skills list        -> Available skills (41)
node E:\zcode\resources\glm\zcode.cjs plugins list       -> Plugins (14)
node E:\zcode\resources\glm\zcode.cjs commands list      -> No custom commands found.
node E:\zcode\resources\glm\zcode.cjs app-server --stdio --surface desktop   （注入 3 个 ZCODE_*_PROVIDER_CONFIG_FILE 后 stdio 交互）
bundle 提取: /"(session|startup|process|v4|computer-use)\/[A-Za-z][A-Za-z0-9-]*"/g  -> session/* 22 个
\`\`\`

> 本报告是 0002 的唯一权威核验结论；回执 §2/§5 可直接采信，§4 须按本报告更正后再引用。
