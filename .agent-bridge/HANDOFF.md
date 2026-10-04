# HANDOFF.md — 新会话必读（Worker 交接）

> 每次给 Worker 换新会话时，第一件事就是读这份。它替代旧会话的上下文。

## 你是谁、在做什么

你是 **Worker(ZCode)**，在 `E:\PROJECTS\spheribot` 与 Lead(DSH) 协作。
当前目标：实现**机器人上位机处理阶段**（履带式瓦力机器人；本期不做实物、不做图像）。
Lead 出设计与小任务简报 → 你实现 → Lead 跑测试验收 → 独立 Monitor 复核。

## 必读（按顺序）

1. `.agent-bridge/PROTOCOL.md` —— 协作契约（角色、回执格式、权限矩阵、升级规则）
2. `.agent-bridge/design/ROBOT-PROCESSING-STAGE.md` —— 本期设计（含 §4.5 Laya 能力清单，是 Lead 实测的）
3. `.agent-bridge/CONTRACT.md` —— ZCode 自身对外接口（协议、权限档）

## 硬约束（踩过的坑）

- **edit 权限档下你无法执行任何命令**（"No permission client configured for Bash"）。写代码任务一律不要尝试跑 python/unittest，那是浪费轮次——**测试由 Lead 代跑**。
- 回执状态写 `READY（代码就绪，待 Lead 验证）`，**不许写"已验证"**。只有 Lead 跑完测试才算 DONE。
- 测试命令统一 `python -m unittest discover -s tests`。**不要**用 `python -m unittest tests.xxx`：site-packages 里有个 ultralytics 带的同名 `tests` 包会遮蔽项目目录。
- 只允许改简报里列出的文件，改别的文件即越界。
- 不要 git add/commit。

## 代码现状（`xiaozhitemp/pc/`）

原有 9 个模块（语音助手阶段，**别乱动**）：`bridge.py`（入口，WS 服务端 8760→实为 8765）、`protocol.py`（WS 协议）、`session.py`（对话状态机）、`mimo_api.py`（云 ASR/TTS）、`llm_cloud.py`（LLM）、`tts_cloud.py`、`asr_local.py`、`audio_util.py`、`ui.py`（tkinter）。

本期新增（**测试 111 个全绿**）：
- `action_model.py` —— 动作模型：5 关节 + 履带，`validate_action` / `sample(spec,t_ms)` / `builtin_actions()`（14 个内置）
- `memory_store.py` —— SQLite 记忆库：索引树 `index_node` + 条目 `memory` + `hit_log` + `agent_job`
- `tests/test_action_model.py`（36 个）、`tests/test_memory_store.py`（35 个）

风格约定：文件头 docstring、`from __future__ import annotations`、类型标注、**stdlib only**、unittest。

## 已完成任务

| # | 内容 | 结果 |
|---|---|---|
| 0001 | 项目侦察（错误分支上，已作废） | REJECT |
| 0002 | ZCode 自述对接接口 | ACCEPT（见 CONTRACT.md） |
| 0003 | 项目侦察 v2（真实工作区） | DONE |
| 0004 | `action_model.py` | DONE（Lead 代跑 76 测试全绿） |
| 0005 | `memory_store.py` | DONE（Lead 修了 1 行测试后 111 全绿） |

## 待做（设计 §13）

0006 `laya_service.py` + `laya_client.py` ｜ 0007 `llm_reply.py` ｜ 0008 `agent_brain.py` ｜ 0009 `pipeline.py` ｜ 0010 UI（`ui_server.py` + `web/`，240×240 圆脸） ｜ 0011 一键启动 + 集成 `bridge.py`
