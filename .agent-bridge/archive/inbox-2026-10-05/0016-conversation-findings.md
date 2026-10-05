# 0016 — 两个 bug 已修复并**用真对话复验**（Lead 接管，因 zcode 撞 429 限流）

- 时间: 2026-10-04 14:45 (+08)
- 背景: 0016 两次下发给 zcode 都撞 **HTTP 429 限流**（分别跑了 287s / 321s 后中断，未写任何文件）。按"zcode 干不了就 Lead 上"的约定，Lead 直接接管实现。

## Bug 1 修复（agent 内心独白被当成回复）

- `AGENT_TOOLS` 的 `finish` 改成结构化：`reply_text`（**必填**，直接对用户说的话）+ `summary`（给日志的总结）；
- 循环里分开接：`finish_reply = parsed["reply_text"]`、`finish_summary = parsed["summary"]`；
- 结果组装改为 `reply_text = finish_reply or last_content or DEFAULT_MISS_REPLY`，**绝不回落 summary**；
- 新增常量 `DEFAULT_MISS_REPLY = "好呀，我在呢。"`；
- miss 提示词写明"收尾必须调 finish：reply_text 是直接对用户说的话，summary 是做了什么改动"。

## Bug 2 修复（树小就乱命中）

- 每层 choice 的 criteria **固定追加逃生项** `__none__`（描述："以上都不属于…"）；模型选它 → 该层判 MISS；
- 候选数含逃生项（`n_options = len(children) + 1`）；
- 只有 1 个真实候选时额外收紧到 `TWO_WAY_MIN_PROB = 0.75`（实测 n=2 时 `p_min` 本身即 0.75，属同一门槛的显式兜底）；
- 逃生项**不写入**记忆库索引树，仅出现在 criteria 里。

## 复验（同一段真对话，真 Laya + 真 DeepSeek）

| 轮次 | 修复前 | 修复后 |
|---|---|---|
| T1 `你好呀` | 回复是元叙述："用户只是打招呼…判定不值得建新记忆…" | **"你好呀！我是小 S，有什么想聊的？"** |
| T4 `往前开一点然后左转` | 命中 greeting/wave，回复"往前开"但**动作是挥手** | **MISS**（轨迹 `__none__(p1=0.80,fail)`）→ agent 新建 `command/move` 记忆，动作 `forward_then_left` |
| T2/T3 | — | 正确命中 `greeting/hello`（p1 0.96~0.99），动作 wave + 表情 happy |

- 记忆树从 2 节点长到 4 节点 / 2 条记忆，说明 MISS→agent→建记忆 的闭环在正常工作；
- 对话历史 8 条（user/assistant 双角色）全部落库。

## 遗留（诚实记录）

- **尚未补单元回归测试**：`finish` 的 reply_text/summary 契约目前只有端到端验证，没进 unittest；下次动 agent_brain 时要补一条，否则可能悄悄回归。
- agent 路径 18~20s 偏慢（DeepSeek flash + thinking + 多步工具），若要提速可减 `max_steps` 或换更快的模型。
- T4 的移动指令配了 `happy` 表情，语义上更该是 `neutral` 或 `alert`——属提示词调优，不阻塞。
