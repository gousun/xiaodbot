# I2C 实物诊断结果（2026-10-15）

用户确认“烧录并实测”后，已编译、烧录并读取 USB 串口。当前 ESP32 上运行的是本目录的只读 I2C 诊断固件。

## 环境与芯片

- ESP-IDF 6.1.0；CMake 3.31.10；Ninja 1.13.2。
- 实际芯片：ESP32-S3，revision v0.2；Flash JEDEC 检测容量 16MB。
- esptool 报告 Embedded PSRAM 8MB (AP_3v3)，本程序未启用 PSRAM，也没有进行 PSRAM 读写验证。
- 当前串口 `/dev/ttyACM0`，原生 USB Serial/JTAG。
- 固件 `build/spheribot_i2c_probe.bin`，194240 字节；烧录数据 hash 校验通过。
- 总线：SDA GPIO38，SCL GPIO39，100kHz，内部上拉关闭，使用外部上拉。

## 连续 5 轮实际结果

| 目标 | 7-bit 地址 | 每轮读取结果 |
| --- | --- | --- |
| 舵机控制片预期地址 | 0x40 | ACK；MODE1=0x11、MODE2=0x04、PRESCALE=0x1E |
| 电机控制片预期地址 | 0x41 | ACK；MODE1=0x11、MODE2=0x04、PRESCALE=0x1E |
| ES8311 | 0x18 | ACK；原始 ID=0x8311，VERSION=0x01 |
| ES8311 另一个候选地址 | 0x19 | NACK；当前芯片在0x18，此项不算故障 |
| PCA9685 默认 ALLCALL | 0x70 | ACK；共享组地址，不算第三片设备 |

5 轮均输出 `SUMMARY I2C_COMMUNICATION_OK`，没有 `BUS_LOW`、`SCAN_ABORT` 或寄存器读取错误。PCA9685 没有唯一芯片 ID，这里通过用户给定地址及可读寄存器验证控制链路，不以地址单独证明器件身份或排除同地址冲突。

原始串口输出摘录：

```text
FOUND address=0x18
FOUND address=0x40
FOUND address=0x41
FOUND address=0x70
PCA_EXPECTED address=0x40 register_read=OK MODE1=0x11 MODE2=0x04 PRESCALE=0x1E
PCA_EXPECTED address=0x41 register_read=OK MODE1=0x11 MODE2=0x04 PRESCALE=0x1E
ES8311_CANDIDATE address=0x18 identity_read=OK rawID=0x8311 version=0x01
SUMMARY I2C_COMMUNICATION_OK servo=REG_READ_OK motor=REG_READ_OK ES8311_candidate=IDENTITY_READ_OK; bus communication only
```

## 验证范围

此次证明的是现有接线下的 I2C 应答与寄存器读取。没有初始化 I2S、验证录音/播放、输出舵机/电机 PWM、测试照明 LED 或按钮；也未对负载供电、运动方向、机械限位或 PSRAM 做验收。程序没有写 PCA9685 配置值、改变 PWM 频率或复位 I2C 外设；读取时会发送寄存器地址指针。

诊断固件每轮结束后等待5秒继续运行，电脑端串口读取程序已经退出并释放端口。无须保持电脑监视程序开启，重新打开串口即可继续查看。

完整构建、芯片识别、烧录及串口证据位于：`/home/gousun/.codex/artifacts/spheribot-20261015-i2c-probe/`。主要日志：`build.log`、`flash-id.log`、`flash.log`、`serial-first.log`。
