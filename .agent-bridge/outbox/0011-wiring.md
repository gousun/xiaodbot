# 0011 — 一键启动 + 集成进现有 bridge/session（最后一块）

- **编号**: 0011
- **权限档**: edit。**不能执行命令**，测试由 Lead 代跑。回执状态写 `READY`。
- **背景**: 设计 `.agent-bridge/design/ROBOT-PROCESSING-STAGE.md` §2、§10。把前六块拼成能一键跑起来的东西，并让真的 WS 链路用上处理阶段。

## 允许创建/修改的文件（5 个）
1. `xiaozhitemp/pc/run_robot.py`（新建：总装 + 启动器）
2. `xiaozhitemp/pc/启动机器人.bat`（新建：一键启动）
3. `xiaozhitemp/pc/tests/test_wiring.py`（新建）
4. `xiaozhitemp/pc/session.py`（**只允许增量改动**，见 §C 的兼容硬约束）
5. `xiaozhitemp/pc/config.example.json`（只允许追加 `robot` 段）

## A. run_robot.py（总装 + 启动器）
- `build_context(config=None, *, store=None, laya=None, reply=None, agent=None) -> dict`：按顺序装配 MemoryStore → LayaClient → ReplyGenerator → AgentBrain → ProcessingPipeline → ApiRouter 的 ctx，并把 config.json 各段读进来。**每个件都可注入**，便于测试。
- `ensure_laya_service(config, *, spawn=True) -> dict`：先 `LayaClient.health()`；不通且 `spawn` 为真时，用 `F:\laya\.venv\Scripts\python.exe` 启动 `laya_service.py --warmup`（`subprocess.Popen`，cwd 用 pc 目录，注入 `HF_ENDPOINT/HF_HOME/PYTHONUTF8`），然后**轮询 health 最多 120 秒**；**幂等**：已在跑就不要再起。返回 {"ok":bool,"started":bool,"detail":str}。laya_service.py 路径 = 与本文件同目录。
- `class IdleScheduler`：后台守护线程，每 `tick_sec`（默认 30）调一次 `pipeline.maybe_run_idle()`；提供 `start()/stop()`，**stop 要能干净退出**（threading.Event）。
- `main(argv=None)`：
  1. 读 config；2. `ensure_laya_service`；3. `build_context`；4. 起 UI 服务（`ui_server.make_server`，端口取 config ui.port）；5. 起 IdleScheduler；6. 打印访问地址；7. 可选按 config 打开浏览器（`webbrowser.open`）；8. Ctrl+C 时停调度器并优雅退出。
- 命令行参数：`--port`、`--no-laya`（跳过 Laya 自动启动）、`--no-browser`、`--config`。

## B. 启动机器人.bat（一键启动）
- 用 `python` 启动 `run_robot.py`，`cd /d %~dp0`；窗口标题写明；`pause` 在异常退出时才停住（正常退出直接关）。编码用 UTF-8（`chcp 65001`）。
- 说明注释里写清：Laya 服务会自动拉起来（用 F 盘的 venv），无需手动开。

## C. session.py 集成（**兼容硬约束**）
- 目标：WS 链路上，用户说完一句话后，**语音回复与动作包都来自处理阶段**。
- 做法：`DeviceSession` 增加可选参数 `pipeline=None`。
  - `pipeline is None` 时**行为与现在完全一致**（既有 40 个测试一个都不许挂，这是硬要求）。
  - 有 pipeline 时：把 ASR 文本交给 `pipeline.process(text)`；回复文本取 `result.reply_text`（仍走原来的 TTS 流程）；并在 `tts.start` 之前，先发一帧新的 `reply.package`（用 `protocol.encode_*` 或既有发送函数，payload 就是 `result.package`）。
- 新增/改动要尽量小；不要重命名既有方法。

## D. 测试（`tests/test_wiring.py`，**至少 14 个**，不许真连网、不许真起 Laya）
- `build_context` 能装配出全部组件且类型正确；注入假件时不被覆盖；config 缺段时用默认值仍能装配。
- `ensure_laya_service`：health 通 → `started=False` 且不起进程（monkeypatch `Popen` 断言调用次数）；health 不通 + `spawn=False` → 返回 ok=False；health 不通 + spawn=True → 调用了 Popen 且注入的环境变量含 `HF_HOME`（用 monkeypatch 替换 Popen 与 health）。
- `IdleScheduler`：start 后确实被调用（用短 tick + 事件等待），stop 后不再调用且线程结束（`join` 带超时）。
- session 兼容性：`pipeline=None` 时走到原来的 LLM 分支（用假 llm 断言被调用）；给了假 pipeline 时断言 `pipeline.process` 被调用、发送序列里 `reply.package` 出现在 `tts.start` 之前。
- `main` 的装配路径可用假依赖跑通（monkeypatch 掉 make_server 与 ensure_laya_service）。

## 约束
- stdlib only（subprocess/threading/webbrowser/argparse/pathlib）。不许改 0004–0010 各模块的既有逻辑。
- 特别提醒：`create_index` 对不存在的父节点会（正确地）抛错，测试里要建多级索引请用 `ensure_path`。

## 时间盒
35 分钟。做完就交。