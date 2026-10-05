# 0021 回执 — idle 整理触发间隔可设置（含最短 60s 下限）

状态: READY
（edit 档不能执行命令，测试由 Lead 代跑；robot/pc 下 `python -m unittest discover -s tests -v`）

## 改动

### robot/pc/agent_brain.py（A，只加常量+一处纯函数）
- 新增 `MIN_IDLE_INTERVAL_SEC = 60`、`DEFAULT_IDLE_INTERVAL_SEC = 600`；
- 新增 `normalize_idle_interval(value) -> int`：非法/缺失/bool → 600；数字（含数字字符串）`int(float(v))` 取整（300.7→300）；<60 夹到 60；`except (TypeError, ValueError, OverflowError)`（inf→600、NaN→ValueError→600）。既有函数零改动。

### robot/pc/pipeline.py（A）
- `maybe_run_idle` 间隔改为 `normalize_idle_interval(self._config["agent"].get(...))`，不再读裸配置。**run_robot.IdleScheduler 无需改**：实测它只每 30s tick `pipeline.maybe_run_idle()`，间隔判定全在 pipeline——归一化天然覆盖它（run_robot.py 也不在允许清单，未动）。

### robot/pc/ui_server.py（A）
- `_api_config_post`：`agent.idle_interval_sec` 专属校验——bool/None/非数字（含非数字字符串）→ **400**（选显式报错，非法值静默落 600 会掩盖手误）；数字（int/float/数字字符串）→ `normalize_idle_interval` 后落盘，**<60 落盘为 60**。
- `_api_state`：`agent.idle_interval_sec` 改为返回 `normalize_idle_interval(ctx.get(...))`——无论 ctx 来源是否夹取过，对外一律夹取值；缺失回落 600。
- `build_ctx`：ctx 的 `idle_interval_sec` 同样走 normalize（替换原 `int(... or 600)`）。
- 白名单：`_CONFIG_GROUPS["agent"]` **已含** `idle_interval_sec`（0013 就加过），无需改。

### robot/pc/web/robot.js（B；index.html 无需改——设置面板全由 JS 渲染）
- `SETTINGS_SCHEMA` agent 分组新增 `["idle_interval_sec", "数字", "空闲整理的触发间隔（秒）；最短 60 秒，低于会被自动夹到 60"]`；
- 渲染循环支持第三位 hint 参数：在字段行下方渲染 `div.drawer-hint` 灰字提示（复用既有样式类，**未改 style.css**）；`数字` 类型输入框改用 `type="number"`；
- `saveSettings`：提交 `agent.idle_interval_sec < 60` 时结果区先显示黄色预警"后端会自动按 60 秒保存"（仍照常 POST，后端夹取）。

### 测试（新增 19 例 ≥8）
- **test_pipeline.py**：`TestNormalizeIdleInterval` 10 例（None→600；0/-5/59→60；60→60；900→900；"300"→300；300.7→300；"垃圾"→600；True→600）；`TestIdleIntervalClamp` 2 例（配置 10s：1000s 首跑、**1010s 不跑**——未夹取时会跑的判别点、1060s 跑；配置 59s：1059s 不跑、1060s 跑）。既有 idle 边界用例（默认 600）不受影响。
- **test_ui_server.py**：`TestIdleIntervalConfig` 6 例（POST 10 → 文件落 **60**；300.7 → 300；"300" → 300；"每分钟" → **400 且文件未被改动**；None → 400；True → 400）；`TestIdleIntervalState` 2 例（ctx 裸值 10 → state 返回 60；ctx 缺键 → 返回 600）。

## 证据
无（edit 档禁止执行命令）。静态自查：既有用例核对——`test_maybe_run_idle_interval_boundaries`（默认 600 路径不变）、`test_api_state_structure`（ctx 600 → 仍 600）、`TestConfigPost` 其余用例（校验只对 agent.idle_interval_sec 生效）；`_api_config_post` 校验在写文件前 raise，400 时文件保证未动；前端提示复用 `drawer-hint`/`warn` 既有样式类，style.css 零改动；config.json 未动。

阻塞: 无
疑问: 无
建议下一步: Lead 代跑全量 unittest；UI 冒烟：设置面板出现数字输入与灰字提示，填 10 保存 → 提示条出现且 config.json 里落 60。
