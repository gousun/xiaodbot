#pragma once

#include <stdbool.h>

#include "esp_err.h"

/* 运行模式：整体决定“谁在开车”，而不是单个功能开关。
 *   DEVICE_RUN_MODE_PC         依赖 PC：语音、对话、动作规划都在 PC，设备只执行
 *                              device.command。这是既有行为，也是默认值。
 *   DEVICE_RUN_MODE_STANDALONE 独立：设备自己连云端 ASR/LLM/TTS 并执行动作，
 *                              PC 可以接入观察，但不能同时下发命令。
 *
 * 模式持久化在 devcfg NVS 里，掉电保持；切换入口有两个：
 *   WS device.command op="run_mode"（PC 控制台按钮）
 *   串口 mode pc|standalone
 */
typedef enum {
    DEVICE_RUN_MODE_PC = 0,
    DEVICE_RUN_MODE_STANDALONE = 1,
} device_run_mode_t;

/* 接受 "pc"/"standalone"，大小写不敏感；"ai" 是历史别名，指 PC 依赖模式。 */
bool run_mode_parse(const char *text, device_run_mode_t *mode);

/* WS 与日志用的稳定名字："pc" / "standalone"。 */
const char *run_mode_name(device_run_mode_t mode);

/* 从 device_config 载入当前模式；须在 device_config_init() 之后调用。 */
esp_err_t run_mode_init(void);

device_run_mode_t run_mode_get(void);

/* 持久化并切换。失败时不改内存状态，保证读取到的永远是已落盘的值。
 * source 只用于日志，不能是敏感信息。 */
esp_err_t run_mode_set(device_run_mode_t mode, const char *source);

/* 模式切换回调。在调用者上下文同步执行，实现方不得阻塞或长时间持锁；
 * 同一模式重复设置不会触发回调。 */
void run_mode_set_listener(void (*listener)(device_run_mode_t from, device_run_mode_t to));
