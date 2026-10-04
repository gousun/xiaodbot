# 0001 — 项目侦察（recon）

- **编号**: 0001
- **背景**: DSH Lead 与 ZCode Worker 首次协作，需要一份对 `E:\PROJECTS\spheribot` 的事实性侦察报告，作为后续所有任务规划的依据。
- **具体动作**:
  1. 列出仓库根目录与全部一级/二级子目录（`3d/`、`pcb/`、`xiaozhitemp/`、`.git` 除外）。
  2. 用 `git log --oneline -15` 和 `git status --porcelain` 取版本历史与当前状态。
  3. 识别项目类型：读关键文件（README、package.json、工程文件、Makefile、CMakeLists、.ioc、.kicad_pro、.epro 等），判断这是硬件/固件/3D/上位机中的哪些。
  4. 统计各子目录文件数量与总体积（前 10 大文件）。
  5. 明确写出：**这个项目是什么**、**当前处于什么阶段**、**有哪些明显缺口或风险**。
- **交付物**: `.agent-bridge/inbox/0001-project-recon.md`，必须包含"证据"小节，逐条给出实际执行的命令与真实输出摘录。
- **验收标准**:
  - 文件存在且 ≥ 40 行；
  - 每条结论后面能看到对应命令或文件路径；
  - 至少 3 条"未知/待确认"，用于区分事实与猜测。
- **边界**: 只读侦察。**禁止修改仓库内任何已有文件**，只允许新建 `.agent-bridge/inbox/0001-project-recon.md`。
- **时间盒**: 5 分钟。
