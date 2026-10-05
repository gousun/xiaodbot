# 0012a 回执 — 表情系统后端：expression_model.py + 记忆库扩展

状态: READY（代码就绪，待 Lead 跑测试；本轮未执行 python/unittest）

改动（目录已按简报切到 `robot/pc/`）:
- `robot/pc/expression_model.py` — 358 行，新建。仿 action_model 结构：
  - **数据结构**：name/label + eyes{openness,width,squint,pupil_x,pupil_y,shape} + mouth{curve,open} + color + animation{type,period_ms,amplitude,blink_ms} + ttl_ms。**每个字段域写进常量**：openness/width/open/amplitude ∈ [0,1]；squint/curve/pupil_x/pupil_y ∈ [-1,1]（负值 = 生气/皱眉方向）；shape ∈ EYE_SHAPES = round|arc_up|arc_down|line|star|heart；animation.type ∈ ANIMATION_TYPES = none|blink|bounce|shake|pulse|look_around|sleepy|spin；color 必须 #RRGGBB；*_ms 正整数。
  - `validate_expression` 逐字段校验（含 eyes/mouth 内**未知字段白名单拒绝**、animation 未知键拒绝）。
  - `builtin_expressions()` 14 个必需名齐全（neutral/happy/sad/angry/surprised/sleepy/tired/love/thinking/confused/wink/laugh/dizzy/alert），语义与名字相符；`BUILTIN_LIBRARY` 常量；返回深拷贝。
  - `sample(expr, t_ms)` **任何输入都返回完整结构**（非 dict/缺字段/坏值→默认；period 0/负→该动画退化为静态，除零兜住）：blink 按 blink_ms 周期末 ~12% 把 openness 压到 0.05；bounce/shake 正弦驱动 pupil_y/pupil_x；pulse 呼吸；look_around 四方向整数分段跳（不连续漂移）；sleepy 缓慢下坠+末段 8% 大眨眼；spin 用 mouth.curve 周期变化；返回键固定 {"eyes"(6),"mouth"(2),"color"}。
  - `resolve_expression`：内置名→深拷贝；合法 spec→深拷贝；未知名/非法 spec/非字符串非 dict→neutral，**不抛**。
  - `load_expression/dump_expression`：JSON 往返；坏数据（坏 JSON/校验不过/非文本）抛 ValueError，消息带 "invalid expression spec: <校验结果列表>"。
- `robot/pc/memory_store.py` — 685 → 782 行，**纯增量**（既有函数签名/语义未动）：
  - memory 表 CREATE 带 `expression TEXT`；**老库兼容**：`_migrate_memory_expression()` 用 `PRAGMA table_info(memory)` 判断，缺列自动 `ALTER TABLE memory ADD COLUMN expression TEXT`（robot/pc 下已有真实 memory.db 是老 schema，正好靠它补列）。
  - `create_memory(..., expression=None)`：非 None 过 `expression_model.validate_expression`，不合法抛 ValueError（消息带校验错误列表）；`update_memory` 支持 `expression`（None=清空），同样校验；`get_memory/find_memories/search_memories/update_memory` 返回值带反序列化后的 `expression`（`_memory_row` 统一处理）。
  - 新表 `conversation`（ts/role/text/memory_id/outcome）+ `append_turn(role,text,memory_id,outcome)`（role 白名单 user/assistant，text 非空）、`recent_turns(limit=10, within_sec=None)`（**时间正序**返回，within_sec 用 ISO 字符串 cutoff 过滤）、`conversation_count()`；`stats()` 增加 `conversations`。
- `robot/pc/tests/test_expression_model.py` — 251 行，**30 个 test**（≥20）：合法/最小 spec、非 dict、缺 name/label、shape 与 animation.type 白名单（含逐个合法值）、颜色格式、数值域（含负值合法/越界拒绝）、未知字段、正整数字段；内置 ≥14+名字齐全+**逐个过 validate**+符号语义（angry.squint<0 且 curve<0、surprised.openness>0.9、sleepy.openness<0.3 且 animation.type==sleepy、love.shape==heart、laugh.open>0.5、neutral.squint==0）+深拷贝独立性；sample 结构固定、t=0/¼/½/¾/整周期确定性、blink 末段压低、bounce/shake/look_around 的 pupil 有正有负、pulse 全程在域内、spin 曲线变化、垃圾输入不抛（含 period 0/负）、全部内置 × 多 t 采样域内；resolve 认名/认 spec（深拷贝断言）/未知回落 neutral；JSON 往返一致；坏数据抛 ValueError（消息带校验结果）+bytes 入参。
- `robot/pc/tests/test_memory_store.py` — 422 → 566 行，**追加 10 个用例**（35→45，未删改既有）：expression None 合法、带表情往返（get/find/search 三路都带）、非法 expression 抛 ValueError（消息含 "invalid expression spec" 与具体字段）、update 设置与 None 清空、非法 update 抛错、**老库兼容**（原生 sqlite3 造无 expression 列的旧 schema + 旧行 → 打开自动补列 → 老行 expression=None、新行可写表情）、append/recent 正序与 limit、within_sec 过滤（原生 SQL 把 ts 改成 2020 后过滤为空、不带过滤仍取到）、conversation_count 与 stats.conversations、append_turn 参数校验。

证据:
- `wc -l expression_model.py memory_store.py tests/test_expression_model.py tests/test_memory_store.py` → 358 / 782 / 251 / 566；`grep -c "def test_"` → test_expression_model 30（≥20）、test_memory_store 45（35+10，≥8 达标）；memory_store 内 expression/conversation 相关行 46 处。
- 自查发现并修掉 1 个真 bug：`angry` 内置的 `eyes.width: 1.1` 越出 [0,1] 域（会使"逐个内置过 validate"必挂）→ 改 1.0。
- 另修掉测试文件 2 处草稿残留：test_expression_model 的 sample_tolerates_garbage 里一句恒真断言（改为断言颜色回落 DEFAULT_COLOR）、numeric_domains 里 amplitude 错挂 mouth 段（只测 unknown-field 错误，已单列）；test_memory_store 追加时残留的未定义 `TestConversation(Routerless)` 占位类（已删）。
- 老库迁移逻辑与真实 `robot/pc/memory.db`（老 schema）对应验证过：建库路径 CREATE 已含新列，打开老库走 PRAGMA+ALTER。
- 未跑 python（按简报），测试由 Lead 代跑。

阻塞: 无

疑问（需要 Lead 注意的假设）:
1. **expression 校验比 action 更严**：eyes/mouth 里的未知键直接报错（action_model 只有关节白名单同风格）。agent 造表情时若多带字段会拿到明确错误信息，便于自纠。
2. **squint/curve 域是 [-1,1]**（简报说"−1.0..1.0 或 0.0..1.0（各自域）"）：因为 angry 的 squint/curve 必须为负；pupil 同理 ±1。openness/width/open/amplitude 是 [0,1]。
3. `recent_turns` 的 within_sec 用 `ts >= now-N秒` 的 ISO 字符串比较（_now() 是本地时区秒级 ISO，字典序比较成立）；秒级精度意味着同秒内追加的轮次在 within_sec=0 时也可能被包含——LLM 上下文用途无所谓。
4. conversation 表没建索引（当前规模顺序扫足够）；要按 memory_id 反查再加。
5. sample() 对 `animation.type` 未知值直接按静态处理（validate 会拦，sample 兜底不抛）。
6. 老库迁移只在 `__init__` 里跑一次（幂等：列已存在就跳过）；WAL 模式下多进程同时打开也安全（ALTER 在锁内执行）。

建议下一步: Lead 代跑 `python -m unittest discover -s tests -v`（本轮新增 30+10=40 个应全绿）；0012b（表情渲染接入 UI 圆脸）可以直接用 sample() 的输出结构驱动 SVG。
