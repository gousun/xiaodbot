# 0004 — action_model.py（动作模型与插值）

- **编号**: 0004
- **权限档**: edit（Lead 已用 --write 放开）——你可以创建/修改文件，但**只允许碰下面列的 2 个文件**，改别的文件即越界。
- **背景**: 上位机处理阶段要能生成"动作"给机器人（瓦力式履带机器人）并用 2D 形象演示。动作需要一个统一的数据模型，UI 仿真与未来固件共用同一份语义。设计见 `.agent-bridge/design/ROBOT-PROCESSING-STAGE.md` 第 5 节，**先读它**。
- **允许创建/修改的文件**（只有这两个）:
  1. `xiaozhitemp/pc/action_model.py`
  2. `xiaozhitemp/pc/tests/test_action_model.py`

## 要实现的内容

### 1) 常量
- 5 个关节（角度 0–180，90 = 中位）：`left_arm_abduct`、`left_arm_lift`、`right_arm_abduct`、`right_arm_lift`、`head_lift`
- 2 个履带通道（归一化 −1.0..1.0 速度指令）：`linear`、`turn`
- 时间轴单位：毫秒

### 2) 数据结构
```json
{
  "name": "wave", "label": "挥手打招呼", "duration_ms": 1800, "loop": false,
  "speech": "你好呀！",
  "keyframes": [
    {"t": 0,    "joints": {"right_arm_lift": 90,  "right_arm_abduct": 30, "head_lift": 45}},
    {"t": 500,  "joints": {"right_arm_lift": 140, "right_arm_abduct": 60, "head_lift": 60}},
    {"t": 1100, "joints": {"right_arm_lift": 130, "right_arm_abduct": 40}},
    {"t": 1800, "joints": {"right_arm_lift": 90,  "right_arm_abduct": 30, "head_lift": 45}}
  ]
}
```
- `joints` 只需写变化的关节，未出现的关节沿用上一关键帧的值；第一帧未出现的关节取中位 90。
- `tracks` 可选，缺省视为 0。
- `action_json` 全程为普通 dict（不引入 pydantic 等第三方依赖，**stdlib only**）。

### 3) 函数（名字照用，便于后续模块调用）
- `validate_action(spec) -> list[str]`：返回错误信息列表，空列表 = 合法。要校验：`name` 非空且为 str；`duration_ms` 为正整数；`keyframes` 非空、`t` 为非负整数且**严格递增**、不超过 `duration_ms`；关节名在白名单内；角度为 0–180 的数；`tracks` 值在 −1..1；`loop`/`speech` 类型正确。
- `sample(spec, t_ms) -> dict`：返回 `{"joints": {...5 个关节全给...}, "tracks": {"linear": x, "turn": y}}`，**线性插值**；`t_ms` 超出范围要 clamp（<0 取首帧，>duration 取末帧）；`loop=True` 时对 `duration_ms` 取模。返回值必须**永远是完整的 5 关节**，方便 UI 直接画。
- `builtin_actions() -> dict[str, dict]`：内置动作库，**至少 12 个**，必须包含：`standby`、`nod`、`shake_head`、`wave`、
  `look_left`、`look_right`、`head_up`、`forward`、`backward`、`turn_left`、`turn_right`、`stop`、`happy`、`sad`。
  语义要与名字相符（例：`turn_left` 的 `turn` 应为**正**值且 `linear` 接近 0；`forward` 的 `linear` 为正）。
- `load_action(data) -> dict` / `dump_action(spec) -> str`：JSON 往返，`load_action` 遇非法结构要抛 `ValueError`（错误信息里带 `validate_action` 的结果）。
- `CLIP`/`JOINT_MIN` 等边界常量。

### 4) 风格
照现有模块（读 `xiaozhitemp/pc/protocol.py` 对齐风格）：文件头 docstring、`from __future__ import annotations`、类型标注、stdlib only。

### 5) 测试（`tests/test_action_model.py`）
`unittest`，**至少 18 个 test 函数**，必须覆盖：合法 spec 通过；非法关节名被抓；角度越界被抓；`t` 非递增被抓；`t` 超 `duration_ms` 被抓；插值中点数值正确（自己算期望值）；`t_ms` 越界 clamp；`loop` 取模；未出现的关节沿用上一帧/首帧取 90；`sample` 永远返回 5 关节；`builtin_actions` 每个都通过 `validate_action` 且数量 ≥ 12；`turn_left`/`forward` 的符号语义断言；JSON 往返一致；`load_action` 对坏数据抛 `ValueError`。

## 必须做的验证（把真实输出贴进回执）
```powershell
cd E:\PROJECTS\spheribot\xiaozhitemp\pc
python -m unittest tests.test_action_model -v
python -m unittest discover -s tests -v
```
要求：**新测试全绿，且原有 40 个测试一个都不能挂**（现在应为 40+新增数 全通过）。把你实际看到的结尾统计行原样贴出来。

## 回执
- 写到 `.agent-bridge/inbox/0004-action-model.md`，六段结构（状态/改动/证据/阻塞/疑问/建议下一步）。
- **证据必须是你真跑的命令与真输出**，没跑过的不许写"已验证"。
- 边界：只允许创建/修改上面那 2 个文件；不许改 `protocol.py` 等任何其它文件；不许 git add/commit。

## 时间盒
15 分钟。
