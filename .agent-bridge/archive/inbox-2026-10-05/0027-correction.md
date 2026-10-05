# 更正：上一轮我报的 memory_id 缺陷是误判

- 时间: 2026-10-04 21:25 (+08)

## 我上次说错了什么

上一轮我报告「连续第三次请求时 `package.memory_id` 为 None，疑为回填缺陷」。**这个判断是错的。**

重跑三次 `process("跟我转个圈")` 的实测：

```text
1) action=spin    memory_id=1     pkg.memory_id=1     outcome=索引为空        记忆数=1
2) action=None    memory_id=None  pkg.memory_id=None  outcome=laya_unavailable 记忆数=1
3) action=None    memory_id=None  pkg.memory_id=None  outcome=laya_unavailable 记忆数=1
```
- 第 1 轮有动作 → **记忆建了、memory_id 正确回填进 package**（回填逻辑本来就对）；
- 第 2、3 轮 **`action` 本身就是 None**（agent 只回了话、没发动作），没有动作可存，memory_id 为空是**符合需求**的行为；
- 我上次只打印了 `package.memory_id` 没打印 `action`，据此推断「回填有 bug」属于**证据不足就下结论**，向你更正。

## 但顺着这次重跑，发现一个**真的**行为问题

- 第 2、3 轮用户说的仍是「跟我转个圈」，agent **只回复文字、没有发出动作**；
- 后果：**机器人不会动**。用户明确要求做动作，却只得到一句「好嘞，我再转一圈」。
- 触发条件：Laya 不可用降级走 agent 时（本轮 Laya 恰好没起）；正常 HIT 路径下 pipeline 会从记忆里取回 action，不受影响。
- 建议修法（下轮做）：agent 在命中已有记忆时，应把该记忆的 `action` 一并返回；或 pipeline 在 agent 返回 `action=None` 但本轮命中/更新了记忆时，**回落到该记忆的 action**。
