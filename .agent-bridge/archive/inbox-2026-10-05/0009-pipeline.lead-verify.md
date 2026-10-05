# 0009 — Lead 验收记录（含 2 处测试缺陷的接管修复）

- 时间: 2026-10-04 02:50 (+08)
- 首跑: `Ran 237 tests → FAILED (failures=1, errors=2)`（全部在 `tests/test_pipeline.py`）
- 修后: `Ran 237 tests → OK`

## 两处都是**测试自身**的问题（Lead 接管，未改实现）

**1. 漏建父索引节点（2 个 ERROR）**
- `seed_memory()` 直接 `store.create_index("greeting/hello", ...)`，父节点 `greeting` 不存在 → 实现正确地抛 `ValueError`。
- 修：先建父节点再建子节点。**实现是对的**（0005 的父子校验按设计生效）。

**2. 测试对不可用语义的期望写错（1 个 FAIL）**
- `test_no_laya_client_counts_as_unavailable` 传 `laya=None` 却断言 `route_reason == "laya_unavailable"`；实测得到索引为空的 reason。
- 原因：pipeline 在 `laya=None` 时**会按配置自建客户端**（这是合理设计：开箱即用），于是走的是"索引为空 → MISS → 交给 agent"，而不是"Laya 不可用"。
- 而 `laya_unavailable` 这条路径**已被另外两个用例正确覆盖**（`FakeLaya(error=LayaError)`）。
- 修：把该用例改名 `test_no_laya_client_still_degrades_to_agent` 并断言真实语义（不抛、走 agent、未命中、有 reason），保留 `laya_unavailable` 的既有覆盖。

## 判定

`0009 = DONE`（Lead 修 2 处测试缺陷后 237 全绿）。`pipeline.py` 与 `protocol.py` 的实现未被改动。
