#include "voice_service.h"
#include "voice_stream_config.h"

#include <inttypes.h>
#include <stdatomic.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/time.h>

#include "audio_test.h"
#include "device_control.h"
#include "esp_heap_caps.h"
#include "esp_log.h"
#include "esp_psram.h"
#include "esp_random.h"
#include "esp_timer.h"
#include "network_service.h"
#include "wake_service.h"
#include "task_layout.h"
#include "freertos/FreeRTOS.h"
#include "freertos/queue.h"
#include "freertos/semphr.h"
#include "freertos/task.h"
#include "lwip/sockets.h"

#define VOICE_CAPTURE_MAX_MS 8000U
#define VOICE_AUTO_CAPTURE_MAX_MS 20000U
#define VOICE_PCM_MAX_BYTES 1280000U
#define VOICE_CAPTURE_MAX_BYTES (VOICE_CAPTURE_MAX_MS * 16U * 2U)
#define VOICE_RECV_CHUNK_BYTES 2048U
#define VOICE_HTTP_TIMEOUT_MS 30000U
#define VOICE_WORKER_STACK 8192U
#define VOICE_RX_WORKER_STACK 6144U
#define VOICE_INTERNAL_CAPTURE_FALLBACK_MAX 256000U
#define VOICE_INTERNAL_PLAYBACK_FALLBACK_MAX 128000U
#define VOICE_STREAM_SLOT_SIZE VOICE_STREAM_MAX_PCM_CHUNK_BYTES
_Static_assert(VOICE_STREAM_SLOT_SIZE <= UINT16_MAX, "slot byte count must fit its metadata");
#define VOICE_STREAM_FALLBACK_SLOTS 2U
#define VOICE_STREAM_MAX_BYTES VOICE_PCM_MAX_BYTES
#define VOICE_STREAM_IDLE_TIMEOUT_MS 10000U
#define VOICE_STREAM_TOTAL_TIMEOUT_MS 90000U
/* Start with 1.5 s of PCM. Short replies still start at EOS; a full fallback
 * pool also starts immediately so it can never wait for impossible capacity. */
#define VOICE_STREAM_RX_TIMEOUT_MS 250U
/* A partial TCP body may span a radio scheduling gap. Still require the full
 * chunk before ACK, with a finite deadline and cancellation checked per read. */
#define VOICE_STREAM_RX_DEADLINE_MS 6000U
#define VOICE_STREAM_RX_QUEUE_DEPTH 32U

/* R19-A bounded chunk-receive diagnostics: numbers only (no token/PCM/body).
 * ``stage`` is a fixed enum: 1 receive, 2 accept, 3 ack. ``err`` is the raw
 * esp_err_t / httpd_req_recv return code. This is what makes a failed chunk
 * self-identifying on the next occurrence. */
typedef struct {
    uint32_t seq;
    uint32_t expected_bytes;
    uint32_t received_bytes;
    uint32_t timeouts;
    uint32_t stage;
    int32_t err;
    uint32_t content_len;
    uint32_t valid;
} stream_rx_diag_t;

static stream_rx_diag_t s_stream_rx_diag;

#define VOICE_STREAM_DISCARD_BUFFER_BYTES 512U

typedef enum {
    VOICE_JOB_CAPTURE,
    VOICE_JOB_PLAY,
    VOICE_JOB_CAPTURE_STREAM,
    VOICE_JOB_CAPTURE_AUTO,
    VOICE_JOB_STREAM_PLAYBACK,
} voice_job_kind_t;

typedef struct {
    voice_job_kind_t kind;
    httpd_req_t *request;
    uint32_t duration_ms;
    size_t pcm_bytes;
    uint32_t session_generation;
    uint32_t speech_wait_ms;
    char capture_id[33];
} voice_job_t;

typedef enum {
    STREAM_SLOT_FREE,
    STREAM_SLOT_RESERVED,
    STREAM_SLOT_QUEUED,
    STREAM_SLOT_WORKER,
} stream_slot_state_t;

typedef enum {
    STREAM_ITEM_CHUNK,
    STREAM_ITEM_END,
} stream_item_kind_t;

typedef struct {
    stream_item_kind_t kind;
    uint8_t slot;
} stream_item_t;

typedef struct {
    httpd_req_t *request;
    uint8_t slot;
    uint32_t session_generation;
    uint32_t seq;
    size_t pcm_bytes;
    bool reject_backpressure;
    size_t wire_bytes;
    bool mulaw;
    char stream_id[33];
} stream_rx_job_t;

static const char *TAG = "voice_service";
static QueueHandle_t s_jobs;
static SemaphoreHandle_t s_mutex;
static TaskHandle_t s_worker;
static TaskHandle_t s_rx_worker;
static QueueHandle_t s_stream_items;
static QueueHandle_t s_stream_rx_jobs;
static uint8_t *s_stream_pool;
static uint8_t s_stream_slot_count;
static stream_slot_state_t s_stream_slots[VOICE_STREAM_SLOT_COUNT];
static uint16_t s_stream_slot_bytes[VOICE_STREAM_SLOT_COUNT];
static _Atomic int s_stream_rx_fd = -1;
static _Atomic int s_capture_stream_fd = -1;
static bool s_started;
static bool s_audio_ready;
static bool s_busy;
static char s_phase[20] = "idle";
static _Atomic bool s_cancel_requested;
static bool s_stream_active;
static bool s_stream_producer_done;
static bool s_stream_rx_inflight;
static uint32_t s_stream_session_generation;
static char s_stream_id[33];
static uint32_t s_stream_expected_seq;
static int64_t s_stream_started_us;
static int64_t s_stream_last_activity_us;
static voice_stream_status_t s_stream_status;
static voice_capture_status_t s_capture_status;
static bool s_auto_capture_end_requested;
static char s_auto_capture_end_reason[12];
static _Atomic uint32_t s_auto_capture_bytes;

/* The RX worker and status readers share one mutex-protected snapshot.
 * Keep the identity check inside that same lock: late work for an older
 * stream must not publish diagnostics under a newer stream's status. */
static void stream_rx_diag_record(const stream_rx_job_t *job, uint32_t stage,
                                  esp_err_t err, uint32_t received,
                                  uint32_t timeouts)
{
    if (job == NULL || s_mutex == NULL ||
        xSemaphoreTake(s_mutex, portMAX_DELAY) != pdTRUE) return;
    if (job->session_generation == s_stream_session_generation &&
        strcmp(job->stream_id, s_stream_id) == 0) {
        s_stream_rx_diag.seq = job->seq;
        s_stream_rx_diag.expected_bytes = (uint32_t)job->wire_bytes;
        s_stream_rx_diag.received_bytes = received;
        s_stream_rx_diag.timeouts = timeouts;
        s_stream_rx_diag.stage = stage;
        s_stream_rx_diag.err = (int32_t)err;
        s_stream_rx_diag.content_len = (uint32_t)job->wire_bytes;
        s_stream_rx_diag.valid = 1;
    }
    xSemaphoreGive(s_mutex);
}

static bool is_cancelled(void *context)
{
    (void)context;
    return atomic_load_explicit(&s_cancel_requested, memory_order_acquire);
}

static void set_phase(const char *phase)
{
    if (s_mutex == NULL || xSemaphoreTake(s_mutex, pdMS_TO_TICKS(50)) != pdTRUE) return;
    snprintf(s_phase, sizeof(s_phase), "%s", phase != NULL ? phase : "idle");
    xSemaphoreGive(s_mutex);
}

static void send_json(httpd_req_t *request, int status, const char *json)
{
    if (request == NULL || json == NULL) return;
    httpd_resp_set_type(request, "application/json");
    if (status == 200) httpd_resp_set_status(request, "200 OK");
    else if (status == 400) httpd_resp_set_status(request, "400 Bad Request");
    else if (status == 409) httpd_resp_set_status(request, "409 Conflict");
    else if (status == 503) httpd_resp_set_status(request, "503 Service Unavailable");
    else httpd_resp_set_status(request, "500 Internal Server Error");
    (void)httpd_resp_sendstr(request, json);
}

static void send_job_error(httpd_req_t *request, int status, const char *stage,
                           esp_err_t err, bool cancelled)
{
    char json[192];
    snprintf(json, sizeof(json),
             "{\"ok\":false,\"stage\":\"%s\",\"rc\":\"%s\",\"cancelled\":%s}",
             stage != NULL ? stage : "unknown", esp_err_to_name(err),
             cancelled ? "true" : "false");
    send_json(request, status, json);
}

static uint8_t *alloc_pcm(size_t bytes, bool playback)
{
    uint8_t *buffer = NULL;
    if (esp_psram_is_initialized()) {
        buffer = heap_caps_malloc(bytes, MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);
        if (buffer != NULL) return buffer;
    }
    const size_t fallback_limit = playback ? VOICE_INTERNAL_PLAYBACK_FALLBACK_MAX :
                                             VOICE_INTERNAL_CAPTURE_FALLBACK_MAX;
    if (bytes <= fallback_limit) {
        return heap_caps_malloc(bytes, MALLOC_CAP_INTERNAL | MALLOC_CAP_8BIT);
    }
    return NULL;
}

static uint32_t fnv1a(const uint8_t *data, size_t length)
{
    uint32_t hash = UINT32_C(2166136261);
    for (size_t i = 0; i < length; ++i) {
        hash ^= data[i];
        hash *= UINT32_C(16777619);
    }
    return hash;
}

static void close_request(httpd_req_t *request)
{
    if (request == NULL) return;
    (void)httpd_sess_trigger_close(request->handle, httpd_req_to_sockfd(request));
}

static void interrupt_stream_rx(void)
{
    const int fd = atomic_load_explicit(&s_stream_rx_fd, memory_order_acquire);
    if (fd >= 0) (void)shutdown(fd, SHUT_RDWR);
    const int capture_fd = atomic_load_explicit(&s_capture_stream_fd, memory_order_acquire);
    if (capture_fd >= 0) (void)shutdown(capture_fd, SHUT_RDWR);
}

static void stream_set_error_locked(const char *error)
{
    if (s_stream_status.stream_error[0] == '\0' && error != NULL) {
        snprintf(s_stream_status.stream_error, sizeof(s_stream_status.stream_error),
                 "%s", error);
    }
}

static void stream_release_slot_locked(uint8_t slot)
{
    if (slot < s_stream_slot_count) {
        s_stream_slots[slot] = STREAM_SLOT_FREE;
        s_stream_slot_bytes[slot] = 0;
    }
}

static void stream_release_failed_rx_locked(const stream_rx_job_t *job)
{
    /* A failed body never reached the playback queue, so only its RX worker
     * can release this reserved slot. Playback cleanup intentionally skips
     * RESERVED slots until the in-flight receive is complete. Fence late jobs
     * so they can never release a newer stream's reservation. */
    if (job != NULL && !job->reject_backpressure &&
        job->session_generation == s_stream_session_generation &&
        strcmp(job->stream_id, s_stream_id) == 0 &&
        job->seq == s_stream_expected_seq && job->slot < s_stream_slot_count &&
        s_stream_slots[job->slot] == STREAM_SLOT_RESERVED) {
        stream_release_slot_locked(job->slot);
    }
}

static void stream_make_id(char output[33])
{
    static const char hex[] = "0123456789abcdef";
    uint8_t random[16];
    esp_fill_random(random, sizeof(random));
    for (size_t i = 0; i < sizeof(random); ++i) {
        output[i * 2] = hex[random[i] >> 4];
        output[i * 2 + 1] = hex[random[i] & 0x0f];
    }
    output[32] = '\0';
}

static void set_socket_timeout(httpd_req_t *request, int option,
                               const struct timeval *timeout)
{
    if (request == NULL || timeout == NULL) return;
    const int fd = httpd_req_to_sockfd(request);
    (void)setsockopt(fd, SOL_SOCKET, option, timeout, sizeof(*timeout));
}

static esp_err_t send_json_response(httpd_req_t *request, int status,
                                    const char *json)
{
    httpd_resp_set_type(request, "application/json");
    switch (status) {
    case 200: httpd_resp_set_status(request, "200 OK"); break;
    case 400: httpd_resp_set_status(request, "400 Bad Request"); break;
    case 409: httpd_resp_set_status(request, "409 Conflict"); break;
    case 429: httpd_resp_set_status(request, "429 Too Many Requests"); break;
    case 503: httpd_resp_set_status(request, "503 Service Unavailable"); break;
    default: httpd_resp_set_status(request, "500 Internal Server Error"); break;
    }
    return httpd_resp_sendstr(request, json);
}

static void free_stream_queue_slots(void)
{
    stream_item_t item;
    while (s_stream_items != NULL && xQueueReceive(s_stream_items, &item, 0) == pdTRUE) {
        if (item.kind == STREAM_ITEM_CHUNK && s_mutex != NULL &&
            xSemaphoreTake(s_mutex, portMAX_DELAY) == pdTRUE) {
            stream_release_slot_locked(item.slot);
            xSemaphoreGive(s_mutex);
        }
    }
}

static esp_err_t receive_pcm(httpd_req_t *request, uint8_t *buffer, size_t length)
{
    const int fd = httpd_req_to_sockfd(request);
    const struct timeval short_timeout = {.tv_sec = 1, .tv_usec = 0};
    (void)setsockopt(fd, SOL_SOCKET, SO_RCVTIMEO, &short_timeout, sizeof(short_timeout));
    const int64_t deadline = esp_timer_get_time() + (int64_t)VOICE_HTTP_TIMEOUT_MS * 1000;
    size_t received_total = 0;
    esp_err_t err = ESP_OK;
    while (received_total < length) {
        if (is_cancelled(NULL)) {
            err = ESP_ERR_INVALID_STATE;
            break;
        }
        if (esp_timer_get_time() >= deadline) {
            err = ESP_ERR_TIMEOUT;
            break;
        }
        size_t want = length - received_total;
        if (want > VOICE_RECV_CHUNK_BYTES) want = VOICE_RECV_CHUNK_BYTES;
        const int count = httpd_req_recv(request, (char *)buffer + received_total, want);
        if (count <= 0) {
            err = count == HTTPD_SOCK_ERR_TIMEOUT ? ESP_ERR_TIMEOUT : ESP_FAIL;
            break;
        }
        received_total += (size_t)count;
    }
    const struct timeval normal_timeout = {.tv_sec = 10, .tv_usec = 0};
    (void)setsockopt(fd, SOL_SOCKET, SO_RCVTIMEO, &normal_timeout, sizeof(normal_timeout));
    return err;
}

static void process_capture(const voice_job_t *job)
{
    const size_t pcm_bytes = (size_t)job->duration_ms * 16U * 2U;
    if (pcm_bytes > VOICE_CAPTURE_MAX_BYTES) {
        send_job_error(job->request, 400, "duration", ESP_ERR_INVALID_ARG, false);
        return;
    }
    uint8_t *pcm = alloc_pcm(pcm_bytes, false);
    if (pcm == NULL) {
        send_job_error(job->request, 503, "buffer", ESP_ERR_NO_MEM, false);
        return;
    }
    set_phase("capturing");
    network_service_capture_display_set(true);
    esp_err_t err = audio_test_capture_mono(pcm, pcm_bytes, is_cancelled, NULL);
    network_service_capture_display_set(false);
    const bool cancelled = is_cancelled(NULL);
    if (err != ESP_OK || cancelled) {
        send_job_error(job->request, cancelled ? 409 : 500, "capture",
                       cancelled ? ESP_ERR_INVALID_STATE : err, cancelled);
        heap_caps_free(pcm);
        return;
    }

    char length[16];
    char checksum[9];
    snprintf(length, sizeof(length), "%u", (unsigned)pcm_bytes);
    snprintf(checksum, sizeof(checksum), "%08" PRIx32, fnv1a(pcm, pcm_bytes));
    esp_err_t send_err = httpd_resp_set_type(job->request, "application/octet-stream");
    if (send_err == ESP_OK) send_err = httpd_resp_set_hdr(job->request, "X-Audio-Rate", "16000");
    if (send_err == ESP_OK) send_err = httpd_resp_set_hdr(job->request, "X-Audio-Channels", "1");
    if (send_err == ESP_OK) send_err = httpd_resp_set_hdr(job->request, "X-Audio-Length", length);
    if (send_err == ESP_OK) send_err = httpd_resp_set_hdr(job->request, "X-Audio-FNV1A", checksum);
    if (send_err == ESP_OK && is_cancelled(NULL)) {
        close_request(job->request);
    } else if (send_err == ESP_OK) {
        send_err = httpd_resp_send(job->request, (const char *)pcm, (ssize_t)pcm_bytes);
    }
    if (send_err != ESP_OK) close_request(job->request);
    heap_caps_free(pcm);
}

typedef struct {
    httpd_req_t *request;
    uint8_t buffer[2048];
    size_t used;
    bool response_started;
} capture_stream_context_t;

static esp_err_t capture_stream_send_buffer(capture_stream_context_t *context)
{
    if (context->used == 0) return ESP_OK;
    if (is_cancelled(NULL)) return ESP_ERR_INVALID_STATE;
    context->response_started = true;
    const esp_err_t err = httpd_resp_send_chunk(context->request,
                                                 (const char *)context->buffer,
                                                 (ssize_t)context->used);
    if (err == ESP_OK) {
        context->used = 0;
    }
    return err;
}

static esp_err_t capture_stream_sink(const uint8_t *pcm, size_t pcm_bytes,
                                     void *opaque)
{
    capture_stream_context_t *context = opaque;
    if (context == NULL || (pcm == NULL && pcm_bytes != 0)) return ESP_ERR_INVALID_ARG;
    size_t offset = 0;
    while (offset < pcm_bytes) {
        if (is_cancelled(NULL)) return ESP_ERR_INVALID_STATE;
        size_t copy = sizeof(context->buffer) - context->used;
        if (copy > pcm_bytes - offset) copy = pcm_bytes - offset;
        memcpy(context->buffer + context->used, pcm + offset, copy);
        context->used += copy;
        offset += copy;
        if (context->used == sizeof(context->buffer)) {
            const esp_err_t err = capture_stream_send_buffer(context);
            if (err != ESP_OK) return err;
        }
    }
    return ESP_OK;
}

static void process_capture_stream(const voice_job_t *job)
{
    capture_stream_context_t context = {.request = job->request};
    atomic_store_explicit(&s_capture_stream_fd, httpd_req_to_sockfd(job->request),
                          memory_order_release);
    char expected_length[16];
    snprintf(expected_length, sizeof(expected_length), "%u",
             (unsigned)(job->duration_ms * 32U));
    struct timeval send_timeout = {.tv_sec = 1, .tv_usec = 0};
    set_socket_timeout(job->request, SO_SNDTIMEO, &send_timeout);

    esp_err_t err = httpd_resp_set_type(job->request, "application/octet-stream");
    if (err == ESP_OK) err = httpd_resp_set_hdr(job->request, "X-Audio-Rate", "16000");
    if (err == ESP_OK) err = httpd_resp_set_hdr(job->request, "X-Audio-Channels", "1");
    if (err == ESP_OK) {
        err = httpd_resp_set_hdr(job->request, "X-Audio-Expected-Length", expected_length);
    }
    if (err == ESP_OK) {
        set_phase("capturing_stream");
        network_service_capture_display_set(true);
        err = audio_test_capture_mono_stream(job->duration_ms, capture_stream_sink,
                                              &context, is_cancelled, NULL);
        network_service_capture_display_set(false);
    }
    const bool cancelled = is_cancelled(NULL);
    if (err == ESP_OK && !cancelled) err = capture_stream_send_buffer(&context);
    if (err == ESP_OK && !cancelled) {
        err = httpd_resp_send_chunk(job->request, NULL, 0);
    } else if (context.response_started || cancelled) {
        close_request(job->request);
    } else {
        send_job_error(job->request, 500, "capture_stream",
                       err == ESP_OK ? ESP_ERR_INVALID_STATE : err, cancelled);
    }
    if (err != ESP_OK) close_request(job->request);
    struct timeval normal_timeout = {.tv_sec = 10, .tv_usec = 0};
    set_socket_timeout(job->request, SO_SNDTIMEO, &normal_timeout);
}

static bool auto_capture_should_stop(void *opaque)
{
    const voice_job_t *job = opaque;
    bool stop = false;
    if (job == NULL || s_mutex == NULL ||
        xSemaphoreTake(s_mutex, pdMS_TO_TICKS(20)) != pdTRUE) return false;
    stop = s_capture_status.session_generation == job->session_generation &&
           strcmp(s_capture_status.capture_id, job->capture_id) == 0 &&
           s_auto_capture_end_requested;
    xSemaphoreGive(s_mutex);
    return stop;
}

static esp_err_t auto_capture_stream_sink(const uint8_t *pcm, size_t pcm_bytes,
                                          void *opaque)
{
    capture_stream_context_t *context = opaque;
    if (context == NULL || pcm == NULL || pcm_bytes == 0) return ESP_ERR_INVALID_ARG;
    const esp_err_t err = capture_stream_sink(pcm, pcm_bytes, context);
    if (err != ESP_OK) return err;
    atomic_fetch_add_explicit(&s_auto_capture_bytes, (uint32_t)pcm_bytes, memory_order_relaxed);
    return ESP_OK;
}

static void process_capture_auto(const voice_job_t *job)
{
    capture_stream_context_t context = {.request = job->request};
    uint8_t *held_pcm = alloc_pcm(WAKE_SERVICE_HELD_AUDIO_MAX_BYTES, false);
    size_t held_bytes = 0;
    uint32_t elapsed_ms = 0;
    if (held_pcm == NULL || !wake_service_prepare_capture(held_pcm,
            WAKE_SERVICE_HELD_AUDIO_MAX_BYTES, &held_bytes, &elapsed_ms)) {
        if (held_pcm != NULL) heap_caps_free(held_pcm);
        send_job_error(job->request, 503, "capture_owner", ESP_ERR_NO_MEM, false);
        if (s_mutex != NULL && xSemaphoreTake(s_mutex, pdMS_TO_TICKS(100)) == pdTRUE) {
            snprintf(s_capture_status.phase, sizeof(s_capture_status.phase), "error");
            snprintf(s_capture_status.reason, sizeof(s_capture_status.reason), "error");
            xSemaphoreGive(s_mutex);
        }
        wake_service_capture_complete();
        return;
    }
    const uint32_t elapsed_at_start_ms = elapsed_ms;
    const int64_t started_us = esp_timer_get_time();
    atomic_store_explicit(&s_capture_stream_fd, httpd_req_to_sockfd(job->request),
                          memory_order_release);
    struct timeval send_timeout = {.tv_sec = 1, .tv_usec = 0};
    set_socket_timeout(job->request, SO_SNDTIMEO, &send_timeout);
    char id_header[33];
    snprintf(id_header, sizeof(id_header), "%s", job->capture_id);

    esp_err_t err = httpd_resp_set_type(job->request, "application/octet-stream");
    if (err == ESP_OK) err = httpd_resp_set_hdr(job->request, "X-Audio-Rate", "16000");
    if (err == ESP_OK) err = httpd_resp_set_hdr(job->request, "X-Audio-Channels", "1");
    if (err == ESP_OK) err = httpd_resp_set_hdr(job->request, "X-Voice-Capture-Id", id_header);
    if (err == ESP_OK) err = httpd_resp_set_hdr(job->request, "X-Voice-Capture-Mode", "auto");
    const uint32_t byte_budget = job->duration_ms * 32U;
    if (held_bytes > byte_budget) held_bytes = byte_budget;
    if (err == ESP_OK) {
        set_phase("capturing_auto");
        if (held_bytes > 0) err = auto_capture_stream_sink(held_pcm, held_bytes, &context);
        const uint32_t held_used = held_bytes > byte_budget ? byte_budget : (uint32_t)held_bytes;
        const uint32_t byte_remaining_ms = (byte_budget - held_used) / 32U;
        const uint32_t wall_remaining_ms = elapsed_ms < job->duration_ms
            ? job->duration_ms - elapsed_ms : 0;
        const uint32_t remaining_ms = byte_remaining_ms < wall_remaining_ms
            ? byte_remaining_ms : wall_remaining_ms;
        if (err == ESP_OK && remaining_ms > 0) {
            network_service_capture_display_set(true);
            err = audio_test_capture_mono_stream_auto(
                remaining_ms, auto_capture_stream_sink, &context,
                auto_capture_should_stop, (void *)job, is_cancelled, NULL);
            network_service_capture_display_set(false);
        }
    }
    const bool cancelled = is_cancelled(NULL);
    bool ended_by_request = auto_capture_should_stop((void *)job);
    if (context.response_started) {
        const uint32_t captured = atomic_load_explicit(&s_auto_capture_bytes, memory_order_relaxed);
        if (captured >= job->duration_ms * 32U) ended_by_request = false;
    }
    if (err == ESP_OK && !cancelled) err = capture_stream_send_buffer(&context);
    bool terminal_status_committed = false;
    if (err == ESP_OK && !cancelled && s_mutex != NULL &&
        xSemaphoreTake(s_mutex, portMAX_DELAY) == pdTRUE) {
        if (strcmp(s_capture_status.capture_id, job->capture_id) == 0 &&
            s_capture_status.session_generation == job->session_generation) {
            s_capture_status.captured_bytes = atomic_load_explicit(&s_auto_capture_bytes, memory_order_relaxed);
            snprintf(s_capture_status.phase, sizeof(s_capture_status.phase), "done");
            const char *reason = ended_by_request ? s_auto_capture_end_reason :
                (atomic_load_explicit(&s_auto_capture_bytes, memory_order_relaxed) >=
                     job->duration_ms * 32U ? "max_duration" :
                ((uint64_t)elapsed_at_start_ms +
                 (uint64_t)((esp_timer_get_time() - started_us) / 1000) >= job->duration_ms
                     ? "max_duration" : "endpoint"));
            snprintf(s_capture_status.reason, sizeof(s_capture_status.reason), "%s",
                     reason[0] != '\0' ? reason : "endpoint");
            terminal_status_committed = true;
        }
        xSemaphoreGive(s_mutex);
    }
    if (err == ESP_OK && !cancelled && !terminal_status_committed) err = ESP_ERR_INVALID_STATE;
    const bool pre_eos_ok = err == ESP_OK && !cancelled && terminal_status_committed;
    if (pre_eos_ok) {
        err = httpd_resp_send_chunk(job->request, NULL, 0);
        if (err != ESP_OK && s_mutex != NULL && xSemaphoreTake(s_mutex, portMAX_DELAY) == pdTRUE) {
            if (strcmp(s_capture_status.capture_id, job->capture_id) == 0 &&
                s_capture_status.session_generation == job->session_generation) {
                snprintf(s_capture_status.phase, sizeof(s_capture_status.phase), "error");
                snprintf(s_capture_status.reason, sizeof(s_capture_status.reason), "error");
            }
            xSemaphoreGive(s_mutex);
        }
    } else if (context.response_started || cancelled) {
        close_request(job->request);
    } else {
        send_job_error(job->request, 500, "capture_auto",
                       err == ESP_OK ? ESP_ERR_INVALID_STATE : err, cancelled);
    }
    if (err != ESP_OK) close_request(job->request);

    if (s_mutex != NULL && xSemaphoreTake(s_mutex, portMAX_DELAY) == pdTRUE) {
        if (strcmp(s_capture_status.capture_id, job->capture_id) == 0 &&
            s_capture_status.session_generation == job->session_generation) {
            if (cancelled) {
                snprintf(s_capture_status.phase, sizeof(s_capture_status.phase), "cancelled");
                snprintf(s_capture_status.reason, sizeof(s_capture_status.reason), "cancelled");
            } else if (err != ESP_OK) {
                snprintf(s_capture_status.phase, sizeof(s_capture_status.phase), "error");
                snprintf(s_capture_status.reason, sizeof(s_capture_status.reason), "error");
            }
        }
        s_auto_capture_end_requested = false;
        s_auto_capture_end_reason[0] = '\0';
        xSemaphoreGive(s_mutex);
    }
    struct timeval normal_timeout = {.tv_sec = 10, .tv_usec = 0};
    set_socket_timeout(job->request, SO_SNDTIMEO, &normal_timeout);
    heap_caps_free(held_pcm);
    network_service_capture_display_set(false);
    wake_service_capture_complete();
}

static void process_play(const voice_job_t *job)
{
    uint8_t *pcm = alloc_pcm(job->pcm_bytes, true);
    if (pcm == NULL) {
        send_job_error(job->request, 503, "buffer", ESP_ERR_NO_MEM, false);
        return;
    }
    set_phase("receiving");
    esp_err_t err = receive_pcm(job->request, pcm, job->pcm_bytes);
    if (err == ESP_OK && is_cancelled(NULL)) err = ESP_ERR_INVALID_STATE;
    bool playback_started = false;
    if (err == ESP_OK) {
        set_phase("playing");
        playback_started = true;
        err = audio_test_play_mono(pcm, job->pcm_bytes, is_cancelled, NULL);
    }
    const bool cancelled = is_cancelled(NULL);
    if (err == ESP_OK && !cancelled) {
        send_json(job->request, 200, "{\"ok\":true,\"phase\":\"idle\"}");
    } else {
        const char *stage = cancelled ? "cancelled" :
                            (playback_started ? "playback" : "receive");
        send_job_error(job->request, cancelled ? 409 : 500, stage,
                       cancelled ? ESP_ERR_INVALID_STATE : err, cancelled);
        if (err == ESP_FAIL || err == ESP_ERR_TIMEOUT ||
            (cancelled && !playback_started)) close_request(job->request);
    }
    heap_caps_free(pcm);
}

static void stream_record_error(const char *error)
{
    if (s_mutex != NULL && xSemaphoreTake(s_mutex, portMAX_DELAY) == pdTRUE) {
        stream_set_error_locked(error);
        xSemaphoreGive(s_mutex);
    }
}

static void process_stream_playback(void)
{
    uint8_t pending_slots[VOICE_STREAM_SLOT_COUNT];
    size_t pending_count = 0;
    size_t pending_bytes = 0;
    bool audio_started = false;
    bool audio_has_played = false;
    bool needs_prebuffer = true;
    bool in_empty_window = false;
    bool saw_end = false;
    esp_err_t err = audio_test_play_stream_begin();
    if (err == ESP_OK) audio_started = true;
    else stream_record_error("audio_begin");
    set_phase("stream_playing");

    while (err == ESP_OK && !saw_end) {
        if (is_cancelled(NULL)) {
            err = ESP_ERR_INVALID_STATE;
            stream_record_error("cancelled");
            break;
        }
        const int64_t now = esp_timer_get_time();
        int64_t started_us = 0;
        int64_t last_activity_us = 0;
        if (s_mutex != NULL && xSemaphoreTake(s_mutex, portMAX_DELAY) == pdTRUE) {
            started_us = s_stream_started_us;
            last_activity_us = s_stream_last_activity_us;
            xSemaphoreGive(s_mutex);
        }
        if (now - started_us >= (int64_t)VOICE_STREAM_TOTAL_TIMEOUT_MS * 1000) {
            err = ESP_ERR_TIMEOUT;
            stream_record_error("total_timeout");
            break;
        }
        if (now - last_activity_us >= (int64_t)VOICE_STREAM_IDLE_TIMEOUT_MS * 1000) {
            err = ESP_ERR_TIMEOUT;
            stream_record_error("idle_timeout");
            break;
        }

        stream_item_t item;
        if (xQueueReceive(s_stream_items, &item, pdMS_TO_TICKS(100)) != pdTRUE) {
            if (audio_has_played && pending_count == 0 && s_mutex != NULL &&
                xSemaphoreTake(s_mutex, portMAX_DELAY) == pdTRUE) {
                if (!s_stream_producer_done && s_stream_active && !in_empty_window) {
                    s_stream_status.underrun_count++;
                    in_empty_window = true;
                    needs_prebuffer = true;
                }
                xSemaphoreGive(s_mutex);
            }
            continue;
        }
        if (item.kind == STREAM_ITEM_END) {
            saw_end = true;
        } else if (item.slot < s_stream_slot_count && pending_count < VOICE_STREAM_SLOT_COUNT) {
            in_empty_window = false;
            if (s_mutex != NULL && xSemaphoreTake(s_mutex, portMAX_DELAY) == pdTRUE) {
                if (s_stream_slots[item.slot] == STREAM_SLOT_QUEUED) {
                    s_stream_slots[item.slot] = STREAM_SLOT_WORKER;
                    pending_slots[pending_count++] = item.slot;
                    pending_bytes += s_stream_slot_bytes[item.slot];
                } else {
                    err = ESP_ERR_INVALID_STATE;
                    stream_set_error_locked("slot_state");
                }
                xSemaphoreGive(s_mutex);
            }
        }

        if (err != ESP_OK) break;
        if ((needs_prebuffer &&
             (pending_bytes >= VOICE_STREAM_PREBUFFER_BYTES ||
              pending_count >= s_stream_slot_count || saw_end)) ||
            (!needs_prebuffer && pending_count > 0)) {
            for (size_t i = 0; i < pending_count; ++i) {
                const uint8_t slot = pending_slots[i];
                size_t bytes = VOICE_STREAM_SLOT_SIZE;
                if (s_mutex != NULL && xSemaphoreTake(s_mutex, portMAX_DELAY) == pdTRUE) {
                    /* The final slot may contain less than a full chunk. The exact
                     * byte count is saved in the slot metadata below. */
                    bytes = s_stream_slot_bytes[slot];
                    xSemaphoreGive(s_mutex);
                }
                const int64_t write_started_us = esp_timer_get_time();
                err = audio_test_play_stream_write(
                    s_stream_pool + ((size_t)slot * VOICE_STREAM_SLOT_SIZE), bytes,
                    is_cancelled, NULL);
                if (err == ESP_OK && s_mutex != NULL &&
                    xSemaphoreTake(s_mutex, portMAX_DELAY) == pdTRUE) {
                    audio_has_played = true;
                    s_stream_status.played_bytes += (uint32_t)bytes;
                    if (!s_stream_status.first_play_valid) {
                        s_stream_status.first_play_ms =
                            (uint32_t)((write_started_us - s_stream_started_us) / 1000);
                        s_stream_status.first_play_valid = true;
                    }
                    stream_release_slot_locked(slot);
                    xSemaphoreGive(s_mutex);
                } else if (s_mutex != NULL &&
                           xSemaphoreTake(s_mutex, portMAX_DELAY) == pdTRUE) {
                    stream_release_slot_locked(slot);
                    stream_set_error_locked(is_cancelled(NULL) ? "cancelled" : "audio_write");
                    xSemaphoreGive(s_mutex);
                }
                if (err != ESP_OK) break;
            }
            pending_count = 0;
            pending_bytes = 0;
            if (err == ESP_OK) needs_prebuffer = false;
        }
    }

    if (err == ESP_OK && !saw_end) err = ESP_ERR_INVALID_STATE;
    if (err != ESP_OK) {
        atomic_store_explicit(&s_cancel_requested, true, memory_order_release);
        interrupt_stream_rx();
    }
    if (audio_started) {
        const esp_err_t end_err = audio_test_play_stream_end();
        if (err == ESP_OK && end_err != ESP_OK) {
            err = end_err;
            stream_record_error("audio_end");
        }
    }

    if (s_mutex != NULL && xSemaphoreTake(s_mutex, portMAX_DELAY) == pdTRUE) {
        s_stream_active = false;
        s_stream_status.active = false;
        xSemaphoreGive(s_mutex);
    }
    for (;;) {
        bool inflight = false;
        if (s_mutex != NULL && xSemaphoreTake(s_mutex, portMAX_DELAY) == pdTRUE) {
            inflight = s_stream_rx_inflight;
            xSemaphoreGive(s_mutex);
        }
        if (!inflight) break;
        vTaskDelay(pdMS_TO_TICKS(10));
    }
    for (size_t i = 0; i < pending_count; ++i) {
        if (s_mutex != NULL && xSemaphoreTake(s_mutex, portMAX_DELAY) == pdTRUE) {
            stream_release_slot_locked(pending_slots[i]);
            xSemaphoreGive(s_mutex);
        }
    }
    free_stream_queue_slots();
    if (s_mutex != NULL && xSemaphoreTake(s_mutex, portMAX_DELAY) == pdTRUE) {
        for (uint8_t slot = 0; slot < s_stream_slot_count; ++slot) {
            if (s_stream_slots[slot] != STREAM_SLOT_RESERVED) {
                s_stream_slots[slot] = STREAM_SLOT_FREE;
            }
        }
        xSemaphoreGive(s_mutex);
    }
}

static esp_err_t receive_stream_chunk(const stream_rx_job_t *job,
                                     uint32_t *timeouts_out,
                                     uint32_t *received_out)
{
    const int fd = httpd_req_to_sockfd(job->request);
    struct timeval timeout = {.tv_sec = 0, .tv_usec = VOICE_STREAM_RX_TIMEOUT_MS * 1000};
    (void)setsockopt(fd, SOL_SOCKET, SO_RCVTIMEO, &timeout, sizeof(timeout));
    const int64_t deadline = esp_timer_get_time() +
                             (int64_t)VOICE_STREAM_RX_DEADLINE_MS * 1000;
    size_t received = 0;
    uint32_t timeouts = 0;
    esp_err_t err = ESP_OK;
    while (received < job->wire_bytes) {
        if (is_cancelled(NULL)) { err = ESP_ERR_INVALID_STATE; break; }
        if (esp_timer_get_time() >= deadline) { err = ESP_ERR_TIMEOUT; break; }
        const int count = httpd_req_recv(job->request,
            (char *)(s_stream_pool + (size_t)job->slot * VOICE_STREAM_SLOT_SIZE + received),
            job->wire_bytes - received);
        if (count == HTTPD_SOCK_ERR_TIMEOUT) { timeouts++; continue; }
        if (count <= 0) { err = ESP_FAIL; break; }
        received += (size_t)count;
    }
    if (err == ESP_OK && job->mulaw) {
        uint8_t *slot = s_stream_pool + (size_t)job->slot * VOICE_STREAM_SLOT_SIZE;
        /* Expand backwards so the unread encoded prefix is never overwritten. */
        voice_stream_expand_mulaw(slot, job->wire_bytes);
    }
    if (timeouts_out != NULL) *timeouts_out = timeouts;
    if (received_out != NULL) *received_out = (uint32_t)received;
    return err;
}

static esp_err_t discard_stream_chunk(const stream_rx_job_t *job)
{
    const int fd = httpd_req_to_sockfd(job->request);
    struct timeval timeout = {.tv_sec = 0, .tv_usec = VOICE_STREAM_RX_TIMEOUT_MS * 1000};
    (void)setsockopt(fd, SOL_SOCKET, SO_RCVTIMEO, &timeout, sizeof(timeout));
    const int64_t deadline = esp_timer_get_time() +
                             (int64_t)VOICE_STREAM_RX_DEADLINE_MS * 1000;
    uint8_t scratch[VOICE_STREAM_DISCARD_BUFFER_BYTES];
    size_t remaining = job->wire_bytes;
    esp_err_t err = ESP_OK;
    while (remaining > 0) {
        if (esp_timer_get_time() >= deadline) {
            err = ESP_ERR_TIMEOUT;
            break;
        }
        size_t want = remaining < sizeof(scratch) ? remaining : sizeof(scratch);
        const int count = httpd_req_recv(job->request, (char *)scratch, want);
        if (count == HTTPD_SOCK_ERR_TIMEOUT) continue;
        if (count <= 0) {
            err = ESP_FAIL;
            break;
        }
        remaining -= (size_t)count;
    }
    const struct timeval normal_timeout = {.tv_sec = 10, .tv_usec = 0};
    (void)setsockopt(fd, SOL_SOCKET, SO_RCVTIMEO, &normal_timeout,
                     sizeof(normal_timeout));
    return err;
}

static esp_err_t reject_backpressure_request(const stream_rx_job_t *job)
{
    const struct timeval send_timeout = {.tv_sec = 1, .tv_usec = 0};
    const int fd = httpd_req_to_sockfd(job->request);
    (void)setsockopt(fd, SOL_SOCKET, SO_SNDTIMEO, &send_timeout, sizeof(send_timeout));
    const esp_err_t err = discard_stream_chunk(job);
    if (err == ESP_OK) {
        if (send_json_response(job->request, 429,
                               "{\"ok\":false,\"error\":\"stream_backpressure\"}") != ESP_OK) {
            close_request(job->request);
        }
    } else {
        (void)httpd_resp_set_hdr(job->request, "Connection", "close");
        close_request(job->request);
    }
    const struct timeval normal_timeout = {.tv_sec = 10, .tv_usec = 0};
    (void)setsockopt(fd, SOL_SOCKET, SO_SNDTIMEO, &normal_timeout, sizeof(normal_timeout));
    return err;
}

static void stream_rx_worker(void *argument)
{
    (void)argument;
    stream_rx_job_t job;
    while (xQueueReceive(s_stream_rx_jobs, &job, portMAX_DELAY) == pdTRUE) {
        const int fd = httpd_req_to_sockfd(job.request);
        atomic_store_explicit(&s_stream_rx_fd, fd, memory_order_release);
        struct timeval send_timeout = {.tv_sec = 1, .tv_usec = 0};
        (void)setsockopt(fd, SOL_SOCKET, SO_SNDTIMEO, &send_timeout, sizeof(send_timeout));
        uint32_t rx_timeouts = 0;
        uint32_t rx_received = 0;
        esp_err_t err = job.reject_backpressure
                            ? ESP_OK
                            : receive_stream_chunk(&job, &rx_timeouts, &rx_received);
        uint32_t diag_stage = job.reject_backpressure ? 0U : 1U;
        /* The body was read completely: any later failure belongs to the
         * accept/queue stage (2), not to the receive stage (1). */
        if (!job.reject_backpressure && err == ESP_OK) diag_stage = 2U;
        bool accepted = false;
        if (job.reject_backpressure) {
            (void)reject_backpressure_request(&job);
        } else if (err == ESP_OK && s_mutex != NULL &&
            xSemaphoreTake(s_mutex, portMAX_DELAY) == pdTRUE) {
            if (s_stream_active &&
                s_stream_session_generation == job.session_generation &&
                strcmp(s_stream_id, job.stream_id) == 0 &&
                !s_stream_producer_done && !is_cancelled(NULL) &&
                s_stream_expected_seq == job.seq &&
                s_stream_slots[job.slot] == STREAM_SLOT_RESERVED) {
                const stream_item_t item = {.kind = STREAM_ITEM_CHUNK, .slot = job.slot};
                if (xQueueSend(s_stream_items, &item, 0) == pdTRUE) {
                    s_stream_slots[job.slot] = STREAM_SLOT_QUEUED;
                    s_stream_slot_bytes[job.slot] = (uint16_t)job.pcm_bytes;
                    s_stream_expected_seq++;
                    s_stream_status.received_bytes += (uint32_t)job.pcm_bytes;
                    s_stream_status.received_chunks++;
                    s_stream_last_activity_us = esp_timer_get_time();
                    accepted = true;
                } else {
                    err = ESP_ERR_TIMEOUT;
                }
            } else if (err == ESP_OK) {
                err = ESP_ERR_INVALID_STATE;
            }
            if (!accepted) stream_release_slot_locked(job.slot);
            xSemaphoreGive(s_mutex);
        }
        if (accepted) {
            char response[96];
            uint32_t next_seq = job.seq + 1U;
            snprintf(response, sizeof(response),
                     "{\"ok\":true,\"next_seq\":%lu,\"accepted_bytes\":%u}",
                     (unsigned long)next_seq, (unsigned)job.pcm_bytes);
            if (send_json_response(job.request, 200, response) != ESP_OK) {
                diag_stage = 3U;
                stream_rx_diag_record(&job, diag_stage, ESP_FAIL,
                                      rx_received, rx_timeouts);
                stream_record_error("ack_send");
                atomic_store_explicit(&s_cancel_requested, true, memory_order_release);
                close_request(job.request);
            }
        } else if (!job.reject_backpressure) {
            if (s_mutex != NULL && xSemaphoreTake(s_mutex, portMAX_DELAY) == pdTRUE) {
                stream_release_failed_rx_locked(&job);
                stream_set_error_locked(is_cancelled(NULL) ? "cancelled" : "chunk_receive");
                xSemaphoreGive(s_mutex);
            }
            /* Stage stays 1 only when the body read itself failed; a queue or
             * state rejection after a complete body reports stage 2. */
            stream_rx_diag_record(&job, diag_stage, err, rx_received,
                                  rx_timeouts);
            char failure[192];
            snprintf(failure, sizeof(failure),
                     "{\"ok\":false,\"error\":\"chunk_receive_failed\","
                     "\"seq\":%lu,\"expected_bytes\":%lu,\"received_bytes\":%lu,"
                     "\"timeouts\":%lu,\"stage\":%lu,\"err\":%ld}",
                     (unsigned long)job.seq,
                     (unsigned long)job.wire_bytes,
                     (unsigned long)rx_received,
                     (unsigned long)rx_timeouts,
                     (unsigned long)diag_stage,
                     (long)err);
            atomic_store_explicit(&s_cancel_requested, true, memory_order_release);
            (void)httpd_resp_set_hdr(job.request, "Connection", "close");
            (void)send_json_response(job.request,
                 err == ESP_ERR_INVALID_STATE ? 409 : 400, failure);
            close_request(job.request);
        }
        struct timeval normal_timeout = {.tv_sec = 10, .tv_usec = 0};
        (void)setsockopt(fd, SOL_SOCKET, SO_RCVTIMEO, &normal_timeout,
                         sizeof(normal_timeout));
        (void)setsockopt(fd, SOL_SOCKET, SO_SNDTIMEO, &normal_timeout,
                         sizeof(normal_timeout));
        atomic_store_explicit(&s_stream_rx_fd, -1, memory_order_release);
        if (!job.reject_backpressure && s_mutex != NULL &&
            xSemaphoreTake(s_mutex, portMAX_DELAY) == pdTRUE) {
            s_stream_rx_inflight = false;
            xSemaphoreGive(s_mutex);
        }
        /* Completing the async request makes this socket readable by httpd
         * immediately. Publish all RX cleanup first so the next request cannot
         * observe a stale inflight flag on the same persistent connection. */
        (void)httpd_req_async_handler_complete(job.request);
    }
}

static bool voice_control_acquire(voice_job_kind_t kind)
{
    return kind == VOICE_JOB_PLAY || kind == VOICE_JOB_STREAM_PLAYBACK
        ? device_control_set_voice_playback_active(true)
        : device_control_set_voice_capture_active(true);
}

static void voice_control_release(voice_job_kind_t kind)
{
    if (kind == VOICE_JOB_PLAY || kind == VOICE_JOB_STREAM_PLAYBACK)
        (void)device_control_set_voice_playback_active(false);
    else
        (void)device_control_set_voice_capture_active(false);
}

static void voice_worker(void *argument)
{
    (void)argument;
    voice_job_t job;
    while (xQueueReceive(s_jobs, &job, portMAX_DELAY) == pdTRUE) {
        if (job.kind != VOICE_JOB_CAPTURE_AUTO) wake_service_suspend();
        if (job.kind == VOICE_JOB_CAPTURE) process_capture(&job);
        else if (job.kind == VOICE_JOB_PLAY) process_play(&job);
        else if (job.kind == VOICE_JOB_CAPTURE_STREAM) process_capture_stream(&job);
        else if (job.kind == VOICE_JOB_CAPTURE_AUTO) process_capture_auto(&job);
        else process_stream_playback();
        if (job.kind != VOICE_JOB_CAPTURE_AUTO) wake_service_capture_complete();
        if (job.kind == VOICE_JOB_CAPTURE_STREAM || job.kind == VOICE_JOB_CAPTURE_AUTO) {
            atomic_store_explicit(&s_capture_stream_fd, -1, memory_order_release);
        }
        if (job.request != NULL) (void)httpd_req_async_handler_complete(job.request);
        if (s_mutex != NULL && xSemaphoreTake(s_mutex, portMAX_DELAY) == pdTRUE) {
            s_busy = false;
            atomic_store_explicit(&s_cancel_requested, false, memory_order_release);
            snprintf(s_phase, sizeof(s_phase), "idle");
            xSemaphoreGive(s_mutex);
        }
        voice_control_release(job.kind);
    }
}

static esp_err_t submit_job(httpd_req_t *request, voice_job_kind_t kind,
                            uint32_t duration_ms, size_t pcm_bytes,
                            uint32_t session_generation, const char *capture_id,
                            uint32_t speech_wait_ms)
{
    if (!s_started || s_jobs == NULL || s_mutex == NULL) return ESP_ERR_NOT_SUPPORTED;
    if (!s_audio_ready) return ESP_ERR_NOT_SUPPORTED;
    if (((kind == VOICE_JOB_CAPTURE || kind == VOICE_JOB_CAPTURE_STREAM) &&
         (duration_ms < 1000U || duration_ms > VOICE_CAPTURE_MAX_MS)) ||
        (kind == VOICE_JOB_CAPTURE_AUTO &&
         (duration_ms == 0 || duration_ms > VOICE_AUTO_CAPTURE_MAX_MS ||
          capture_id == NULL || strlen(capture_id) != 32 || speech_wait_ms > 5000U)) ||
        (kind == VOICE_JOB_PLAY &&
         (pcm_bytes == 0 || pcm_bytes > VOICE_PCM_MAX_BYTES || (pcm_bytes & 1U) != 0))) {
        return ESP_ERR_INVALID_ARG;
    }
    if (!voice_control_acquire(kind)) return ESP_ERR_INVALID_STATE;
    if (xSemaphoreTake(s_mutex, pdMS_TO_TICKS(50)) != pdTRUE) {
        voice_control_release(kind);
        return ESP_ERR_TIMEOUT;
    }
    if (s_busy) {
        xSemaphoreGive(s_mutex);
        voice_control_release(kind);
        return ESP_ERR_INVALID_STATE;
    }
    s_busy = true;
    snprintf(s_phase, sizeof(s_phase), "%s",
             kind == VOICE_JOB_CAPTURE ? "queued_capture" : "queued_playback");
    atomic_store_explicit(&s_cancel_requested, false, memory_order_release);
    if (kind == VOICE_JOB_CAPTURE_AUTO) {
        atomic_store_explicit(&s_auto_capture_bytes, 0, memory_order_relaxed);
        memset(&s_capture_status, 0, sizeof(s_capture_status));
        snprintf(s_capture_status.capture_id, sizeof(s_capture_status.capture_id), "%s", capture_id);
        snprintf(s_capture_status.phase, sizeof(s_capture_status.phase), "active");
        s_capture_status.session_generation = session_generation;
        s_auto_capture_end_requested = false;
        s_auto_capture_end_reason[0] = '\0';
    }
    xSemaphoreGive(s_mutex);

    httpd_req_t *async_request = NULL;
    esp_err_t err = httpd_req_async_handler_begin(request, &async_request);
    if (err != ESP_OK) goto rollback;
    voice_job_t job = {
        .kind = kind,
        .request = async_request,
        .duration_ms = duration_ms,
        .pcm_bytes = pcm_bytes,
        .session_generation = session_generation,
        .speech_wait_ms = speech_wait_ms,
    };
    if (capture_id != NULL) snprintf(job.capture_id, sizeof(job.capture_id), "%s", capture_id);
    if (xQueueSend(s_jobs, &job, 0) != pdTRUE) {
        (void)httpd_req_async_handler_complete(async_request);
        err = ESP_ERR_TIMEOUT;
        goto rollback;
    }
    return ESP_OK;

rollback:
    if (xSemaphoreTake(s_mutex, pdMS_TO_TICKS(50)) == pdTRUE) {
        s_busy = false;
        snprintf(s_phase, sizeof(s_phase), "idle");
        xSemaphoreGive(s_mutex);
    }
    voice_control_release(kind);
    return err;
}

esp_err_t voice_service_start(bool audio_ready)
{
    if (s_started) return ESP_ERR_INVALID_STATE;
    s_mutex = xSemaphoreCreateMutex();
    if (s_mutex == NULL) return ESP_ERR_NO_MEM;
    s_jobs = xQueueCreate(1, sizeof(voice_job_t));
    if (s_jobs == NULL) {
        vSemaphoreDelete(s_mutex);
        s_mutex = NULL;
        return ESP_ERR_NO_MEM;
    }
    s_stream_items = xQueueCreate(VOICE_STREAM_SLOT_COUNT + 1U, sizeof(stream_item_t));
    s_stream_rx_jobs = xQueueCreate(VOICE_STREAM_RX_QUEUE_DEPTH, sizeof(stream_rx_job_t));
    if (s_stream_items == NULL || s_stream_rx_jobs == NULL) {
        if (s_stream_items != NULL) vQueueDelete(s_stream_items);
        if (s_stream_rx_jobs != NULL) vQueueDelete(s_stream_rx_jobs);
        vQueueDelete(s_jobs);
        vSemaphoreDelete(s_mutex);
        s_stream_items = NULL;
        s_stream_rx_jobs = NULL;
        s_jobs = NULL;
        s_mutex = NULL;
        return ESP_ERR_NO_MEM;
    }
    if (esp_psram_is_initialized()) {
        s_stream_pool = heap_caps_malloc(VOICE_STREAM_SLOT_COUNT * VOICE_STREAM_SLOT_SIZE,
                                        MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);
        if (s_stream_pool != NULL) s_stream_slot_count = VOICE_STREAM_SLOT_COUNT;
    }
    if (s_stream_pool == NULL) {
        s_stream_pool = heap_caps_malloc(VOICE_STREAM_FALLBACK_SLOTS * VOICE_STREAM_SLOT_SIZE,
                                        MALLOC_CAP_INTERNAL | MALLOC_CAP_8BIT);
        if (s_stream_pool != NULL) s_stream_slot_count = VOICE_STREAM_FALLBACK_SLOTS;
    }
    s_audio_ready = audio_ready;
    if (xTaskCreatePinnedToCore(voice_worker, "voice_worker", VOICE_WORKER_STACK,
                    NULL, 4, &s_worker, SPHERIBOT_CORE_CONTROL) != pdPASS) {
        if (s_stream_pool != NULL) heap_caps_free(s_stream_pool);
        s_stream_pool = NULL;
        s_stream_slot_count = 0;
        vQueueDelete(s_stream_rx_jobs);
        vQueueDelete(s_stream_items);
        vQueueDelete(s_jobs);
        vSemaphoreDelete(s_mutex);
        s_stream_rx_jobs = NULL;
        s_stream_items = NULL;
        s_jobs = NULL;
        s_mutex = NULL;
        return ESP_ERR_NO_MEM;
    }
    if (s_stream_pool != NULL &&
        xTaskCreatePinnedToCore(stream_rx_worker, "voice_rx_worker", VOICE_RX_WORKER_STACK,
                    NULL, 4, &s_rx_worker, SPHERIBOT_CORE_NETWORK) != pdPASS) {
        heap_caps_free(s_stream_pool);
        s_stream_pool = NULL;
        s_stream_slot_count = 0;
        ESP_LOGW(TAG, "stream RX worker unavailable");
    }
    s_started = true;
    ESP_LOGI(TAG, "service ready audio_ready=%d stream_slots=%u",
             audio_ready, (unsigned)s_stream_slot_count);
    return ESP_OK;
}

void voice_service_cancel(void)
{
    atomic_store_explicit(&s_cancel_requested, true, memory_order_release);
    interrupt_stream_rx();
    if (s_mutex == NULL || xSemaphoreTake(s_mutex, pdMS_TO_TICKS(50)) != pdTRUE) return;
    if (s_busy) {
        snprintf(s_phase, sizeof(s_phase), "cancelling");
    }
    if (s_stream_active) stream_set_error_locked("cancelled");
    xSemaphoreGive(s_mutex);
}

void voice_service_get_status(bool *busy, bool *audio_ready,
                              char *phase, size_t phase_size)
{
    if (s_mutex != NULL && xSemaphoreTake(s_mutex, pdMS_TO_TICKS(50)) == pdTRUE) {
        if (busy != NULL) *busy = s_busy;
        if (audio_ready != NULL) *audio_ready = s_started && s_audio_ready;
        if (phase != NULL && phase_size > 0) {
            snprintf(phase, phase_size, "%s", s_phase);
        }
        xSemaphoreGive(s_mutex);
        return;
    }
    if (busy != NULL) *busy = true;
    if (audio_ready != NULL) *audio_ready = false;
    if (phase != NULL && phase_size > 0) snprintf(phase, phase_size, "unavailable");
}

void voice_service_get_stream_status(voice_stream_status_t *status)
{
    if (status == NULL) return;
    memset(status, 0, sizeof(*status));
    if (s_mutex != NULL && xSemaphoreTake(s_mutex, pdMS_TO_TICKS(50)) == pdTRUE) {
        *status = s_stream_status;
        status->rx_seq = s_stream_rx_diag.seq;
        status->rx_expected_bytes = s_stream_rx_diag.expected_bytes;
        status->rx_received_bytes = s_stream_rx_diag.received_bytes;
        status->rx_timeouts = s_stream_rx_diag.timeouts;
        status->rx_stage = s_stream_rx_diag.stage;
        status->rx_err = s_stream_rx_diag.err;
        status->rx_valid = s_stream_rx_diag.valid;
        status->queue_depth = s_stream_items != NULL
                                  ? (uint32_t)uxQueueMessagesWaiting(s_stream_items)
                                  : 0;
        status->pending_bytes = 0;
        for (uint8_t i = 0; i < s_stream_slot_count; ++i) {
            if (s_stream_slots[i] == STREAM_SLOT_QUEUED ||
                s_stream_slots[i] == STREAM_SLOT_WORKER) {
                status->pending_bytes += s_stream_slot_bytes[i];
            }
        }
        status->buffered_bytes = status->pending_bytes;
        xSemaphoreGive(s_mutex);
    } else {
        snprintf(status->stream_error, sizeof(status->stream_error), "unavailable");
    }
}

esp_err_t voice_service_capture_async(httpd_req_t *request, uint32_t duration_ms)
{
    return submit_job(request, VOICE_JOB_CAPTURE, duration_ms, 0, 0, NULL, 0);
}

esp_err_t voice_service_capture_stream_async(httpd_req_t *request,
                                             uint32_t duration_ms)
{
    return submit_job(request, VOICE_JOB_CAPTURE_STREAM, duration_ms, 0, 0, NULL, 0);
}

esp_err_t voice_service_play_async(httpd_req_t *request, size_t pcm_bytes)
{
    return submit_job(request, VOICE_JOB_PLAY, 0, pcm_bytes, 0, NULL, 0);
}

esp_err_t voice_service_capture_auto_async(httpd_req_t *request,
                                           uint32_t session_generation,
                                           const char *capture_id,
                                           uint32_t max_duration_ms,
                                           uint32_t speech_wait_ms)
{
    return submit_job(request, VOICE_JOB_CAPTURE_AUTO, max_duration_ms, 0,
                      session_generation, capture_id, speech_wait_ms);
}

esp_err_t voice_service_capture_end(uint32_t session_generation,
                                    const char *capture_id,
                                    const char *reason)
{
    if (capture_id == NULL || reason == NULL ||
        (strcmp(reason, "endpoint") != 0 && strcmp(reason, "no_speech") != 0) ||
        s_mutex == NULL) return ESP_ERR_INVALID_ARG;
    if (xSemaphoreTake(s_mutex, pdMS_TO_TICKS(50)) != pdTRUE) return ESP_ERR_TIMEOUT;
    const bool matches = s_capture_status.session_generation == session_generation &&
                         strcmp(s_capture_status.capture_id, capture_id) == 0 &&
                         strcmp(s_capture_status.phase, "active") == 0;
    if (matches) {
        s_auto_capture_end_requested = true;
        snprintf(s_auto_capture_end_reason, sizeof(s_auto_capture_end_reason), "%s", reason);
    }
    xSemaphoreGive(s_mutex);
    return matches ? ESP_OK : ESP_ERR_INVALID_STATE;
}

bool voice_service_capture_status(uint32_t session_generation,
                                  const char *capture_id,
                                  voice_capture_status_t *status)
{
    if (capture_id == NULL || status == NULL || s_mutex == NULL ||
        xSemaphoreTake(s_mutex, pdMS_TO_TICKS(50)) != pdTRUE) return false;
    const bool matches = s_capture_status.session_generation == session_generation &&
                         strcmp(s_capture_status.capture_id, capture_id) == 0;
    if (matches) {
        *status = s_capture_status;
        if (strcmp(status->phase, "active") == 0)
            status->captured_bytes = atomic_load_explicit(&s_auto_capture_bytes, memory_order_relaxed);
    }
    xSemaphoreGive(s_mutex);
    return matches;
}

esp_err_t voice_service_stream_start(uint32_t session_generation,
                                     char stream_id[33])
{
    if (stream_id == NULL) return ESP_ERR_INVALID_ARG;
    if (!s_started || !s_audio_ready || s_stream_pool == NULL ||
        s_rx_worker == NULL || s_stream_items == NULL) {
        return ESP_ERR_NOT_SUPPORTED;
    }
    if (!voice_control_acquire(VOICE_JOB_STREAM_PLAYBACK)) return ESP_ERR_INVALID_STATE;
    if (s_mutex == NULL || xSemaphoreTake(s_mutex, pdMS_TO_TICKS(50)) != pdTRUE) {
        voice_control_release(VOICE_JOB_STREAM_PLAYBACK);
        return ESP_ERR_TIMEOUT;
    }
    if (s_busy || s_stream_rx_inflight || s_stream_active) {
        xSemaphoreGive(s_mutex);
        voice_control_release(VOICE_JOB_STREAM_PLAYBACK);
        return ESP_ERR_INVALID_STATE;
    }

    for (uint8_t i = 0; i < s_stream_slot_count; ++i) {
        if (s_stream_slots[i] != STREAM_SLOT_FREE) {
            xSemaphoreGive(s_mutex);
            voice_control_release(VOICE_JOB_STREAM_PLAYBACK);
            return ESP_ERR_INVALID_STATE;
        }
        s_stream_slot_bytes[i] = 0;
    }
    while (uxQueueMessagesWaiting(s_stream_items) > 0) {
        stream_item_t stale;
        if (xQueueReceive(s_stream_items, &stale, 0) != pdTRUE) break;
    }
    memset(&s_stream_rx_diag, 0, sizeof(s_stream_rx_diag));
    memset(&s_stream_status, 0, sizeof(s_stream_status));
    stream_make_id(s_stream_id);
    snprintf(s_stream_status.stream_id, sizeof(s_stream_status.stream_id), "%s", s_stream_id);
    s_stream_session_generation = session_generation;
    s_stream_expected_seq = 0;
    s_stream_status.max_slot_count = s_stream_slot_count;
    s_stream_started_us = esp_timer_get_time();
    s_stream_last_activity_us = s_stream_started_us;
    s_stream_producer_done = false;
    atomic_store_explicit(&s_stream_rx_fd, -1, memory_order_release);
    s_stream_active = true;
    s_stream_status.active = true;
    s_busy = true;
    snprintf(s_phase, sizeof(s_phase), "stream_wait");
    atomic_store_explicit(&s_cancel_requested, false, memory_order_release);
    const voice_job_t job = {.kind = VOICE_JOB_STREAM_PLAYBACK};
    if (xQueueSend(s_jobs, &job, 0) != pdTRUE) {
        s_busy = false;
        s_stream_active = false;
        s_stream_status.active = false;
        snprintf(s_phase, sizeof(s_phase), "idle");
        xSemaphoreGive(s_mutex);
        voice_control_release(VOICE_JOB_STREAM_PLAYBACK);
        return ESP_ERR_TIMEOUT;
    }
    snprintf(stream_id, 33, "%s", s_stream_id);
    xSemaphoreGive(s_mutex);
    return ESP_OK;
}

esp_err_t voice_service_stream_chunk_async(httpd_req_t *request,
                                           uint32_t session_generation,
                                           const char *stream_id,
                                           uint32_t seq,
                                           size_t wire_bytes, bool mulaw)
{
    size_t pcm_bytes = 0;
    if (request == NULL || stream_id == NULL ||
        !voice_stream_chunk_length(wire_bytes, mulaw, &pcm_bytes)) {
        return ESP_ERR_INVALID_ARG;
    }
    if (!s_started || s_stream_pool == NULL || s_rx_worker == NULL ||
        s_stream_rx_jobs == NULL) return ESP_ERR_NOT_SUPPORTED;
    if (s_mutex == NULL || xSemaphoreTake(s_mutex, pdMS_TO_TICKS(50)) != pdTRUE) {
        return ESP_ERR_TIMEOUT;
    }
    if (!s_stream_active || s_stream_session_generation != session_generation ||
        strcmp(s_stream_id, stream_id) != 0 || s_stream_producer_done ||
        is_cancelled(NULL) || seq != s_stream_expected_seq ||
        s_stream_status.received_bytes + pcm_bytes > VOICE_STREAM_MAX_BYTES) {
        xSemaphoreGive(s_mutex);
        return ESP_ERR_INVALID_STATE;
    }
    /* An ACK may reach the client just before async cleanup. Queue a bounded
     * discard job in that window so the retriable 429 does not abandon a body. */
    int slot = -1;
    if (!s_stream_rx_inflight) {
        for (uint8_t i = 0; i < s_stream_slot_count; ++i) {
            if (s_stream_slots[i] == STREAM_SLOT_FREE) {
                slot = i;
                break;
            }
        }
    }
    const bool reject_backpressure = s_stream_rx_inflight || slot < 0;
    if (!reject_backpressure) {
        s_stream_slots[slot] = STREAM_SLOT_RESERVED;
        s_stream_rx_inflight = true;
    }
    xSemaphoreGive(s_mutex);

    stream_rx_job_t job = {
        .request = request,
        .slot = slot >= 0 ? (uint8_t)slot : 0,
        .session_generation = session_generation,
        .seq = seq,
        .pcm_bytes = pcm_bytes,
        .wire_bytes = wire_bytes,
        .mulaw = mulaw,
        .reject_backpressure = reject_backpressure,
    };
    snprintf(job.stream_id, sizeof(job.stream_id), "%s", stream_id);
    httpd_req_t *async_request = NULL;
    esp_err_t err = httpd_req_async_handler_begin(request, &async_request);
    if (err != ESP_OK) {
        if (reject_backpressure) {
            (void)reject_backpressure_request(&job);
            return ESP_OK;
        }
        goto rollback;
    }
    job.request = async_request;
    if (!reject_backpressure) {
        if (s_mutex == NULL || xSemaphoreTake(s_mutex, pdMS_TO_TICKS(50)) != pdTRUE) {
            err = ESP_ERR_TIMEOUT;
            goto rollback;
        }
        if (!s_stream_active || s_stream_session_generation != session_generation ||
            strcmp(s_stream_id, stream_id) != 0 || !s_stream_rx_inflight ||
            is_cancelled(NULL)) {
            xSemaphoreGive(s_mutex);
            err = ESP_ERR_INVALID_STATE;
            goto rollback;
        }
        xSemaphoreGive(s_mutex);
    }
    if (xQueueSend(s_stream_rx_jobs, &job, 0) != pdTRUE) {
        (void)reject_backpressure_request(&job);
        (void)httpd_req_async_handler_complete(async_request);
        goto rollback_cleanup;
    }
    return ESP_OK;

rollback:
    if (!reject_backpressure) {
        /* The async queue path could not take ownership. Drain the finite body
         * before returning a retryable response to avoid a keep-alive RST. */
        job.request = async_request != NULL ? async_request : request;
        (void)reject_backpressure_request(&job);
        if (async_request != NULL) (void)httpd_req_async_handler_complete(async_request);
        goto rollback_cleanup;
    }
    return err;

rollback_cleanup:
    if (s_mutex != NULL && xSemaphoreTake(s_mutex, portMAX_DELAY) == pdTRUE) {
        if (!reject_backpressure && slot >= 0) {
            stream_release_slot_locked((uint8_t)slot);
            s_stream_rx_inflight = false;
        }
        xSemaphoreGive(s_mutex);
    }
    return ESP_OK;
}

esp_err_t voice_service_stream_end(uint32_t session_generation,
                                   const char *stream_id)
{
    if (stream_id == NULL || s_mutex == NULL) return ESP_ERR_INVALID_ARG;
    if (xSemaphoreTake(s_mutex, pdMS_TO_TICKS(50)) != pdTRUE) return ESP_ERR_TIMEOUT;
    if (!s_stream_active || s_stream_session_generation != session_generation ||
        strcmp(s_stream_id, stream_id) != 0 || s_stream_producer_done ||
        is_cancelled(NULL)) {
        xSemaphoreGive(s_mutex);
        return ESP_ERR_INVALID_STATE;
    }
    /* The owner may retry end after the prior chunk's RX cleanup completes. */
    if (s_stream_rx_inflight) {
        xSemaphoreGive(s_mutex);
        return ESP_ERR_TIMEOUT;
    }
    const stream_item_t item = {.kind = STREAM_ITEM_END};
    if (xQueueSend(s_stream_items, &item, 0) != pdTRUE) {
        xSemaphoreGive(s_mutex);
        return ESP_ERR_TIMEOUT;
    }
    s_stream_producer_done = true;
    s_stream_status.producer_done = true;
    s_stream_last_activity_us = esp_timer_get_time();
    snprintf(s_phase, sizeof(s_phase), "draining");
    xSemaphoreGive(s_mutex);
    return ESP_OK;
}
