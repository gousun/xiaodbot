# 任务3+4 完成：46s 离群与「MISS 后 action=None」同一根因 —— 工具格式错误白耗步数

- 时间: 2026-10-05 11:35 (+08)；单测 **584 tests — OK**（新增 11 个）

## 定位过程（用 agent 自己的 transcript）

- agent 把每步 transcript 存进 `agent_jobs` 表 → 直接读出来看它在 5 步里干了什么；
- 第 21 轮「往前走快一点」慢，是因为它在**为工具格式错误反复重试**，最后耗尽 `max_steps=5` 提前收尾。

## 挖出**同一类 bug 的三个变体**（模型传参格式与工具期望不一致）

| # | 现象 | 修法 |
|---|---|---|
| 1 | `remember(expression='{"name":"happy",...}')` → unknown expression name | 新增 `_resolve_expression_arg`：字符串先尝试 JSON 解析 |
| 2 | `remember(action='{"name":"forward"}')` → unknown action name | `_resolve_action_arg` 同样支持 JSON 字符串（递归走 dict 分支） |
| 3 | `build_action(spec={只有 keyframes})` → invalid action spec | `spec` 由**整体替换**改为**在选中内置动作之上合并**，缺的字段自动补全 |

共同点：**模型把刚拿到的对象序列化成字符串、或只给部分字段**，而工具要求严格格式 → 报错 → 白费一整步 LLM 往返（约 3~5s）；步数用尽时还会**丢掉动作**（这正是遗留③ 的症状）。

## 修复前后（同一输入「往前走快一点」，各 3 次）

| 指标 | 修复前 | 修复后 |
|---|---|---|
| 工具报错 | 1 次 | **0 次** |
| 产出动作 | 有时 `action=None` | **3/3 都有动作** |
| 耗尽步数 | 有时 `exhausted=True` | **3/3 都是 False** |
| 耗时 | 8.8 ~ 20.3s（波动大） | 15.4 ~ 16.0s（稳定） |

## 结论

- 遗留②（46s 离群）与遗留③（MISS 后 action=None）**是同一个根因**：工具格式错误吃掉了步数预算；
- 修好三处格式容忍后：**不再有工具报错、不再耗尽步数、动作不再丢失**；
- 耗时方差明显收窄（原来 8.8~20.3s，现在 15.4~16.0s）——尾部离群的那条路径被消掉了。

## 仍可优化（非本次范围）

- 5 步仍偏多：其中 2 步是"探查"（find_similar_memories + list_index_tree、get_index_node + search_memory）；
- 若把常见路径的探查合并/省掉，有望压到 3 步（约 9~10s）。这属于后续优化。
