# .agent-bridge — DSH ⇄ ZCode 协作通道

一句话：**DSH 当 Lead 出计划，ZCode 当 Worker 干活，第三条独立视线的子智能体负责复核。**

## 结果：通道已打通 ✅

| 能力 | 状态 | 证据 |
|---|---|---|
| 联系上 ZCode agent | ✅ | 首轮回复 `ZCODE-ONLINE` |
| 结构化回包 | ✅ | `--json` → `{sessionId, response, usage, projection}` |
| 多轮会话记忆 | ✅ | 复述首轮埋的 token `ALPHA-77` |
| 在共享目录写文件 | ✅ | 写出 `inbox/zcode-write-test.md`，内容逐字一致 |
| 真实任务执行 | ✅ | 任务 0001 侦察，5.1 分钟 / 8 次模型调用 / 回执 92 行 |

## 原理

ZCode 桌面版自带的 CLI（`E:\zcode\resources\glm\zcode.cjs`，v0.16.9）支持 headless 单轮模式。
桌面版平时就是用它跑 `app-server --stdio`。唯一门槛是它启动时要读 built-in provider 配置，
直接跑会报"无法定位 CLI ZCode Built-in Provider Config"；本通道通过注入三个环境变量解决：

```
ZCODE_BUILTIN_PROVIDER_CONFIG_FILE
ZCODE_BUILTIN_PROVIDER_BUNDLED_CONFIG_FILE
ZCODE_PERSONAL_PROVIDER_CONFIG_FILE
```

（见 `config.json`，路径由 `.zcode/v2/runtime/provider/...` 自动发现）

- 用的是**你自己的 Z.AI coding plan 账号**（modelProviderFamily: bigmodel / oauth），每轮消耗真实额度。
- headless 会话落库在 `~/.zcode/cli/db/db.sqlite`（与桌面版同一个库），单轮记录另存
  `~/.zcode/cli/rollout/model-io-sess_<id>.jsonl`。

## 用法

```powershell
# 1) 写任务简报
#    .agent-bridge/outbox/0002-<slug>.md   （格式见 PROTOCOL.md 第 5 节）

# 2) 下发（自动续用 Worker 主会话）
node .agent-bridge/zcode-dispatch.cjs .agent-bridge/outbox/0002-<slug>.md

# 3) 读回执
#    .agent-bridge/inbox/0002-<slug>.md    （格式见 PROTOCOL.md 第 6 节）
```

底层驱动：`zcode-bridge.cjs`（`--prompt-file` / `--resume` / `--mode` / `--json` / `--timeout`）。
每轮 stdout/stderr/耗时/退出码落盘到 `logs/<label>.json`。

## 目录

```
outbox/   Lead 写：任务简报（唯一任务来源）
inbox/    Worker 写：任务回执（唯一交付载体）
logs/     bridge 自动写，禁止手改
PROTOCOL.md      协作契约（角色/格式/升级/并发）
session.json     Worker 主会话 id
config.json      路径与环境配置
```

## 已完成

- **0001 项目侦察** → `inbox/0001-project-recon.md`（zcode 执行，5.1 分钟）
- **0001 独立核验** → `inbox/0001-project-recon.verify.md`（Monitor 子智能体，**REJECT**，纠正了 0001 的致命误判）
- **0002 ZCode 自述对接接口** → `inbox/0002-zcode-integration.md`（zcode 执行，149 行；它实测打通了 app-server 协议，并反过来指出本 bridge 的 6 个缺陷）
- **0002 独立核验** → `inbox/0002-zcode-integration.verify.md`（Monitor，200 行）判定 **ACCEPT**：协议核心逐帧复现全 PASS，附 7 条勘误
- **权威接口契约** → `CONTRACT.md`（已核验版 v1，引用接口以此为准）

## ⚠️ 仓库真实状态（Lead 与 Monitor 双方独立确认）

工作区当前在 **空分支 `main`**（只有 1 个 init 提交，tracked 文件 0 个）。
真正的工程在 **`feature/hardware-schematic`**：47 个提交、47 个 tracked 文件（完整固件 `device/` 与上位机 `pc/` 源码、`plan/hardware-schematic.md` 388 行整机硬件定稿）。

```
git reflog → 4113d60 HEAD@{2026-10-03 22:20:39}: checkout: moving from feature/hardware-schematic to main
```

那次切分支把 47 个 tracked 文件从工作区删掉了，只剩 untracked 的 build 产物、`3d/`、`pcb/`。
**`3d/`(10-02) 与 `pcb/`(10-03) 从未被任何提交跟踪**，是最新工作且零备份。

恢复无冲突（已核验：47 个 tracked 文件与 1388 个 untracked 文件交集为 0）：

```
git checkout feature/hardware-schematic   # 等用户拍板后再执行
```

## 通道 v2（2026-10-03 晚）

zcode 在 0002 回执里指出 bridge 的 6 个问题，全部已修并自测：

| # | 问题 | 修法 |
|---|---|---|
| 1 | `--fresh` 会让 bridge 抛 unknown arg（dispatch 必崩） | parseArgs 支持 `--fresh` |
| 2 | sessionId 靠 regex 从 stdout 抠 | 优先 JSON.parse `--json` 载荷，regex 兜底 |
| 3 | 无并发锁，两个 `--resume` 会污染上下文 | `logs/sess-*.lock`（O_EXCL + pid 存活检查），冲突退出 125 |
| 4 | Windows 上 `child.kill()` 留孙进程 | `taskkill /pid <pid> /T /F`，超时退出码 124 |
| 5 | 三个环境变量名是逆向所得，升级即碎 | 启动比对 CLI 版本与 `config.expectedCliVersion`，不符告警 |
| 6 | 上下文只增不减 | PROTOCOL §7 增加“每 5 个任务总结交接、换新会话” |

自测：`logs/bridge-v2-selftest.meta.json` → `exitCode 0, sessionId sess_d9e395d5…, cliVersion 0.16.9`

## 你也可以直接给 zcode 发话

```
node .agent-bridge/zcode-say.cjs "把这段话说给 zcode"
node .agent-bridge/zcode-say.cjs --file msg.txt
node .agent-bridge/zcode-say.cjs "..." --fresh --mode plan
```
