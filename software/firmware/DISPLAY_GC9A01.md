# GC9A01 圆屏接入记录（2026-10-15）

## 2026-10-16 开机显示与 ES8311 补焊后复测（最新）

已把 GC9A01 加入开机流程：单 worker 调用 display_test_boot()，使用已验证的 compat/BGR/X 镜像配置，只绘制默认静态图案，不运行彩色测试。显示失败仍开放控制台；未取消的开机显示不会停止呼吸灯。修复实际发现的启动握手竞态：开机任务完成、释放 busy 后才发 COMMANDS，就绪前所有 help 路径只发 BOOT_BUSY。初版主机过早发 sound 被 busy 拒绝并取消开机显示的失败日志已保留。

最终固件327824字节，SHA256 `850e21e2d262cee74bb36fd67843189248affe65b43a2374aeaffef835498708`，已编译、烧录并实际重启复测。用户确认“声音和屏幕都正常”：覆盖自动显示及本轮播放；不要据此声称麦克风人声录音通过。sound/record/dump/play/status 完整执行，sound结束恢复音量50。普通录音192000字节仍接近零（左声道仅-1/0，右声道全0），未取得有效人声。

补焊后 codecprobe 首次取得正确双声道数字回录：每声道48000帧、峰值±4096、RMS1672.144，首秒1kHz幅度约4045.98；0x44从0x58设0x68再恢复0x58，读回均匹配。这支持 ES8311 数字反馈和外部 I2S 返回通路已工作，不代表外接模拟麦克风通过，也不能仅凭前后差异确定具体虚焊引脚。用户报告功放CTRL/VCC和codec AVDD均3.3V。

第一轮录放音末尾出现一次呼吸灯 I2C 超时并自行停止，原因未定；后续重启及 I2C 扫描三片设备通过，codecprobe全程无该超时，最终呼吸灯保持运行、串口已释放。未驱动电机/舵机。私有构建、烧录、原始串口、WAV分析和冻结源码：`/home/gousun/.codex/artifacts/spheribot-20261016-boot-screen/`。实际配置哈希未变；未打开真实记忆库，未操作PCB/3D、定时任务或Git提交。当前后续重点：单独复测模拟麦克风有效人声，以及观察I2C超时是否复现。


## 用户确认的硬件

1.28英寸、240×240圆形TFT模块，控制器GC9A01。用户确认模块只需要下列三根控制信号，不额外接ESP控制的CS、复位或背光脚。

| 信号 | ESP32-S3 |
| --- | --- |
| SCK | GPIO12 |
| MOSI | GPIO13 |
| DC | GPIO14 |
| 电源 | 用户表述为3V；未将其改写成实测电压 |
| CS / RST / BL | 不分配ESP GPIO，不推定模块内部接法 |

配置为SPI2、mode 0、RGB565；初次实测20 MHz，黑屏后将当前诊断配置降为4 MHz。屏幕没有MISO输入到ESP，因此不能读取屏幕ID，也不能由SPI发送返回成功判断屏幕已识别。图案、颜色、方向与边界需要直接看屏确认。

## 实现方式

采用官方 [espressif/esp_lcd_gc9a01 2.0.4](https://components.espressif.com/components/espressif/esp_lcd_gc9a01/versions/2.0.4/readme)，使用模块的软件复位与显示命令。显示操作接入现有串口诊断worker；首次执行显示命令时才初始化SPI和屏幕，通用状态查询不自动刷屏。

按8行、3840字节的小块DMA缓冲发送，等待完成回调后才复用缓冲区，避免与已有192000字节录音占用争抢整帧内存。RGB565像素按高字节在前发送。颜色顺序/反相为可配置项，需要实屏确定。

测试命令预期为：

- `screen` / `screen test`：红、绿、蓝、白、黑和彩条，最后保留圆形定位与方向文字。
- `screen info`：显示模块信息页。
- `screen clear`：发送黑色像素，不等同于关闭背光电源。
- `screen white`：发送全白像素并保留，便于低速SPI诊断。
- `screen status`：仅打印显示模块状态。
- `stop`：取消正在进行的显示测试；已发送到屏幕的图案可以保留。

## 验收状态

20 MHz版本已在本机IDF 6.1编译、烧录并完成串口显示命令，SPI/API传输返回成功；用户实际反馈为黑屏、背光亮，没有图像，因此屏幕尚未通过。首次烧录重试前USB曾暂时消失；成功烧录后曾停留在ROM下载模式，通过esptool watchdog-reset恢复正常启动，再执行了实际显示诊断。

4 MHz配置与保持全白命令已构建烧录并实际执行，保留RGB顺序、不反相；SPI/API成功，用户反馈仍黑屏、背光亮。用户确认同版LED持续呼吸正常。新可选兼容初始化诊断已构建烧录并实际执行：按Adafruit初始化顺序发送后，红绿蓝白各约800ms，最后全白；API成功、status为profile=compat/invert=1，用户随后确认“屏幕有白色了”。用户给出的ESP侧原理图与GPIO12/13/14配置一致，尚未给出屏幕器件端全部连线；不推定模块内部CS、RST或背光连接。

实测材料与前版固件备份：`/home/gousun/.codex/artifacts/spheribot-20261015-gc9a01/`。

此前录音、PWM与六舵机的结果仍以 [AUDIO_PWM_VALIDATION.md](AUDIO_PWM_VALIDATION.md) 为准，不因加入屏幕而视为通过。

## 默认序列修复及最新实测

兼容初始化已设为默认（DISPLAY_USE_COMPAT_INIT=1），仍按原有GPIO与4 MHz配置；先完成managed panel资源初始化，再执行经实屏验证的兼容reset/寄存器表。仅第一次显示命令初始化，状态查询不自动刷屏。显式screen compat可强制重跑。软件复位传输不确定或部分初始化取消/失败均标unavailable，不保留错误的ready。

默认版325856字节固件已构建烧录校验，实际执行普通screen命令，无需先发screen compat，最终发送圆圈、箭头与文字；SPI/API成功，profile=compat/invert=1，实际图案、方向与颜色仍待用户确认。保持LED呼吸，舵机与电机关闭，串口已释放。最新检查点见私有default-display-final-checkpoint.json。白色画面已由用户确认，不等同于全部颜色和文字验收。

## 色序与镜像最终校准

用户在325856字节版观察到文字左右反、圆圈黄色；本轮将色序改BGR、X镜像打开/Y关闭，两条初始化路径在绘图前统一调用panel mirror API并同步driver缓存。compat表的MADCTL基值也使用配置的BGR位，不再硬编码RGB。实际327328字节版已构建烧录并运行screen，status为BGR/profile compat/invert1/mirror_x1/mirror_y0。用户随后明确确认“屏幕正常了”，本项显示方向及颜色已有目视确认。呼吸灯持续运行。
