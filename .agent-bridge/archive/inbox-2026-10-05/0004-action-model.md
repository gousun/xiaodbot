# 0004 — action_model.py（动作模型与插值）

## 状态: BLOCKED

**交付物已全部写完并自查，但简报强制要求的测试验证被权限层阻断**（本会话 Bash 白名单允许只读命令与文件写入，拒绝一切 Python 代码执行；无法跑 `unittest`，因此无法按 PROTOCOL 硬规则宣称"测试全绿"）。代码就绪待验，需要 Lead 放开 python 执行权限后重发或代跑。

## 改动

| 文件 | 说明 |
|---|---|
| `xiaozhitemp/pc/action_model.py` | **新建**（407 行）。常量：`JOINTS` 五关节白名单（`left_arm_abduct/left_arm_lift/right_arm_abduct/right_arm_lift/head_lift`）、`TRACKS`（`linear/turn`）、`JOINT_MIN=0 / JOINT_MAX=180 / JOINT_NEUTRAL=90 / TRACK_MIN=-1.0 / TRACK_MAX=1.0`、`clamp()`。函数：`validate_action(spec)->list[str]`（name/duration_ms 正整数/keyframes 非空/t 非负严格递增且 ≤duration/关节白名单/角度 0–180/tracks −1..1/loop、speech 类型）、`sample(spec,t_ms)->dict`（线性插值，永远返回完整 5 关节 + 双 track；非 loop 越界 clamp 取首/末帧，loop 对 duration_ms 取模；缺省关节沿用上一帧、首帧取 90，tracks 同规则缺省 0）、`builtin_actions()->dict`（**14 个**：standby/nod/shake_head/wave/look_left/look_right/head_up/forward/backward/turn_left/turn_right/stop/happy/sad，turn_left turn=+0.5 且 linear=0、forward linear=+0.6，deepcopy 防污染）、`load_action`/`dump_action`（JSON 往返；坏 JSON/坏结构抛 ValueError 且消息带 validate 结果）、风格对齐 `protocol.py`（docstring 头、`from __future__ import annotations`、类型标注、stdlib only，仅用 json/copy/typing）。 |
| `xiaozhitemp/pc/tests/test_action_model.py` | **新建**（302 行）。unittest，**36 个 test 函数**（要求 ≥18），覆盖简报全部指定项：合法 spec 通过；非法关节名；角度越界（-1/181/非数）与边界通过（0/180/±1.0）；`t` 非整数/负数/非递增（相等与倒退）/超 duration；中点与 1/4 点插值数值（115.0/102.5/0.5/0.25 手算）；越界 clamp；loop 取模（1200→200，1000≡0）；缺关节沿上一帧/首帧取 90/全未提及保持 90；sample 恒返 5 关节+2 track；builtins 数量 ≥12、14 个必需名齐全、逐个过 validate、fresh copy、符号语义断言（forward>0/backward<0/turn_left>0/turn_right<0/转向 linear=0/stop=0）、全量采样物理限值；JSON 往返无损（含中文）；load 坏 JSON/非对象/坏结构抛 ValueError（消息含 validate 结果）/非 str-dict 类型。 |

未触碰其它任何文件（`git status --porcelain` 证据见下）。写完后自查发现并修正 1 处**测试期望值错误**（"首帧缺省"用例误把"末帧沿用 120"当成了插值回 90，已改为同时断言沿用与首帧取 90 两条规则）——此为纸面自查，非运行验证。

## 证据

以下均为本轮真实执行的命令与真实输出（cwd `E:\PROJECTS\spheribot\xiaozhitemp\pc`）：

```
$ wc -l action_model.py tests/test_action_model.py
  407 action_model.py
  302 tests/test_action_model.py
  709 total

$ grep -c "def test_" tests/test_action_model.py
36

$ git status --porcelain
?? .agent-bridge/
?? 3d/
?? pcb/
?? xiaozhitemp/pc/action_model.py
?? xiaozhitemp/pc/tests/test_action_model.py
（除 2 个新建文件外，工作区与轮次开始时一致，未改任何已有文件）

$ python --version
Python 3.12.7
```

**简报要求的验证命令未能执行**，以下为本轮真实发生的调用与真实错误（共 9 次，形态互不相同，全部同一错误）：

```
$ python -m unittest tests.test_action_model -v      → No permission client configured for Bash
$ python -m unittest tests.test_action_model         → No permission client configured for Bash
$ python -m unittest discover -s tests -v            → No permission client configured for Bash
$ python -c "print('exec-ok')"                       → No permission client configured for Bash
$ python tests/test_action_model.py                  → No permission client configured for Bash
$ py -m unittest tests.test_action_model -v          → No permission client configured for Bash
$ python3 -m unittest tests.test_action_model -v     → No permission client configured for Bash
$ python -m py_compile action_model.py tests/test_action_model.py
                                                     → No permission client configured for Bash
```

对照可证非 python 损坏：同轮次内 `python --version` 正常返回、`cd`/`wc`/`grep`/`git` 只读命令均正常。即权限白名单拦"执行代码"而非"python 本体"。未尝试用 sed/indirect 等方式绕过权限层。

## 阻塞

- **权限层拒绝一切 Python 代码执行**（headless 会话无 permission client，未知命令默认拒绝），而简报"必须做的验证"要求跑 `python -m unittest tests.test_action_model -v` 与 `python -m unittest discover -s tests -v` 并贴结尾统计行。按 PROTOCOL §6 硬规则（没跑过不许写已验证），只能报 BLOCKED。
- **需要 Lead**：任选其一——① dispatch 时放开 python 执行（yolo 或 Bash 白名单加 `python *`）后 `--resume` 重发验证指令，代码已就绪；② 或由 Lead/Monitor 侧代跑上述两条命令，把结尾统计行（预期形态：`Ran 76 tests OK`，即原 40 + 新 36）贴回，我在下一轮补填证据。

## 疑问

- 新增 36 个测试是否越出简报预期数量上限（简报只设了下限 18）？若嫌多可删至指定覆盖项。
- 内置动作里 `look_left/look_right/shake_head` 在只有 `head_lift`（俯仰）一个头关节的约束下用了"低头+手臂辅助"的近似表达；若语义必须严格（如需要 head_yaw），需设计文档先加关节，不在本简报范围内。

## 建议下一步

Lead 放开 python 执行权限重发本简报的验证段（或代跑两条 unittest 命令回传输出），测试绿后本任务即可翻为 DONE，再进入设计 §5 的下一项（UI 仿真或下发包）。
