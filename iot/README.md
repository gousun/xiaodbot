# 小D蓝牙 IoT 发送端（ESP-IDF）

本目录提供外部物联网设备接入小D机器人的发送端库和 ESP32-S3 示例。机器人作为蓝牙外设广播发现 UUID `f819ad10-6a78-4cad-91cd-62b817a1b101`。发送端在需要注册或发送事件时连接，收到应用层确认后断开。

PC 端使用每台设备独立的密钥校验 HMAC，将事件持久化后再确认接收。本项目基于 ESP-IDF NimBLE 实现自定义协议，不兼容 BTHome 协议。

## 运行示例

1. 准备 ESP-IDF 6.x 环境，目标芯片为 ESP32-S3。示例位于 `examples/esp32s3_sender`，组件清单固定使用 Espressif cJSON 1.7.19，SDK 使用环境中已安装的 PSA 加密 API。
2. 从项目根目录运行以下命令，在仓库外为设备生成独立身份：

   ```powershell
   python iot/tools/create_identity.py --device-id kitchen-sensor --out C:/Users/you/.spheribot/iot/kitchen-sensor
   ```

   路径中的 `you` 替换为自己的用户名。设备完成配对后，如需更换密钥，应先在控制台移除原设备。
3. 进入 `iot/examples/esp32s3_sender` 目录编译：

   ```powershell
   idf.py -DIDF_TARGET=esp32s3 -DROBOT_IOT_PRIVATE_INCLUDE=C:/Users/you/.spheribot/iot/kitchen-sensor build
   idf.py -p COMxx flash
   ```

   将 `COMxx` 替换为发送端开发板的实际串口。机器人本体使用另一个工程 `software/firmware/`，不要混用镜像。
4. 示例会定期发送 `hello`，直到设备完成注册。在 PC 控制台的物联网设备入口选择待注册设备，填写名称、位置、类别及 64 位十六进制私有密钥。状态接口不会返回该密钥。
5. 短按一次 GPIO0/BOOT 按键，或使用下面的 USB 串口命令发送消息。只有需要进入下载模式时，才在复位过程中按住 BOOT。

```
IOT hello
IOT send float temperature 28.5
IOT send bool door_open true
IOT send int count 3
IOT send text note "device ready"
IOT send enum mode "finished"
IOT send event job_finished "finished"
IOT repeat
IOT retry
```

`IOT repeat` 会使用上一条消息的 ID 重新发送，用于验证去重。`IOT wrong_key` 是示例中的反向测试：临时修改内存中的密钥发送 `hello`，随后恢复，不应触发通知。串口输出不会显示真实密钥。

## 接入自己的应用

将 `sdk/components/robot_iot` 加入工程的组件搜索路径，先初始化 NVS，再从单个应用任务调用 SDK，不要直接在 BLE 回调中调用。

配置字符串和 32 字节密钥在 SDK 使用期间应始终有效。需要启用 NimBLE 的 central、observer 和安全连接支持，可参考示例中的 `sdkconfig.defaults`。

```c
robot_iot_config_t cfg = {
  .device_id = "kitchen-sensor",
  .model = "Temperature sensor",
  .fields_json = "{\"temperature\":\"float\",\"door_open\":\"bool\"}",
  .key = per_device_key_32_bytes,
};
ESP_ERROR_CHECK(robot_iot_init(&cfg));
robot_iot_hello();
robot_iot_send_float("temperature",28.5);
robot_iot_send_bool("door_open",1);
robot_iot_send_event("job_finished","finished"); // 先在设备清单中声明此字段
```

设备首次注册时确定字段清单，后续消息必须使用清单中声明的字段和数据类型。支持 `bool`、`int`、`float`、`text`、`enum`、`event` 六种类型；新增字段需要显式重新注册。上例中的 `job_finished` 也需要先加入设备字段清单。

PC 端的设备模板用于提供类别等元数据，实际可发送的字段由设备清单决定。目前提供 ESP-IDF 适配，其他 MCU 平台需要实现对应的传输适配层。

## 重试与接收状态

发送失败的事件保存在发送端 NVS 的 `robot_iot/pending` 项中，重试时沿用原消息 ID。目前只支持一条待发送消息；发送新消息前会先尝试处理旧消息。调用失败不代表消息已被接受，可使用 `robot_iot_flush()` 显式重试。

通过签名验证的 `queued` 确认表示 PC 已将事件入队，不表示机器人已经播放完毕。实际播放成功、失败或状态不确定，应在控制台中确认。

PC 离线时，发送端无法获得有效的接收确认，应在连接恢复后重试。PC 会在一小时后过期处理尚未播报的事件。对于已提交播报、但因崩溃无法确认完成的任务，系统标记为状态不确定，避免重复播放用户可能已经听过的内容。

## 蓝牙通信协议

IoT GATT 服务 UUID 中间段为 `...ad20...`，设备信息特征为 `...ad21...`，分帧接收特征为 `...ad22...`，确认与状态特征为 `...ad23...`；其余 UUID 部分与发现服务一致。

正常连接使用 BLE 安全连接加密，并通过应用层 HMAC 校验。访问机器人已有 Wi-Fi 凭据仍需在明确开启的配网窗口中完成认证配对。

每次连接时，设备信息特征会提供新的随机数 `nonce`，格式为 32 位十六进制字符串。发送方将原始 UTF-8 消息正文编码为 JSON 字符串，封装为 `{body,mac}`，计算方式为：

```text
mac = HMAC-SHA256(key, nonce_ascii || body_utf8)
```

分帧格式如下：

| 帧类型 | 内容 |
| --- | --- |
| START | 起始字节值为 1 |
| DATA | 起始字节值为 2，随后最多 19 字节数据 |
| COMMIT | 起始字节值为 3 |

重组缓冲区上限为 1024 字节，消息正文上限为 640 字节。ATT 写入确认仅表示传输层收到数据，必须验证应用层确认后才能认为消息被接受。

注册消息结构：`{id,kind:"hello",model,fields}`。

事件消息结构：`{id,kind:"event",mid,key,type,value}`。

事件被接受后，发送端需验证确认消息中的 `nonce`、`mid` 及以下签名：

```text
HMAC-SHA256(key, nonce_ascii || mid || ":queued")
```

未知设备发送 `hello` 时可进入待注册状态，但其事件不能唤醒机器人。同一 `(device_id,mid)` 与相同内容重复发送时不会重复播报；同一 ID 对应不同内容时会被拒绝。事件文本不会直接变成动作命令，也不会自动取得相机或麦克风使用租约。

## 已有验证与限制

ESP32-S3 实机测试已覆盖控制台注册、六种数据类型、签名确认后断连、重复消息抑制、错误密钥拒绝，以及 PC 中断后结合发送端复位的重试。

