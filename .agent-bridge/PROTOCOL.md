# .agent-bridge — DSH ⇄ ZCode 协作协议 v1

> 本文件是两个 agent 的共同契约。任何一方改动本文件必须在本轮报告中说明原因。

## 1. 角色

| 角色 | 是谁 | 职责 |
|---|---|---|
| **Lead（主导/规划）** | DSH agent（当前会话） | 拆解任务、写任务简报、定义验收标准、审核产出、zcode 连续失败时接管 |
| **Worker（执行）** | ZCode agent（GLM，session 见 §3） | 一次只做一件小任务，写回执报告，遇到阻塞立刻上报 |
| **Monitor（监测/检查）** | DSH 子智能体 | 独立复算与取证，不信任何一方的自述，输出逐条判定 |

## 2. 通信通道（已验证）

> 接口的**权威版本**见 `CONTRACT.md`（Worker 自述 + Monitor 逐帧核验 + 7 条勘误）。本节只讲怎么用。

ZCode 桌面版自带的 CLI 支持 headless 单轮对话，可复用会话：

```powershell
node .agent-bridge/zcode-bridge.cjs `
  --prompt "..."            # 或 --prompt-file <path>
  --resume <sess_id>        # 续用同一会话（保持上下文）
  --cwd E:\PROJECTS\spheribot `
  --mode yolo `
  --json --label <name> --timeout 600000
```

- 运行时环境（provider 配置）在 `config.json` + `zcode-env.ps1`，bridge 会自动注入。
- `--json` 返回结构化结果：`{sessionId, response, usage, projection}`。
- 每轮记录落盘：`.agent-bridge/logs/<label>.json`（含 stdout/stderr/耗时/退出码）。
- **已验证能力**：跨轮记忆、写文件、工具调用（yolo 模式默认开）。
- 更省事的下发方式（推荐）：

```powershell
node .agent-bridge/zcode-dispatch.cjs .agent-bridge/outbox/0002-xxx.md          # 执行轮，续用主会话
node .agent-bridge/zcode-dispatch.cjs .agent-bridge/outbox/0002-xxx.md --discuss # 讨论轮，只出意见不执行
node .agent-bridge/zcode-dispatch.cjs .agent-bridge/outbox/0002-xxx.md --fresh   # 新会话（上下文爆了才用）
```

- **并发规则**：同一 session 同一时刻只能有一轮在跑（两个进程同时 `--resume` 会互相污染）。不同 session 可并行。

## 3. 会话

- Worker 主会话：`MAIN_SESSION`（写在 `.agent-bridge/session.json`，脚本自动维护）
- 一个任务 = 一轮 `--resume`，保持连续上下文。

## 4. 文件契约

```
.agent-bridge/
  outbox/  NNNN-<slug>.md    # Lead 写：任务简报（唯一任务来源）
  inbox/   NNNN-<slug>.md    # Worker 写：任务回执（唯一交付载体）
  logs/                      # bridge 自动写，任何人不许手改
  PROTOCOL.md                # 本文件
  session.json               # 当前 Worker 会话 id
```

编号规则：四位递增，outbox/inbox 同号对应。**一个编号只允许一个写入者。**

## 5. 任务简报（Lead → Worker）必须包含

1. 编号 + 标题
2. 背景（一句话，为什么做）
3. 具体动作（可执行、可核对，禁止"优化一下"这类模糊动词）
4. 交付物（确切文件路径 / 确切命令）
5. 验收标准（Lead 或 Monitor 能独立复现的判据）
6. 边界（不许动什么）
7. 时间盒

## 6. 任务回执（Worker → Lead）必须包含

> **权限档决定谁来落盘**（2026-10-03 实测：`--mode build` 下 Worker 没有写文件权限，会直接回 WORK-BLOCKED 式的拒绝）：
> - **只读任务（build / plan）**：Worker 把回执正文作为**最终回复**输出；`zcode-dispatch.cjs` 自动把它落盘成 `inbox/NNNN-*.md`（默认对非 edit 档启用）。
> - **写任务（`--write` → edit）**：Worker 自己写回执与交付物。

```
状态: DONE | READY | BLOCKED | FAILED
（READY = 代码/文档已就绪但本档无法执行验证，等 Lead 代跑；它不是 DONE，不许写成已验证）
改动: <文件路径> — <改了什么、为什么>        （没有就写"无"）
证据: <命令> → <真实输出摘录>                 （必须是真的跑过的）
阻塞: <卡在哪、需要谁做什么>                  （没有写"无"）
疑问: <需要 Lead 决策的点>                    （没有写"无"）
建议下一步: <一句话>
```

**硬规则**：不许编造证据；没跑过就不许写"已验证"；做不到就写 BLOCKED/FAILED，比假装 DONE 强。

## 7. 升级与接管

- Worker 收到 `BLOCKED` 或回执不合规 → Lead 追问一次（同一会话，指出具体缺什么）。
- 同一任务连续 2 次不达标 → Lead 直接接管，Worker 降级为辅助。
- Lead 接管后必须在回执文件里写明接管原因，不许静默改写。

## 8. 讨论机制

- 需要讨论时 Lead 用 `--resume` 发"讨论轮"：给出双方观点、给 Worker 一次反驳机会、记录结论。
- 结论以文件为准（写进对应编号的 report 或 `DECISIONS.md`），口头结论不算数。

## 8.5 权限档（2026-10-03 用户拍板）

- **默认 `--mode build`**（只读 + 安全命令）。侦察、审计、只读盘点都走这一档。
- 需要改文件的活，Lead 必须**显式放开**：`node .agent-bridge/zcode-dispatch.cjs <brief> --write`（等价 `--mode edit`）。
- `--mode yolo`（全工具、无人工确认）**只在 Lead 明确批准且已审查动作范围时**使用；headless 下它等于「prompt 即全权」。
- `--disallowed-tools` 只有**整工具粒度**（写 `\"Bash(git *)\"` 也会移除整个 Bash，pattern 不匹配），所以收口靠 mode，别指望它做命令级白名单。

## 8.6 权限档 × 能力矩阵（2026-10-04 实测补充）

| 档 | 读文件 | 写文件 | 执行命令 |
|---|---|---|---|
| `build` | ✅ | ❌（实测回 WRITE-BLOCKED） | ✅ 安全命令（复合命令含 `;` 会被整体拒） |
| `edit` | ✅ | ✅ | ❌ 实测全部被拒：`No permission client configured for Bash` |
| `yolo` | ✅ | ✅ | ✅ 全工具、无确认 |

**因此写代码任务的正确分工是**：Worker 在 `--write`（edit）档只负责**写代码**，**由 Lead 代跑测试并回传结果**；Worker 不得声称"已验证"。若某任务必须由 Worker 自己迭代跑测试，才由 Lead 显式改用 `yolo` 并在简报里写明动作范围。

**测试命令统一用** `python -m unittest discover -s tests -v`：系统 Python 的 site-packages 里有一个 ultralytics 带的同名 `tests` 包，会遮蔽项目目录，`python -m unittest tests.xxx` 会加载到它并因 torch DLL 损坏而炸。

## 9. 并发与安全

- 同一时刻一个文件只有一个写入者；Lead 和 Worker 不同时改同一文件。
- Worker 不许改 `.git`、`logs/`、`config.json`、`PROTOCOL.md`。
- 破坏性操作（删除/移动/格式化/覆盖未备份文件）必须先问 Lead。
