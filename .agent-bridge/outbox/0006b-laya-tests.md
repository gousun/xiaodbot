# 0006b — 补齐 0006：测试文件 + 回执（只做这两件事）

- **编号**: 0006b（0006 的收尾）
- **权限档**: edit。**你仍无法执行命令**，不要尝试跑 python；测试由 Lead 代跑。回执状态写 `READY`。
- **发生了什么**: 0006 那一轮**被超时终止**了（桥 20 分钟上限）。你已经写完 `laya_service.py`（12.4KB）与 `laya_client.py`（10.4KB），**但 `tests/test_laya_client.py` 和回执没写**。Lead 已静态检查：两文件 `py_compile` 通过，且 `laya`/`torch` 全部是函数内延迟 import、无顶层 import——这两点是对的，保持。

## 本轮只做两件事

### 1) 写 `xiaozhitemp/pc/tests/test_laya_client.py`
按 `.agent-bridge/outbox/0006-laya-service.md` **§C** 的要求（先读那个文件），`unittest`，**至少 18 个 test 函数**，必须覆盖：
health 正常/异常；decide 超时抛 `LayaError`；decide 返回 `ok=false` 抛错；单层 HIT；多层 HIT（3 层）；置信度不足 MISS 且 reason 正确；叶子无记忆 MISS；超 `max_depth` MISS；**索引为空时不调用 Laya（断言 fake 的调用次数为 0）**；`need_agent` 阈值置位/不置位；`trace` 每层结构正确且长度等于层数；criteria 确实由 children 的 description 组成（断言传进 decide 的 questions 内容）；shortlist 开关与 k 传递正确；子节点数 ≤ k 时不启用 shortlist；config 缺省值生效；`LayaError` 不被吞掉。
- **不许真的连网/连 Laya**：用 `unittest.mock` 或手写 Fake 替换 `decide`。
- 用 `tempfile` 建真 `MemoryStore` 铺索引树（`memory_store` 是 stdlib，主环境可 import）。
- 先读 `laya_client.py` 的实际签名再写测试，**以文件里的真实实现为准**（Lead 只做了静态检查，没跑过）。

### 2) 写回执 `.agent-bridge/inbox/0006-laya-service.md`
六段结构；状态 `READY`；"改动"里写清 3 个文件各自的职责与行数；"证据"只写你真实做过的静态检查；"疑问"里如果发现 `laya_service.py` / `laya_client.py` 有需要 Lead 注意的假设，写出来。

## 允许修改的文件（只有这 1 个 + 1 个回执）
- 新建 `xiaozhitemp/pc/tests/test_laya_client.py`
- 新建 `.agent-bridge/inbox/0006-laya-service.md`
- **不要重写** `laya_service.py` / `laya_client.py`：除非你发现明确 bug，那就改并在回执里说明改了哪一行、为什么。

## 时间盒
**8 分钟**，做完就交，不要润色、不要扩展。
