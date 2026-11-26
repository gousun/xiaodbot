# 小D机器人固件

本目录是机器人本体的 ESP-IDF 工程，目标芯片为 ESP32-S3，CMake 项目名为 `spheribot_bringup`。固件负责采集、通信和执行；模型对话、记忆和任务调度由 [PC 服务](../pc/README.md) 完成。

[IoT 发送端](../../iot/README.md) 是独立工程，不使用机器人本体的固件镜像。

## 主要功能

- 语音与按键唤醒、音频采集和分块播放。
- 相机采集和图像传输，播放语音期间暂停传图。
- Wi-Fi 联网、PC 会话、蓝牙配网与 BLE IoT 接入。
- 舵机关节、履带和屏幕表情控制。
- 设备状态回执、会话校验、超时保护与固件升级。
- 云端直连模式：只连 Wi-Fi 与云端，自己完成唤醒、端点检测、ASR、LLM、动作与 TTS。

部分名称含 `test` 的 C 文件属于正式模块，参与 `main/CMakeLists.txt` 中的编译。

## 硬件与环境

当前硬件采用 ESP32-S3，使用 PSRAM 支持相机与音频缓冲。固件包含 ES8311 音频、OV2640 摄像头、PCA9685 PWM 和 GC9A01 显示相关模块。

构建环境使用 ESP-IDF 6.1。组件版本由 [组件清单](main/idf_component.yml) 和 `dependencies.lock` 固定，包括 ESP-SR、音频 Codec、相机和 WebSocket 组件。

适配其他硬件前，应检查 [hardware_config.h](main/hardware_config.h)、相关 Kconfig 与实际接线。

## 构建

在已加载 ESP-IDF 环境的 PowerShell 中，从项目根目录运行：

```powershell
cd software/firmware
idf.py -B ../../build/firmware -DIDF_TARGET=esp32s3 build
```

主要输出位于 `build/firmware/`，应用镜像名为 `spheribot_bringup.bin`。

[sdkconfig.defaults](sdkconfig.defaults) 提供默认配置；已有 `sdkconfig` 时应检查实际生效的值。工程会检查相机与音频并发需要的 PSRAM 和内部 DMA 内存参数，不满足要求时停止构建。

复制或移动工程后，应使用新的构建目录，避免沿用包含其他源路径的 CMake 缓存。已有设备的部署配置应保留，不要直接用默认配置覆盖。

## USB 烧录与日志

确认串口对应机器人本体，将 `COMxx` 替换为实际端口：

```powershell
idf.py -B ../../build/firmware -p COMxx flash
idf.py -B ../../build/firmware -p COMxx monitor
```

首次安装或修改分区表时使用完整 USB 烧录。[partitions.csv](partitions.csv) 定义工程分区布局。

## 联网与无线升级

机器人与 PC 通过局域网通信。需要配网时，可通过 PC 控制台的蓝牙入口设置 Wi-Fi 和连接参数。

设备支持 OTA 时，可在控制台上传应用镜像进行无线升级。升级后应检查设备重新连接及启动确认状态。应用 OTA 只更新应用分区，不能代替分区表迁移。

## 模块索引

| 路径 | 职责 |
| --- | --- |
| `main/main.c` | 初始化与任务启动 |
| `main/hardware_config.h` | 引脚与硬件配置 |
| `main/voice_service.c`、`main/audio_test.c` | 收放音与音频缓冲 |
| `main/wake_service.c` | 唤醒与采集协调 |
| `main/network_service.c`、`main/net_config.c` | 网络通信与配置 |
| `main/ble_provision.c`、`main/ble_iot.c` | 蓝牙配网与 IoT |
| `main/camera_preview.c`、`main/rtc_camera_service.c` | 图像采集与会话 |
| `main/device_control.c`、`main/pwm_test.c` | 动作与 PWM 执行 |
| `main/eye_face.c` | 屏幕表情 |
| `main/ota_service.c` | 固件升级 |
| `main/cloud_*.c` | 云端直连模式：HTTP/编解码、SNTP、ASR、LLM、TTS、视觉、人设、动作与回合状态机 |
| `tools/` | 主机诊断与边界检查 |

`managed_components/` 是 ESP-IDF 管理的组件目录，构建输出和下载依赖不属于业务源码。

## 云端直连模式与串口自检

`mode standalone` 切换后设备自行完成一整轮对话，`mode pc` 切回。云端凭据存 `devcfg`，与 Wi-Fi 配网 `netcfg` 分离；切换时比较 FNV-1a 指纹，由控制台决定是否随命令下发，并单独推送人设。

串口可用 `tools/device_console.py --port COMxx --send "<命令>"` 下发（该工具在 USB CDC 掉线时会自动重开端口）：

| 命令 | 用途 |
| --- | --- |
| `cloud` | 凭据与模式摘要，密钥只报 set/unset |
| `cloud time` | SNTP 状态与当前时间 |
| `cloud session` / `cloud net` | 回合统计、VAD 电平与各云模块请求数 |
| `cloud shot` | 只抓一张 JPEG，不上传 |
| `cloud asr <ms>` / `cloud tts <text>` / `cloud llm <text>` | 分段验证 |
| `cloud say <text>` | 跳过录音，跑完整一轮（含拍照、动作、朗读） |
| `cloud turn` | 真录音、真过端点检测，但不需要唤醒词 |
| `cloud prompt` / `cloud action` / `mem` | 提示词、动作统计、内存水位 |

`cloud turn` 用于把「唤醒词识别」和「唤醒之后的编排」分开验证，出问题时一条命令就能定位是哪一段。端点检测用整流平均幅度，阈值跟随环境噪声底自适应（`噪声 × 3`，钳在 90~400），不再是写死的固定值；`cloud session` 的 `vad peak/threshold/noise` 一行可直接判断阈值是否合适。

## 验证与资料

完成构建后，建议按联网、唤醒、收音、播放、图像、动作和升级分别验证。编译成功与软件检查通过并不代表硬件已验收。

2026-11-10 已完成云端直连模式真机全流程验收：真人喊「小迪小迪」后跑通
`ASR → LLM(action=head_up) → ACTION_START → TTS_OK pcm_bytes=173066 → TURN_DONE ok=1`，
并确认实际有声音、有动作。随后连跑 19 轮不同输入，19/19 全成功：LLM 耗时中位
2010ms、首字延迟中位 1078ms、19/19 带动作，内部 RAM 稳定在 30099 不泄漏。

尚未覆盖：真人长时间连续多轮唤醒、不同房间噪声下的唤醒率与误唤醒率。

历史联调文档保留对应阶段的现象与处理方式，阅读时请结合日期和后续修改记录。

[项目总览](../../README.md)
