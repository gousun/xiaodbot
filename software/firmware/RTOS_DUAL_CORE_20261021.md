# 小D ESP32-S3 双核任务分工

日期：2026-10-22。范围是 `software/firmware/main/` 的 FreeRTOS 任务放置、低帧率 JPEG 预览调度及当前构建采用的相机/内存配置；目标板为 ESP32-S3 双核。任务布局保持已有任务优先级、栈大小、I2S缓冲及语音流缓冲不变，只设置应用任务 affinity，并将 HTTPD 与 WebSocket 客户端放到 CPU0。普通 malloc 的 PSRAM 策略属于本轮新增配置，详见下文。

## 2026-10-22 最新运行检查点

当前诊断固件 `cacf0634fd96a7d680d2945326df4d9746fa111884d94312efff5a8e4d3e79a0`（1,368,176 B）已通过 OTA：HTTP 200、约16.8秒、运行于 `ota_1`、`pending_verify=false`，boot ID `c844766e223d60dd`，板端 SHA 与镜像匹配。该版增加跨 WebSocket 重连保留的网络计数、整数错误码和两处 text send 失败/短写计数；PC 已读到11项 transport 数组并解析为白名单字典。最终150秒网络监视有150样本/149.5秒，全部 connected=true、same boot；Wi-Fi/WS error、disconnect、send failure、short-write 均为0，最大文本发送耗时21168 µs。

此前功能固件 `d0ad15d3e5810839d51701dc17dc77a9c7e9d7e68c70828122489341f47e7626`（1,367,424 B）OTA后取得两组预览单项证据：一组174次有效160×120 Pillow帧，含150连续帧和4轮各6帧；另一组单次连续306.6秒、305次有效JPEG请求、243个不同seq/image，最大frame age 2401 ms。停止分别约1.1–1.2 ms及1.3 ms，stopped状态均以409拒绝旧帧。第一组第6次start附近曾出现约3秒WebSocket断线并在同boot重连；第二组期间 boot `ea98dabf1836cd01`、generation 3稳定。新诊断固件上的60帧+10 cycles脚本遇到真实语音任务后按预期 gate 暂停而中断，因此没有完成。该先前非 OTA 断线原因尚未确认，不声称已修复。

新固件一次真实唤醒/播放期间有33个有效JPEG后，预览因 voice gate 暂停；播放后经历两次 no_speech 续收，camera 同 boot 自动恢复 running。后续 voice watch 完成240样本/120.7秒、全connected且generation 2；camera running 194、paused 41、starting 5，结束时 running。已记录4个完整播放turn，sent=played分别为87,040、87,040、291,840、92,160 bytes，均underrun 0；包含同一job两轮续聊，最后 action turn `ad65d…` 完成。一次播放记录有2次/234 ms stream start重试，无 error、handoff无pending；最终 UI QA为160×120、visible、预览中、JS errors为空。用户实际听感及点头/续聊体验仍待反馈。PC event 中 `device_watchdog` 对应 OTA 计划重启窗口，不是新固件运行期非计划断线。USB未枚举，待用户接回。

当前 PC PID 25785、API端口8080，Laya PID 19560、端口7861且CUDA health ready。冷加载遇镜像站卡住后，当前进程使用本地HF cache并设 `HF_HUB_OFFLINE=1`、`TRANSFORMERS_OFFLINE=1` 后成功；真实config未改。529项跨模块回归（57.532秒）、相机定向18项和 `device_camera.js` Node语法检查均通过。六张记忆表在部署/真实语音前的只读对比计数为47/256/1/20/1/13；目前合法新增4轮真实语音对话后最新读取为47/264/1/20/1/17，不回滚，也不将部署前计数说成当前库仍完全一致。

以下任务表、配置和源码说明对应上述构建；文中较早的 OTA 镜像信息是历史记录，当前运行镜像以本检查点为准。

## 任务布局

| 任务 | Core | Priority | Stack | 创建方式/职责 |
|---|---:|---:|---:|---|
| IDF `main` / `app_main` console | 0 | IDF默认 1 | 项目配置 | `sdkconfig.defaults` 明确 `CONFIG_ESP_MAIN_TASK_AFFINITY_CPU0=y`；阻塞等待USB console输入，EOF时短暂延时 |
| `network_service` | 0 | 5 | 16384 | Wi-Fi连接状态、websocket事件、网络控制和发送队列 |
| `httpd` | 0 | 5 | 8192 | IDF HTTP server；保持已有socket/超时配置 |
| WebSocket client | 0 | 5 | 8192 | `task_core_id_set=true` 后应用设置生效；此前代码语义为组件默认 no-affinity |
| `voice_rx_worker` | 0 | 4 | 6144 | 有PSRAM stream pool时创建；网络socket接收及stream slot生产者 |
| `diag_worker` | 0 | 5 | 12288 | 单深队列串行执行设备诊断；camera预览不应持续占用它 |
| `display_status` | 0 | 2 | 4096 | best-effort状态渲染，已有单深快照队列和锁忙时跳过行为 |
| `led_breathe` | 0 | 4 | 4096 | 按需创建；PCA9685 LED渐变周期任务 |
| `ota_rollback` | 0 | 4 | 3072 | OTA确认超时期间按需创建 |
| `device_control` | 1 | 6 | 6144 | 控制循环、动作/watchdog、停止和PWM状态；保留最高应用任务优先级 |
| `wake_audio_owner` | 1 | 4 | 8192 | 唤醒检测和音频采集owner；继续沿用held audio及capture takeover流程 |
| `voice_worker` | 1 | 4 | 8192 | 音频capture/play/stream playback串行owner；不改I2S及48 KB预缓冲/slot配置 |
| `audio_loop_tx` | 1 | 2 | 3072 | 仅一次性audio loop诊断时创建 |
| Camera preview worker | 0 | 2 | 6144 | 独立低优先级任务；最新帧单槽覆盖、旧帧丢弃，发送时不持有camera/PWM/audio锁 |
| esp32-camera `cam_task` | 0 | `configMAX_PRIORITIES-2` | 4096 | `CONFIG_CAMERA_CORE0=y` 写入项目默认配置；等待采集事件并由组件管理帧缓冲 |

项目任务使用 [task_layout.h](main/task_layout.h) 中集中定义的两个核号。ESP HTTP server 的默认优先级为5且默认无亲和性；应用将 `core_id` 设为0。当前组件版 WebSocket client 在 `task_core_id_set=false` 时读取其 `tskNO_AFFINITY` 默认值，因此显式设置 flag 与 core ID，避免零初始化结构体的歧义。

## 放置理由与边界

CPU0承载网络、console诊断、屏幕刷新和camera；CPU1承载动作控制、唤醒检测与音频工作。`device_control` priority 6 高于同核语音/wake priority 4，让停止和控制循环先得到调度。应用层 camera preview priority 2，不会抢占wake/voice；相机组件自己的 `cam_task` priority 是 `configMAX_PRIORITIES-2`，因此低优先级应用worker不能降低驱动采集任务优先级。相机采集会占用CPU0与DMA/ISR时间，需实际测量网络吞吐和音频稳定性；其CPU亲和性确保不会在CPU1直接抢占音频或control。

`diag_worker` 现有priority 5和单项队列保留供一次性诊断。持续预览使用专属worker，不能在HTTP handler中等待周期性取帧，也不能以camera lease覆盖语音动作或持有音频/控制锁。语音播放、唤醒held、自动收音期间应暂停摄像头取帧；恢复后清掉过期帧。建议首版预览限制在1–2 FPS，后续按实机发送延迟与丢帧情况调整。

当前保存的 `sdkconfig` 中 `FREERTOS_NUMBER_OF_CORES=2`、main task affinity CPU0、camera core0、Wi-Fi driver task core0；LwIP `tcpip_thread` 是 no-affinity。应用不改Wi-Fi driver及LwIP线程配置。HTTP/websocket的 affinity 在应用配置中单独明确，以便和两条语音任务分工一致。

## 已知验证与待验收

`network_service` 中两处 `send_text` 调用使用 `WS_TX_TIMEOUT_MS=500`。本地 WebSocket transport 将 socket poll 返回0（等待超时）作为写失败，client随后会断开连接；500 ms为短暂发送拥塞留出更多等待时间。该设置只调整 network worker 的发送等待，不应用于 device control 或 control watchdog 路径，也不更改独立的WebSocket接收任务、控制帧租约/看门狗、停止逻辑或 ACK 处理。

摄像头组件源码确认ESP32-S3使用LCD_CAM + GDMA；GDMA RX EOF和LCD_CAM VSYNC通过IRAM-capable ISR处理，camera采集task pin到CPU0。SCCB有效频率为100 kHz，配置与驱动宏通过 `_Static_assert` 检查一致性。`__wrap_SCCB_Write` 的真实写重试限制在 camera 初始化、当前 camera owner 和摄像头地址 `0x30`；最多5次真实写尝试，失败后调用 `i2c_master_bus_reset`，各次重试前延迟1、2、3、4 tick（100 Hz tick）。不扩展到其他 I2C owner、设备地址或读操作；最终失败会继续向上报告。

此前 camera 启动约8秒后出现的 unexpected stopped 已由 USB 证据定位：MultiNet 闭源 zipformer 的普通 malloc 曾有 2068 B 分配失败，随后 Core1 发生 LoadProhibited 并重启。仅启用 camera PSRAM DMA 后，仍观察到 4116 B 普通 malloc 失败，因此当前构建采用 `CONFIG_CAMERA_PSRAM_DMA=y`、`CONFIG_SPIRAM_USE_MALLOC=y`、`CONFIG_SPIRAM_MALLOC_ALWAYSINTERNAL=16384` 和 `CONFIG_SPIRAM_MALLOC_RESERVE_INTERNAL=32768`；`camera_test.c` 初始化参数的 `.fb_location = CAMERA_FB_IN_PSRAM` 指定 framebuffer 使用 PSRAM，这是 camera 驱动枚举值，不是 sdkconfig 项。上述配置允许普通分配使用 PSRAM，同时保留小分配内部优先策略及内部预留。新策略是否解决 MultiNet 分配失败仍待最终实机采样验证。

2026-10-22 首个功能固件构建通过，`spheribot_bringup.bin` 为 1,367,424 B，SHA256 `d0ad15d3e5810839d51701dc17dc77a9c7e9d7e68c70828122489341f47e7626`。该版已 OTA，HTTP 200、约15.8秒，运行分区 `ota_0`、`pending_verify=false`，设备 SHA 匹配。后续174帧多轮启停及306.6秒单次预览证据和曾出现的WebSocket断线见本文件顶部最新检查点；当前运行镜像已更新为网络诊断固件，阶段性传图/遥测与语音 gate 样本通过，10 cycles未完成。

较早回归记录：2026-10-22 PC 侧 525 项跨模块回归用时57.399秒并全部通过；相机隔离测试18项用时44.157秒并通过；`device_camera.js` Node 语法检查通过。当前版本回归为529项/57.532秒，详见顶部最新检查点。

阶段结论：已部署版传图与遥测共存实测通过阶段样本（150监视样本/149.5秒全连接、transport错误计数为0；voice watch期间camera多次暂停/恢复，最后running）。用户对实际声音、点头动作和续聊体验仍待反馈；10 cycles未完成。此前一次非 OTA WebSocket断线根因尚未确认。OTA计划重启窗口中的 `device_watchdog` 不计作新固件非计划断线。
