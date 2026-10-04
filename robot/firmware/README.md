# robot/firmware — 下位机固件（待实现）

当前状态：**空**。原 `xiaozhitemp/device`（小智 ESP32 语音固件）已按用户要求删除（git 历史里可找回）。

## 将来这里要放什么

ESP32 侧只做三件事：
1. **收音**：麦克风采集 → 通过局域网 WebSocket 发给上位机（`robot/pc`）；
2. **放音**：接收上位机下发的 TTS 音频帧并播放；
3. **执行动作**：接收 `reply.package` 里的 `ActionSpec`（5 关节 + 履带），驱动舵机与电机。

识别、决策、记忆全部在上位机，不在下位机。

## 接口约定（上位机侧已实现）

- 传输：WebSocket，见 `robot/pc/protocol.py`（proto 版本 1）；
- 设备 → 上位机：`hello` / `listen.start` / `listen.stop` + 二进制 PCM 帧；
- 上位机 → 设备：`ready` / `stt` / `llm.delta` / `reply.package` / `tts.start` / 二进制 PCM / `tts.end` / `llm.done` / `error`；
- `reply.package.action` 的结构见 `robot/pc/action_model.py`：`sample(spec, t_ms)` 给出任一时刻的 5 关节角度与履带速度，可直接移植成 C。
