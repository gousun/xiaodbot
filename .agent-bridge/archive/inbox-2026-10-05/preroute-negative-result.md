# ③ 前置分流：实测不可用，建议关闭（负结果）

- 时间: 2026-10-05 00:50 (+08)

## 一、先纠正我自己的测量错误

- 之前诊断里我打印 `r.kind` 全是 None，据此以为功能坏了 —— **那是我看错了对象**：
  `r` 是 `ProcessResult`，它没有 kind 字段；应该读 `r.trace[-1]["kind"]`。
- 用正确方式重测后，拿到了真实数据（见下）。

## 二、真实数据：前置分流从未生效

```text
今天天气怎么样   agent=True  kind=remember  kp=0.70
讲个笑话        agent=True  kind=remember  kp=0.56
你叫什么名字     agent=True  kind=remember  kp=0.85
谢谢你          agent=True  kind=remember  kp=0.78
你好呀          agent=True  kind=remember  kp=0.72
```
- 5 句**纯闲聊**全部被判成 `remember`，所以 `answer_only` 这一支永远不成立 → 便宜路径一次都没走过；
- 这解释了 A/B 里 ON(12.0s) 与 OFF(11.6s) 几乎没差别。

## 三、决定性实验：criteria 顺序主导结果，两种顺序都不可用

| 输入 | 原顺序（answer_only 在前） | 换顺序（remember 在前） |
|---|---|---|
| 今天天气怎么样 | remember 0.70 | answer_only 0.61 对 |
| 讲个笑话 | remember 0.56 | answer_only 0.65 对 |
| 你叫什么名字 | remember 0.85 | answer_only 0.81 对 |
| **往前走** | remember 0.71 | **answer_only 0.68 错（危险）** |
| 跟我转个圈 | remember 0.57 | action 0.37 对（置信很低） |
| 我叫小明 | remember 0.62 | answer_only 0.45 错 |
| 我喜欢吃苹果 | remember 0.77 | answer_only 0.43 错 |

- **原顺序**：9 个输入**全部塌缩成同一个标签**（remember），完全没有区分度；
- **换顺序**：闲聊判对了，但把「往前走」这种**动作请求判成可以直接回答** —— 这正是最危险的方向（机器人只会回话、不做动作）；
- 这与 R3 的 noul 失败、0022 的四分类失败**是同一个模式**：这个多语言 checkpoint 在中文细粒度意图判别上不可靠，且**对选项顺序敏感**。

## 四、结论与建议

1. **关闭前置分流**（`laya.use_preroute` 默认改为 `false`），保留代码与开关以备将来换模型；
2. 不再在 Laya 的意图分类上调参 —— 三轮实验（noul / 四分类 / kind）都失败，继续投入是浪费；
3. 速度收益改由**已验证的确定性匹配**承担：命中率 0.7→4.0/20、平均耗时 11.6s→9.8s，**零风险**；
4. Laya 保留它真正擅长的：**粗粒度路由（选大类节点）**，这部分在诊断中是有效的（L1 选 motion / greeting 基本正确）。
