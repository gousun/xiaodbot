# 0018 — 空闲整理时的索引路径 bug（Lead 从运行日志里发现）

- 时间: 2026-10-04 15:10 (+08)
- 来源: `run_robot.py` 后台运行时，IdleScheduler 触发的 `agent.organize("idle")` 在日志里刷错：

```text
agent tool update_index_node failed: ValueError: index path must be a non-empty string
agent tool update_index_node failed: ValueError: index node does not exist: 'root'
```

## 判断

- agent 在**空闲整理**时调 `update_index_node` 用了两种不存在的路径：**空字符串** 和 `root`。
- 说明它不知道索引树的真实路径形态（形如 `greeting/hello`），且很可能把 `store.tree()` 返回的**合成根节点**（path 为空）当成了真节点。
- 工具本身抛 ValueError 是**对的**（校验生效）；问题在 agent 侧：
  1. system prompt 没写清"索引路径形如 a/b，没有 root 这种节点，改之前先 `list_index_tree` 拿到真实路径"；
  2. 或 `list_index_tree` 的输出里那个空 path 的根节点应当被过滤/显式标注为"非真实节点，不可改"。
- 后果：空闲整理会**部分静默失败**（每轮报几条错，整理不完整），但不影响主对话链路。

## 建议修法（下轮派活时并入）

- 在 `list_index_tree` 的返回里去掉/标注合成根；
- system prompt 增加：改索引前必须先 `list_index_tree`，只能用返回里出现过的 path；
- `organize` 收尾时把"工具失败次数"计入 summary，不要静默；
- 补测试：给一个空 path / `root` 的 `update_index_node` 调用，断言工具回错误字符串且**不抛**、循环继续。
