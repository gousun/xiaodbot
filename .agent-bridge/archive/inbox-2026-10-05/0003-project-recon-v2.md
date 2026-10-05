# 0003-project-recon-v2.md — 项目侦察 v2

## 状态： DONE
## 改动： 无（只读轮）
## 证据： 本报告所有结论均来自本轮真实执行的命令（`git branch -a`、`git rev-parse HEAD`、`git status --porcelain`、`git log --all --oneline`、`git rev-list --all --count`、`git log main --oneline -3`、`git ls-files`、`wc -l`、`ls`、`cat`、`grep`），详见下文各节。简报 8 项逐节对应如下。
## 阻塞： 无。（执行期间 3 次含 `;` 的复合 Bash 命令被权限层整体拒绝，改用单条/`&&` 命令后全部完成，不影响结论。）
## 疑问： 见第 7 节（4 条待 Lead/用户确认）。
## 建议下一步： 先把 `pcb/` Gerber 与 `3d/` 结构件入库或备份（单副本丢失风险最高），再做固件引脚表与硬件终版对齐（详见第 8 节）。

---

## 1. 版本控制事实

**本节命令**：`git branch -a`、`git rev-parse HEAD`、`git log -1 --format='%H %ci %s'`、`git status --porcelain`、`git log -15 --format='%h %ci %s'`、`git log --all --oneline | head -60`、`git rev-list --all --count`、`git log main --oneline -3`、`git ls-files | wc -l`（均于本轮在 E:\PROJECTS\spheribot 实跑）。

- **当前分支**：`feature/hardware-schematic`（`git branch -a` 仅两个本地分支：`* feature/hardware-schematic`、`main`；无远程分支）。
- **HEAD**：`c9e0ed3bec53490d2890e7af515a5969a5859da8`，2026-10-01 23:57:19 +0800，`feat(gpio): T19 - move camera I2C to GPIO48/47, I2S clocks back to 43/44`。
- **提交总数**：47（`git rev-list --all --count` → 47；`git log --all --oneline` 从根提交 `4113d60 chore: initialize repository` 单线到 `c9e0ed3`，无分叉、无 merge）。恰与 47 个 tracked 文件同数，纯属巧合。
- **main 分支**：tip = `4113d60`（仅初始化提交），印证简报背景“main 上曾只剩 1 个提交”；全部实质工作在 `feature/hardware-schematic` 上。
- **最近 15 个提交**（`git log -15`）：T19（10-01 23:57）、T18（10-01 23:50）、T16+T17（10-01 20:56）、T15 docs/feat（09-29）、DRV8833 docs（09-28）、xiaozhi perf×3 + feat×2（09-28）、xiaozhi fix×3（09-28）、MiMo 云 ASR/LLM/TTS（09-28 12:11）、按键重启修复（09-28 11:33）。
- **工作区状态**（`git status --porcelain`）：仅 3 条 untracked 目录——`?? .agent-bridge/`、`?? 3d/`、`?? pcb/`；tracked 文件零改动、干净。
- **47 个 tracked 文件按目录归类**（`git ls-files` 逐条归类，合计 47 ✓）：

  | 目录 | 数量 | 内容 |
  |---|---|---|
  | 仓库根 | 1 | `.gitignore` |
  | `plan/` | 2 | `hardware-schematic.md`（462 行）、`pin-connections.md`（1072 行） |
  | `xiaozhitemp/device/` | 25 | 顶层 CMakeLists、`components/bsp/`（CMakeLists + es8311×3 + oled×3）、`main/`（CMakeLists + 7×.c + 7×.h + board_pins.h + board_config.h）、`sdkconfig.defaults` |
  | `xiaozhitemp/docs/compose/spec/` | 1 | `xiaozhi-local-voice.md`（语音助手规格，status: delivered） |
  | `xiaozhitemp/pc/` | 17 | README、9 个 `.py` 模块、`config.example.json`、requirements×2、`tests/`×3、`一键启动.bat` |
  | `xiaozhitemp/.gitignore` | 1 | 忽略 `pc/config.json`、`sdkconfig`、`build/`、`__pycache__` 等 |

- **tracked vs untracked**：`plan/`、`xiaozhitemp/`（device+docs+pc）全部 tracked；`3d/`、`pcb/`、`.agent-bridge/` 三个目录 100% untracked（从未被任何提交跟踪，`git log --all -- pcb/ 3d/` 口径下亦无历史）。另 `.gitignore` 忽略 `plan/refs/`（数据手册缓存）与全局 `build/`；本地实际存在未跟踪的 `xiaozhitemp/device/build/`（ESP-IDF 构建产物）。

## 2. 硬件方案（plan/ 两份文档）

**证据**：通读 `plan/hardware-schematic.md`（462 行，frontmatter `status: delivered`、`commits: 4113d60..e2de813`）；`plan/pin-connections.md`（1072 行）按 `grep -n '^#'` 提取全部标题结构并抽查。

- **板卡架构**：**单板 4 层 PCB**（T17 定稿，2026-09-29；双板方案已合并），约 70×90mm。叠层 L1 信号 / L2 完整 GND / L3 电源平面（5V 与 3V3 分区）/ L4 信号+GND。
- **电源树**：2S 锂电（6.0–8.4V，**板外充电、板上无充电电路**）→ J2 XH2.54-2P → **TPS5450DDAR** 降压 5V（5A 器件，**固件协调上限 3.0A**，两条互斥错峰工况 ≈2.7–2.79A 闭合）→ 电机（2×N20 经 DRV8833）/ 4 路舵机 / NS4150B 功放 5V 直供；5V → **AMS1117-3.3** LDO → **3V3 全板唯一逻辑轨**（峰值 ~700mA < 1A）。Type-C **仅 USB 数据**，VBUS 只接 TVS/ESD 绝不进系统。
- **主要器件**：ESP32-S3-WROOM-1-**N16R8**（16MB Flash + 8MB Octal PSRAM）；音频 ES8311（I2C 0x18）+ 2 线驻极体麦 + **NS4150B** 3W D 类功放（T15 换型；CTRL 直连 5V 常开，静音由 ES8311 DAC mute 负责，T16）；GC9A01 1.28" 圆屏（SPI，7 脚模块只接 6 线，T12）；OV5640 DVP 摄像头（18pin 连接器，RST=GPIO14，T13）；**PCA9685×2**（U_SV 0x40@50Hz 舵机 / U_MOT 0x41@20kHz 电机）→ DRV8833（0.22Ω 采样 → 0.91A/桥）；MAX17049 电量计（0x36，CELL 直连 PACK+）；倾倒开关 GPIO2；状态灯挂 PCA9685 CH5。
- **GPIO 分配规则**（S2.7 表）：可用外设脚 28 个，**实占 27 + 空脚 1（GPIO3）**；USB=19/20；Octal PSRAM 占用 35/36/37；strapping 45/46 不接；Boot=GPIO0；nFAULT=GPIO1；**共享 I2C=38/39（T18）、CAM 独立 I2C=48/47（T14→T19）、I2S 五脚重聚 40/41/42/44/43（T19）**；调试/下载走 USB-Serial-JTAG。
- **布局要点**：功率区（J2+TPS5450+MAX17049+DRV8833+舵机座）置板缘、远离音频模拟区与天线；DVP 等长 ≤5mm；PH 开关节点环路最小。
- **交付收敛**：KiCad 工程、生成器、Word 接线图、手册缓存等中间产物**已按用户要求删除**（git 历史可找回），设计真源 = 这两份 Markdown；`pin-connections.md` 是按模块分组的元器件引脚级连线表（主板区 7 节 + 驱动分区 4 节 + 网络索引），供手工画图用。
- **文档内遗留开放项**（S2.8 保留问题清单）：① 0.22Ω 采样电阻淘宝规格确认；② 舵机座 2.0/2.54mm 线序；③ SW-520D 倾倒方向；④ NS4150B 已关闭（2026-09-29）。

## 3. 固件（xiaozhitemp/device/）

**证据**：`git ls-files` 文件清单；`cat` 了 `CMakeLists.txt`（顶层+main+bsp）、`sdkconfig.defaults`、`board_pins.h`、`board_config.h`、`app_main.c`；`grep -rli "pca9685|drv8833|max17049|ov5640|gc9a01|camera" xiaozhitemp/device/` 仅命中 build 产物；ESP-IDF 版本取自本地 `device/build/project_description.json` 的 `idf_path: E:/esp32/espidf/Espressif/frameworks/esp-idf-v5.1.2`。

- **目标芯片**：esp32s3（`sdkconfig.defaults`: `CONFIG_IDF_TARGET="esp32s3"`，16MB Flash QIO 80M，Octal PSRAM 80M，FreeRTOS 1kHz）。**ESP-IDF v5.1.2**（本机构建元数据 + spec 文档 Report 一致）。
- **模块职责**（main/，共 ~1200 行 C）：`app_main`（分阶段初始化，外设失败只记日志不 abort）、`app_ui`（OLED 四行状态）、`app_audio`（ES8311 + I2S，16kHz/s16le/单声道，64ms/帧）、`app_button`（GPIO11 短按开停/长按取消）、`app_net`（WiFi STA）、`app_session`（对话状态机）、`ws_client`（自研 RFC6455 WebSocket 客户端连 PC）。`components/bsp/`：`oled`（SSD1306 I2C 驱动+字库）、`es8311`（codec 驱动，自 esp-bsp 适配）。
- **构建与烧录**：`idf.py set-target esp32s3 && idf.py build`（spec Report 记录 PASS，`xiaozhi_device.bin` 0xcfd00）；本地 `build/` 存在证明本机跑过构建。烧录命令未在 tracked 文档中明确记录（推测 `idf.py flash` 走 USB，见第 7 节）。
- **关键差距（本报告最重要发现之一）**：固件实现的是**小智语音助手在开发板/面包板接线上的 bring-up**——`board_pins.h` 的引脚（OLED I2C=10/9、ES8311 I2C=17/16、I2S=15/7/5/4/6、按键=11）与 `plan/hardware-schematic.md` S2.7 终版 GPIO 表（I2C=38/39、CAM I2C=48/47、I2S=40/41/42/44/43）**完全不一致**；且固件**零代码**涉及 PCA9685/DRV8833/MAX17049/OV5640/GC9A01（grep 证实）。`board_config.h` 还硬编码 WiFi SSID/密码与 `PC_HOST "192.168.31.199"`。

## 4. 上位机（xiaozhitemp/pc/，约 2400 行 Python）

**证据**：`head` 了 `bridge.py`、`protocol.py`、`session.py`、`mimo_api.py`、`llm_cloud.py`、`README.md`；`grep` 了 `ui.py`；`grep -c "def test_" tests/*.py`；`cat config.example.json`、`requirements*.txt`。

- **模块职责**：`bridge.py`（入口：起 WS 服务端 0.0.0.0:8765、打印局域网 IP、控制台文本注入）；`protocol.py`（协议编解码，stdlib only）；`session.py`（每设备状态机：LISTENING 收 PCM → `listen.stop` 后跑 ASR→LLM→TTS，按序转发 `stt → llm.delta* → tts.start → 二进制PCM* → tts.end → llm.done`；ASR/LLM/TTS 均为注入式可调用，方便测试）；`mimo_api.py`（小米 MiMo 云 ASR `mimo-v2.5-asr`（base64 wav）+ 流式 TTS `mimo-v2.5-tts`（SSE，pcm16 24k→重采样 16k））；`llm_cloud.py`（OpenAI 兼容 `/chat/completions` 流式，openai 包优先、urllib 兜底）；`tts_cloud.py`（mimo/openai/edge-tts 三通道）；`asr_local.py`（faster-whisper 本地识别，可选）；`audio_util.py`（重采样）；`ui.py`（tkinter 图形界面：状态/日志/文本注入/配置编辑/8765 端口防双开）。
- **进程间协议**：设备 ⇄ PC 走**局域网 WebSocket 8765 端口**（`board_config.h` 的 PC_PORT 对应）；JSON 文本帧 + 二进制 PCM 帧，proto v1，`pcm_s16le` 16kHz 单声道。设备→PC：`hello/listen.start/listen.stop`；PC→设备：`ready/stt/llm.delta/llm.done/tts.start/tts.end/error`。
- **依赖**：必装仅 `websockets>=12.0`；可选 faster-whisper / openai / numpy / edge-tts（README 注明各选项）。**测试**：`tests/` 3 个文件共 **40 个 test 函数**（test_events 5 + test_protocol 22 + test_session 13，`grep -c "def test_"` 实测；spec 文档所记 33 个为早期数字），纯 stdlib unittest + 注入 fake，零第三方依赖。运行方式：`一键启动.bat`（自动装依赖/建 config/开界面）或 `python ui.py` / `python bridge.py`。
- **云端配置**（`config.example.json`）：LLM 指向火山方舟 `https://ark.cn-beijing.volces.com/api/v3`（模型 doubao-seed-2-1-lite，thinking disabled）；ASR/TTS 指向 `api.xiaomimimo.com`。LLM/ASR/TTS 各自独立 `api_key` 字段。

## 5. 未入库资产与密钥现状

**证据**：`ls -R 3d pcb`、`ls -la pcb 3d`、`cat .gitignore xiaozhitemp/.gitignore`、`grep -o '"[a-zA-Z_]*"\s*:' xiaozhitemp/pc/config.json`（**只提取字段名，未读取任何密钥值**）。

- **`3d/`**（untracked，4 个文件，2026-10-02）：舵机结构件 `舵机1底.SLDPRT/.STL`、`舵机1臂.SLDPRT/.STL`（SolidWorks 零件 + STL，共约 380KB）。机械侧已开工，**从未被任何提交跟踪**。
- **`pcb/`**（untracked，1 个文件）：`Gerber_PCB1_2026-10-03.zip`（335KB，文件时间 2026-10-03 18:54，即**本轮侦察当天**，晚于最后一次提交 T19 整整 2 天）。这是仓库里唯一 PCB 制造物：**只有 Gerber 导出包，没有原理图/PCB 源文件**（设计文档说 KiCad 中间产物已删；从命名风格看疑为立创/EasyEDA 导出，属猜测，见第 7 节）。单副本、未入库 = 最高丢失风险。
- **`xiaozhitemp/pc/config.json`**：被 `xiaozhitemp/.gitignore` 的 `pc/config.json` 规则忽略，本地实际存在。含字段：`server{host,port}`、`llm{base_url,api_key,model,temperature,max_tokens,system_prompt,thinking}`、`tts{provider,base_url,api_key,model,voice,timeout,ui_volume}`、`asr{provider,language,base_url,api_key,model,timeout,model_size,device,compute_type,beam_size,vad_filter}`——即 **3 处 `api_key` 字段**（LLM/TTS/ASR 各一）。风险：真实云凭证仅靠 gitignore 一层保护，`git add -f`、目录整体拷贝、同步盘/备份工具都可能把它带进版本库；凭证本体已按简报要求不写入本报告。
- **已入库的弱密钥**：`xiaozhitemp/device/main/board_config.h`（tracked）**明文提交了 WiFi SSID `Xiaomi_0C30` 与密码 `12345678`**，且已随提交 14c5539 等进入 git 历史永久留存（局域网家用网口令，风险低但属实）。

## 6. 缺口与风险清单（每条附证据来源）

1. **【高】PCB 成果单副本未入库**：`pcb/Gerber_PCB1_2026-10-03.zip` 是全仓唯一 PCB 制造物，untracked 且无源文件；`3d/` 4 个结构件同况。（证据：`git status --porcelain`、`ls -la pcb 3d`、`plan/hardware-schematic.md` S3“中间产物已删除”）
2. **【高】固件与硬件终版脱节**：`device/main/board_pins.h` 引脚是面包板/开发板接线版，与 `plan/hardware-schematic.md` S2.7 终版 GPIO 表完全不一致；机器人外设（PCA9685/DRV8833/MAX17049/OV5640/GC9A01）固件零覆盖。（证据：两文件对读；`grep -rli` 无命中）
3. **【中】config.json 含 3 处真实 api_key**，仅 gitignore 单层防护；另有 WiFi 口令明文入库。（证据：第 5 节字段清单；`board_config.h`）
4. **【中】PCB 源文件没有版本化归宿**：设计文档明确交付收敛为两份 Markdown，但 Gerber 已经产出来了——原理图/布局的真源在仓库之外（哪套 EDA、哪个工程文件，仓库内无记录）。（证据：`plan/hardware-schematic.md` S2/S3 与 `pcb/` 现状矛盾点）
5. **【低】`board_config.h` 硬编码 `PC_HOST` 局域网 IP**，IP 变化需改代码重编译（README 也承认此流程）。（证据：`board_config.h`、`pc/README.md`）
6. **【低】文档元数据漂移**：`plan/hardware-schematic.md` frontmatter 仍为 `updated: 2026-09-25 / commits: 4113d60..e2de813`，而 T15–T19 提交落在 09-29～10-01。（证据：frontmatter vs `git log -15`）
7. **【低】PC 侧测试数与 spec 记录不一致**（33 → 40），属文档滞后非缺陷。（证据：`grep -c "def test_"` vs spec Report）

## 7. 未知 / 待确认（区分事实与猜测）

1. **Gerber 是否基于 T19 终版引脚表**——事实：zip 导出时间（10-03）晚于 T19 提交（10-01）2 天。猜测：由 EasyEDA/立创按最新方案导出。**UNVERIFIABLE**：未解包 zip，也没有 PCB 源文件可比对；需用户确认。
2. **PCB 源工程（原理图/布局）存于何处**——事实：仓库内不存在。猜测：EasyEDA 云端或本机其他目录。**UNVERIFIABLE**：本仓无任何线索，需用户说明。
3. **config.json 的 3 个 api_key 是否为在用生产凭证**——事实：字段存在且非 example 的 REPLACE_ME 占位形态（存在真实配置文件这一层）。值**刻意未读**。是否在用、是否需要轮换，需用户确认。
4. **烧录/调试实际走哪条链路**——事实：tracked 文档只写“下载走 USB-Serial-JTAG”（板图 S2.3 口径），bring-up 期实操（COM 口、flash 命令）无记录。**UNVERIFIABLE**：需用户或 logs 补充。
5. **3d/ 是否只是结构件全集中的一小部分**——事实：仓内仅 2 个舵机零件。猜测：底盘/外壳等在用户机器别处。**UNVERIFIABLE**。
6. （背景核对项）**spheribot 实体板是否已打样/到手**——事实：Gerber 10-03 才导出。猜测：尚未打样或刚送出；固件 bring-up 用的是开发板（spec Journey log 有“模块丝印”人工核对记录）。**UNVERIFIABLE**。

## 8. 结论

**项目阶段**：硬件设计文档已交付（T1–T19 全部勾选，两份 Markdown 为真源）；PCB 已画完并导出 Gerber（2026-10-03，但成果在版本库外单副本）；机械件开画（2 个舵机零件）；固件 = 语音助手在开发板接线上的可用 bring-up（构建 PASS、33→40 个 PC 侧单测护住协议）；**机器人口径的固件（执行器/屏/摄像头/电量）尚未开始**，且现固件引脚表与终版硬件不兼容。整体处于「硬件纸面+Gerber 完结、语音链路端到端打通、整机集成未启动」的拐点。**0001 报告的“源码缺失、不可构建不可审计”结论确认作废**：本次在真实工作区上，47 个 tracked 文件齐全，`idf.py build` 产物与 40 个单测在本地可复现路径上。

**下一步候选（按优先级）**：

1. **【P0】未入库资产抢救入库**——把 `pcb/Gerber_PCB1_2026-10-03.zip`、`3d/` 结构件以一次 `chore` 提交收进版本库（二进制小，无泄漏面），同时**向用户确认 PCB/3D 源工程的存放地**并在 `plan/` 或 README 里登记指针。理由：成本约 5 分钟，消除当前唯一“丢了就重画”的单点风险；且 Gerber 是打样依据，版本可追溯直接影响后续改版对账。
2. **【P1】固件引脚表与硬件终版对齐 + 机器人外设驱动起步**——按 S2.7 重写 `board_pins.h`（或引入 devkit/spheribot 双板型开关），先落 PCA9685（U_SV/U_MOT 双地址）+ DRV8833 + MAX17049 三块 I2C 器件驱动（共享总线 38/39），后续再上 OV5640/GC9A01。理由：这是“语音能用”到“机器人能动”的唯一桥梁；越晚切换，新增代码按旧引脚写的返工越大；三块器件纯 I2C、无并行时序风险，适合第一刀。
3. **【P2】密钥与配置卫生**——`pc/config.json` 保持 gitignore（已满足）并约定禁止 `add -f`；LLM/ASR/TTS 的 api_key 改为进程环境变量注入、config.json 仅留非敏感项；`board_config.h` 的 WiFi 凭证迁移到 Kconfig/NVS 或未跟踪头文件，`PC_HOST` 改为可被 NVS/配网页覆盖。理由：当前均为低危（家用局域网 + 本机文件），但三处云 key 一旦随仓库外发即永久泄露，趁仓库还小治理成本最低。
