# 0013 回执 — Web UI 重构：双手可见 + 圆屏眼睛 + 表情播放 + 设置面板

状态: READY（代码就绪，待 Lead 跑测试；本轮未执行 python/unittest）

改动:
- `robot/pc/ui_server.py` — 415 → 503 行，**纯增量**：
  - 新常量 `_CONFIG_GROUPS`（asr/tts/llm/agent/laya 五组白名单字段）与 `_KEY_ELLIPSIS`；`_mask_key`（>8 字符 → `前4…后4`，≤8 → 全 `*`，**完整密钥绝不回给浏览器**）、`_looks_masked`（含 `…` 即视为打码值）、`_mask_config`（JSON 往返深拷贝 + **任意分组**的 api_key 一律打码）。
  - 新端点 `GET /api/config`（返回 config.json 内容、api_key 全部打码；**文件不存在 → 200 + config:{}**，这是本轮明确约定并测试的降级行为）、`POST /api/config`（部分更新：未知分组/未知字段 → 400；api_key 收到打码值 → 跳过不覆盖原 key；**读-改-写保留文件里的未知键**；**原子写** = 先写 `config.json.tmp` 再 `os.replace`；返回 `{"ok","updated":[...],"restart_required"}`，restart_required 仅在密钥类字段真的变更时为 true）。
  - `build_ctx` 增加 `config_path`（默认 config.json；测试指向临时文件，**没碰真配置**）。
- `robot/pc/web/index.html` — 169 行，重构：
  - 圆屏改为**眼睛屏**（脸=眼睛+嘴，注释写明）：240×240 正圆 clip r=120、内容距圆心 ≤112px（眼位 (76,106)/(164,106)、嘴 (120,166) 逐点核算在安全区内）；眼元素 = 椭圆球+瞳孔（round 用），非圆形表情由 JS 动态插入 path；嘴 = curve 路径 + open 椭圆。
  - **双手一眼可见**：肩关节圆 + 大臂 + 肘关节 + 小臂 + 掌板 + **两指夹爪**（hand-left/right-finger-a/b），左右臂各 2 自由度分组（arm-*=绕肩、forearm-*=绕肘），与 5 关节一一对应。
  - 新增：骨架调试 overlay（5 个角度文本，默认 hidden）、状态条"表情：…"与"骨架调试"开关、**⚙ 设置抽屉**（表单由 JS 按 schema 生成）。
- `robot/pc/web/robot.js` — 490 → 742 行，重构：
  - 新增 `sampleExpression(expr, tMs)` **与 `expression_model.sample` 逐条对齐**（对照 0012a 源码逐行写的）：默认值 0.75/1.0/0/0/0/round/0/0.1；blink 末 12% 压到 0.05（blink_ms 缺省 3200）；bounce/shake/pulse 正弦；look_around 四方向整数分段（缺省 period 1600）；sleepy 漂移+末 8% 大眨眼；spin 驱动 curve；amplitude 缺省 0.15 且 clamp [0,1]；period 0/负 → 静态（除零兜住）；color 正则校验回落 #7CE0FF。
  - `renderExpression/renderEye`：round=椭圆(ry 随 openness)+瞳孔（openness≤0.25 或非 round 时隐藏瞳孔），arc_up/arc_down/line=描边路径，star/heart=填充路径，scale(width, openness)，squint 左右镜像内倾 rotate；嘴 curve→Q 控制点、open→椭圆 ry、说话时 open 叠加振荡；color 同步眼睛/嘴/胸口灯。
  - 表情播放：收到 `reply.package.expression` 用之；缺省时按 reply_text 关键词映射到**与 0012a 内置库同值的兜底 spec**（JS 不能 import python，10 个常用内置以同值内嵌，见疑问 2）；播 `ttl_ms` 后回待机。等待回复期间播 thinking。
  - **待机自然行为**：不播表情时每 3~6s 随机眨眼（140ms）+ 每 5~11s 随机方向看 0.5~0.9s。
  - 动作渲染：abduct 绕肩(44/196,56)、lift 绕肘(44/196,96)、**夹爪开合由 lift 驱动**（抬得越高张越开）；履带纹理滚动+车身位移/转向保留；**骨架调试开关**把 5 关节角度实时标在画面上。
  - 单 rAF 主循环统一驱动动作播放、表情播放、待机行为与嘴部振荡；对话/路由可视化/满意度/记忆树/Agent 面板逻辑沿用 0010（满意度"满意"时播 happy 表情）。
- `robot/pc/web/style.css` — 157 行：移除 0010 的 CSS 眨眼/表情规则（眨眼改 JS 驱动），新增设置抽屉（固定右侧、fieldset 分组、密钥 password 框）、.dbg 骨架文本、.warn 重启提示、设置按钮。
- `robot/pc/tests/test_ui_server.py` — 522 行，**追加 15 个**（28→43，≥12）：GET 打码（长 key `sk-0…cdef`、短 key 全 `*`、未知分组里的 api_key 也打码、**响应体断言不含真 key**）、GET 缺文件 → 200+{}；POST 白名单部分更新（未提及键与未知分组保留、updated 列表）、未知分组/字段 400 且文件未动、**打码值提交不覆盖原 key**（updated==[] 且文件仍是真 key）、真 key 覆盖成功且 restart_required=true、仅改 model 时 restart_required=false、**原子写无 .tmp 残留**、POST→GET 往返（GET 仍打码）、坏 JSON 400、空 body 400、PATCH → 405。

证据:
- `wc -l` → ui_server 503 / index.html 169 / robot.js 742 / style.css 157 / test 522；`grep -c "def test_" tests/test_ui_server.py` → 43（28+15）。
- robot.js ↔ index.html 交叉引用人工核对：JS 引用的全部 40+ 个 element id（eye-*-inner/.eye-ball/.eye-pupil、mouth-curve/open-e、arm-/forearm-/hand-*-finger-a/b、track-*-ribs、dbg-*、settings-* 等）在 HTML 逐一存在，SVG 枢轴坐标（肩 44/196@56、肘 44/196@96、夹爪指位）与 rotate/translate 参数一致。
- sampleExpression ↔ expression_model.sample 逐行对照（0012a 源码）：阈值 0.88/0.92、缺省 3200/1600/0.15、四方向表、clamp 域全部一致。
- 后端白名单 5 组 24 个字段与前端 SETTINGS_SCHEMA 一致；密钥打码在 GET（任意分组）与 POST（打码值跳过）两侧闭环，测试断言响应体不含真 key。
- 未跑 python（按简报）；**未动 config.json**（测试全部指向 tempfile）；未改 action/expression/memory/pipeline/agent/llm 模块。

阻塞: 无

疑问（需要 Lead 注意的假设）:
1. **表情兜底数据在 JS 内嵌了 10 个与 0012a 同值的 spec**（neutral/happy/sad/angry/surprised/sleepy/tired/love/thinking/laugh）：因为 reply.package 目前不带 expression（pipeline 的 package_for_device 还没加表情字段，本轮不许改它），前端只能按 reply_text 关键词兜底。等下一轮 pipeline 把 memory.expression / agent 产出的表情塞进 package.expression 后，前端会自动优先用它（`result.package.expression` 优先级最高）。更干净的做法是加 `GET /api/expression/builtins`，但本轮端点增量只授权了配置读写，没加。
2. restart_required 的语义：**只有 api_key 真的变更才为 true**（其余配置改完即生效或下次请求生效）；UI 会显示"需要重启"黄条。
3. GET 缺文件返回 200 + `{}`（而非 404）——设置面板首次在空目录启动时也能打开表单；简报允许自定并测。
4. POST 会把 `temperature` 等按 Number 提交（前端转型）；后端不做类型校验（白名单只管"字段名"），坏值由消费方容错——和现有 config.json 的宽松风格一致。
5. 眼睛的 squint 旋转是左右镜像（×±16°），angry 为负值时两眼向眉心压——这是视觉映射约定，Python 端不管渲染。
6. 骨架调试的数值直接取每帧采样后的关节角（含插值中间值），四舍五入显示。

建议下一步: Lead 代跑 `python -m unittest discover -s tests -v`（43 个 ui_server 测试应全绿）；然后 `python ui_server.py` 肉眼验收：双手摆动+夹爪开合、眼睛随表情变化、待机随机眨眼、设置抽屉保存密钥后 config.json 里是真值而 GET 返回打码。
