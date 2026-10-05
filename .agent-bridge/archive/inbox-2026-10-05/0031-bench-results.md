# 0031 基准结果（干净数据，482 全绿代码）

- 时间: 2026-10-04 22:50 (+08)；脚本 `robot/pc/bench_agent.py --reps 1`
- 矩阵: 4 个任务（greet / spin / remember / organize）× thinking × max_steps × 模型

| model | thinking | steps | 平均耗时 | 成功率 | steps_exhausted |
|---|---|---|---|---|---|
| deepseek-flash | disabled | 4 | **9.10s** | 100% | 2 |
| deepseek-flash | disabled | 6 | 9.94s | 100% | 1 |
| deepseek-flash | enabled | 4 | 10.30s | 100% | 2 |
| deepseek-flash | enabled | 6 | 14.34s | 100% | 1 |
| deepseek-v4-pro | disabled | 4 | 11.33s | 100% | 2 |
| deepseek-v4-pro | disabled | 6 | 14.75s | 100% | 1 |
| deepseek-v4-pro | enabled | 4 | 17.37s | 100% | 2 |
| deepseek-v4-pro | enabled | 6 | 26.16s | 100% | 1 |

## 结论

1. **三种开关的方向全都一致**：flash 比 v4-pro 快、disabled 比 enabled 快、4 步比 6 步快；
2. **所有组合成功率都是 100%** —— 所以这里比的是纯速度，没有正确性权衡；
3. **最快组合 = flash + disabled + steps=4 → 9.10s**，比最慢的 v4-pro+enabled+steps=6（26.16s）快 **2.9 倍**。

## 一个重要保留意见（不能只看平均耗时）

- steps=4 的 `exhausted` 计数是 **2/4**，steps=6 是 **1/4** —— 说明**有任务在 4 步时被截断**；
- 从任务明细看，被截断的主要是 `organize`（整理任务天然需要更多步），而 greet / remember 3 步就够；
- 所以**不该全局用一个步数上限**，建议**按任务类型给预算**：常见路径 4 步、organize 6~8 步 —— 这比全局调参更合理，列入下一步。

## 另一个发现

- 之前那次带 bug 的基准（`pwsh-457`）里 `remember` 一直报 invalid action spec，修好 0032 后本轮**没有再出现该错误**，确认修复有效。
