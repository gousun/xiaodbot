# 0029 复验：方向指令类错误命中已消除（含代价）

- 时间: 2026-10-04 22:00 (+08)；同一段 24 轮长对话，修复前后对比

| 输入 | 修复前 | 修复后 |
|---|---|---|
| 往后退 | HIT action → forward_small ❌ | MISS → 新建 motion/backward + backward ✅ |
| 左转 | HIT motion/forward → forward_small ❌ | MISS → 新建 motion/turn_left + turn_left ✅ |
| 右转 | HIT motion/forward → forward_small ❌ | MISS → 新建 motion/turn_right + turn_right ✅ |
| 向前走（第二次） | HIT ✅ | HIT ✅ |

## 代价

| 指标 | 修复前 | 修复后 |
|---|---|---|
| 命中率 | 5/24（其中 3 次错） | 2/24 |
| 平均耗时 | ~11s | 13.0s |
| 记忆条数 | 16 | 19 |

- 交叉校验把拿不准的命中降级为 MISS，于是更多轮走 agent（更慢、记忆更多）；
- 这是有意取舍：宁可慢、宁可不命中，也不要让机器人做错动作；
- 阈值 0.34 偏保守，有误伤：第 12 轮「跟我挥挥手」修复前能命中，现在也 MISS。

## 仍未解决（详见 OPEN-QUESTIONS.md）

1. 第 14 轮「把头抬起来」错误命中 gesture/arm_raise（头 vs 手串了）；
2. 第 21 轮耗时 46.1s 离群；
3. 第 7/20/22 轮 MISS 后 action=None（只回话不做动作）；
4. 命中率偏低，需要比字符重叠更好的判据。

## 除 idle 外全用 LLM 的实验结论

- 平均 2.0s、24/24 都给出了像样回复，比 agent 路径（13.0s）快 6 倍多；
- 但它不产生任何动作、不写任何记忆（0 条），所以能完成对话、不能完成任务；
- 要让它也出动作写记忆就得给工具/结构化输出，那本质就是现在的 agent。
