---
feature: xiaozhi-local-voice
status: delivered
updated: 2026-09-20
branch: (workspace override：未建 worktree/新分支，见 Report)
commits: 
---

# 小智本地语音对话（ESP32-S3 + PC 桥接）

## Report

**What was built** — 仿小智 AI 的语音对话系统两端交付。设备端 `device/`（ESP-IDF v5.1.2 / esp32s3，16MB flash + 8MB octal PSRAM）：OLED（SDA=10/SCL=9）四行状态 UI、ES8311 采音放音（I2C SDA=16/SCL=17，I2S MCLK=15/BCLK=7/WS=5/D0=4/D1=6，16 kHz s16le 单声道）、GPIO11 按键对讲（短按开/停/打断，长按取消，30s 超时）、WiFi STA（`Xiaomi_0C30_5G`）、自研 RFC6455 WebSocket 客户端连 `ws://<PC_HOST>:8765`，状态门闩保证打断后忽略 PC 残留帧。PC 端 `pc/`：WS 服务端 + 会话管线（本地 faster-whisper ASR → OpenAI 兼容 LLM → OpenAI 兼容 TTS / edge-tts 备选），控制台文本注入，33 个 stdlib 单测锁住协议与管线时序。

**Verification** — `idf.py set-target esp32s3 && idf.py build`（device/）：PASS，`xiaozhi_device.bin` 0xcfd00（终态）；`python -m unittest discover -s tests -v`（pc/）：PASS，Ran 33 tests OK（修复 critical 后复跑仍绿）。独立评审 2 个 critical（打断残留帧、长按 THINKING）已修复并通过聚焦复审。

**Journey log** —
1. `export.ps1` 因 tools 目录 cmake 元数据损坏无法配 PATH，改为手动拼 PATH（cmake/ninja/xtensa-esp32s3-elf/idf python）构建成功。
2. ES8311 无本机参考，从 esp-bsp 拉官方驱动适配；es8311_reg.h 路径 404，按驱动内用法还原寄存器地址。
3. 用户澄清模块丝印：「scl」实为 SDA、「sck」实为 SCL → SDA=16/SCL=17；若无响应交换 `board_pins.h` 两宏。
4. 评审暴露打断竞态：设备以状态门闩拒收非本轮残留帧（无请求 ID 的简化代价）；后续协议可加 generation。
5. 工作区为用户指定 cwd（xiaozhitemp），未建 git worktree；未做任何 commit（待用户确认入库方式）。

## [S1] Problem

仿小智 AI 的语音对话设备：ESP32-S3-N16R8 主控，ES8311 采音/放音，OLED 显示状态，按键触发对话。设备不上云，只经局域网 WebSocket 连 PC；PC 做本地 ASR，并调用云端 LLM/TTS 后把语音回传设备播放。

## [S2] Design

### S2.1 架构

```
麦克风 → ES8311(ADC) → I2S → ESP32-S3 ──WS(ws://<PC_IP>:8765)──→ PC 桥接
                                                    │  本地 ASR (faster-whisper)
扬声器 ← ES8311(DAC) ← I2S ← ESP32-S3 ←──WS 回传PCM──┘  云 LLM (OpenAI 兼容)
                                                    └  云 TTS (OpenAI 兼容 / edge-tts)
```

- 设备端：ESP-IDF v5.1.2，target `esp32s3`，16MB flash，8MB octal PSRAM。工作目录 `device/`。
- PC 端：Python 3.10+，工作目录 `pc/`，WS 服务端监听 `0.0.0.0:8765`，每设备一个会话。
- WiFi 固定写入：SSID `Xiaomi_0C30_5G`，密码 `12345678`（`board_config.h`）。
- PC 地址 `PC_HOST` 宏写在 `board_config.h`（默认占位，用户烧录前改成 PC 局域网 IP）。

### S2.2 引脚契约（`device/main/board_pins.h` 单点定义）

| 外设 | 信号 | GPIO | 说明 |
| --- | --- | --- | --- |
| OLED I2C | SDA | 10 | I2C_NUM_0，地址 0x3C |
| OLED I2C | SCL | 9 | |
| ES8311 I2C | SDA | 16 | 模块丝印"scl"实为 SDA |
| ES8311 I2C | SCL | 17 | 模块丝印"sck"实为 SCL；若无响应交换 16/17 |
| I2S | MCLK | 15 | 256·fs = 4.096 MHz |
| I2S | BCLK | 7 | |
| I2S | WS | 5 | |
| I2S | D0 | 4 | ESP→codec（DAC 数据，DSDIN） |
| I2S | D1 | 6 | codec→ESP（ADC 数据，DOUT） |
| 按键 | BUTTON | 11 | 内部上拉，按下接地（低有效）；若无效翻转 `BUTTON_ACTIVE_LOW` |

所有引脚与有效电平集中在 `board_pins.h` / `board_config.h`，出现反接时只改宏即可。

### S2.3 音频契约

- PCM signed 16-bit LE，单声道 16 kHz；设备 I2S 与 WS 均按此格式。
- 录音帧：1024 样本（64 ms）/帧，二进制 WS 帧上行。
- 放音：PC 逐块回传 PCM，设备收到即播（`tts.start` 后允许中途开播）。

### S2.4 WebSocket 协议（JSON 文本帧 + 二进制音频帧）

设备→PC：

| 帧 | 内容 |
| --- | --- |
| text | `{"type":"hello","proto":1,"device_id":"s3-xiaozhi","sample_rate":16000,"channels":1,"format":"pcm_s16le"}` |
| text | `{"type":"listen.start"}` |
| binary | 麦克风 PCM 帧（LISTENING 期间） |
| text | `{"type":"listen.stop","reason":"button"\|"timeout"}` |

PC→设备：

| 帧 | 内容 |
| --- | --- |
| text | `{"type":"ready"}` |
| text | `{"type":"stt","text":"..."}` |
| text | `{"type":"llm.delta","text":"..."}` |
| text | `{"type":"llm.done","text":"..."}` |
| text | `{"type":"tts.start","format":"pcm_s16le","sample_rate":16000}` |
| binary | TTS PCM 块 |
| text | `{"type":"tts.end"}` |
| text | `{"type":"error","code":"...","message":"..."}` |

连接后设备先发 `hello`，PC 回 `ready` 才进入 IDLE。断线设备指数退避重连（1→15 s）。

### S2.5 设备状态机与按键（`app_session.c`）

状态：`BOOT → WIFI_CONNECT → WS_CONNECT → IDLE ⇄ LISTENING → THINKING → SPEAKING → IDLE`；错误只在 OLED 提示并回到可重试状态。

| 当前状态 | 按键（GPIO11 短按） | 行为 |
| --- | --- | --- |
| IDLE | 短按 | → LISTENING，发 `listen.start`，开始上传麦克风帧 |
| LISTENING | 短按 | 停止上传，发 `listen.stop:button`，→ THINKING |
| SPEAKING | 短按 | 打断：清空放音，直接 → LISTENING（新一轮） |
| 任意 | 长按 ≥800 ms | 取消：停止上传/放音 → IDLE |
| LISTENING | 30 s 超时 | 自动 `listen.stop:timeout` → THINKING |

半双工：SPEAKING 期间麦克风帧丢弃不上传；LISTENING 期间若有残余放音先停。

状态门闩（评审修复）：`tts.start` 仅在 THINKING 生效、`tts.end` 仅在 SPEAKING 生效、`stt`/`llm.*`/`error` 仅在 THINKING/SPEAKING 生效——打断或取消后 PC 残留帧一律忽略。

OLED 128×64 四行文本（8×16 字体，ASCII 状态词）：行0 状态（BOOT/WIFI/WS/IDLE/LISTEN/THINK/SPEAK），行1 WiFi+WS 状态与设备 IP，行2 用户文本（ASR 或注入文本），行3 助手回复摘要（截断）。

### S2.6 驱动与组件

- `components/bsp/oled`：移植自 `E:\PROJECTS\bluefan_esp32wroom32e\firmware\components\bsp\oled`（含 `oled_font.h`），仅改 I2C 引脚为 SDA=10/SCL=9（I2C_NUM_0）。
- `components/bsp/es8311`：基于 esp-bsp 官方驱动适配（I2C 地址 0x18）：复位、时钟（从模式，MCLK 256·fs）、I2S 16-bit Philips、ADC/DAC 上电与音量。**注意 coeff 表 4.096 MHz/16 kHz 行为本工程唯一生效配置。**
- `main/ws_client.c`：自研最小 RFC6455 客户端（明文 `ws://`，客户端帧掩码，ping/pong/close），避免引入需联网下载的 managed component。
- I2S 使用 IDF 5.x `driver/i2s_std.h`，MCLK 经 GPIO 矩阵输出到 GPIO15。

### S2.7 PC 桥接（`pc/`）

| 模块 | 职责 |
| --- | --- |
| `bridge.py` | 入口：加载配置、起 WS 服务、打印本机 IP、控制台文本注入 |
| `protocol.py` | 协议常量与 JSON 帧编解码（零重依赖，单测对象） |
| `session.py` | 每设备会话：收 PCM、`listen.stop` 后跑 ASR→LLM→TTS 并回传 |
| `asr_local.py` | faster-whisper（lazy import），中文，模型大小可配 |
| `llm_cloud.py` | OpenAI 兼容 `POST /chat/completions`（base_url/api_key/model 来自配置） |
| `tts_cloud.py` | 首选 OpenAI 兼容 `POST /audio/speech`（wav）→ 单声道 16k PCM；备选 edge-tts（需 ffmpeg） |
| `audio_util.py` | 重采样与 WAV→pcm_s16le 纯 Python/numpy 实现 |
| `config.example.json` | LLM/TTS/ASR 参数模板，复制为 `config.json` 使用 |

会话时序：`listen.stop` → 聚合本次 PCM → ASR → 发 `stt` → LLM 流式发 `llm.delta` → TTS 生成→ `tts.start` + 二进制块 + `tts.end` → `llm.done`。控制台输入文本等价一次 ASR 结果，直接进 LLM。

### S2.8 错误行为

- WiFi 连不上：OLED 显示 WIFI 重试循环，不复位。
- WS 断连：OLED 显示重连，后台退避重连；SPEAKING 中断则丢弃残余 PCM 回 IDLE。
- 云端 LLM/TTS 失败：PC 发 `error`，设备 OLED 显示错误短语后回 IDLE。
- ASR 为空文本：PC 发 `stt` 空串与 `error:code=empty_asr`，设备回 IDLE。

## [S3] Out of Scope

- 唤醒词、AEC/回声消除、设备直连云服务、OTA、蓝牙配网、多语言 UI。
- 真机声学调优（音量曲线、增益）以外的硬件验证（本次交付以编译与 PC 单测为准）。
- `xiaozhitemp/led` 模板工程不动。

## Tasks

- [x] T3: 设备工程骨架 `device/`（board_pins/board_config、CMake、sdkconfig.defaults=esp32s3 16MB+octal PSRAM）— acceptance: `idf.py set-target esp32s3 && idf.py build` 通过（covers: S2.1, S2.2）
- [x] T4: 移植 OLED 驱动（SDA=10/SCL=9）并实现 `app_ui` 四行状态显示 — acceptance: 全量编译通过，`app_ui` 为唯一显示入口（covers: S2.5, S2.6; depends: T3）
- [x] T5: ES8311 驱动 + I2S 16 kHz 录放 API — acceptance: 编译通过，提供录音/放音/清空接口（`app_audio_record_read/play/play_clear`）（covers: S2.3, S2.6; depends: T3）
- [x] T6: 按键 GPIO11 + 会话状态机 — acceptance: 编译通过，状态转换与 S2.5 表一致（covers: S2.5; depends: T4, T5）
- [x] T7: WiFi STA + 最小 WebSocket 客户端 + 协议收发 — acceptance: 编译通过，`board_config.h` 含 SSID/密码/PC_HOST，协议字段与 S2.4 一致（covers: S2.1, S2.4; depends: T6）
- [x] T8: PC 桥接服务端与会话管线（protocol/session + 假 ASR/LLM/TTS）— acceptance: `python -m unittest` 中 protocol/session 测试全绿（covers: S2.4, S2.7; depends: 无）
- [x] T9: PC 真实适配器 faster-whisper / OpenAI 兼容 LLM+TTS / 文本注入 — acceptance: 适配器 lazy import，未装依赖时服务仍可起；配置示例完整（covers: S2.7; depends: T8）
- [x] T10: 端到端验证 — acceptance: 设备 `idf.py build` 成功 + `python -m unittest discover pc/tests` 全绿（covers: S2.8; depends: T7, T9）
