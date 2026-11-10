#include "wake_service.h"

#include <inttypes.h>
#include <math.h>
#include <stdatomic.h>
#include <string.h>

#include "audio_test.h"
#include "esp_heap_caps.h"
#include "esp_log.h"
#include "esp_psram.h"
#include "esp_mn_models.h"
#include "esp_mn_speech_commands.h"
#include "model_path.h"
#include "esp_timer.h"
#include "freertos/FreeRTOS.h"
#include "freertos/semphr.h"
#include "freertos/task.h"
#include "network_service.h"
#include "voice_service.h"
#include "hardware_config.h"
#include "task_layout.h"

#define WAKE_RING_BYTES WAKE_SERVICE_HELD_AUDIO_MAX_BYTES
#define WAKE_PREROLL_MS 300U
#define WAKE_HOLD_TIMEOUT_MS 10000U
#define WAKE_LEASE_START_WINDOW_MS 15000U
#define WAKE_TASK_STACK 8192
#define WAKE_MN_DURATION_MS 8000
#define WAKE_MN_THRESHOLD 0.20f

static const char *TAG = "wake_service";
static srmodel_list_t *s_models;
static const esp_mn_iface_t *s_mn;
static model_iface_data_t *s_mn_data;
static bool s_mn_commands_allocated;
static bool s_mn_needs_reset;
static int16_t *s_model_frame;
static size_t s_model_frame_samples;
static size_t s_model_frame_used;
static int16_t *s_ring;
static size_t s_ring_samples;
static size_t s_ring_write;
static size_t s_ring_count;
static SemaphoreHandle_t s_ring_mutex;
static SemaphoreHandle_t s_owner_stopped;
static portMUX_TYPE s_diag_mux = portMUX_INITIALIZER_UNLOCKED;
static _Atomic bool s_hold_after_wake;
static _Atomic bool s_capture_requested;
static _Atomic bool s_owner_running;
static _Atomic bool s_conversation_lease;
static _Atomic bool s_camera_warmup_hold;
/* 独立模式下云端 ASR/TTS 要独占 audio_test：唤醒采集一次是 20 秒的长调用，
 * 期间一直持有 audio_test 的操作锁，云端播放永远抢不到。这里用一个可嵌套的
 * 让出标志，采集的 stop 回调每帧检查，能在几十毫秒内退出。
 * 不用 s_conversation_lease：那个语义是"唤醒后接管麦克风"，有一次性消费限制，
 * 复用会把 PC 模式的唤醒租约判断带偏。 */
static _Atomic bool s_audio_yield;
static _Atomic int s_audio_yield_refs;
static _Atomic bool s_started;
static int64_t s_wake_started_us;
static int64_t s_last_wake_us;
static bool s_wake_lease_consumed;
static char s_owner_state[24] = "starting";
static int64_t s_stats_deadline_us;
static int64_t s_audio_error_log_us;
static uint32_t s_pcm_chunks_window;
static uint32_t s_pcm_peak_window;
static uint64_t s_pcm_samples_window;
static uint64_t s_pcm_abs_sum_window;
static uint32_t s_detect_calls_window;
static uint32_t s_wake_count_window;
static uint64_t s_detect_calls_total;
static uint64_t s_wake_count_total;
static uint64_t s_timeout_count;
static uint64_t s_clean_count;
static uint32_t s_latest_frame_rms;
static uint32_t s_highest_frame_rms;
static uint32_t s_last_detect_us;
static uint64_t s_detect_total_us;
static uint64_t s_audio_samples_total;
static int64_t s_first_audio_us;
static int32_t s_candidate_id = -1;
static int32_t s_candidate_phrase_id = -1;
static float s_candidate_probability;
static int32_t s_candidate_num;
static uint64_t s_last_detected_count;
static uint64_t s_last_detected_uptime_ms;
static int32_t s_last_detected_id = -1;
static int32_t s_last_detected_phrase_id = -1;
static float s_last_detected_probability;
static int32_t s_last_detected_num;
static char s_candidate_source[12] = "none";
static char s_syllable_source[8] = "none";
static uint32_t s_candidate_text_len;
static uint32_t s_target_syllable_mask;
static bool s_target_sequence_match;
static bool s_commands_registered;
static uint32_t s_commands_count;
static esp_err_t s_init_result = ESP_ERR_INVALID_STATE;

static void wake_model_clean(void)
{
    if (s_mn_needs_reset && s_mn_data != NULL && s_mn != NULL) {
        s_mn->clean(s_mn_data);
        s_mn_needs_reset = false;
        portENTER_CRITICAL(&s_diag_mux);
        ++s_clean_count;
        portEXIT_CRITICAL(&s_diag_mux);
    }
}

static void wake_set_state(const char *state)
{
    if (state == NULL) return;
    portENTER_CRITICAL(&s_diag_mux);
    const bool changed = strcmp(state, s_owner_state) != 0;
    if (changed) strlcpy(s_owner_state, state, sizeof(s_owner_state));
    portEXIT_CRITICAL(&s_diag_mux);
    if (!changed) return;
    ESP_LOGI(TAG, "owner_state=%s", state);
}

static void wake_log_audio_stats(void)
{
    const int64_t now_us = esp_timer_get_time();
    portENTER_CRITICAL(&s_diag_mux);
    if (s_stats_deadline_us == 0) s_stats_deadline_us = now_us + INT64_C(5000000);
    if (now_us < s_stats_deadline_us) {
        portEXIT_CRITICAL(&s_diag_mux);
        return;
    }
    const uint64_t samples = s_pcm_samples_window;
    const uint64_t abs_sum = s_pcm_abs_sum_window;
    const uint32_t chunks = s_pcm_chunks_window;
    const uint32_t peak = s_pcm_peak_window;
    const uint32_t detect_calls = s_detect_calls_window;
    const uint32_t wakes = s_wake_count_window;
    const uint64_t detect_total = s_detect_calls_total;
    const uint64_t wake_total = s_wake_count_total;
    char state[sizeof(s_owner_state)];
    strlcpy(state, s_owner_state, sizeof(state));
    s_pcm_chunks_window = s_pcm_peak_window = s_detect_calls_window = s_wake_count_window = 0;
    s_pcm_samples_window = s_pcm_abs_sum_window = 0;
    s_stats_deadline_us = now_us + INT64_C(5000000);
    portEXIT_CRITICAL(&s_diag_mux);
    const uint64_t mean_abs = samples == 0 ? 0 : abs_sum / samples;
    ESP_LOGI(TAG,
             "audio_5s state=%s chunks=%" PRIu32 " read_frames=%" PRIu64
             " peak=%" PRIu32 " mean_abs=%" PRIu64
             " detect_calls=%" PRIu32 "/total:%" PRIu64
             " wakes=%" PRIu32 "/total:%" PRIu64,
             state, chunks, samples, peak, mean_abs, detect_calls, detect_total,
             wakes, wake_total);
}

static void ring_reset(void)
{
    if (s_ring_mutex != NULL && xSemaphoreTake(s_ring_mutex, portMAX_DELAY) == pdTRUE) {
        s_ring_write = 0;
        s_ring_count = 0;
        xSemaphoreGive(s_ring_mutex);
    }
}

static void ring_append(const int16_t *samples, size_t count)
{
    if (s_ring == NULL || samples == NULL || count == 0 || s_ring_samples == 0 ||
        s_ring_mutex == NULL || xSemaphoreTake(s_ring_mutex, portMAX_DELAY) != pdTRUE) return;

    /* Keep exactly the same tail and write position as per-sample insertion.
     * A batch larger than the ring discards its oldest input before copying. */
    const size_t skipped = count > s_ring_samples ? count - s_ring_samples : 0;
    const size_t kept = count - skipped;
    const size_t start = (s_ring_write + skipped % s_ring_samples) % s_ring_samples;
    const size_t first = kept < s_ring_samples - start ? kept : s_ring_samples - start;
    memcpy(s_ring + start, samples + skipped, first * sizeof(*samples));
    if (kept > first) memcpy(s_ring, samples + skipped + first, (kept - first) * sizeof(*samples));
    s_ring_write = (start + kept) % s_ring_samples;
    const size_t available = s_ring_samples - s_ring_count;
    s_ring_count += count < available ? count : available;
    xSemaphoreGive(s_ring_mutex);
}

static uint32_t wake_syllable_bit(const char *token, size_t length)
{
    if (length == 4 && memcmp(token, "xiao", 4) == 0) return 1U;
    if (length == 2 && memcmp(token, "di", 2) == 0) return 2U;
    return 0U;
}

static void wake_record_mn_result(const esp_mn_results_t *results, const char *source)
{
    int32_t candidate_num = 0;
    int32_t candidate_id = -1;
    int32_t candidate_phrase_id = -1;
    float candidate_probability = 0.0f;
    uint32_t result_text_len = 0;
    const char *syllable_source = "none";
    uint32_t syllable_mask = 0;
    bool sequence_match = false;
    const bool is_detected = source != NULL && strcmp(source, "detected") == 0;
    if (results != NULL) {
        if (results->num >= 0 && results->num <= ESP_MN_RESULT_MAX_NUM) {
            candidate_num = results->num;
            if (results->num > 0) {
                const float probability = results->prob[0];
                if (isfinite(probability) && probability >= 0.0f && probability <= 1.0f) {
                    candidate_id = results->command_id[0];
                    if (results->phrase_id[0] >= 0 && results->phrase_id[0] <= 399) {
                        candidate_phrase_id = results->phrase_id[0];
                    }
                    candidate_probability = probability;
                }
            }
        }
        const char *result_text = results->raw_string;
        size_t text_capacity = sizeof(results->raw_string);
        result_text_len = (uint32_t)strnlen(result_text, text_capacity);
        if (result_text_len == 0) {
            result_text = results->string;
            text_capacity = sizeof(results->string);
            result_text_len = (uint32_t)strnlen(result_text, text_capacity);
            if (result_text_len > 0) syllable_source = "string";
        } else {
            syllable_source = "raw";
        }
        bool exact = true;
        uint32_t matched_second_syllable = 0;
        size_t token_index = 0;
        size_t offset = 0;
        while (offset < result_text_len) {
            while (offset < result_text_len && result_text[offset] == ' ') ++offset;
            if (offset >= result_text_len) break;
            const size_t start = offset;
            while (offset < result_text_len && result_text[offset] != ' ') ++offset;
            const size_t length = offset - start;
            const uint32_t bit = wake_syllable_bit(result_text + start, length);
            syllable_mask |= bit;
            if (token_index == 0 || token_index == 2) {
                if (bit != 1U) exact = false;
            } else if (token_index == 1) {
                if (bit != 2U) exact = false;
                matched_second_syllable = bit;
            } else if (token_index == 3) {
                if (bit != 2U || bit != matched_second_syllable) exact = false;
            } else {
                exact = false;
            }
            ++token_index;
        }
        /* Diagnostics match only the configured xiao di xiao di command. */
        sequence_match = result_text_len < text_capacity && exact && token_index == 4 &&
                         matched_second_syllable == 2U;
    }
    const uint64_t detected_uptime_ms = is_detected ?
        (uint64_t)esp_timer_get_time() / 1000U : 0;
    portENTER_CRITICAL(&s_diag_mux);
    strlcpy(s_candidate_source, source, sizeof(s_candidate_source));
    s_candidate_num = candidate_num;
    s_candidate_id = candidate_id;
    s_candidate_phrase_id = candidate_phrase_id;
    s_candidate_probability = candidate_probability;
    strlcpy(s_syllable_source, syllable_source, sizeof(s_syllable_source));
    s_candidate_text_len = result_text_len;
    s_target_syllable_mask = syllable_mask;
    s_target_sequence_match = sequence_match;
    if (is_detected) {
        if (s_last_detected_count < UINT64_MAX) ++s_last_detected_count;
        s_last_detected_uptime_ms = detected_uptime_ms;
        s_last_detected_id = candidate_id;
        s_last_detected_phrase_id = candidate_phrase_id;
        s_last_detected_probability = candidate_probability;
        s_last_detected_num = candidate_num;
    }
    portEXIT_CRITICAL(&s_diag_mux);
    ESP_LOGI(TAG, "mn_diag source=%s num=%ld candidate_id=%ld phrase_id=%ld probability=%.3f"
                 " text_source=%s text_len=%" PRIu32 " syllable_mask=%" PRIu32 " target_sequence=%d",
             source, (long)candidate_num, (long)candidate_id, (long)candidate_phrase_id,
             (double)candidate_probability, syllable_source, result_text_len,
             syllable_mask, sequence_match);
}

static esp_err_t wake_audio_sink(const uint8_t *pcm, size_t pcm_bytes, void *context)
{
    (void)context;
    if (pcm == NULL || (pcm_bytes & 1U) != 0 || s_model_frame == NULL) return ESP_ERR_INVALID_ARG;
    const int16_t *samples = (const int16_t *)pcm;
    const size_t sample_count = pcm_bytes / sizeof(int16_t);
    wake_set_state("listening");
    uint32_t chunk_peak = 0;
    uint64_t chunk_abs_sum = 0;
    for (size_t i = 0; i < sample_count; ++i) {
        const int32_t value = samples[i];
        const uint32_t magnitude = (uint32_t)(value < 0 ? -value : value);
        chunk_abs_sum += magnitude;
        if (magnitude > chunk_peak) chunk_peak = magnitude;
    }
    portENTER_CRITICAL(&s_diag_mux);
    ++s_pcm_chunks_window;
    s_pcm_samples_window += sample_count;
    s_pcm_abs_sum_window += chunk_abs_sum;
    if (chunk_peak > s_pcm_peak_window) s_pcm_peak_window = chunk_peak;
    if (s_first_audio_us == 0) s_first_audio_us = esp_timer_get_time();
    s_audio_samples_total += sample_count;
    portEXIT_CRITICAL(&s_diag_mux);
    wake_log_audio_stats();
    ring_append(samples, sample_count);

    if (atomic_load_explicit(&s_hold_after_wake, memory_order_acquire)) return ESP_OK;
    size_t offset = 0;
    while (offset < sample_count) {
        size_t copy = s_model_frame_samples - s_model_frame_used;
        if (copy > sample_count - offset) copy = sample_count - offset;
        memcpy(s_model_frame + s_model_frame_used, samples + offset, copy * sizeof(int16_t));
        s_model_frame_used += copy;
        offset += copy;
        if (s_model_frame_used == s_model_frame_samples) {
            const int64_t detect_started_us = esp_timer_get_time();
            uint64_t frame_square_sum = 0;
            for (size_t i = 0; i < s_model_frame_samples; ++i) {
                const int64_t sample = s_model_frame[i];
                frame_square_sum += (uint64_t)(sample * sample);
            }
            const uint32_t frame_rms = s_model_frame_samples == 0 ? 0 :
                (uint32_t)sqrt((double)frame_square_sum / (double)s_model_frame_samples);
            const esp_mn_state_t detected = s_mn->detect(s_mn_data, s_model_frame);
            const uint32_t detect_us = (uint32_t)(esp_timer_get_time() - detect_started_us);
            s_mn_needs_reset = true;
            portENTER_CRITICAL(&s_diag_mux);
            ++s_detect_calls_total;
            ++s_detect_calls_window;
            s_latest_frame_rms = frame_rms;
            if (frame_rms > s_highest_frame_rms) s_highest_frame_rms = frame_rms;
            s_last_detect_us = detect_us;
            s_detect_total_us += detect_us;
            portEXIT_CRITICAL(&s_diag_mux);
            s_model_frame_used = 0;
            if (detected == ESP_MN_STATE_TIMEOUT) {
                const esp_mn_results_t *results = s_mn->get_results(s_mn_data);
                wake_record_mn_result(results, "timeout");
                portENTER_CRITICAL(&s_diag_mux);
                ++s_timeout_count;
                portEXIT_CRITICAL(&s_diag_mux);
                wake_model_clean();
            }
            if (detected == ESP_MN_STATE_DETECTED) {
                esp_mn_results_t *results = s_mn->get_results(s_mn_data);
                wake_record_mn_result(results, "detected");
                bool matched_wake = false;
                if (results != NULL && results->num > 0 &&
                    results->num <= ESP_MN_RESULT_MAX_NUM) {
                    for (int i = 0; i < results->num; ++i) {
                        ESP_LOGI(TAG, "mn_result id=%d probability=%.3f",
                                 results->command_id[i], results->prob[i]);
                    }
                    /* Only the valid best candidate can trigger; id 2 is diagnostic-only. */
                    if (isfinite(results->prob[0]) && results->prob[0] >= 0.0f &&
                        results->prob[0] <= 1.0f && results->command_id[0] == 1) {
                        matched_wake = true;
                    }
                    if (results->num > 0 && isfinite(results->prob[0]) &&
                        results->prob[0] >= 0.0f && results->prob[0] <= 1.0f) {
                        portENTER_CRITICAL(&s_diag_mux);
                        s_candidate_id = results->command_id[0];
                        s_candidate_probability = results->prob[0];
                        portEXIT_CRITICAL(&s_diag_mux);
                    }
                }
                wake_model_clean();
                if (!matched_wake) continue;
                portENTER_CRITICAL(&s_diag_mux);
                ++s_wake_count_total;
                ++s_wake_count_window;
                portEXIT_CRITICAL(&s_diag_mux);
                wake_set_state("held_after_wake");
                atomic_store_explicit(&s_hold_after_wake, true, memory_order_release);
                s_wake_started_us = esp_timer_get_time();
                portENTER_CRITICAL(&s_diag_mux);
                s_last_wake_us = s_wake_started_us;
                s_wake_lease_consumed = false;
                portEXIT_CRITICAL(&s_diag_mux);
                if (s_ring_mutex != NULL && xSemaphoreTake(s_ring_mutex, portMAX_DELAY) == pdTRUE) {
                    const size_t preroll_samples = AUDIO_SAMPLE_RATE * WAKE_PREROLL_MS / 1000U;
                    if (s_ring_count > preroll_samples) s_ring_count = preroll_samples;
                    xSemaphoreGive(s_ring_mutex);
                }
                if (!network_service_send_voice_wake()) {
                    atomic_store_explicit(&s_hold_after_wake, false, memory_order_release);
                    portENTER_CRITICAL(&s_diag_mux);
                    s_last_wake_us = 0;
                    s_wake_lease_consumed = true;
                    portEXIT_CRITICAL(&s_diag_mux);
                    s_model_frame_used = 0;
                    ring_reset();
                }
                ESP_LOGI(TAG, "wake detected; holding bounded audio for auto-capture");
                break;
            }
        }
    }
    return ESP_OK;
}

static bool wake_capture_should_stop(void *context)
{
    (void)context;
    if (atomic_load_explicit(&s_hold_after_wake, memory_order_acquire) &&
        esp_timer_get_time() - s_wake_started_us >= (int64_t)WAKE_HOLD_TIMEOUT_MS * 1000) return true;
    return atomic_load_explicit(&s_capture_requested, memory_order_acquire) ||
           atomic_load_explicit(&s_conversation_lease, memory_order_acquire) ||
           atomic_load_explicit(&s_camera_warmup_hold, memory_order_acquire) ||
           atomic_load_explicit(&s_audio_yield, memory_order_acquire) ||
           !network_service_voice_wake_allowed();
}

static void wake_owner_task(void *argument)
{
    (void)argument;
    while (true) {
        if (atomic_load_explicit(&s_camera_warmup_hold, memory_order_acquire)) {
            wake_set_state("camera_warmup");
            vTaskDelay(pdMS_TO_TICKS(50));
            continue;
        }
        if (atomic_load_explicit(&s_conversation_lease, memory_order_acquire)) {
            wake_set_state("rtc_lease");
            vTaskDelay(pdMS_TO_TICKS(50));
            continue;
        }
        if (atomic_load_explicit(&s_audio_yield, memory_order_acquire)) {
            wake_set_state("audio_yield");
            vTaskDelay(pdMS_TO_TICKS(20));
            continue;
        }
        if (!network_service_voice_wake_allowed()) {
            wake_set_state("gate_closed");
            if (!atomic_load_explicit(&s_capture_requested, memory_order_acquire)) {
                atomic_store_explicit(&s_hold_after_wake, false, memory_order_release);
                ring_reset();
            }
            vTaskDelay(pdMS_TO_TICKS(250));
            continue;
        }
        bool voice_busy = false;
        voice_service_get_status(&voice_busy, NULL, NULL, 0);
        if (voice_busy) {
            wake_set_state("voice_busy");
            vTaskDelay(pdMS_TO_TICKS(80));
            continue;
        }
        if (atomic_load_explicit(&s_capture_requested, memory_order_acquire)) {
            wake_set_state("paused_for_capture");
            vTaskDelay(pdMS_TO_TICKS(20));
            continue;
        }
        if (s_ring_mutex == NULL || xSemaphoreTake(s_ring_mutex, portMAX_DELAY) != pdTRUE) continue;
        if (atomic_load_explicit(&s_capture_requested, memory_order_acquire)) {
            xSemaphoreGive(s_ring_mutex);
            continue;
        }
        atomic_store_explicit(&s_owner_running, true, memory_order_release);
        xSemaphoreGive(s_ring_mutex);
        const esp_err_t err = audio_test_capture_mono_stream_auto(
            20000U, wake_audio_sink, NULL, wake_capture_should_stop, NULL, NULL, NULL);
        if (atomic_load_explicit(&s_hold_after_wake, memory_order_acquire) &&
            !atomic_load_explicit(&s_conversation_lease, memory_order_acquire) &&
            esp_timer_get_time() - s_wake_started_us >= (int64_t)WAKE_HOLD_TIMEOUT_MS * 1000 &&
            !atomic_load_explicit(&s_capture_requested, memory_order_acquire)) {
            atomic_store_explicit(&s_hold_after_wake, false, memory_order_release);
            s_model_frame_used = 0;
            ring_reset();
            ESP_LOGI(TAG, "wake hold expired without capture takeover");
        }
        /* Keep ownership asserted through every model operation above. */
        atomic_store_explicit(&s_owner_running, false, memory_order_release);
        if (s_owner_stopped != NULL) xSemaphoreGive(s_owner_stopped);
        if (err != ESP_OK) {
            if (atomic_load_explicit(&s_conversation_lease, memory_order_acquire)) {
                continue;
            }
            wake_set_state("audio_error");
            const int64_t now_us = esp_timer_get_time();
            if (now_us - s_audio_error_log_us >= INT64_C(5000000)) {
                s_audio_error_log_us = now_us;
                ESP_LOGW(TAG, "audio_owner_error=%s", esp_err_to_name(err));
            }
            vTaskDelay(pdMS_TO_TICKS(500));
        }
        if (!atomic_load_explicit(&s_hold_after_wake, memory_order_acquire) &&
            !atomic_load_explicit(&s_capture_requested, memory_order_acquire) &&
            !atomic_load_explicit(&s_conversation_lease, memory_order_acquire)) {
            ring_reset();
        }
    }
}

/* Only used before the owner task has been created successfully. */
static void wake_init_cleanup(void)
{
    if (s_mn_commands_allocated) esp_mn_commands_free();
    s_mn_commands_allocated = false;
    if (s_mn_data != NULL && s_mn != NULL) s_mn->destroy(s_mn_data);
    s_mn_data = NULL;
    if (s_models != NULL) esp_srmodel_deinit(s_models);
    s_models = NULL;
    if (s_model_frame != NULL) heap_caps_free(s_model_frame);
    if (s_ring != NULL) heap_caps_free(s_ring);
    if (s_owner_stopped != NULL) vSemaphoreDelete(s_owner_stopped);
    if (s_ring_mutex != NULL) vSemaphoreDelete(s_ring_mutex);
    s_model_frame = NULL;
    s_ring = NULL;
    s_owner_stopped = NULL;
    s_ring_mutex = NULL;
    s_model_frame_samples = 0;
    s_model_frame_used = 0;
    s_ring_samples = 0;
    s_ring_write = 0;
    s_ring_count = 0;
}

esp_err_t wake_service_start(void)
{
    if (atomic_load_explicit(&s_started, memory_order_acquire)) return ESP_OK;
    portENTER_CRITICAL(&s_diag_mux);
    s_init_result = ESP_ERR_INVALID_STATE;
    portEXIT_CRITICAL(&s_diag_mux);
    if (!esp_psram_is_initialized()) {
        portENTER_CRITICAL(&s_diag_mux);
        s_init_result = ESP_ERR_NO_MEM;
        portEXIT_CRITICAL(&s_diag_mux);
        return ESP_ERR_NO_MEM;
    }
    s_ring_samples = WAKE_RING_BYTES / sizeof(int16_t);
    s_ring = heap_caps_malloc(WAKE_RING_BYTES, MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);
    s_ring_mutex = xSemaphoreCreateMutex();
    s_owner_stopped = xSemaphoreCreateBinary();
    if (s_ring == NULL || s_ring_mutex == NULL || s_owner_stopped == NULL) {
        goto no_memory;
    }

    s_models = esp_srmodel_init("model");
    if (s_models == NULL) {
        ESP_LOGE(TAG, "model partition unavailable; wake detection disabled");
        goto not_found;
    }
    const char *model_name = "mn7_cn";
    if (esp_srmodel_exists(s_models, (char *)model_name) < 0) {
        ESP_LOGE(TAG, "selected wake model '%s' missing; wake capability disabled", model_name);
        goto not_found;
    }
    s_mn = esp_mn_handle_from_name((char *)model_name);
    if (s_mn == NULL) goto not_found;
    s_mn_data = s_mn->create(model_name, WAKE_MN_DURATION_MS);
    if (s_mn_data == NULL) goto no_memory;
    /* MN7 returns trunc(logf(threshold)), not a status code: 0.20 returns -1. */
    const int threshold_api_result = s_mn->set_det_threshold(s_mn_data, WAKE_MN_THRESHOLD);
    if (esp_mn_commands_alloc(s_mn, s_mn_data) != ESP_OK) {
        ESP_LOGE(TAG, "wake backend=multinet command list allocation failed");
        goto no_memory;
    }
    s_mn_commands_allocated = true;
    /* The configured wake phrase has one command ID and no aliases. */
    if (esp_mn_commands_clear() != ESP_OK ||
        esp_mn_commands_add(1, "xiao di xiao di") != ESP_OK) {
        ESP_LOGE(TAG, "wake backend=multinet canonical command add failed");
        goto not_found;
    }
    bool canonical_added = true;
    esp_mn_error_t *command_errors = esp_mn_commands_update();
    if (command_errors != NULL && command_errors->num != 0) {
        for (int i = 0; i < command_errors->num; ++i) {
            const esp_mn_phrase_t *rejected = command_errors->phrases != NULL ?
                                                command_errors->phrases[i] : NULL;
            const char *rejected_text = rejected != NULL ? rejected->string : NULL;
            if (rejected != NULL && rejected->command_id == 1 && rejected_text != NULL &&
                strcmp(rejected_text, "xiao di xiao di") == 0) {
                canonical_added = false;
                ESP_LOGE(TAG, "canonical wake phrase xiao di xiao di rejected");
            } else {
                ESP_LOGE(TAG, "unclassified MultiNet command rejection id=%d", rejected != NULL ?
                         rejected->command_id : -1);
                canonical_added = false;
            }
        }
    }
    if (!canonical_added) {
        ESP_LOGE(TAG, "canonical wake phrase is not active; wake initialization failed");
        goto not_found;
    }
    const uint32_t registered_commands = 1U;
    portENTER_CRITICAL(&s_diag_mux);
    s_commands_count = registered_commands;
    s_commands_registered = canonical_added && registered_commands == 1U;
    portEXIT_CRITICAL(&s_diag_mux);
    esp_mn_commands_print();
    if (s_mn->print_active_speech_commands != NULL) {
        ESP_LOGI(TAG, "active command print available; listing active phrases");
        s_mn->print_active_speech_commands(s_mn_data);
    } else {
        ESP_LOGW(TAG, "active command print unavailable for selected MultiNet model");
    }
    const int mn_frame_samples = s_mn->get_samp_chunksize(s_mn_data);
    if (mn_frame_samples <= 0 || s_mn->get_samp_rate(s_mn_data) != AUDIO_SAMPLE_RATE) goto invalid_size;
    s_model_frame_samples = (size_t)mn_frame_samples;
    s_model_frame = heap_caps_malloc(s_model_frame_samples * sizeof(int16_t),
                                 MALLOC_CAP_INTERNAL | MALLOC_CAP_8BIT);
    if (s_model_frame == NULL) goto no_memory;
    if (xTaskCreatePinnedToCore(wake_owner_task, "wake_audio_owner", WAKE_TASK_STACK,
                    NULL, 4, NULL, SPHERIBOT_CORE_CONTROL) != pdPASS) goto no_memory;
    atomic_store_explicit(&s_started, true, memory_order_release);
    portENTER_CRITICAL(&s_diag_mux);
    s_init_result = ESP_OK;
    portEXIT_CRITICAL(&s_diag_mux);
    ESP_LOGI(TAG, "wake_backend=multinet model=%s canonical=xiao di xiao di id=1"
                 " only_id1_triggers=1 active_phrases=%lu",
             model_name, (unsigned long)registered_commands);
    ESP_LOGI(TAG, "wake_config duration_ms=%u threshold=%.2f threshold_set=1 threshold_api_log_result=%d recognition_validation=pending",
             (unsigned)WAKE_MN_DURATION_MS, (double)WAKE_MN_THRESHOLD,
             threshold_api_result);
    ESP_LOGI(TAG, "model_ready=1 sample_rate=%d frame_samples=%u",
             s_mn->get_samp_rate(s_mn_data), (unsigned)s_model_frame_samples);
    return ESP_OK;

no_memory:
    ESP_LOGE(TAG, "wake model/task allocation failed; wake detection disabled");
    wake_init_cleanup();
    portENTER_CRITICAL(&s_diag_mux);
    s_init_result = ESP_ERR_NO_MEM;
    portEXIT_CRITICAL(&s_diag_mux);
    return ESP_ERR_NO_MEM;

not_found:
    wake_init_cleanup();
    portENTER_CRITICAL(&s_diag_mux);
    s_init_result = ESP_ERR_NOT_FOUND;
    portEXIT_CRITICAL(&s_diag_mux);
    return ESP_ERR_NOT_FOUND;

invalid_size:
    wake_init_cleanup();
    portENTER_CRITICAL(&s_diag_mux);
    s_init_result = ESP_ERR_INVALID_SIZE;
    portEXIT_CRITICAL(&s_diag_mux);
    return ESP_ERR_INVALID_SIZE;
}

bool wake_service_ready(void)
{
    return atomic_load_explicit(&s_started, memory_order_acquire);
}

uint64_t wake_service_detection_count(void)
{
    portENTER_CRITICAL(&s_diag_mux);
    const uint64_t count = s_last_detected_count;
    portEXIT_CRITICAL(&s_diag_mux);
    return count;
}

void wake_service_get_diagnostics(wake_service_diag_t *out)
{
    if (out == NULL) return;
    memset(out, 0, sizeof(*out));
    out->ready = atomic_load_explicit(&s_started, memory_order_acquire);
    strlcpy(out->backend, "multinet", sizeof(out->backend));
    strlcpy(out->phrase, "xiao di xiao di", sizeof(out->phrase));
    portENTER_CRITICAL(&s_diag_mux);
    out->init_result = (int32_t)s_init_result;
    strlcpy(out->owner_state, s_owner_state, sizeof(out->owner_state));
    out->commands_registered = s_commands_registered;
    out->commands_count = s_commands_count;
    out->pcm_peak_5s = s_pcm_peak_window;
    const uint64_t samples_5s = s_pcm_samples_window;
    const uint64_t abs_sum_5s = s_pcm_abs_sum_window;
    out->pcm_chunks_5s = s_pcm_chunks_window;
    out->detect_calls_5s = s_detect_calls_window;
    out->detect_calls_total = s_detect_calls_total;
    out->timeout_count = s_timeout_count;
    out->clean_count = s_clean_count;
    out->latest_frame_rms = s_latest_frame_rms;
    out->highest_frame_rms = s_highest_frame_rms;
    out->last_detect_us = s_last_detect_us;
    out->detect_total_us = s_detect_total_us;
    out->audio_ms_total = s_audio_samples_total / 16U;
    out->candidate_id = s_candidate_id;
    out->candidate_phrase_id = s_candidate_phrase_id;
    out->candidate_probability = s_candidate_probability;
    out->candidate_num = s_candidate_num;
    out->last_detected_count = s_last_detected_count;
    out->last_detected_uptime_ms = s_last_detected_uptime_ms;
    out->last_detected_id = s_last_detected_id;
    out->last_detected_phrase_id = s_last_detected_phrase_id;
    out->last_detected_probability = s_last_detected_probability;
    out->last_detected_num = s_last_detected_num;
    strlcpy(out->candidate_source, s_candidate_source, sizeof(out->candidate_source));
    strlcpy(out->syllable_source, s_syllable_source, sizeof(out->syllable_source));
    out->result_text_len = s_candidate_text_len;
    out->target_syllable_mask = s_target_syllable_mask;
    out->target_sequence_match = s_target_sequence_match;
    const int64_t first_audio_us = s_first_audio_us;
    portEXIT_CRITICAL(&s_diag_mux);
    out->pcm_mean_abs_5s = samples_5s == 0 ? 0 : (uint32_t)(abs_sum_5s / samples_5s);
    if (first_audio_us > 0) {
        const int64_t elapsed_us = esp_timer_get_time() - first_audio_us;
        out->elapsed_ms = elapsed_us > 0 ? (uint64_t)elapsed_us / 1000U : 0;
    }
    if (out->audio_ms_total > 0) {
        uint64_t load = out->detect_total_us / out->audio_ms_total;
        out->detect_load_permille = load > UINT32_MAX ? UINT32_MAX : (uint32_t)load;
    }
}

bool wake_service_prepare_capture(uint8_t *pcm, size_t capacity,
                                  size_t *pcm_bytes, uint32_t *elapsed_ms)
{
    if (pcm_bytes == NULL || elapsed_ms == NULL || (pcm == NULL && capacity != 0)) return false;
    *pcm_bytes = 0;
    *elapsed_ms = 0;
    atomic_store_explicit(&s_capture_requested, true, memory_order_release);
    if (s_ring_mutex != NULL && xSemaphoreTake(s_ring_mutex, portMAX_DELAY) == pdTRUE)
        xSemaphoreGive(s_ring_mutex);
    const int64_t deadline = esp_timer_get_time() + INT64_C(1500000);
    while (atomic_load_explicit(&s_owner_running, memory_order_acquire) &&
           esp_timer_get_time() < deadline) vTaskDelay(pdMS_TO_TICKS(5));
    if (atomic_load_explicit(&s_owner_running, memory_order_acquire)) return false;
    const bool held = atomic_load_explicit(&s_hold_after_wake, memory_order_acquire);
    if (!held) return true;
    if (s_ring_mutex == NULL || xSemaphoreTake(s_ring_mutex, pdMS_TO_TICKS(100)) != pdTRUE) return false;
    const size_t count = s_ring_count;
    const size_t bytes = count * sizeof(int16_t);
    if (bytes > capacity) {
        xSemaphoreGive(s_ring_mutex);
        return false;
    }
    const size_t start = (s_ring_write + s_ring_samples - count) % s_ring_samples;
    for (size_t i = 0; i < count; ++i) ((int16_t *)pcm)[i] = s_ring[(start + i) % s_ring_samples];
    *pcm_bytes = bytes;
    const int64_t elapsed = esp_timer_get_time() - s_wake_started_us;
    *elapsed_ms = elapsed > 0 ? (uint32_t)(elapsed / 1000) : 0;
    xSemaphoreGive(s_ring_mutex);
    return true;
}

void wake_service_capture_complete(void)
{
    /* Keep the owner parked while discarding partial samples and ring audio. */
    wake_service_suspend();
    atomic_store_explicit(&s_capture_requested, false, memory_order_release);
}

bool wake_service_note_button_wake(void)
{
    /* Called only by the debounced physical button after local admission.
     * Reuse the voice wake lease window; this is not a network wake bypass. */
    if (!wake_service_ready()) return false;
    const int64_t now = esp_timer_get_time();
    portENTER_CRITICAL(&s_diag_mux);
    s_last_wake_us = now;
    s_wake_lease_consumed = false;
    portEXIT_CRITICAL(&s_diag_mux);
    return true;
}

bool wake_service_conversation_lease_begin(void)
{
    if (!wake_service_ready()) return false;
    const int64_t now = esp_timer_get_time();
    portENTER_CRITICAL(&s_diag_mux);
    const int64_t last_wake_us = s_last_wake_us;
    const bool consumed = s_wake_lease_consumed;
    portEXIT_CRITICAL(&s_diag_mux);
    if (last_wake_us <= 0 || consumed ||
        now - last_wake_us > (int64_t)WAKE_LEASE_START_WINDOW_MS * 1000) return false;
    atomic_store_explicit(&s_conversation_lease, true, memory_order_release);
    const int64_t deadline = now + INT64_C(1500000);
    while (atomic_load_explicit(&s_owner_running, memory_order_acquire) &&
           esp_timer_get_time() < deadline) vTaskDelay(pdMS_TO_TICKS(5));
    if (atomic_load_explicit(&s_owner_running, memory_order_acquire)) {
        atomic_store_explicit(&s_conversation_lease, false, memory_order_release);
        return false;
    }
    portENTER_CRITICAL(&s_diag_mux);
    s_wake_lease_consumed = true;
    portEXIT_CRITICAL(&s_diag_mux);
    wake_set_state("rtc_lease");
    return true;
}

void wake_service_conversation_lease_end(void)
{
    portENTER_CRITICAL(&s_diag_mux);
    s_wake_lease_consumed = true;
    portEXIT_CRITICAL(&s_diag_mux);
    atomic_store_explicit(&s_conversation_lease, false, memory_order_release);
}

bool wake_service_conversation_lease_active(void)
{
    return atomic_load_explicit(&s_conversation_lease, memory_order_acquire);
}

esp_err_t wake_service_camera_warmup_hold(bool held, uint32_t timeout_ms)
{
    atomic_store_explicit(&s_camera_warmup_hold, held, memory_order_release);
    if (!held) return ESP_OK;
    const TickType_t deadline = xTaskGetTickCount() + pdMS_TO_TICKS(timeout_ms);
    while (atomic_load_explicit(&s_owner_running, memory_order_acquire)) {
        if (xTaskGetTickCount() >= deadline) return ESP_ERR_TIMEOUT;
        vTaskDelay(pdMS_TO_TICKS(5));
    }
    return ESP_OK;
}

void wake_service_suspend(void)
{
    atomic_store_explicit(&s_capture_requested, true, memory_order_release);
    if (s_ring_mutex != NULL && xSemaphoreTake(s_ring_mutex, portMAX_DELAY) == pdTRUE)
        xSemaphoreGive(s_ring_mutex);
    while (atomic_load_explicit(&s_owner_running, memory_order_acquire))
        vTaskDelay(pdMS_TO_TICKS(5));
    atomic_store_explicit(&s_hold_after_wake, false, memory_order_release);
    s_model_frame_used = 0;
    wake_model_clean();
    ring_reset();
}

bool wake_service_audio_yield(uint32_t timeout_ms)
{
    if (timeout_ms == 0) timeout_ms = 3000;
    atomic_fetch_add_explicit(&s_audio_yield_refs, 1, memory_order_acq_rel);
    atomic_store_explicit(&s_audio_yield, true, memory_order_release);
    const int64_t deadline = esp_timer_get_time() + (int64_t)timeout_ms * 1000;
    while (atomic_load_explicit(&s_owner_running, memory_order_acquire) &&
           esp_timer_get_time() < deadline) {
        vTaskDelay(pdMS_TO_TICKS(5));
    }
    if (atomic_load_explicit(&s_owner_running, memory_order_acquire)) {
        /* 没等到就让回去：留一个永久的让出请求会把唤醒彻底停掉。 */
        wake_service_audio_reclaim();
        return false;
    }
    /* 让出时丢掉半句残留：暂停前采到一半的音频，恢复后不该被当成新唤醒。 */
    s_model_frame_used = 0;
    ring_reset();
    return true;
}

void wake_service_audio_reclaim(void)
{
    const int previous = atomic_fetch_sub_explicit(&s_audio_yield_refs, 1,
                                                   memory_order_acq_rel);
    if (previous <= 1) {
        atomic_store_explicit(&s_audio_yield_refs, 0, memory_order_release);
        atomic_store_explicit(&s_audio_yield, false, memory_order_release);
    }
}
