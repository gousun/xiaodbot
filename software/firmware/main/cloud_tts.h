#pragma once

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

#include "esp_err.h"

/* 流式 TTS：POST 一次，逐行读 base64 PCM 直接喂给 I2S。
 *
 * 端点固定为 Ark 的 unidirectional 接口，body 里要求 format=pcm / 16000，
 * 这样设备端完全不需要 MP3 解码。响应是逐行 JSON（可能带 SSE 的 data: 前缀）：
 *   {"code":0,"data":"<base64 pcm>"} ... {"code":20000000}
 */

#define CLOUD_TTS_MAX_TEXT 800
#define CLOUD_TTS_MAX_PCM_BYTES (60 * 16000 * 2) /* 60s 上限，防服务端异常长流 */

typedef struct {
    size_t pcm_bytes;
    uint32_t first_audio_ms; /* 首包延迟；0 表示一帧都没收到 */
    uint32_t total_ms;
    int status;
    int service_code; /* 非 0 的服务端错误码，便于区分鉴权/参数/额度 */
} cloud_tts_result_t;

/* 阻塞播放，返回时音频已写完（含尾部静音）。
 * 失败语义：
 *   ESP_ERR_INVALID_STATE 未配凭据 / 时间未同步 / 音频忙
 *   ESP_ERR_INVALID_RESPONSE 网络或协议失败
 *   ESP_ERR_NOT_SUPPORTED 服务端返回的不是 PCM（例如配置写错成 mp3）
 */
esp_err_t cloud_tts_speak(const char *text, size_t length, cloud_tts_result_t *out);

/* 串口 `cloud tts <text>`。 */
void cloud_tts_selftest(const char *text);

void cloud_tts_report(void);
