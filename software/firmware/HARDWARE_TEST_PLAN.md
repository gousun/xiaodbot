# 录放音和 PWM 联调计划（2026-10-15）

已确认引脚：I2C SDA38/SCL39；ES8311 MCLK2/BCLK43/LRCK42/DOUT(ESP->codec)41/DIN(codec->ESP)44。NS4150B 已硬件使能，不分配 PA GPIO；按钮IO1与屏幕暂不用。

音频采用 ESP-IDF6.1 与 Espressif esp_codec_dev 1.5.4，ES8311 I2C 7-bit0x18；双声道I2S 16kHz、16bit、MCLK256fs；低音量1秒提示音，录3秒、统计双声道DC/RMS/峰值/削波/零值，回放录音；允许转储原始PCM到电脑生成WAV。只把驱动成功当作传输完成，实际录音波形和听感另作验收。

PWM：舵机片0x40频率约50Hz；LED6分级亮度测试，舵机按通道0–5分别以1500us附近的小幅脉宽测试；电机片0x41频率约1kHz，DRV8833的0/0为coast，单桥一端PWM另一端0；先停、间隔后换向，低占空比短时测试，结束全部关闭。没有物理输出测量时不能把寄存器回读称为波形验收。

所有负载测试由串口命令触发，不在上电自动运行。独立串口读任务接收stop，工作任务执行单个有界测试，最多一个活动任务、不排队叠加运动；取消后不得重新驱动。运动前确认机器人架空且舵机有活动空间。遇I2C失败中止，尝试全关并报告结果。

## 协作文件与接口

- audio_test.c/.h 与 main/idf_component.yml：音频代理独占。
- pwm_test.c/.h：PWM代理独占。
- main.c、main/CMakeLists.txt、hardware_config.h、根CMakeLists.txt：集成代理独占。
- 文档/电脑端验收与构建/烧录由Root审核处理，旧I2C固件已备份到私有artifact。

公共配置hardware_config.h提供 AUDIO_MCLK_GPIO=2/AUDIO_BCLK_GPIO=43/AUDIO_WS_GPIO=42/AUDIO_DOUT_GPIO=41/AUDIO_DIN_GPIO=44/AUDIO_SAMPLE_RATE=16000/AUDIO_RECORD_SECONDS=3/PWM_SERVO_ADDR=0x40/PWM_MOTOR_ADDR=0x41/PWM_LED_CHANNEL=6，并声明 bool diagnostics_cancelled(void)。所有模块接受同一个现有I2C master bus，不自行new_bus。

音频接口 esp_err_t audio_test_init(i2c_master_bus_handle_t); audio_test_tone(void); audio_test_record(void); audio_test_play(void); audio_test_dump(void); void audio_test_status(void)。dump文本协议 AUDIO_BEGIN rate=16000 channels=2 bits=16 bytes=N fnv1a=8hex，AUDIO_DATA offset=数字 HEX（每行最多128字节PCM），AUDIO_END bytes=N fnv1a=8hex；偏移连续、FNV-1a从2166136261起逐字节xor*16777619 mod2^32；取消/失败不发成功END。

PWM接口 esp_err_t pwm_test_init(i2c_master_bus_handle_t); pwm_test_led(void); pwm_test_servo(unsigned channel); pwm_test_motor(unsigned motor); pwm_test_stop(void); pwm_test_status(void)。motor取1或2，每次正反各短转，servo只取0–5。任何动作等待期间每约20ms检查diagnostics_cancelled；stop与工作任务不并发直接操作pwm，串口读任务只置取消标志，工作任务见标志关输出；idle状态收到stop则以工作任务执行all-off。总线单次事务最多50ms，尽量不以无限mutex等待抵消取消界限。

串口命令：help/i2c/status/tone/record/play/dump/led/servo 0..5/motor 1..2/stop；前台命令读取始终可取消，busy时拒绝新测试，stop后不自动接着跑排队任务。
