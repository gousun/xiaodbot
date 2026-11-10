#pragma once

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

#include "esp_err.h"

/* 独立模式下的一次问答。
 *
 * 形态是刻意的“一次 HTTP 换一整轮”：请求里带人设 + 最近三轮 + 本轮问题，
 * 响应必须是一个 JSON，reply 拿去做 TTS、action 拿去做动作。
 * 不再有 PC 端那种 tool-calling 循环——设备既没有上下文预算，
 * 也没有余力在一次对话里来回四五趟。
 */

#define CLOUD_LLM_REPLY_MAX 640
#define CLOUD_LLM_ACTION_MAX 24
/* 保留最近几轮：桌面机器人对话里，“它还记得上一句”比“记得十句”重要得多，
 * 而每多一轮都要多付首字延迟。 */
#define CLOUD_LLM_TURNS 3

typedef struct {
    char reply[CLOUD_LLM_REPLY_MAX];
    char action[CLOUD_LLM_ACTION_MAX]; /* 空串表示这轮没有动作 */
    bool has_action;
    int status;          /* HTTP 状态码，连接没建立时为 0 */
    uint32_t request_ms; /* 含 TLS 握手 */
    uint32_t prompt_bytes;
    uint32_t body_bytes;
    uint32_t reply_bytes;
    uint32_t image_bytes; /* 本轮附带的 JPEG 字节数，0 表示纯文本 */
} cloud_llm_result_t;

/* 阻塞。失败语义：
 *   ESP_ERR_INVALID_STATE    未配凭据 / 时间未同步 / 上一轮还没收尾
 *   ESP_ERR_INVALID_RESPONSE 网络失败或服务端报错（看 out->status）
 *   ESP_ERR_NOT_FOUND        模型回了空内容
 * 成功时 out->reply 一定有内容（模型只给了动作没给话时，reply 留空由调用方处理）。
 */
esp_err_t cloud_llm_ask(const char *user_text, size_t length, cloud_llm_result_t *out);

/* 带一张图的一轮问答：多模态 message 里先文本后 image_url（data:image/jpeg;base64）。
 * jpeg 为 NULL 或 jpeg_length 为 0 时等价于 cloud_llm_ask。
 * 图片按 3072 字节分块编码后流式写出，不会在内存里拼出整段 base64。 */
esp_err_t cloud_llm_ask_with_image(const char *user_text, size_t length, const uint8_t *jpeg,
                                   size_t jpeg_length, cloud_llm_result_t *out);

/* 清空多轮上下文。切模式、换凭据、串口复位时调用，避免把上一段对话带过去。 */
void cloud_llm_reset_history(void);

/* 串口 `cloud llm <文本>`。 */
void cloud_llm_selftest(const char *text);

void cloud_llm_report(void);
