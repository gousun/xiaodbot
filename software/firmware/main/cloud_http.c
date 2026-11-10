#include "cloud_http.h"

#include <stdio.h>
#include <string.h>

#include "esp_crt_bundle.h"
#include "esp_heap_caps.h"
#include "esp_http_client.h"
#include "esp_log.h"
#include "esp_timer.h"
#include "freertos/FreeRTOS.h"
#include "freertos/semphr.h"

static const char *TAG = "cloud_http";

/* 行缓冲的起点与上限。TTS 的响应是"一行一整句音频"，行有多长由服务端分句决定：
 * 实测短句每行几 KB，但长句单行能超过 32KB，硬顶在这里就会 HTTP_LINE_TOO_LONG，
 * 表现是"语音识别和思考都成功，最后一声不响"。所以缓冲从 32KB 起步按需翻倍，
 * 上限放到 256KB（PSRAM 有 4MB 余量，够一整句 10 秒音频的 base64）。 */
#define CLOUD_HTTP_LINE_MIN (32 * 1024)
#define CLOUD_HTTP_LINE_MAX (256 * 1024)
#define CLOUD_HTTP_READ_SLICE 1024
#define CLOUD_HTTP_ERROR_PREVIEW 120

static SemaphoreHandle_t s_lock;
static uint32_t s_requests;
static uint32_t s_failures;
static uint32_t s_lock_rejects;
static int32_t s_min_internal_free = -1;
static volatile bool s_abort;

void cloud_http_abort(void)
{
    s_abort = true;
}

static esp_err_t ensure_lock(void)
{
    if (s_lock != NULL) return ESP_OK;
    s_lock = xSemaphoreCreateMutex();
    return s_lock != NULL ? ESP_OK : ESP_ERR_NO_MEM;
}

esp_err_t cloud_http_init(void)
{
    return ensure_lock();
}

bool cloud_http_busy(void)
{
    if (s_lock == NULL) return false;
    if (xSemaphoreTake(s_lock, 0) != pdTRUE) return true;
    xSemaphoreGive(s_lock);
    return false;
}

static void note_internal_free(void)
{
    const size_t free_bytes = heap_caps_get_free_size(MALLOC_CAP_INTERNAL | MALLOC_CAP_8BIT);
    if (s_min_internal_free < 0 || (int32_t)free_bytes < s_min_internal_free) {
        s_min_internal_free = (int32_t)free_bytes;
    }
}

void *cloud_heap_alloc(size_t bytes)
{
    if (bytes == 0) return NULL;
    /* 云端缓冲都是一次性的、按请求分配的，放 PSRAM 不影响 DMA；
     * 内部 SRAM 留给 TLS 握手和音频，那才是真正抢不到会出故障的地方。 */
    void *pointer = heap_caps_malloc(bytes, MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);
    if (pointer == NULL) pointer = heap_caps_malloc(bytes, MALLOC_CAP_8BIT);
    return pointer;
}

typedef struct {
    esp_http_client_handle_t client;
    size_t written;
} emit_state_t;

static esp_err_t http_emit(void *context, const char *data, size_t length)
{
    emit_state_t *state = (emit_state_t *)context;
    if (state == NULL || state->client == NULL) return ESP_ERR_INVALID_STATE;
    size_t offset = 0;
    while (offset < length) {
        const size_t remaining = length - offset;
        const int slice = remaining > 8192 ? 8192 : (int)remaining;
        const int written = esp_http_client_write(state->client, data + offset, slice);
        if (written <= 0) {
            ESP_LOGE(TAG, "HTTP_WRITE_FAILED offset=%u total=%u", (unsigned)offset,
                     (unsigned)length);
            return ESP_ERR_INVALID_RESPONSE;
        }
        offset += (size_t)written;
    }
    state->written += offset;
    return ESP_OK;
}

static void apply_headers(esp_http_client_handle_t client, const cloud_http_request_t *request)
{
    const char *content_type = request->content_type != NULL ? request->content_type
                                                             : "application/json";
    esp_http_client_set_header(client, "Content-Type", content_type);
    esp_http_client_set_header(client, "Accept", "application/json, text/event-stream");
    esp_http_client_set_header(client, "Accept-Encoding", "identity");
    if (request->auth_header != NULL && request->auth_value != NULL) {
        esp_http_client_set_header(client, request->auth_header, request->auth_value);
    }
    if (request->extra_header != NULL && request->extra_value != NULL) {
        esp_http_client_set_header(client, request->extra_header, request->extra_value);
    }
}

static esp_err_t map_transport_error(esp_err_t raw)
{
    /* esp_http_client 把 TLS 失败、DNS 失败、超时都折成 ESP_FAIL，
     * 这里不再细分（状态帧只需要知道“这次外呼失败”），但日志保留原始码。 */
    return raw == ESP_OK ? ESP_OK : ESP_ERR_INVALID_RESPONSE;
}

esp_err_t cloud_http_post(const cloud_http_request_t *request, size_t body_length,
                          cloud_http_body_fn_t write_body, void *write_context,
                          cloud_http_chunk_fn_t on_chunk, void *chunk_context,
                          cloud_http_result_t *out)
{
    if (out != NULL) memset(out, 0, sizeof(*out));
    if (request == NULL || request->url == NULL || request->url[0] == '\0') {
        return ESP_ERR_INVALID_ARG;
    }
    if (body_length > CLOUD_HTTP_MAX_BODY) {
        ESP_LOGE(TAG, "HTTP_BODY_TOO_LARGE bytes=%u", (unsigned)body_length);
        return ESP_ERR_INVALID_SIZE;
    }
    if (write_body == NULL && request->body != NULL) body_length = request->body_len;
    const esp_err_t lock_err = ensure_lock();
    if (lock_err != ESP_OK) return lock_err;
    if (xSemaphoreTake(s_lock, pdMS_TO_TICKS(45000)) != pdTRUE) {
        s_lock_rejects++;
        ESP_LOGW(TAG, "HTTP_BUSY rejected=1");
        return ESP_ERR_INVALID_STATE;
    }

    esp_err_t err = ESP_OK;
    esp_http_client_handle_t client = NULL;
    const int64_t started = esp_timer_get_time();
    s_abort = false;
    note_internal_free();
    const size_t internal_free = heap_caps_get_free_size(MALLOC_CAP_INTERNAL | MALLOC_CAP_8BIT);
    if (internal_free < CLOUD_HTTP_MIN_INTERNAL_FREE) {
        ESP_LOGE(TAG, "HTTP_LOW_MEMORY internal_free=%u need=%u", (unsigned)internal_free,
                 (unsigned)CLOUD_HTTP_MIN_INTERNAL_FREE);
        err = ESP_ERR_NO_MEM;
        goto done;
    }

    esp_http_client_config_t config = {
        .url = request->url,
        .method = HTTP_METHOD_POST,
        .crt_bundle_attach = esp_crt_bundle_attach,
        .timeout_ms = request->timeout_ms != 0 ? (int)request->timeout_ms
                                               : CLOUD_HTTP_DEFAULT_TIMEOUT_MS,
        .buffer_size = 2048,
        .buffer_size_tx = 1024,
        .keep_alive_enable = false,
        .disable_auto_redirect = true,
        .user_agent = "spheribot-esp32s3/2.0",
    };
    client = esp_http_client_init(&config);
    if (client == NULL) {
        err = ESP_ERR_NO_MEM;
        goto done;
    }
    apply_headers(client, request);

    s_requests++;
    err = esp_http_client_open(client, (int)body_length);
    if (err != ESP_OK) {
        ESP_LOGE(TAG, "HTTP_OPEN_FAILED url_host_ok=1 rc=%s", esp_err_to_name(err));
        err = map_transport_error(err);
        goto done;
    }

    emit_state_t emit_state = {.client = client, .written = 0};
    if (write_body != NULL) {
        err = write_body(http_emit, &emit_state, write_context);
    } else if (request->body != NULL) {
        err = http_emit(&emit_state, request->body, body_length);
    }
    if (err != ESP_OK) goto done;
    if (emit_state.written != body_length) {
        ESP_LOGE(TAG, "HTTP_BODY_SHORT sent=%u expected=%u", (unsigned)emit_state.written,
                 (unsigned)body_length);
        err = ESP_ERR_INVALID_SIZE;
        goto done;
    }

    const int64_t declared = esp_http_client_fetch_headers(client);
    if (declared < 0) {
        ESP_LOGE(TAG, "HTTP_HEADERS_FAILED");
        err = ESP_ERR_INVALID_RESPONSE;
        goto done;
    }
    const int status = esp_http_client_get_status_code(client);
    if (out != NULL) out->status = status;

    if (status < 200 || status >= 300) {
        char preview[CLOUD_HTTP_ERROR_PREVIEW + 1];
        const int read = esp_http_client_read(client, preview, CLOUD_HTTP_ERROR_PREVIEW);
        preview[read > 0 ? read : 0] = '\0';
        for (int index = 0; index < read; ++index) {
            if (preview[index] == '\n' || preview[index] == '\r') preview[index] = ' ';
        }
        ESP_LOGE(TAG, "HTTP_STATUS status=%d body=%s", status, preview);
        s_failures++;
        err = ESP_ERR_INVALID_RESPONSE;
        goto done;
    }

    uint8_t buffer[CLOUD_HTTP_READ_SLICE];
    size_t total = 0;
    while (true) {
        if (s_abort) {
            if (out != NULL) out->stopped_early = true;
            break;
        }
        const int read = esp_http_client_read(client, (char *)buffer, sizeof(buffer));
        if (read < 0) {
            ESP_LOGE(TAG, "HTTP_READ_FAILED after=%u", (unsigned)total);
            s_failures++;
            err = ESP_ERR_INVALID_RESPONSE;
            break;
        }
        if (read == 0) {
            if (!esp_http_client_is_complete_data_received(client)) {
                ESP_LOGW(TAG, "HTTP_READ_INCOMPLETE after=%u", (unsigned)total);
            }
            break;
        }
        total += (size_t)read;
        if (on_chunk != NULL) {
            const esp_err_t chunk_err = on_chunk((const char *)buffer, (size_t)read, chunk_context);
            if (chunk_err != ESP_OK) {
                s_failures++;
                err = chunk_err;
                break;
            }
        }
        if (on_chunk == NULL && total > CLOUD_HTTP_MAX_RESPONSE) {
            err = ESP_ERR_INVALID_SIZE;
            break;
        }
    }
    if (out != NULL) out->bytes = total;

done:
    if (client != NULL) esp_http_client_cleanup(client);
    note_internal_free();
    if (out != NULL) {
        out->elapsed_ms = (uint32_t)((esp_timer_get_time() - started) / 1000);
    }
    xSemaphoreGive(s_lock);
    if (err != ESP_OK) {
        ESP_LOGW(TAG, "HTTP_DONE error=%s elapsed_ms=%u", esp_err_to_name(err),
                 out != NULL ? (unsigned)out->elapsed_ms : 0u);
    }
    return err;
}

typedef struct {
    const char *body;
    size_t length;
} buffered_body_t;

static esp_err_t emit_buffered(cloud_http_emit_fn_t emit, void *emit_context, void *context)
{
    const buffered_body_t *body = (const buffered_body_t *)context;
    if (emit == NULL || body == NULL) return ESP_ERR_INVALID_ARG;
    if (body->length == 0) return ESP_OK;
    return emit(emit_context, body->body, body->length);
}

typedef struct {
    char *buffer;
    size_t capacity;
    size_t used;
    bool truncated;
} collect_state_t;

static esp_err_t collect_chunk(const char *data, size_t length, void *context)
{
    collect_state_t *state = (collect_state_t *)context;
    const size_t room = state->capacity > 0 ? state->capacity - 1 - state->used : 0;
    const size_t take = length < room ? length : room;
    if (take > 0) {
        memcpy(state->buffer + state->used, data, take);
        state->used += take;
    }
    if (take < length) state->truncated = true;
    return ESP_OK;
}

esp_err_t cloud_http_post_to_buffer(const cloud_http_request_t *request, size_t body_length,
                                    cloud_http_body_fn_t write_body, void *write_context,
                                    char *response, size_t capacity, cloud_http_result_t *out)
{
    if (response == NULL || capacity == 0) return ESP_ERR_INVALID_ARG;
    response[0] = '\0';
    collect_state_t state = {.buffer = response, .capacity = capacity};
    const esp_err_t err = cloud_http_post(request, body_length, write_body, write_context,
                                          collect_chunk, &state, out);
    response[state.used] = '\0';
    if (out != NULL) out->truncated = state.truncated;
    if (err == ESP_OK && state.truncated) return ESP_ERR_INVALID_SIZE;
    return err;
}

esp_err_t cloud_http_post_buffered(const cloud_http_request_t *request, char *response,
                                   size_t capacity, cloud_http_result_t *out)
{
    buffered_body_t body = {.body = request != NULL ? request->body : NULL,
                            .length = request != NULL ? request->body_len : 0};
    /* 正文已经是一整块连续内存，emit_buffered 只是把它原样交回去；
     * 走 to_buffer 是为了让「响应收集」只有一份实现。 */
    return cloud_http_post_to_buffer(request, body.length,
                                     body.body != NULL ? emit_buffered : NULL, &body,
                                     response, capacity, out);
}

typedef struct {
    char *line;
    size_t used;
    size_t capacity;
    size_t max_capacity;
    bool overflow;
    cloud_http_line_fn_t on_line;
    cloud_http_stop_fn_t stop;
    void *context;
} lines_state_t;

/* 行装满了就翻倍，而不是直接判失败。返回 false 只代表到了硬上限，
 * 那时候再报 TOO_LONG 才是真的异常。 */
static bool grow_line(lines_state_t *state)
{
    if (state->capacity >= state->max_capacity) return false;
    size_t next = state->capacity * 2;
    if (next > state->max_capacity) next = state->max_capacity;
    char *grown = heap_caps_realloc(state->line, next, MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);
    if (grown == NULL) grown = heap_caps_realloc(state->line, next, MALLOC_CAP_8BIT);
    if (grown == NULL) return false;
    state->line = grown;
    state->capacity = next;
    return true;
}

static esp_err_t flush_line(lines_state_t *state)
{
    if (state->used == 0) return ESP_OK;
    size_t length = state->used;
    if (length > 0 && state->line[length - 1] == '\r') length--;
    state->line[length] = '\0';
    state->used = 0;
    if (length == 0) return ESP_OK;
    return state->on_line(state->line, length, state->context);
}

static esp_err_t lines_chunk(const char *data, size_t length, void *context)
{
    lines_state_t *state = (lines_state_t *)context;
    for (size_t index = 0; index < length; ++index) {
        const char character = data[index];
        if (character == '\n') {
            const esp_err_t err = flush_line(state);
            if (err != ESP_OK) return err;
            /* 终止帧之后服务端未必立刻断流，用 abort 让读循环干净退出。 */
            if (state->stop != NULL && state->stop(state->context)) {
                cloud_http_abort();
                return ESP_OK;
            }
            continue;
        }
        if (state->used + 1 >= state->capacity && !grow_line(state)) {
            state->overflow = true;
            return ESP_ERR_INVALID_SIZE;
        }
        state->line[state->used++] = character;
    }
    return ESP_OK;
}

esp_err_t cloud_http_post_lines(const cloud_http_request_t *request, cloud_http_line_fn_t on_line,
                                cloud_http_stop_fn_t stop, void *context,
                                cloud_http_result_t *out)
{
    if (on_line == NULL) return ESP_ERR_INVALID_ARG;
    if (out != NULL) memset(out, 0, sizeof(*out));

    /* 32KB 起步：TTS 的短句每条分片都在几 KB 级，长句再按需翻倍。
     * 优先放 PSRAM，避免 TLS 握手期间再向内部 RAM 要 32KB。 */
    lines_state_t state = {.max_capacity = CLOUD_HTTP_LINE_MAX, .on_line = on_line,
                           .stop = stop, .context = context};
    state.capacity = CLOUD_HTTP_LINE_MIN;
    state.line = heap_caps_malloc(state.capacity, MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);
    if (state.line == NULL) {
        state.line = heap_caps_malloc(state.capacity, MALLOC_CAP_8BIT);
    }
    if (state.line == NULL) {
        ESP_LOGE(TAG, "HTTP_LINE_BUFFER_FAILED bytes=%u", (unsigned)state.capacity);
        return ESP_ERR_NO_MEM;
    }

    esp_err_t err = cloud_http_post(request, request->body_len, NULL, NULL, lines_chunk, &state,
                                    out);
    /* 正常读完时，最后一行可能没有换行结尾，补交一次。 */
    if (err == ESP_OK && out != NULL && !out->stopped_early) {
        const esp_err_t flush_err = flush_line(&state);
        if (flush_err != ESP_OK) err = flush_err;
    }
    if (err == ESP_ERR_INVALID_SIZE && state.overflow) {
        ESP_LOGE(TAG, "HTTP_LINE_TOO_LONG capacity=%u", (unsigned)state.capacity);
    }
    heap_caps_free(state.line);
    return err;
}

void cloud_http_report(void)
{
    printf("CLOUD_HTTP requests=%u failures=%u lock_rejects=%u min_internal_free=%ld busy=%d\n",
           (unsigned)s_requests, (unsigned)s_failures, (unsigned)s_lock_rejects,
           (long)s_min_internal_free, cloud_http_busy() ? 1 : 0);
}
