# OV2640 接入与诊断记录

## 2026-10-21 低帧率预览缓冲配置

持续预览使用单个 QQVGA JPEG framebuffer，位置固定为 `CAMERA_FB_IN_PSRAM`；PSRAM 未初始化时以 `ESP_ERR_NO_MEM` 和 `psram_unavailable` 阶段诊断失败，不回退到 DRAM。ESP32-S3 支持 SDK 的 PSRAM DMA 模式，当前 `CONFIG_CAMERA_PSRAM_DMA=y`：DMA 描述符直接指向 PSRAM framebuffer，驱动不再另分配16KiB内部DMA暂存缓冲。为闭源 MultiNet `malloc()` 请求配置 `CONFIG_SPIRAM_USE_MALLOC=y`，16KiB及以下优先内部RAM、失败可回退到PSRAM；`CONFIG_SPIRAM_MALLOC_RESERVE_INTERNAL=32768`保留32KiB给必须使用内部/DMA内存的请求。外部任务栈仍关闭。帧数、16KiB JPEG上限、1fps和唤醒监听配置不变。此前一次性诊断抓图的 DRAM配置属于历史记录，不代表当前预览配置。

## 2026-10-17 摄像头再次接回复测：仍无SCCB应答

USB重新枚举后成功执行camera probe，PWDN=0/RESET=1、内部上拉后SDA48/SCL47均为1，0x08..77扫描仍无ACK，0x30 MISSING，ESP_ERR_NOT_FOUND，临时bus/device释放成功。未重烧固件、未得到图像。随后camera off→i2c→status→breathe全部实际成功，原I2C设备通信通过，音频ready、屏幕ready，呼吸灯恢复并由最终stop motion保留，串口释放。此次摄像头探测结果是已连接板上的真实失败，不是USB未连接。继续等待模块照片/完整电路，核对模块端电源、SCCB连线、PWDN/RST和自带时钟/XCLK来源，不能仅据无ACK断言缺时钟或模块损坏。私有证据 `/home/gousun/.codex/artifacts/spheribot-20261017-ov2640-retry/`，源码与配置未改。


## 2026-10-17 OV2640诊断接入与实测：控制总线无应答（最新）

用户新增OV2640并确认3.3V、自带时钟，接线D0..D7=4/5/6/7/15/16/17/18，PCLK8、HREF9、VSYNC10、PWDN11、RST21、SDA48、SCL47；模块实际时钟来源/频率尚无照片核对。使用官方esp32-camera2.1.8精确锁定，SCCB new master/I2C1独立于原I2C0，XCLK GPIO=-1、不输出时钟，驱动参数暂按20MHz假设。单DRAM帧JPEG160x120/16KiB/quality20，不启PSRAM或WiFi；开机不初始化/拍照。

GPT-6 Luna实现、Root审核。新增camera info/capture/dump/off以及camera probe、host --jpeg完整偏移/FNV/JPEG头尾校验后原子写文件；取消dump释放帧，失败capture不留旧图，清理错误保留资源状态并阻止盲目重试。probe独立临时I2C1总线，控制PWDN/RST、扫0x08..77、若0x30 ACK则保存bank/读ID/恢复核对；正常及可清理的失败路径释放设备和bus，既有屏幕/音频代码未改。构建、host AST通过；首次构建有IDF自身WiFi组件私有include依赖CMake警告，无C编译error/warning；未新增/运行单元测试。

首版416592字节SHA256 `54cf9c6666a51b9f6eae231e20d5810f85cd9209807866f5f495fcf2369ecd4d`烧录成功；实际camera info返回ESP_ERR_NOT_SUPPORTED，无PID/帧。补探测最终版420224字节SHA256 `e7f0d84d64c691d9a4d521c614f7dc10417c45618211a3cf226cfd1275cb4e11`烧录hash验证通过。实际camera probe：PWDN=0/RESET=1，启内部上拉后SDA48=1/SCL47=1，完整扫描无任何ACK、0x30 MISSING，返回ESP_ERR_NOT_FOUND且cleanup=RELEASED。PCLK/VSYNC瞬时0不构成无时钟证明；ESP引脚读回也不证明模块端接线电平。没有生成JPEG，未验收图像、host JPEG实际传输或清晰度；不得称摄像头已识别/型号不支持/确定坏了。

第一次失败后曾status/breathe复查，原音频ready、屏幕ready、呼吸灯运行。最终probe失败后host已ACK全局stop并全关PWM；最后两次恢复camera off/i2c/status/breathe在串口打开阶段均因USB Protocol error(71)失败，未执行这些命令。USB期间反复断开重新枚举ACM0/ACM1，原因未知，不将其直接归因于供电或摄像头代码，最终呼吸灯实际状态未复验。串口无本轮运行句柄占用。

后续需要用户提供模块正反面/完整电路，核对真实振荡器与XCLK来源（PCLK不等于XCLK），以及模块端供电、SDA/SCL/PWDN/RST接线。USB也需稳定后继续。私有证据 `/home/gousun/.codex/artifacts/spheribot-20261017-ov2640/` 保存两版固件/冻结源码manifest、构建/烧录日志、首轮识别与rawprobe/恢复失败日志、接线JSON。未改真实应用配置/记忆库，未操作PCB/3D/运动/定时任务或Git提交。用户此前试听确认麦克风有人声，屏幕、放音基本功能通过，不把摄像头失败混为旧功能失效。
