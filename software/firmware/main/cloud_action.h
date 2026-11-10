#pragma once

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

#include "device_control.h"
#include "esp_err.h"

/* 内置动作在设备侧的落地表。
 *
 * PC 端每次生成动作都会把整份 ActionSpec（name/label/duration/keyframes）发下来，
 * 设备只负责执行；独立模式没有人替它拼这份 JSON，所以这里把控制台上那 16 个
 * 内置动作原样搬过来，让云端模型只回一个名字即可。
 *
 * 数值与控制台 action_model.py 的 _BUILTINS 保持一致（关节角度 0~180，90 中立；
 * 履带 linear/turn 归一化到 ±1），改任何一帧都要两边一起改，否则“同一个动作”
 * 在两种模式下姿态会不一样。
 */

#define CLOUD_ACTION_NAME_MAX 24

/* 名字是否在内置表里。云端模型回了表外的名字时必须丢弃而不是猜。 */
bool cloud_action_name_known(const char *name);

/* 名字 -> device_action_t。turn_id 由调用方给，ttl_ms 传 0 表示按
 * 动作时长 + 2s 余量自动算。 */
esp_err_t cloud_action_build(const char *name, const char *turn_id, uint32_t ttl_ms,
                             device_action_t *out);

/* 生成唯一 turn_id 并提交给 device_control。返回值：
 *   ESP_OK 已开始执行
 *   ESP_ERR_NOT_FOUND 名字不认识（调用方应忽略，不影响语音回复）
 *   ESP_ERR_INVALID_STATE 当前不能动（手动模式/正在播放动作/急停中） */
esp_err_t cloud_action_execute(const char *name);

void cloud_action_report(void);
