# 0005 — memory_store.py（SQLite 多级记忆索引库）

- **编号**: 0005
- **权限档**: edit（Lead 已 --write 放开）。**重要：本档下你无法执行任何命令**（实测 "No permission client configured for Bash"），所以：
  - **不要尝试跑 python/unittest/py_compile**，那是浪费轮次；测试由 Lead 代跑。
  - 回执状态按新约定写 `READY（代码就绪，待 Lead 跑测试）`，并在"证据"里只写你真实做过的静态检查（读文件、grep 计数等），**不许写"已验证"**。
- **背景**: 设计见 `.agent-bridge/design/ROBOT-PROCESSING-STAGE.md` 第 3 节（先读），第 4.5 节讲 Laya 路由会怎么用它。
- **依赖**: `xiaozhitemp/pc/action_model.py`（已在 0004 交付，`validate_action(spec) -> list[str]`）。

## 只允许创建/修改这 2 个文件
1. `xiaozhitemp/pc/memory_store.py`
2. `xiaozhitemp/pc/tests/test_memory_store.py`

## 表结构（照设计 §3 原文，不要自创字段）
`index_node`(id, path UNIQUE, parent_path, label, description, hit_count, created_at, updated_at)
`memory`(id, index_path, title, keywords, reply_text, action_json, need_agent, notes, hit_count, satisfaction, created_at, updated_at)
`hit_log`(id, ts, input_text, route_path, confidence, memory_id, outcome, detail)
`agent_job`(id, ts, trigger, status, summary, transcript)
- 建表用 `CREATE TABLE IF NOT EXISTS`，重复打开不报错；启用 `WAL`；时间戳统一 ISO8601 本地时间字符串。

## API（名字照用）
索引树：
- `create_index(path, label, description, parent_path=None)` / `ensure_path(paths, description=None)`（逐级建，返回叶子 path）
- `get_index(path)` / `list_children(parent_path=None)`（parent_path=None 取根）
- `update_index(path, **patch)`（只允许 label/description）/ `delete_index(path, cascade=True)`
- `tree()` → 嵌套 dict（`{"path","label","description","children":[...],"memory_count":n}`）
- `touch_index(path)`、`all_paths()`

记忆条目：
- `create_memory(index_path, title, keywords="", reply_text="", action=None, need_agent=0, notes="") -> int`
  - `action` 可为 `None`（**记忆不一定有动作**，这是硬需求）；非 None 时先过 `action_model.validate_action`，不合法抛 `ValueError`（消息里带校验错误列表），存为 `action_json`
  - `index_path` 不存在时抛 `ValueError`
- `get_memory(mid)`（action 反序列化回 dict）/ `find_memories(index_path, include_descendants=False)`
- `search_memories(query, limit=20)`（对 title/keywords/notes/reply_text 做 LIKE，返回按 hit_count 降序）
- `update_memory(mid, **patch)`（只允许 title/keywords/reply_text/action/need_agent/notes/satisfaction；`action=None` 表示清空动作）/ `delete_memory(mid)`
- `touch_memory(mid)`（hit_count+1 并返回新值）/ `set_satisfaction(mid, ok: bool)`

日志与任务：
- `log_hit(input_text, route_path=None, confidence=None, memory_id=None, outcome="hit", detail=None)`
- `recent_hits(limit=50)` / `start_agent_job(trigger) -> int` / `finish_agent_job(job_id, status, summary="", transcript="")` / `recent_agent_jobs(limit=20)`
- `stats()` → `{"index_nodes":n,"memories":n,"hits":n,"agent_jobs":n}`

## 硬性约束
- **stdlib only**（sqlite3/json/datetime/threading/os），不许用第三方库，不许 import torch/websockets。
- 线程安全：`sqlite3.connect(..., check_same_thread=False)` + 一把 `threading.Lock`，或用连接池；说明你选了哪种、为什么。
- 关闭：提供 `close()`，并支持 `with MemoryStore(...) as s:` 上下文管理。
- 风格对齐 `xiaozhitemp/pc/protocol.py` 与 `action_model.py`（docstring 头、`from __future__ import annotations`、类型标注）。
- 路径参数一律用 `str`，内部归一化（去首尾 `/`，保证 `/a/b` 与 `a/b/` 等价）。

## 测试（`tests/test_memory_store.py`）
`unittest`，**至少 20 个 test 函数**，必须覆盖：重复初始化幂等；建/取/改/删索引；级联删子节点与其下记忆；`ensure_path` 多级；根节点查询；`tree()` 结构与 memory_count；`index_path` 不存在时抛错；记忆 CRUD；`action=None` 合法；非法 action 抛 `ValueError` 且消息含校验错误；`action` 往返一致；`touch_memory` 计数；`search_memories` 命中与排序；`find_memories(include_descendants)`；`set_satisfaction`；`log_hit`/`recent_hits`；`agent_job` 生命周期；`stats`；**关闭再打开同一 db 数据仍在**；路径归一化等价。用 `tempfile.TemporaryDirectory` 建临时库，别写进仓库。

## 时间盒
20 分钟。做完就交，不要反复润色。
