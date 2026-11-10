#pragma once

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

#include "esp_err.h"

/* 一次性（非流式）语音转写：录一段 PCM，打包成 WAV 走一次 HTTPS。
 *
 * 为什么不用流式：PC 端用的 Ark ASR 是自定义二进制分帧 + gzip 的 WebSocket，
 * 设备侧既没有 gzip 也没有余力维护那条长连接。当前配置里的 MiMo 兼容端点
 * 支持 OpenAI 风格的 input_audio 一次性调用，纯 HTTP + JSON，是唯一能落地的形态。
 */

#define CLOUD_ASR_MIN_MS 1000
#define CLOUD_ASR_MAX_MS 8000
/* 低于这个峰值基本可以判定没人说话，直接省掉一次云端调用（也省一次计费）。 */
#define CLOUD_ASR_SILENCE_PEAK 600

typedef struct {
    uint32_t capture_ms;
    size_t pcm_bytes;
    uint32_t peak;
    int status;
    uint32_t request_ms;
} cloud_asr_result_t;

/* 阻塞，最长 duration_ms。成功时 text 为 NUL 结尾的 UTF-8。
 * 失败语义：
 *   ESP_ERR_INVALID_STATE 未配凭据 / 时间未同步 / 音频忙
 *   ESP_ERR_NOT_FOUND    没听到有效语音，或模型返回空文本
 *   ESP_ERR_INVALID_RESPONSE 网络或协议失败（status 里有 HTTP 码）
 */
esp_err_t cloud_asr_transcribe(uint32_t duration_ms, char *text, size_t capacity,
                               cloud_asr_result_t *out);

/* 同一套上传路径，但 PCM 由调用方给（独立模式已经带着唤醒尾巴录完了）。
 * pcm 为 16kHz/mono/s16le，不含 WAV 头；失败语义与上面一致。 */
esp_err_t cloud_asr_transcribe_pcm(const uint8_t *pcm, size_t pcm_bytes, char *text,
                                   size_t capacity, cloud_asr_result_t *out);

/* 串口 `cloud asr <ms>`。 */
void cloud_asr_selftest(uint32_t duration_ms);

void cloud_asr_report(void);
