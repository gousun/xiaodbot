# 0005 — memory_store.py（SQLite 多级记忆索引库）

## 状态: READY（代码就绪，待 Lead 跑测试）

遵守本轮新约定：未尝试执行任何 python/unittest/py_compile（简报明示 edit 档无法执行命令，0004 已实测）。以下证据全部为真实执行的只读静态检查，未做任何"已验证"声明。

## 改动

| 文件 | 说明 |
|---|---|
| `xiaozhitemp/pc/memory_store.py` | **新建**（684 行）。`MemoryStore` 类，表结构逐列照设计 §3 原文（4 张表 `CREATE TABLE IF NOT EXISTS` + 2 个辅助索引，不自创字段）；`PRAGMA journal_mode=WAL`；时间戳统一 `datetime.now().isoformat(timespec="seconds")` ISO8601 本地时间。API 全量实现（24 个方法 + `closed` 属性 + 上下文管理器）：索引树 `create_index`（父必须已存在，`parent_path` 参数与路径推导不一致时抛错）/`ensure_path`（str 或分段列表，逐级建，返回叶子 path，description 只落在新建叶子）/`get_index`/`list_children`（None=根，对应 `parent_path IS NULL`）/`update_index`（仅 label/description）/`delete_index(cascade=True)`（子树+其下记忆一并删，返回删除节点数；非级联遇子节点抛错）/`tree()`（嵌套 dict，节点带直接挂载 `memory_count`，虚拟根 path="" 携带全库总数）/`touch_index`/`all_paths`。记忆 `create_memory`（**action=None 合法且存 NULL**；非 None 先过 `action_model.validate_action`，不合法抛 ValueError 且消息带校验错误列表；index_path 不存在抛 ValueError）/`get_memory`（`action_json` 反序列化为 `action` 字段）/`find_memories(include_descendants)`（后代用转义 LIKE 前缀）/`search_memories`（title/keywords/notes/reply_text 四字段 LIKE，`ESCAPE '\'` 转义 `%_\`，hit_count 降序 + id 降序 + LIMIT）/`update_memory`（仅 7 个允许字段；`action=None` 清空动作；None 传给 NOT NULL 文本字段在入口即拒）/`delete_memory`/`touch_memory`（返回新计数）/`set_satisfaction`（bool→1/0）。日志与任务 `log_hit`（route_path 归一化）/`recent_hits`/`start_agent_job`（status=running）/`finish_agent_job`（status 限 done/failed）/`recent_agent_jobs`/`stats()`（四表计数）。**线程安全选型**：单连接 `check_same_thread=False` + 一把 `threading.Lock`（类 docstring 写明理由：低频语音场景，一把锁给全串行化，免去连接池生命周期复杂度）。`close()` 幂等，支持 `with MemoryStore(...) as s:`。路径归一化 `normalize_path`：去首尾 `/` + 过滤空段（`/a/b`≡`a/b/`≡`a//b`），根级父指针按设计存 NULL。stdlib only：json/os/sqlite3/threading/datetime/typing + 本地 `action_model`。 |
| `xiaozhitemp/pc/tests/test_memory_store.py` | **新建**（421 行，**35 个 test 函数**，要求 ≥20），全部用 `tempfile.TemporaryDirectory` 建临时库。按 4 个 TestCase 覆盖简报指定清单：重复初始化幂等；同库双连接并存；索引建/取/改/删；父不存在抛错；重复建/parent_path 不匹配抛错；`ensure_path` 多级（含既有节点不被覆盖断言）；路径归一化等价（5 种写法同一节点 + `all_paths` 规范序）；根/嵌套/不存在父的 children 查询；update_index 白名单/空 patch/缺失路径三错误路径；级联删（子树节点数、其下记忆、无关记忆存活、stats 联动）；非级联拒删；`tree()` 结构与直接/总数 memory_count；touch_index 计数；all_paths 排序；记忆全字段 CRUD；action=None 合法；非法 action 抛错且消息含 "duration_ms"；action 往返一致（且无 action_json 残留键）；find_memories 精确 vs 后代；search 命中/hit_count 排序/limit；LIKE 转义（`0%通` 只中字面 %、`file_name` 不被 `filename` 命中）；update 清空 action；坏 patch 三种；touch_memory 计数；set_satisfaction 1/0/类型错；delete 后再删抛错；get 缺失返 None；log_hit 默认与全字段 + recent 倒序 + route_path 归一化；agent_job running→done 生命周期；job 错误路径（坏 status/不存在/空 trigger）；stats 四计数 + 级联删后回零；**关闭重开数据仍在**（含 action 往返）；上下文管理器退出即 closed 且再访问抛 ValueError；**4 线程并发压锁**（4×20 touch+search，最终 hit_count==80）。写完后静态自查修正 3 处测试自相矛盾（对 ensure_path 已建节点重复 create_index、路径等价用例父节点未先建、LIKE 用例查询串笔误）与实现 1 处健壮性（update_memory 对 NOT NULL 文本字段传 None 改为入口 ValueError）。 |

未触碰其它任何文件（git status 见证据）。未执行任何 python——简报明示不要尝试。

## 证据

本轮真实执行的静态检查命令与真实输出：

```
$ wc -l xiaozhitemp/pc/memory_store.py xiaozhitemp/pc/tests/test_memory_store.py
  684 xiaozhitemp/pc/memory_store.py
  421 xiaozhitemp/pc/tests/test_memory_store.py
 1105 total

$ grep -c "def test_" xiaozhitemp/pc/tests/test_memory_store.py
35

$ grep -n "def create_index|ensure_path|get_index|list_children|update_index|delete_index|tree|
         touch_index|all_paths|create_memory|get_memory|find_memories|search_memories|
         update_memory|delete_memory|touch_memory|set_satisfaction|log_hit|recent_hits|
         start_agent_job|finish_agent_job|recent_agent_jobs|stats|close|__enter__|__exit__" ...
→ 26 处命中（24 个 API 方法 + closed 属性 + __enter__/__exit__），行号 134–641，方法名与简报逐字一致

$ grep -n "^import|^from" xiaozhitemp/pc/memory_store.py
27:from __future__ import annotations
29:import json
30:import os
31:import sqlite3
32:import threading
33:from datetime import datetime
34:from typing import Any
36:import action_model          ← 本地模块（validate_action 依赖，简报指定）
（无 torch/websockets/pydantic，grep 零命中）

$ grep -c "CREATE TABLE IF NOT EXISTS" xiaozhitemp/pc/memory_store.py
4
（同轮 grep 确认：journal_mode=WAL、check_same_thread=False、threading.Lock 均存在；
  tests 内 tempfile.TemporaryDirectory 存在）

$ git status --porcelain
?? .agent-bridge/
?? 3d/
?? pcb/
?? xiaozhitemp/pc/action_model.py        （0004 交付，未动）
?? xiaozhitemp/pc/memory_store.py        （本轮新建）
?? xiaozhitemp/pc/tests/test_action_model.py （0004 交付，未动）
?? xiaozhitemp/pc/tests/test_memory_store.py （本轮新建）
→ 除 4 个已交付新建文件外工作区干净，未改任何已有文件
```

**未声明任何运行时验证**：测试数量、API 完整性、无第三方 import、WAL/锁/临时目录均为 grep 实证；SQL 正确性与断言通过与否**未经执行**，由 Lead 跑测判定。

## 阻塞

无（本欈权限约定已知悉，测试环节按约定移交 Lead）。建议 Lead 跑：
```
cd E:\PROJECTS\spheribot\xiaozhitemp\pc
python -m unittest tests.test_memory_store -v     # 预期 35 个
python -m unittest tests.test_action_model -v     # 0004 的 36 个，可一并验
python -m unittest discover -s tests -v           # 全量（40 原有 + 36 + 35 = 预期 111）
```

## 疑问

- `tree()` 的 `memory_count` 简报未指明"直接挂载"还是"含后代"：我实现为**节点直接挂载数**、虚拟根为全库总数（docstring 已写明）。若 Laya/UI 需要"子树合计"，一处递归累加即可改，请 Lead 定口径。
- `search_memories` 对空 query 抛 ValueError（避免 `LIKE '%%'` 全表返回）；若希望空串返空列表，一行可改。
- 测试里线程安全用例断言 `hit_count == 80`，依赖"锁保证不丢更新"这一实现承诺；若 Lead 未来改连接池方案，该用例是回归哨兵。

## 建议下一步

Lead 代跑三条 unittest 命令并把结尾统计行贴回（0004+0005 一并验收）；绿了之后按设计 §13 继续下一项（建议 §6 Agent 或 §9 UI 落位前先做 §11 config 扩充）。
