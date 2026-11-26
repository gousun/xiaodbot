# 小D控制台与 PC 服务

PC 端连接机器人、语音与模型服务，并提供网页控制台。对话上下文、长期记忆、提醒和外部工具在这里协调，机器人固件负责采集、播放与动作执行。

本文命令使用相对路径，可在自己的项目目录中运行。机器人端的部署见 [固件说明](../firmware/README.md)。

## 运行环境

- Windows PC，当前部署使用 Python 3.12。
- 与机器人互通的局域网；蓝牙配网还需要 PC 支持蓝牙。
- 已配置的对话、语音识别和语音合成服务。
- 辅助模型接口：可使用本地服务或兼容的云端 API。

基础依赖见 [requirements.txt](requirements.txt)。人脸识别、句尾检测和其他可选语音后端需要额外模型与依赖，基础依赖文件不包含完整的模型运行环境。

## 安装与配置

在项目根目录打开 PowerShell：

```powershell
cd software/pc
py -3.12 -m venv .venv-win
./.venv-win/Scripts/python.exe -m pip install -r requirements.txt
if (-not (Test-Path config.json)) { Copy-Item config.example.json config.json }
```

上例用于首次安装。已有部署可复用现有环境与配置。[config.example.json](config.example.json) 提供配置结构，其中 API 密钥和设备地址需要替换为实际值。

模型和语音服务参数可在控制台设置页调整；接入功能区用于启停音乐、Codex 通知和 IoT 功能。首次部署需要准备辅助模型接口。桌面启动器的默认启动链可能检查本地模型；尚未准备本地模型时，可以先通过下方服务入口打开控制台，再配置外部辅助模型 API。人脸识别等扩展还需要各自的配置和模型文件。

## 启动与关闭

配置完成后，可运行项目根目录的 `小D控制台.exe`，等待服务就绪并打开控制台。

也可从 `software/pc` 手工启动服务：

```powershell
./.venv-win/Scripts/python.exe -B service.py --serve --project-dir . --config config.json
```

默认访问地址为 `http://127.0.0.1:8080/`。机器人应连接 PC 的局域网地址，而不是机器人自身的 `127.0.0.1`。

| 接口 | 默认值 | 用途 |
| --- | --- | --- |
| 控制台 HTTP | `127.0.0.1:8080` | 网页与管理 API |
| 设备连接 | `0.0.0.0:8765` | 机器人连接 PC |
| 本地辅助模型 API | `http://127.0.0.1:8081/v1` | 兼容接口的本地模型服务 |

监听地址和端口可通过启动参数及配置修改。不要让两个实例同时占用同一组端口。停止服务使用控制台的关闭按钮；关闭浏览器页签不会自动停止后台服务。

## 代码结构

| 路径 | 职责 |
| --- | --- |
| `service.py`、`host_wiring.py` | 服务组装与依赖连接 |
| `conversation_agent.py`、`trial_pipeline.py` | 对话与模型流程 |
| `assistant_inference.py`、`assistant_endpoint.py` | 辅助模型接口、前后台调度与请求取消 |
| `automatic_memory.py`、`memory_search_assistant.py` | 普通语音后台记忆与前台检索排序 |
| `conversation_tools.py`、`integration_features.py` | 工具调用与接入开关 |
| `device_link.py`、`device_voice.py`、`device_camera.py` | 设备通信、音频与图像 |
| `voice_session.py`、`wake_rtc_session.py` | 唤醒与会话管理 |
| `ui_server.py`、`web/` | HTTP API 与网页 |
| `desktop/Launcher.cs`、`desktop_runtime.py` | Windows 桌面启动器 |
| `assets/branding/` | 图标源文件 |
| `tests/`、`tools/` | 测试与开发工具 |

查看完整启动参数：

```powershell
./.venv-win/Scripts/python.exe -B service.py --help
```

## 构建桌面启动器

需要 Windows PowerShell 与 .NET Framework C# 编译器。从 `software/pc` 运行：

```powershell
New-Item -ItemType Directory -Force ../../build/desktop | Out-Null
powershell.exe -NoProfile -ExecutionPolicy Bypass -File tools/build_desktop_launcher.ps1 -OutputPath ../../build/desktop/小D控制台.exe
```

构建产物位于 `build/desktop/`。使用时将 EXE 放到项目根目录，或通过 `--project-dir` 指定项目位置。打包内容包含网页、图标和启动运行时，不包含 Python 环境、模型及私有配置。

不指定 `-OutputPath` 时默认生成项目根目录的 EXE。`-DesktopShortcut` 可创建或更新桌面快捷方式。图标源文件在 `assets/branding/`，网页副本为 `web/favicon.ico`。

打包脚本递归收集 `web/` 下的 `.html`、`.css`、`.js`、`.svg`、`.png`、`.ico`、`.woff2`，没有硬编码清单，新增文件会自动收进去。启动器把资源压缩为 `Spheribot.Web.zip` 内嵌，并按 zip 内容的 SHA256 前 16 位生成缓存目录，每次启动解压覆盖。**因此改动 `web/` 后必须重跑此脚本并重启桌面应用**：只改源码不会让控制台生效，服务读的是缓存副本而不是 `web/`。可用「构建输出里的 `web_assets` 数量」核对是否包含新增文件。

## 云端直连模式与控制台

控制台顶部导航「设备」的第一张卡片是「运行模式」，含「切回 PC 依赖」和「切到云端直连」两个按钮；顶栏另有只读的模式徽章。按钮仅在设备已连接时可用（每 4 秒轮询），断连时保持灰态而不是缓存一个可能过期的模式。

云端直连模式下控制台是观察态：输入框禁用，表单提交在捕获阶段拦截，避免与设备自己的动作流并行覆盖关节。云端 ASR / 对话 / TTS 端点与密钥在「设置 → 云端直连接口」配置；切换到云端直连模式时比较 FNV-1a 指纹，不一致才随命令下发，并同步推送人设。

后端接口：`GET/POST /api/device/run-mode`、`GET/POST /api/device/cloud-endpoint`、`GET /api/device/cloud-endpoint/suggest`。注意 TTS 必须填 Ark 的单向流接口，MiMo 的 TTS 是 `chat/completions` SSE，固件没有实现该协议。

**命名约定**：对外统一称「云端直连」，但协议取值 `'standalone'`、枚举 `DEVICE_RUN_MODE_STANDALONE`、DOM id `run-mode-standalone`、固件串口命令 `mode standalone`、NVS 里已持久化的值都**保持不变**。原英文名取的是 "stand alone from PC"（独立于 PC），本身没有错，改的只是容易被读成「离线自主」的中文文案；动协议值会让已部署设备与新旧版本互不识别，OTA 回滚也会错位。新增代码请沿用 `standalone` 标识符，只在用户可见文本里用「云端直连」。

## 测试

快速检查桌面运行时：

```powershell
./.venv-win/Scripts/python.exe -B -m unittest discover -s tests -p test_r91_desktop_runtime.py
```

运行维护中的综合回归，并指定独立输出文件：

```powershell
./.venv-win/Scripts/python.exe -B tools/run_regression.py --output ../../build/checks/my_regression.log
```

全量单测可直接用 `unittest discover`（`tests/` 没有 `__init__.py`，不要加 `-t .`）：

```powershell
./.venv-win/Scripts/python.exe -B -m unittest discover -s tests -q
```

2026-11-10 全量为 2445 项，失败数从 49 降到 27（逐条 A/B 比对确认无新增失败）；剩余失败集中在部分 stage2 观察链、语音归属契约和启动类用例，多为旧断言与新语义脱节，属既有测试债。修复时优先按「同源根因」成批处理，并用 `git stash` 做改动前后清单对比，避免把既有失败误判成本轮引入。

回归测试用于验证程序行为。收音、音质、机械动作和固件升级仍需实机验证；云端直连模式已在 2026-11-10 完成真机全流程验收，详见[项目总览](../../README.md)。

## 配置与数据

`config.json`、`*.local.json`、数据库和模型是运行资产。API 密钥和设备身份文件不应提交到公开仓库或放入公开报告。迁移机器时需要单独准备这些文件，并检查其中的本机路径。

[项目总览](../../README.md)

## 辅助记忆检索

默认由控制台选择的辅助模型处理记忆检索候选的相关性排序和分类。本机部署使用 `xiaod-action` 本地模型；云端对话模型继续负责普通对话与工具调用。检索标签包含个人资料、偏好、人际关系、经历、计划和其他，仅用于整理结果，不改写原始事实。

`search_memory` 在程序确认的人物范围内拆分查询词，并补充有限的近期候选以支持同义表达。单次最多为 16 条候选评分，返回最多 6 条结果。模型超时或不可用时回退到数据库检索；没有真实记录时不能编造答案。这不是全库语义向量检索，较早且完全没有词语重合的事实仍可能漏查。

独立决策模型不再判断明确的记忆归属请求。需要设置人物归属时使用控制台原有入口；模型不能指定或更改说话者身份。记忆写入、更正和检索仍接受人物范围、证据与会话校验。

`agent.memory_search_timeout_sec` 默认 5 秒，上限 8 秒。排序和分类只在存在检索候选时调用。独立决策模型保留在开发对比脚本中，不参与当前记忆写入或检索。

## 记忆写入

明确说“记住、记下、更正”时，云端对话模型继续调用原有 `remember` 或 `update_memory` 工具。本地辅助模型为写入事实提供分类建议，程序保存用户原话、真实 ID 和已确认的人物归属；关键词只是检索线索，不是记忆内容本身。

普通语音对话结束后，本地模型在后台判断是否存在值得长期保留的事实，并分类为个人资料、偏好、人际关系、经历、计划或其他。通过本人原话和人物范围校验后才保存；引用、假设、问句、拒绝记录、临时状态及不重要的日常内容不直接写成长期记忆。自动路径会跳过明确保存请求，避免重复写入。同一事实重复出现保持幂等；更正仅能使用已查询到的本人记录 ID。

自动保存要求先完成说话者归属确认，控制台文字与外部设备事件不会冒用现场人物。后台判断不等待在语音回复链上；新对话优先，停止、身份变化或会话失效会取消旧任务。分类与保存状态可在控制台“对话记忆”查看。

新记录分别进入明确保存和普通对话的分类目录。已有记录保留原内容与归属，不执行全库自动重分类。自动记忆仍由小模型判断，存在漏记或分类不准的可能，应以数据库回执和控制台显示为准。

## 多轮记忆对照测试

开发测试可运行 `tools/benchmark_memory_multiturn.py`，在三个隔离数据库中比较原有记忆、本地自动写入、完整本地辅助记忆。每组执行相同的38轮对话，关键查询前清空聊天历史以验证持久化记忆，并记录云端生成、工具与本地后台的独立耗时。

```powershell
./.venv-win/Scripts/python.exe -B tools/benchmark_memory_multiturn.py --config config.json --output C:/Temp/xiaod-memory-test
python tools/report_memory_multiturn.py C:/Temp/xiaod-memory-test
```

测试需要已配置的云端对话接口和运行中的本地模型，使用虚构人物和事实，不连接机器人执行器，也不读取真实个人记忆。结果目录须为新目录；图表脚本额外需要 Matplotlib。该测试等待每轮后台整理完成，不代表高速连续说话、音视频并传或整机出声延迟的验收。

自动记忆模型的事实和证据字段只能选择本轮原话片段；历史候选仅用于判断重复或替代的真实 ID。自然表达的偏好和职业变化同样可以更新记忆，不要求特定“记住”话术；明确保存请求继续使用原有工具。

## 记忆与动作并发

默认本地服务开启两个推理槽，每槽保留4096个上下文令牌。动作规划和记忆检索共享前台优先级，可同时推理；普通对话的后台记忆整理只在前台空闲时运行。前台请求到来时会关闭未完成的后台流，稍后使用原始证据重新整理。后台写入仍检查人物、会话和配置版本；同一有效会话内的反复打断会延后任务，队列容量保持8条。

检索的5秒预算覆盖排队与推理；取消或超时会传到模型请求，失败仍保留数据库检索结果。显式“记住”的工具路线保持原有行为。已存在的单槽模型服务需要关闭其所属启动器后重新启动，才能采用双槽配置。

可运行以下隔离测试，分别检查基础并发、后台落库与人物切换。测试调用真实本地模型，使用虚构数据，不向机器人发送动作。

```powershell
./.venv-win/Scripts/python.exe -B tools/benchmark_memory_concurrency.py --output C:/Temp/xiaod-concurrency --repeats 5
./.venv-win/Scripts/python.exe -B tools/benchmark_memory_concurrency.py --output C:/Temp/xiaod-integration --integration --repeats 5
./.venv-win/Scripts/python.exe -B tools/benchmark_memory_concurrency.py --output C:/Temp/xiaod-varied --varied --repeats 5
./.venv-win/Scripts/python.exe -B tools/benchmark_memory_concurrency.py --output C:/Temp/xiaod-pipeline --pipeline --repeats 3
```

`--pipeline` 对比普通对话的串行检索与并行规划，云端回复使用测试桩，仅验证本地工作阶段与上下文准备顺序。模型按时返回与检索首条正确分别评分；测试不会覆盖已有结果目录。

## 动作格式纠正

动作模型结合本轮语义、近期历史与当前姿态决定是否动作。已结束的历史转圈或移动不作为新的执行请求，能力、身份和知识问句也不自动重复旧轨迹。

输出的轨迹需通过时间点、关节范围、履带末尾停车和设备会话检查。格式不合规时，允许同一本地模型在原截止时间内重新生成一次；程序不会手动修改轨迹来绕过检查。再次失败、预算不足或取消时保留拒绝结果。该纠正仅用于动作规划，不重试已经执行的工具或记忆写入。

控制台性能信息显示动作推理轮次及模型纠正原因。历史失败仍保留在对应旧轮次中，应以新轮次和真实设备回执判断当前结果。桌面启动器版本为1.0.111.0，网页与启动桥接需要随EXE重新打包，业务Python代码仍随项目目录部署。
