# 0006c — 修正路由判定语义（top 概率 + 随选项数缩放 + 差距要求）

- **编号**: 0006c
- **权限档**: edit（不能执行命令，测试由 Lead 代跑）。回执状态写 `READY`。
- **背景**: Lead 端到端实测发现 Laya 的 `confidence` 不是 top 概率，且选项数 ≥ 11 时未校准。设计 §4.6 已定新规则（**先读 `.agent-bridge/design/ROBOT-PROCESSING-STAGE.md` 的 §4.6 与 §4**）。当前 `laya_client.py` 用的是旧的 `confidence_threshold` 语义，需要改。

## 允许修改的文件（2 个）
1. `xiaozhitemp/pc/laya_client.py`
2. `xiaozhitemp/pc/tests/test_laya_client.py`（只增/改与本规则相关的用例，别删已有的）

## 要改的语义
- 每一层判定改用 **top 原始概率** `p1 = answers["bucket"]["probabilities"][choice]`：
  - `p1 >= max(min_top_prob, 1.5 / n_options)`，其中 `n_options` 是该层实际提供给 Laya 的候选数；
  - 且 `p1 >= min_margin_ratio * p2`（`p2` = 次高概率；只有一个候选时跳过此条）。
  - 三条任一不满足 → 该层 MISS，reason 里写清是"概率不足"还是"与次高项差距不够"。
- `config` 新增 `min_top_prob`（默认 0.25）与 `min_margin_ratio`（默认 1.5）；旧的 `confidence_threshold` 若存在**仍要能读**（兼容），但不再参与判定，只在 `trace` 里带上 `confidence` 供 UI 展示。
- `trace` 每层除已有的 choice/confidence/probabilities 外，增加 `p1`、`p2`、`n_options`、`pass`（bool）与 `reason`。
- 兼容性：如果 `answers` 里缺 `probabilities`（异常返回），退化为用 `confidence` 判定并在 trace 里标注 `degraded=True`，**不要抛异常**。

## 测试要求（追加到 `tests/test_laya_client.py`）
新增 **至少 8 个** test：n_options=3 且 p1=0.6 通过；n_options=3 且 p1=0.4 不通过（阈值 0.5）；n_options=20 且 p1=0.26 通过（阈值降到 0.25）；p1=0.5/p2=0.45 因差距不足 MISS 且 reason 正确；单候选时跳过差距检查；缺 probabilities 时降级且 degraded=True；trace 含 p1/p2/n_options/pass/reason 五项；旧 `confidence_threshold` 配置仍可被读取不报错。

## 时间盒
10 分钟。做完就交。
