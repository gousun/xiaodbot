# 0026 回执 — UI 修复：响应式 / 动画自检 / 动作文字随语音 / 眼上残环

状态: READY
（edit 档不能执行命令；改动全部在 robot/pc/web/ 三件内，后端未碰、无 CDN/npm）

## 1. 响应式（style.css + index.html）
- `body`：`min-height:100vh` → `height:100vh; overflow:hidden`（锁视口、无页面滚动条）。
- `main`：`flex-wrap: wrap → nowrap`，加 `min-width:0`——三栏始终同排按比例收缩。
- `#stage`：`flex: 0 0 auto` → `flex: 0 1 360px; min-width:200px; min-height:0; overflow:hidden`。
- `#robot-svg`：`width:100%; max-width:340px; height:auto` → `flex:1 1 auto; width:100%; height:100%`，并在 svg 标签显式加 `preserveAspectRatio="xMidYMid meet"`——机器人在栏内**等比缩放、永不裁切**（viewBox 340×640 按栏宽/栏高取小者适配）。
- `#chat-panel` min-width 320→260；`#side-panel` min-width 280→240；`#action-hud` 定宽 260 → `width:100%; max-width:260px`。
- 输入类防溢出：`.settings-row input` 加 `min-width:0`；新增 `#text-input,#search-input,#feedback-input { min-width:0 }`。设置抽屉本就是 `min(420px,92vw)` 不动。
- 1000×700 下三栏最小合计 764px < 1000，不换行不裁切；2000×1400 下 chat 弹性占满。

## 2. 动作动画回归排查 + 自检（robot.js）
- **id 核对清单**（JS 引用 vs HTML 现存，逐一确认存在且拼写一致）：`body / head / arm-left / arm-right / forearm-left / forearm-right / hand-{left,right}-finger-{a,b} / track-{left,right}-ribs / eye-{left,right}-inner / chest-light / screen-glow / action-hud / action-name / progress-fill / current-action / current-expression / skeleton-toggle / skeleton-overlay / dbg-*×5 / neck(仅CSS) / history / input-form / text-input / route-viz / route-lines / satisfaction-row / feedback-row / feedback-input / feedback-send / sat-ok / sat-bad / memory-results / memory-tree / search-form / search-input / organize-btn / organize-result / agent-jobs / laya-dot / laya-label / mem-count / error-line / voice-on / settings-btn / settings-close / settings-save / settings-form / settings-result / settings-drawer`。**结论：0025 只改了属性（坐标/尺寸/配色），未删未改任何 id，JS 取元素不会拿到 null。**
- 播放链路核对完整：`/api/input → result.action → playAction(spec) → rAF loop → sampleAction 插值 → applyState（arm/forearm/hand/head/track-ribs/body）→ showActionHud 更新顶栏+进度条`，代码路径无断点。
- **新增启动自检** `verifyCriticalElements()`（启动段，IIFE）：24 个关键 id 逐一 `getElementById`，缺失则 `console.warn("[小S] 页面缺少关键元素…", missing)`，不静默。
- **疑问（重要，非 UI 可证伪）**：若自检无告警但顶栏仍恒为「动作： 无」，大概率是 **0024 行为回归**——miss 查重后走 `update_memory` 更新旧记忆时不一定重造动作，`package.action` 为 null 则 UI 无动作可播。建议 Lead 抓一条「转个圈」的 `/api/input` 响应看 `result.action` 是否为 null；若为 null 属 agent 侧问题，需另派单（本轮 UI 侧无法修复）。

## 3. 动作文字随语音（robot.js + style.css）
- `speak(text, hooks)` 新增可选 `hooks={onstart,onend,unavailable}`：TTS onstart/onend/onerror 透传；**语音关闭或不可用时立即回调 `unavailable`**。
- 新增 `addActionTag(label)`：往最近一条 bot 气泡的 meta 行前插入 `<span class="action-tag">（动作：<label>）</span>`（label 取 `action.label || action.name`，来自既有 package，不改 /api 契约）。
- 回复处理接线：有动作时建 tag；TTS 开始 `add("show")`、TTS 结束 `remove`、动作播完也 remove（幂等）；**语音关闭 → unavailable 立即显示、动作播完隐藏**。
- 新增 CSS `.action-tag`（11px 灰字 #93a4b8，`opacity:0` + `transition .4s`，`.show` 类淡入）。

## 4. 眼睛外圈残环（robot.js + index.html）
- **根因**：`renderEye` 里非 round 表情创建的 `path.eye-shape` 在切回 round 时**从不隐藏**——上一个表情（如 happy 的 arc_up 弧线）一直叠画在圆眼球上，即用户看到的"眉毛/眼睑环"。
- 修复：round 分支先把 `path.eye-shape` 的 opacity 置 0；非 round 分支创建/复用时显式置 1。
- 辅助：圆屏渐晕 `screen-vignette` 内圈起点 `55%→75%`——放大后的眼睛不再落在渐晕变暗区，消除"眼外一圈暗环"观感。

阻塞: 无
疑问: 见第 2 节——「动作恒无」若自检通过仍在，请优先核查 `/api/input` 返回的 `action` 字段（疑 0024 update 路径不造动作）。
建议下一步: Lead 无头截图 1100×820 与 1600×900 各一张核对响应式；控制台确认无自检告警；发「转个圈」看动画与气泡内动作小标签；连发「开心点」→「你好」确认圆眼上不再有残弧。
