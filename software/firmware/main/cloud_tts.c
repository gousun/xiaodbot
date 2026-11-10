#include "cloud_tts.h"

#include <stdio.h>
#include <string.h>

#include "audio_test.h"
#include "cJSON.h"
#include "cloud_base64.h"
#include "cloud_http.h"
#include "cloud_json.h"
#include "cloud_time.h"
#include "device_config.h"
#include "esp_heap_caps.h"
#include "esp_log.h"
#include "esp_timer.h"
#include "wake_service.h"

static const char *TAG = "cloud_tts";

#define TTS_DECODE_BUFFER 4096
#define TTS_ARK_COMPLETE 20000000

static uint32_t s_calls;
static uint32_t s_failures;
static uint32_t s_bytes;
static uint32_t s_first_ms;

typedef struct {
    uint8_t *decode;
    size_t decode_capacity;
    uint8_t pending[2];
    size_t pending_len;
    size_t played;
    int service_code;
    bool complete;
    bool format_error;
    int64_t started_us;
    uint32_t first_audio_ms;
} tts_state_t;

static bool tts_stop(void *context)
{
    const tts_state_t *state = (const tts_state_t *)context;
    return state->complete || state->format_error;
}

/* Ark 的一行就是整句音频：实测 13656 个 base64 字符 ≈ 10KB PCM，
 * 而解码缓冲只有 4KB，一次性解必然 INVALID_SIZE。这里按 4 的整数倍切块，
 * 每块解出来立刻写进 I2S，内存占用与句子长短无关。
 *
 * 切在 4 字符的整数倍上很重要：base64 每 4 字符对应 3 字节，
 * 切在别处会把一组三元组劈开，后续每块都要带着残片重新对齐。 */
static esp_err_t tts_feed_base64(tts_state_t *state, const char *source, size_t text_len)
{
    esp_err_t err = ESP_OK;
    size_t offset = 0;
    while (offset < text_len && err == ESP_OK) {
        /* 缓冲首字节留给上一块剩下的半个样本；之前漏了这一步拷贝，
         * 奇数长度的块之后音频会错位一个字节。 */
        const size_t head = state->pending_len;
        if (head > 0) state->decode[0] = state->pending[0];
        const size_t room = state->decode_capacity - head;
        const size_t quads = room / 4;
        if (quads == 0) return ESP_ERR_INVALID_SIZE;
        size_t take = text_len - offset;
        if (take > quads * 4) take = quads * 4;
        const int decoded = cloud_base64_decode(source + offset, take, state->decode + head, room);
        if (decoded < 0) return ESP_ERR_INVALID_SIZE;
        offset += take;

        const size_t total = head + (size_t)decoded;
        const size_t even = total & ~(size_t)1;
        if (even > 0) {
            err = audio_test_play_stream_write(state->decode, even, NULL, NULL);
            if (err != ESP_OK) return err;
            state->played += even;
            if (state->first_audio_ms == 0) {
                state->first_audio_ms =
                    (uint32_t)((esp_timer_get_time() - state->started_us) / 1000);
            }
        }
        state->pending_len = total - even;
        if (state->pending_len > 0) state->pending[0] = state->decode[even];
    }
    return err;
}

static esp_err_t tts_line(const char *line, size_t length, void *context)
{
    tts_state_t *state = (tts_state_t *)context;
    if (state->complete) return ESP_OK;
    if (length > 5 && strncmp(line, "data:", 5) == 0) {
        line += 5;
        length -= 5;
        while (length > 0 && (*line == ' ' || *line == '\t')) {
            line++;
            length--;
        }
    }
    if (length == 0) return ESP_OK;
    if (line[0] == ':' || (length > 6 && strncmp(line, "event:", 6) == 0)) return ESP_OK;

    cJSON *root = cJSON_Parse(line);
    if (root == NULL) {
        ESP_LOGW(TAG, "TTS_LINE_INVALID bytes=%u", (unsigned)length);
        return ESP_OK; /* 单行坏掉不该终结整段语音 */
    }
    esp_err_t err = ESP_OK;
    const cJSON *code = cJSON_GetObjectItemCaseSensitive(root, "code");
    const int code_value = cJSON_IsNumber(code) ? (int)code->valuedouble : -1;
    if (code_value == TTS_ARK_COMPLETE) {
        state->complete = true;
        cJSON_Delete(root);
        return ESP_OK;
    }
    if (code_value != 0) {
        state->service_code = code_value;
        ESP_LOGE(TAG, "TTS_SERVICE_ERROR code=%d", code_value);
        cJSON_Delete(root);
        return ESP_ERR_INVALID_RESPONSE;
    }
    const cJSON *data = cJSON_GetObjectItemCaseSensitive(root, "data");
    if (cJSON_IsString(data) && data->valuestring != NULL && data->valuestring[0] != '\0') {
        const size_t text_len = strlen(data->valuestring);
        err = tts_feed_base64(state, data->valuestring, text_len);
        if (err != ESP_OK) {
            ESP_LOGE(TAG, "TTS_DECODE_FAILED chars=%u rc=%s", (unsigned)text_len,
                     esp_err_to_name(err));
        }
    }
    cJSON_Delete(root);
    return err;
}

esp_err_t cloud_tts_speak(const char *text, size_t length, cloud_tts_result_t *out)
{
    if (out != NULL) memset(out, 0, sizeof(*out));
    if (text == NULL || length == 0) return ESP_ERR_INVALID_ARG;
    if (length > CLOUD_TTS_MAX_TEXT) length = CLOUD_TTS_MAX_TEXT;

    device_config_t config;
    device_config_snapshot(&config);
    if (config.tts_url[0] == '\0' || config.tts_key[0] == '\0') {
        ESP_LOGW(TAG, "TTS_NOT_CONFIGURED");
        return ESP_ERR_INVALID_STATE;
    }
    if (!cloud_time_ready()) {
        ESP_LOGW(TAG, "TTS_NO_TIME");
        return ESP_ERR_INVALID_STATE;
    }

    const size_t escaped_capacity = cloud_json_escaped_bound(length);
    char *escaped = heap_caps_malloc(escaped_capacity, MALLOC_CAP_8BIT);
    if (escaped == NULL) return ESP_ERR_NO_MEM;
    const size_t escaped_length = cloud_json_escape(text, length, escaped, escaped_capacity);
    if (escaped_length == 0) {
        heap_caps_free(escaped);
        return ESP_ERR_INVALID_SIZE;
    }

    const char *voice = config.tts_voice[0] != '\0' ? config.tts_voice : "zh_female_vv_uranus_bigtts";
    const size_t body_capacity = escaped_length + strlen(voice) + 200;
    char *body = heap_caps_malloc(body_capacity, MALLOC_CAP_8BIT);
    if (body == NULL) {
        heap_caps_free(escaped);
        return ESP_ERR_NO_MEM;
    }
    const int body_length = snprintf(body, body_capacity,
        "{\"req_params\":{\"text\":\"%s\",\"speaker\":\"%s\","
        "\"audio_params\":{\"format\":\"pcm\",\"sample_rate\":16000}}}",
        escaped, voice);
    heap_caps_free(escaped);
    if (body_length <= 0 || (size_t)body_length >= body_capacity) {
        heap_caps_free(body);
        return ESP_ERR_INVALID_SIZE;
    }

    uint8_t *decode = cloud_heap_alloc(TTS_DECODE_BUFFER);
    if (decode == NULL) {
        heap_caps_free(body);
        return ESP_ERR_NO_MEM;
    }

    /* 唤醒采集是单次 20 秒的长调用，期间一直持有 audio_test 的操作锁，
     * 不让出来 play_stream_begin 必然返回 INVALID_STATE。 */
    if (!wake_service_audio_yield(3000)) {
        ESP_LOGW(TAG, "TTS_YIELD_TIMEOUT");
        heap_caps_free(decode);
        heap_caps_free(body);
        return ESP_ERR_INVALID_STATE;
    }
    const esp_err_t begin_err = audio_test_play_stream_begin();
    if (begin_err != ESP_OK) {
        ESP_LOGW(TAG, "TTS_AUDIO_BUSY rc=%s", esp_err_to_name(begin_err));
        wake_service_audio_reclaim();
        heap_caps_free(decode);
        heap_caps_free(body);
        return begin_err;
    }

    char authorization[128];
    snprintf(authorization, sizeof(authorization), "%s", config.tts_key);
    const char *resource = config.tts_resource[0] != '\0' ? config.tts_resource : "seed-tts-2.0";

    tts_state_t state = {.decode = decode, .decode_capacity = TTS_DECODE_BUFFER,
                         .started_us = esp_timer_get_time()};
    cloud_http_request_t request = {
        .url = config.tts_url,
        .auth_header = "X-Api-Key",
        .auth_value = authorization,
        .extra_header = "X-Api-Resource-Id",
        .extra_value = resource,
        .body = body,
        .body_len = (size_t)body_length,
        .timeout_ms = 20000,
    };

    s_calls++;
    cloud_http_result_t http = {0};
    esp_err_t err = cloud_http_post_lines(&request, tts_line, tts_stop, &state, &http);
    /* 不论成败都要收尾，否则 s_operation_active 会一直占着音频。 */
    const esp_err_t end_err = audio_test_play_stream_end();
    wake_service_audio_reclaim();
    heap_caps_free(decode);
    heap_caps_free(body);

    if (err == ESP_OK && !state.complete) {
        /* 没有终止帧就断流：可能是服务端提前关闭，也可能是网关截断。
         * 已经播出去的部分算数，但要如实标记为失败。 */
        ESP_LOGW(TAG, "TTS_NO_TERMINAL status=%d played=%u", http.status, (unsigned)state.played);
        err = ESP_ERR_INVALID_RESPONSE;
    }
    if (err == ESP_OK && end_err != ESP_OK) err = end_err;

    s_bytes = (uint32_t)state.played;
    s_first_ms = state.first_audio_ms;
    if (out != NULL) {
        out->pcm_bytes = state.played;
        out->first_audio_ms = state.first_audio_ms;
        out->total_ms = http.elapsed_ms;
        out->status = http.status;
        out->service_code = state.service_code;
    }
    if (err != ESP_OK) {
        s_failures++;
        ESP_LOGE(TAG, "TTS_FAILED rc=%s status=%d code=%d elapsed_ms=%u", esp_err_to_name(err),
                 http.status, state.service_code, (unsigned)http.elapsed_ms);
        return err;
    }
    ESP_LOGI(TAG, "TTS_OK pcm_bytes=%u first_audio_ms=%u total_ms=%u", (unsigned)state.played,
             (unsigned)state.first_audio_ms, (unsigned)http.elapsed_ms);
    return ESP_OK;
}

void cloud_tts_selftest(const char *text)
{
    if (text == NULL || text[0] == '\0') {
        printf("CLOUD_TTS ok=0 error=missing_text\n");
        return;
    }
    cloud_tts_result_t result;
    const esp_err_t err = cloud_tts_speak(text, strlen(text), &result);
    printf("CLOUD_TTS ok=%d error=%s pcm_bytes=%u first_audio_ms=%u total_ms=%u status=%d code=%d\n",
           err == ESP_OK ? 1 : 0, esp_err_to_name(err), (unsigned)result.pcm_bytes,
           (unsigned)result.first_audio_ms, (unsigned)result.total_ms, result.status,
           result.service_code);
}

void cloud_tts_report(void)
{
    printf("CLOUD_TTS calls=%u failures=%u last_pcm_bytes=%u last_first_audio_ms=%u\n",
           (unsigned)s_calls, (unsigned)s_failures, (unsigned)s_bytes, (unsigned)s_first_ms);
}
