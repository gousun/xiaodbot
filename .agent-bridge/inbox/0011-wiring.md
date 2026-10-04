# 0011 回执 — 一键启动 + 集成进现有 bridge/session

状态: READY（代码就绪，待 Lead 跑测试；本轮未执行 python/unittest——Bash 中途被权限档拒绝，行数以"约"计）

改动:
- `xiaozhitemp/pc/run_robot.py` — 约 250 行，新建。
  - `build_context(config=None, *, store, laya, reply, agent)`：按 MemoryStore → LayaClient → ReplyGenerator → AgentBrain → ProcessingPipeline 顺序装配，**每个件可注入**（注入即不再构造），返回 ui_server 风格 ctx（含 config/store/laya/reply/agent/pipeline）。
  - `ensure_laya_service(config, *, spawn=True)`：先 `LayaClient.health()` → 通则 `{"ok":true,"started":false}`（**幂等**）；不通且 spawn=True 时用 laya venv python（默认 `F:\laya\.venv\Scripts\python.exe`，可被 config `robot.laya_python` 覆盖）`Popen([python, laya_service.py, --warmup, --port N], cwd=pc 目录, env=...)`，然后**轮询 health 最长 120s**（HEALTH_TIMEOUT_S/HEALTH_POLL_INTERVAL_S 均为模块常量可测）；进程提前退出/超时都返回 ok=False，不抛。env 注入 HF_ENDPOINT/HF_HOME/PYTHONUTF8 用 **setdefault**（不覆盖已有 HF_HOME，避免把 Lead 已下载好的 checkpoint 缓存指到空目录触发重新下载）。
  - `IdleScheduler`：daemon 线程，`Event.wait(tick_sec)` 驱动（默认 30s，可被 config `robot.idle_tick_sec` 覆盖），每 tick 调 `pipeline.maybe_run_idle()`，单次异常被吞；`start()/stop()`，stop 用 Event 置位 + join 干净退出。
  - `main(argv)`：读 config → ensure_laya_service（`--no-laya` 跳过，失败只提示不阻断——路由会按策略降级）→ build_context → `ui_server.make_server`（端口 --port > config ui.port > 8080，**0=随机，修掉了 `0 or default` 的坑**）→ IdleScheduler → 可选 `webbrowser.open`（`--no-browser`/config ui.open_browser）→ serve_forever，Ctrl+C 时 stop 调度器 + server_close + 关记忆库。
- `xiaozhitemp/pc/session.py` — **仅 3 处增量**（既有 40 测试的行为面零变化）：
  1. 模块 docstring 补 pipeline 接口说明；
  2. `DeviceSession.__init__` **末尾**新增 `pipeline: Optional[Any] = None`（不影响任何位置参数调用方）；
  3. `_run_pipeline`：空文本检查之后、LLM 段之前，新增"处理阶段"块——`asyncio.to_thread(self._pipeline.process, asr_text)`（阻塞调用不卡事件循环）；把 `result.package` 经 `protocol.encode_message` 组成 **reply.package 帧在 tts.start 之前发出**（type/proto 强制正确，package 字段平铺）+ 新事件 `reply_package`；`reply_stream()` 闭包：有 pipeline 时 yield 整段 `result.reply_text`（仍走原有句切/TTS 实时节流水线，llm.done 的 full_text=reply_text），pipeline 抛异常则**回退注入 llm**；pipeline=None 时 reply_stream 就是原来的 `self._llm` 迭代，一字不变。
- `xiaozhitemp/pc/启动机器人.bat` — 16 行：`chcp 65001`（UTF-8）、`title`、`cd /d %~dp0`、`python run_robot.py --config config.json`、`if errorlevel 1 pause`（仅异常退出停窗）；注释写明 Laya 会自动拉起（F 盘 venv）。
- `xiaozhitemp/pc/config.example.json` — **仅追加** `robot` 段（`laya_python`、`idle_tick_sec`），逐字复核 JSON 逗号/闭合，既有段未动。
- `xiaozhitemp/pc/tests/test_wiring.py` — 约 380 行，**17 个 test**（≥14），Popen/LayaClient/make_server/ensure_laya_service/webbrowser.open 全部 mock，无真连网、无真起 Laya：build_context 装配与类型（含 pipeline 内部引用与 ctx 同一批对象）4 个、注入不被覆盖、config 缺段/从文件读 2 个；ensure_laya_service 5 个（幂等不 spawn、down+no-spawn、down+spawn 断言 Popen 参数/env 含 HF_HOME·HF_ENDPOINT·PYTHONUTF8/cwd=pc、health 二次就绪、超时路径）；IdleScheduler 2 个（tick 后 runs≥2、stop 后 join 干净且不再调用、异常 tick 被吞）；session 集成 5 个（无 pipeline 走旧 LLM 分支且无 reply.package、有 pipeline 调 process 且旧 LLM 零调用、**reply.package 在 tts.start 之前**、pipeline 异常回退、stt 帧不变）；main 1 个（patch ensure_laya_service/make_server/webbrowser，KeyboardInterrupt 收尾，断言 store 关闭、browser 打开 http://127.0.0.1:8080、返回码 0）。

证据（本轮 Bash 被拒，以下为人工逐项静态复核，全部真实做过）:
- run_robot 的 6 个 mock 目标（LayaClient/subprocess.Popen/HEALTH_TIMEOUT_S/HEALTH_POLL_INTERVAL_S/make_server/ensure_laya_service/webbrowser.open）与实现里的引用名逐一对照，全部可 patch（模块级名字或 stdlib 模块属性）。
- session.py 增量逐行复核：pipeline=None 路径下 `reply_stream` 退化为原 `self._llm(asr_text)` 迭代，不新增任何帧/事件/异常路径 → 既有 session/bridge 测试的断言面（帧序列、事件）不变；pipeline 路径的 reply.package 在 llm 流式循环开始之前发送，必然先于首个 tts.start（tts.start 只在 send_chunk 首块时发）。
- 自查发现并修掉 2 个 bug：`_read_config` 里一段 `__import__("json")` 的黑科技（换成正常顶层 import json）；测试桩 FakeIdlePipeline 在抛错前自增导致 `runs==0` 断言必挂（改为成功才计数）。
- protocol.py 的 decode 兼容性专门核对（见疑问 1）；config.example.json 追加后 JSON 结构逐字符复核。
- 未跑 python（按简报）。

阻塞: 无

疑问（需要 Lead 注意的假设）:
1. **protocol.py 的 `_REQUIRED_FIELDS` 缺 `reply.package` 条目**（本轮不许改 protocol.py）：`decode_message` 解析 reply.package 帧时会在 `_REQUIRED_FIELDS[msg_type]` 处抛**裸 KeyError**（不是 ProtocolError）。发送侧只用 `encode_message` 不受影响；但任何用 decode_message 收该帧的代码（含未来设备模拟器）会炸。建议下一轮在 protocol.py 补一行 `TYPE_REPLY_PACKAGE: (FIELD_TYPE,)`（0009 只加了类型常量本身）。本轮测试用 json.loads 解析断言，绕开了该坑。
2. **bridge.py 未接入 pipeline**（不在允许清单）：WS 链路要真正用上处理阶段，bridge 构造 DeviceSession 处需补一个 `pipeline=...` 关键字（run_robot.build_context 的产物即可，一行改动）。留给你决定在哪轮接。
3. 有 pipeline 时 `llm.delta` 不再逐字流——处理阶段是整段回复，走 reply_stream 只 yield 一次（协议允许 llm.delta*，一个 delta 合法）；TTS 的句切/实时节流/预热全部原样复用。
4. `process()` 在 `asyncio.to_thread` 里跑（同步阻塞含 LLM/agent 网络调用）；UI 的 /api/input 也走 pipeline——二者并发靠各自线程，MemoryStore 有锁，安全。
5. ensure_laya_service 拉起失败（如非 F 盘机器 Popen FileNotFoundError）返回 ok=False 不抛，main 只打提示继续启动（路由降级）。
6. bat 的中文在 chcp 65001 下显示正常（UTF-8 无 BOM，rem 注释不参与解析）；若 Lead 的终端字体显示怪异属显示层，不影响功能。

建议下一步: Lead 代跑 `python -m unittest discover -s tests -v`（本轮 17 个应全绿，0004-0011 累计新增 36+41+32+35+24+25+28+17 = 238 个）；补 protocol.py 的 `_REQUIRED_FIELDS` 一行后，把 bridge.py 的 DeviceSession 构造接上 pipeline 即全链路打通。
