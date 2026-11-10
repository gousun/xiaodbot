#pragma once

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

#include "esp_err.h"

#define WAKE_SERVICE_HELD_AUDIO_MAX_BYTES (5U * 16000U * 2U)

typedef struct {
    bool ready;
    bool commands_registered;
    int32_t init_result;
    char backend[16];
    char phrase[32];
    char owner_state[24];
    uint32_t commands_count;
    uint32_t pcm_peak_5s;
    uint32_t pcm_mean_abs_5s;
    uint32_t pcm_chunks_5s;
    uint32_t detect_calls_5s;
    uint64_t detect_calls_total;
    uint64_t timeout_count;
    uint64_t clean_count;
    uint32_t latest_frame_rms;
    uint32_t highest_frame_rms;
    uint32_t last_detect_us;
    uint64_t detect_total_us;
    uint64_t audio_ms_total;
    uint64_t elapsed_ms;
    uint32_t detect_load_permille;
    int32_t candidate_id;
    int32_t candidate_phrase_id;
    float candidate_probability;
    int32_t candidate_num;
    uint64_t last_detected_count;
    uint64_t last_detected_uptime_ms;
    int32_t last_detected_id;
    int32_t last_detected_phrase_id;
    float last_detected_probability;
    int32_t last_detected_num;
    char candidate_source[12];
    char syllable_source[8];
    uint32_t result_text_len;
    uint32_t target_syllable_mask;
    bool target_sequence_match;
} wake_service_diag_t;

esp_err_t wake_service_start(void);
bool wake_service_ready(void);
void wake_service_get_diagnostics(wake_service_diag_t *out);
/* 独立模式用：只取唤醒累计次数。
 * 不要用 get_diagnostics 轮询——那会把 5s 窗口的均值/峰值一起算一遍，
 * 10Hz 轮询等于让 CPU 白干。 */
uint64_t wake_service_detection_count(void);
void wake_service_suspend(void);
/* 独立模式用：云端 ASR/TTS 需要独占 audio_test 时，把唤醒采集让出来。
 * 可嵌套，按引用计数恢复；让出失败（采集没在超时内退出）返回 false，
 * 调用方应当放弃这次云端请求，而不是硬闯音频。 */
bool wake_service_audio_yield(uint32_t timeout_ms);
void wake_service_audio_reclaim(void);
bool wake_service_prepare_capture(uint8_t *pcm, size_t capacity,
                                  size_t *pcm_bytes, uint32_t *elapsed_ms);
void wake_service_capture_complete(void);
/* Physical button only: marks the same bounded wake lease as the wake word. */
bool wake_service_note_button_wake(void);
bool wake_service_conversation_lease_begin(void);
void wake_service_conversation_lease_end(void);
bool wake_service_conversation_lease_active(void);
esp_err_t wake_service_camera_warmup_hold(bool held, uint32_t timeout_ms);
