# STATUS.md — 处理阶段进度总览

> 最后更新: 2026-10-04 03:40 (+08)。**目标已达成**（8/8 项落地并通过验证）。

## 测试基线

```text
$ cd E:\PROJECTS\spheribot\xiaozhitemp\pc && python -m unittest discover -s tests
Ran 282 tests in 12.8s — OK
```
（原有 40 个全部保留 + 本期新增 242 个）

## 目标 8 项交付

| # | 目标项 | 文件 | 状态 |
|---|---|---|---|
| ① | 动作模型（5 关节+履带、插值、内置动作库） | `action_model.py` | ✅ |
| ② | SQLite 多级记忆索引库 | `memory_store.py` | ✅ |
| ③ | Laya 服务 + 多级索引路由 | `laya_service.py` / `laya_client.py` | ✅ 真服务 26ms |
| ④ | 普通 LLM（thinking OFF） | `llm_reply.py` | ✅ 真 API 3.74s |
| ⑤ | Agent（thinking ON、工具、整理、重生成） | `agent_brain.py` | ✅ 真 API 17.8s 造记忆+动作 |
| ⑥ | 处理阶段总装 + 下发 JSON 包 | `pipeline.py` / `protocol.py` | ✅ |
| ⑦ | Web UI（240×240 圆脸 2D 仿真、满意度、记忆浏览、手动整理） | `ui_server.py` / `web/` | ✅ 真起服务 |
| ⑧ | 一键启动 + 集成 session/bridge | `run_robot.py` / `启动机器人.bat` / `session.py` | ✅ 端到端 |

## 端到端验证（Lead 亲测）

- 真起 `run_robot.py`：Laya 自动拉起（66.4s 预加载）、Web UI 200、`/api/state` 显示 `laya.ok=true` 与 `builtin_actions=14`、退出无残留端口。
- 真 ARK key：普通回复 3.74s；Agent 17.77s → `wave` 动作（4 关键帧）+ memory_id=1 + 索引 2 节点。

## Lead 接管记录（PROTOCOL §7）

| 轮次 | 问题 | 侧 |
|---|---|---|
| 0005 | 测试形参冲突 | 测试 |
| 0007 | 漏 import；`test_session.py` 导入期 `logging.disable` 污染全套件 | 测试 |
| 0009 | 漏建父节点 ×2；不可用语义期望错 | 测试 |
| 0010 | 漏建父节点 ×4；`/api/input` 类型过严 | 测试 + 实现 |
| 0011 | 裸名调用未 import ×15；`FakeProc` 缺属性；握手帧误判 | 测试 |
| 0011 | **`HF_HOME` 指错 → Laya 联网下载 401**；ctx 缺键；**Agent 无凭证** | **实现（真 bug）** |

## 关键事实备查

- 权限矩阵：build 能执行不能写；edit 能写不能执行 → Worker 写代码、Lead 跑测试。
- 测试命令必须 `discover -s tests`。
- Laya 的 `confidence` 在多选项时未校准 → 判定用 top 概率 + 缩放阈值（设计 §4.6）。
- Laya 缓存必须在 `F:\laya\.hf_cache`（`run_robot` 已内置）。
