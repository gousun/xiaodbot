#pragma once

#include <stdbool.h>
#include <stddef.h>

#include "esp_err.h"

/* 独立模式的 system prompt。
 *
 * 与 PC 端最大的差别：PC 用 function calling + 多轮 agent 循环，一次对话可能
 * 跑十几轮；设备只有一次 HTTP 机会，所以这里退化成“一次问答 + 一个附带的动作”，
 * 靠 prompt 里的输出契约把动作挤进同一个 JSON 里。
 *
 * 人设原文存在 NVS（由控制台推送，和 PC 端共用同一份文本）。prompt 只取前面
 * 一段：512KB SRAM 的板子上，人设越长首字延迟越明显，而人设里真正起作用的
 * 通常只是开场几句。上限 3000 字节是权衡结果——控制台的人设上限是 8000
 * 字符，超出的部分在推送时按 UTF-8 边界截断，并由控制台明确提示，不做静默丢弃。
 */

#define CLOUD_PROMPT_MAX 4096
#define CLOUD_PROMPT_PERSONA_MAX 3000

/* 组装完整 system prompt，成功时 out 以 NUL 结尾、length 为字节数。
 * 人设缺失时用内置的短版本，不会失败。 */
esp_err_t cloud_prompt_build(char *out, size_t capacity, size_t *length);

/* 串口 `cloud prompt`：打印当前 prompt 与其长度（人设属于用户内容，可打印）。 */
void cloud_prompt_report(void);
