# 0020 回执 — 动作规则写死 + memory_created 显式化

状态: READY
（edit 档不能执行命令，测试由 Lead 代跑；robot/pc 下 `python -m unittest discover -s tests -v`）

## 改动

### R2 动作规则
1. **robot/pc/action_model.py**：新增常量 `JOINT_RULES_TEXT`（TRACK 常量之后）——写死"只有 5 个关节 left_arm_abduct / left_arm_lift / right_arm_abduct / right_arm_lift / head_lift（0-180，90 中立）；手臂任意角度外展+上抬；头只能俯仰上抬、不能左右转头、没有 head_yaw / waist，不要发明关节；另有履带 linear / turn（-1.0..1.0）"。**未改任何既有函数语义**（validate_action 本就拒绝未知关节且错误信息含关节名 `unknown joint 'head_yaw'`，无需动文案）。
2. **robot/pc/agent_brain.py**：`AGENT_SYSTEM_PROMPT` 末尾拼接 `action_model.JOINT_RULES_TEXT`；`build_action` 工具描述同样拼接——两处同源一个常量，零漂移。
3. 测试：
   - **test_action_model.py** 新增 `TestJointRules` 4 例：`head_yaw` 被拒且错误信息含关节名；`waist` 同理；5 个合法关节在 0/90/180 三档边界全部通过；`JOINT_RULES_TEXT` 内容含 5 关节 + linear/turn + head_yaw 点名。
   - **test_agent_brain.py** 新增 `TestActionRules` 3 例：system prompt 含规则（left_arm_abduct / head_lift / head_yaw / linear）；build_action 工具描述含规则；`build_action` 传 `head_yaw` spec → 回 `{"error":"invalid action spec","validation_errors":[...]}`（含 head_yaw）**不抛**、循环继续、`result["action"] is None`、模型下轮回复成为 reply_text。

### R1 memory_created 显式化
1. **隐式强制建记忆排查（只读确认，无需改）**：`pipeline.py` 三个唤起点（MISS / need_agent / laya_unavailable-agent 降级）都只调 `handle_miss` 并用 `_take_agent_result` 提取，无任何自动建记忆分支；`agent_brain.py` 的 miss 指令本就是"请**判断**是否值得建新记忆：值得就建…不值得就直接简短回复"。两处均干净，未动（简报也约束 pipeline 本轮只读）。
2. **agent_brain.py**：`_run_loop` 新增 `memory_created` 局部标志，仅在 `create_memory` 返回 ok 时置 True；`run()`/`handle_miss()` 返回字典新增 `"memory_created": bool`。summary **未改**（既有测试精确断言 summary 文本，不动）；复盘可见性走 **transcript**——agent_job 的 transcript 本就完整记录 create_memory 工具调用与含 memory_id 的返回。
3. 测试：**test_agent_brain.py** 新增 `TestMemoryCreatedFlag` 3 例：只回复不建记忆 → `memory_created is False`、`memory_id is None`、store memories 计数不变；建了记忆 → True、计数 +1、`find_memories` 可查到；agent_job transcript 里含 `create_memory` 与该 memory_id（复盘可见）。

## 证据
无（edit 档禁止执行命令）。静态自查：`import action_model` 在 agent_brain.py 模块头（第 34 行），先于 AGENT_SYSTEM_PROMPT / AGENT_TOOLS 定义，常量拼接无前向引用；既有用例核对——summary 精确断言（test_organize…/test_finish_ends_loop 等）不受影响（summary 未改）、`test_message_protocol_order` 的"工具返回"断言仍在、result 字典新增键对 test_pipeline 的 FakeAgent/`_take_agent_result` 无影响；本轮共新增 13 个用例，既有断言零改动。

阻塞: 无
疑问: 无
建议下一步: Lead 代跑全量 unittest；再用真实模型冒烟一句「把头转向左边」——预期 build_action 返回 validation_errors（head_yaw）且模型不再重试发明关节。
