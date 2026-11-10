#include "cloud_asr.h"

#include <stdlib.h>
#include <stdio.h>
#include <string.h>

#include "audio_test.h"
#include "hardware_config.h"
#include "cJSON.h"
#include "cloud_base64.h"
#include "cloud_http.h"
#include "cloud_time.h"
#include "device_config.h"
#include "esp_heap_caps.h"
#include "esp_log.h"
#include "esp_timer.h"
#include "wake_service.h"

static const char *TAG = "cloud_asr";

#define ASR_WAV_HEADER 44
/* 3072 字节按 3 的倍数分块编码后是 4096 字符，再加结尾 NUL 要 4097。
 * 缓冲原来正好 4096，每块都编码失败，变成"录到了音但请求发不出去"。 */
#define ASR_SCRATCH 4200
#define ASR_RESPONSE_MAX 4096
#define ASR_TEXT_MAX 512

static uint32_t s_calls;
static uint32_t s_failures;
static uint32_t s_last_ms;
static uint32_t s_last_peak;

static void wav_header(uint8_t *out, size_t pcm_bytes)
{
    const uint32_t sample_rate = 16000;
    const uint16_t channels = 1;
    const uint16_t bits = 16;
    const uint32_t byte_rate = sample_rate * channels * bits / 8;
    const uint16_t block_align = channels * bits / 8;
    const uint32_t data_bytes = (uint32_t)pcm_bytes;

    memcpy(out + 0, "RIFF", 4);
    uint32_t riff = 36 + data_bytes;
    memcpy(out + 4, &riff, 4);
    memcpy(out + 8, "WAVE", 4);
    memcpy(out + 12, "fmt ", 4);
    uint32_t fmt_size = 16;
    memcpy(out + 16, &fmt_size, 4);
    uint16_t format = 1; /* PCM */
    memcpy(out + 20, &format, 2);
    memcpy(out + 22, &channels, 2);
    memcpy(out + 24, &sample_rate, 4);
    memcpy(out + 28, &byte_rate, 4);
    memcpy(out + 32, &block_align, 2);
    memcpy(out + 34, &bits, 2);
    memcpy(out + 36, "data", 4);
    memcpy(out + 40, &data_bytes, 4);
}

static uint32_t peak_amplitude(const uint8_t *pcm, size_t bytes)
{
    const int16_t *samples = (const int16_t *)pcm;
    const size_t count = bytes / sizeof(int16_t);
    int32_t peak = 0;
    for (size_t index = 0; index < count; ++index) {
        int32_t value = samples[index];
        if (value < 0) value = -value;
        if (value > peak) peak = value;
    }
    return (uint32_t)peak;
}

typedef struct {
    const uint8_t *pcm;
    size_t pcm_len;
    const char *prefix;
    const char *suffix;
    char *scratch;
    size_t scratch_capacity;
} asr_body_t;

static esp_err_t asr_body_emit(cloud_http_emit_fn_t emit, void *emit_context, void *context)
{
    asr_body_t *body = (asr_body_t *)context;
    esp_err_t err = emit(emit_context, body->prefix, strlen(body->prefix));
    if (err != ESP_OK) return err;
    /* 每次编码 3072 字节（3 的整数倍），只有最后一块可能带 '=' 填充，
     * 否则中间出现填充位会让服务端解出的 PCM 缺字节。 */
    const size_t step = 3072;
    for (size_t offset = 0; offset < body->pcm_len; offset += step) {
        size_t chunk = body->pcm_len - offset;
        if (chunk > step) chunk = step;
        const size_t encoded = cloud_base64_encode(body->pcm + offset, chunk, body->scratch,
                                                  body->scratch_capacity);
        if (encoded == 0) return ESP_ERR_INVALID_SIZE;
        err = emit(emit_context, body->scratch, encoded);
        if (err != ESP_OK) return err;
    }
    return emit(emit_context, body->suffix, strlen(body->suffix));
}

static bool extract_text(const char *json, char *out, size_t capacity, size_t *text_length)
{
    cJSON *root = cJSON_Parse(json);
    if (root == NULL) return false;
    bool ok = false;
    const cJSON *choices = cJSON_GetObjectItemCaseSensitive(root, "choices");
    const cJSON *first = cJSON_IsArray(choices) ? cJSON_GetArrayItem(choices, 0) : NULL;
    const cJSON *message = first != NULL ? cJSON_GetObjectItemCaseSensitive(first, "message") : NULL;
    const cJSON *content = message != NULL ? cJSON_GetObjectItemCaseSensitive(message, "content")
                                           : NULL;
    if (cJSON_IsString(content) && content->valuestring != NULL) {
        const char *start = content->valuestring;
        while (*start == ' ' || *start == '\t' || *start == '\r' || *start == '\n') ++start;
        size_t length = strlen(start);
        while (length > 0 && (start[length - 1] == ' ' || start[length - 1] == '\t' ||
                              start[length - 1] == '\r' || start[length - 1] == '\n')) {
            length--;
        }
        if (length > 0 && length + 1 <= capacity) {
            memcpy(out, start, length);
            out[length] = '\0';
            if (text_length != NULL) *text_length = length;
            ok = true;
        } else if (length > 0) {
            /* 超长时截断并仍然接受：宁可回一句残缺的话，也比整轮丢掉好。 */
            const size_t take = capacity - 1;
            memcpy(out, start, take);
            out[take] = '\0';
            if (text_length != NULL) *text_length = take;
            ok = true;
        }
    }
    cJSON_Delete(root);
    return ok;
}

/* 把已经拿到的 PCM 打上 WAV 头后发出去。
 * 独立模式的会话在唤醒瞬间就把音频录好了（还带着唤醒词的尾巴），
 * 所以录音和上传必须能分开——这个函数就是那条分界线。 */
static esp_err_t transcribe_pcm(const uint8_t *pcm, size_t pcm_bytes, char *text,
                                size_t capacity, cloud_asr_result_t *out)
{
    if (out != NULL) memset(out, 0, sizeof(*out));
    if (text == NULL || capacity < 8) return ESP_ERR_INVALID_ARG;
    text[0] = '\0';
    if (pcm == NULL || pcm_bytes < 3200) return ESP_ERR_INVALID_ARG;

    device_config_t config;
    device_config_snapshot(&config);
    if (config.asr_url[0] == '\0' || config.asr_key[0] == '\0') {
        ESP_LOGW(TAG, "ASR_NOT_CONFIGURED");
        return ESP_ERR_INVALID_STATE;
    }
    if (!cloud_time_ready()) {
        ESP_LOGW(TAG, "ASR_NO_TIME");
        return ESP_ERR_INVALID_STATE;
    }

    const size_t wav_bytes = ASR_WAV_HEADER + pcm_bytes;
    uint8_t *wav = heap_caps_malloc(wav_bytes, MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);
    if (wav == NULL) {
        ESP_LOGE(TAG, "ASR_NO_BUFFER bytes=%u", (unsigned)wav_bytes);
        return ESP_ERR_NO_MEM;
    }
    wav_header(wav, pcm_bytes);
    memcpy(wav + ASR_WAV_HEADER, pcm, pcm_bytes);

    const uint32_t peak = peak_amplitude(pcm, pcm_bytes);
    s_last_peak = peak;
    if (out != NULL) {
        out->pcm_bytes = pcm_bytes;
        out->peak = peak;
    }
    if (peak < CLOUD_ASR_SILENCE_PEAK) {
        ESP_LOGW(TAG, "ASR_SILENCE peak=%u threshold=%u", (unsigned)peak,
                 (unsigned)CLOUD_ASR_SILENCE_PEAK);
        heap_caps_free(wav);
        return ESP_ERR_NOT_FOUND;
    }

    char *scratch = cloud_heap_alloc(ASR_SCRATCH);
    char *response = cloud_heap_alloc(ASR_RESPONSE_MAX);
    if (scratch == NULL || response == NULL) {
        if (scratch != NULL) heap_caps_free(scratch);
        if (response != NULL) heap_caps_free(response);
        heap_caps_free(wav);
        return ESP_ERR_NO_MEM;
    }

    char prefix[256];
    const int prefix_len = snprintf(prefix, sizeof(prefix),
        "{\"model\":\"%s\",\"messages\":[{\"role\":\"user\",\"content\":[{\"type\":\"input_audio\","
        "\"input_audio\":{\"data\":\"",
        config.asr_model[0] != '\0' ? config.asr_model : "asr");
    static const char SUFFIX[] =
        "\",\"format\":\"wav\"}}]}],\"asr_options\":{\"language\":\"zh\"},\"stream\":false}";
    if (prefix_len <= 0 || (size_t)prefix_len >= sizeof(prefix)) {
        heap_caps_free(scratch);
        heap_caps_free(response);
        heap_caps_free(wav);
        return ESP_ERR_INVALID_SIZE;
    }

    char authorization[128];
    snprintf(authorization, sizeof(authorization), "Bearer %s", config.asr_key);

    asr_body_t body = {.pcm = wav, .pcm_len = wav_bytes, .prefix = prefix, .suffix = SUFFIX,
                       .scratch = scratch, .scratch_capacity = ASR_SCRATCH};
    const size_t body_len = (size_t)prefix_len + cloud_base64_encoded_length(wav_bytes) +
                            strlen(SUFFIX);

    cloud_http_request_t request = {
        .url = config.asr_url,
        .auth_header = "Authorization",
        .auth_value = authorization,
        .body = NULL,
        .body_len = body_len,
        .timeout_ms = 30000,
    };

    s_calls++;
    cloud_http_result_t http = {0};
    const int64_t request_started = esp_timer_get_time();
    esp_err_t err = cloud_http_post_to_buffer(&request, body_len, asr_body_emit, &body, response,
                                              ASR_RESPONSE_MAX, &http);
    const uint32_t request_ms = (uint32_t)((esp_timer_get_time() - request_started) / 1000);
    s_last_ms = request_ms;
    if (out != NULL) {
        out->status = http.status;
        out->request_ms = request_ms;
    }
    heap_caps_free(scratch);
    heap_caps_free(wav);

    if (err != ESP_OK) {
        ESP_LOGE(TAG, "ASR_REQUEST_FAILED rc=%s status=%d elapsed_ms=%u", esp_err_to_name(err),
                 http.status, (unsigned)request_ms);
        s_failures++;
        heap_caps_free(response);
        return err;
    }

    size_t text_length = 0;
    const bool parsed = extract_text(response, text, capacity, &text_length);
    heap_caps_free(response);
    if (!parsed) {
        ESP_LOGW(TAG, "ASR_EMPTY_TEXT status=%d", http.status);
        s_failures++;
        return ESP_ERR_NOT_FOUND;
    }
    ESP_LOGI(TAG, "ASR_OK chars=%u pcm_bytes=%u request_ms=%u peak=%u", (unsigned)text_length,
             (unsigned)pcm_bytes, (unsigned)request_ms, (unsigned)peak);
    return ESP_OK;
}

esp_err_t cloud_asr_transcribe_pcm(const uint8_t *pcm, size_t pcm_bytes, char *text,
                                   size_t capacity, cloud_asr_result_t *out)
{
    return transcribe_pcm(pcm, pcm_bytes, text, capacity, out);
}

esp_err_t cloud_asr_transcribe(uint32_t duration_ms, char *text, size_t capacity,
                               cloud_asr_result_t *out)
{
    if (out != NULL) memset(out, 0, sizeof(*out));
    if (text == NULL || capacity < 8) return ESP_ERR_INVALID_ARG;
    text[0] = '\0';

    device_config_t config;
    device_config_snapshot(&config);
    if (config.asr_url[0] == '\0' || config.asr_key[0] == '\0') {
        ESP_LOGW(TAG, "ASR_NOT_CONFIGURED");
        return ESP_ERR_INVALID_STATE;
    }

    if (duration_ms < CLOUD_ASR_MIN_MS) duration_ms = CLOUD_ASR_MIN_MS;
    if (duration_ms > CLOUD_ASR_MAX_MS) duration_ms = CLOUD_ASR_MAX_MS;
    /* 每秒 16000 样本 × 2 字节。这里原来写成 (16 * 2)，等于每秒 32 字节，
     * 7.5 秒只采到 240 字节（约 7ms），转写自然是空的。 */
    const size_t pcm_bytes = (size_t)AUDIO_SAMPLE_RATE * sizeof(int16_t) * duration_ms / 1000;

    uint8_t *pcm = heap_caps_malloc(pcm_bytes, MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);
    if (pcm == NULL) {
        ESP_LOGE(TAG, "ASR_NO_BUFFER bytes=%u", (unsigned)pcm_bytes);
        return ESP_ERR_NO_MEM;
    }
    const int64_t capture_started = esp_timer_get_time();
    /* 唤醒采集占着 audio_test，先让它退出去，否则这里只会拿到 INVALID_STATE。 */
    if (!wake_service_audio_yield(3000)) {
        ESP_LOGW(TAG, "ASR_YIELD_TIMEOUT");
        heap_caps_free(pcm);
        return ESP_ERR_INVALID_STATE;
    }
    esp_err_t err = audio_test_capture_mono(pcm, pcm_bytes, NULL, NULL);
    const uint32_t capture_ms = (uint32_t)((esp_timer_get_time() - capture_started) / 1000);
    /* 录完立刻还回去：后面的转写是网络活，不需要占着麦克风。 */
    wake_service_audio_reclaim();
    if (err != ESP_OK) {
        ESP_LOGE(TAG, "ASR_CAPTURE_FAILED rc=%s", esp_err_to_name(err));
        audio_test_report();
        heap_caps_free(pcm);
        s_failures++;
        return err;
    }
    err = transcribe_pcm(pcm, pcm_bytes, text, capacity, out);
    /* transcribe_pcm 会 memset(out)，所以 capture_ms 必须在它返回后再写。 */
    if (out != NULL) out->capture_ms = capture_ms;
    heap_caps_free(pcm);
    return err;
}

void cloud_asr_selftest(uint32_t duration_ms)
{
    char text[ASR_TEXT_MAX];
    cloud_asr_result_t result;
    const esp_err_t err = cloud_asr_transcribe(duration_ms, text, sizeof(text), &result);
    if (err == ESP_OK) {
        printf("CLOUD_ASR ok=1 ms=%u chars=%u peak=%u text=%s\n", (unsigned)result.request_ms,
               (unsigned)strlen(text), (unsigned)result.peak, text);
        return;
    }
    printf("CLOUD_ASR ok=0 error=%s status=%d capture_ms=%u peak=%u\n", esp_err_to_name(err),
           result.status, (unsigned)result.capture_ms, (unsigned)result.peak);
}

void cloud_asr_report(void)
{
    printf("CLOUD_ASR calls=%u failures=%u last_request_ms=%u last_peak=%u\n", (unsigned)s_calls,
           (unsigned)s_failures, (unsigned)s_last_ms, (unsigned)s_last_peak);
}
