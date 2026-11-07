#include "rtc_camera_service.h"

#include <stdlib.h>
#include <stdatomic.h>
#include <string.h>

#include "cJSON.h"
#include "camera_preview.h"
#include "device_control.h"
#include "esp_heap_caps.h"
#include "esp_log.h"
#include "esp_peer.h"
#include "esp_peer_default.h"
#include "esp_timer.h"
#include "freertos/FreeRTOS.h"
#include "freertos/queue.h"
#include "freertos/task.h"
#include "hardware_config.h"
#include "network_service.h"
#include "task_layout.h"
#include "wake_service.h"

#define TAG "rtc_camera"
#define RTC_SIGNAL_VALUE_MAX 2047
#define RTC_WORKER_STACK_BYTES (12 * 1024)
#define RTC_COMMAND_DEPTH 2
#define RTC_WORKER_PRIORITY 3
#define RTC_FRAME_INTERVAL_MS 500
#define RTC_MAX_FRAME_BYTES (128 * 1024)
#define RTC_MAX_CHUNK_BYTES (12 * 1024)
#define RTC_FRAME_HEADER_BYTES 28
#define RTC_PACKET_BYTES (RTC_FRAME_HEADER_BYTES + RTC_MAX_CHUNK_BYTES)
#define RTC_LABEL "xiaod.camera.jpeg.v1"
#define RTC_DATA_CHANNEL_RECV_CACHE_BYTES (4 * 1024)

typedef enum {
    RTC_COMMAND_OFFER,
    RTC_COMMAND_CANDIDATE,
    RTC_COMMAND_CLOSE,
    RTC_COMMAND_LEASE,
} rtc_command_kind_t;

typedef struct {
    rtc_command_kind_t kind;
    char session_id[DEVICE_SESSION_ID_MAX + 1];
    char negotiation_id[33];
    char sdp[RTC_SIGNAL_VALUE_MAX + 1];
    uint32_t lease_ms;
} rtc_command_t;

static QueueHandle_t s_commands;
static StaticQueue_t s_command_queue_control;
static uint8_t *s_command_queue_storage;
static rtc_command_t *s_command_scratch;
static TaskHandle_t s_worker;
static esp_peer_handle_t s_peer;
static esp_peer_default_cfg_t s_peer_extra;
static bool s_peer_connected;
static bool s_channel_open;
static bool s_active_offer_received;
static uint16_t s_channel_stream_id;
static char s_active_session[DEVICE_SESSION_ID_MAX + 1];
static char s_active_negotiation[33];
static char s_remote_sdp[RTC_SIGNAL_VALUE_MAX + 1];
static uint8_t *s_packet;
static uint32_t s_last_frame_sequence;
static bool s_has_frame_sequence;
static bool s_available;
static bool s_conversation_lease;
static bool s_lease_release_pending;
static bool s_lease_stop_failure_logged;
static bool s_mainloop_failure_logged;
static bool s_close_rc_failure_logged;
static atomic_bool s_session_invalidate_pending = ATOMIC_VAR_INIT(false);
static int32_t s_last_logged_peer_state = -1;
static int64_t s_lease_expires_us;
static char s_lease_session[DEVICE_SESSION_ID_MAX + 1];
static char s_lease_negotiation[33];
static portMUX_TYPE s_diag_mux = portMUX_INITIALIZER_UNLOCKED;
static rtc_camera_service_status_t s_diag = {
    .stage = RTC_CAMERA_STAGE_IDLE,
    .last_rc = ESP_OK,
    .last_state = -1,
};

void rtc_peer_allocator_link_anchor(void);

static void log_heap_snapshot(const char *event)
{
    ESP_LOGI(TAG, "%s internal_free=%u internal_largest=%u internal_min=%u",
             event,
             (unsigned)heap_caps_get_free_size(MALLOC_CAP_INTERNAL | MALLOC_CAP_8BIT),
             (unsigned)heap_caps_get_largest_free_block(MALLOC_CAP_INTERNAL | MALLOC_CAP_8BIT),
             (unsigned)heap_caps_get_minimum_free_size(MALLOC_CAP_INTERNAL | MALLOC_CAP_8BIT));
}

static void diag_record(rtc_camera_stage_t stage, int32_t rc)
{
    portENTER_CRITICAL(&s_diag_mux);
    s_diag.stage = stage;
    s_diag.last_rc = rc;
    portEXIT_CRITICAL(&s_diag_mux);
}

static void diag_state(int32_t state)
{
    portENTER_CRITICAL(&s_diag_mux);
    s_diag.last_state = state;
    portEXIT_CRITICAL(&s_diag_mux);
}

static void diag_flags(bool available, bool peer_running, bool peer_connected,
                       bool channel_open)
{
    portENTER_CRITICAL(&s_diag_mux);
    s_diag.available = available;
    s_diag.peer_running = peer_running;
    s_diag.peer_connected = peer_connected;
    s_diag.channel_open = channel_open;
    portEXIT_CRITICAL(&s_diag_mux);
}

static void diag_peer_flags(bool peer_running, bool peer_connected, bool channel_open)
{
    portENTER_CRITICAL(&s_diag_mux);
    s_diag.peer_running = peer_running;
    s_diag.peer_connected = peer_connected;
    s_diag.channel_open = channel_open;
    portEXIT_CRITICAL(&s_diag_mux);
}

static void diag_packet_sent(void)
{
    portENTER_CRITICAL(&s_diag_mux);
    ++s_diag.packets_sent;
    portEXIT_CRITICAL(&s_diag_mux);
}

static void diag_frame_sent(void)
{
    portENTER_CRITICAL(&s_diag_mux);
    ++s_diag.frames_sent;
    portEXIT_CRITICAL(&s_diag_mux);
}

static void diag_send_failed(void)
{
    portENTER_CRITICAL(&s_diag_mux);
    ++s_diag.send_failures;
    portEXIT_CRITICAL(&s_diag_mux);
}

static void diag_lease(bool active)
{
    portENTER_CRITICAL(&s_diag_mux);
    s_diag.conversation_lease_active = active;
    portEXIT_CRITICAL(&s_diag_mux);
}

const char *rtc_camera_service_stage_name(rtc_camera_stage_t stage)
{
    switch (stage) {
        case RTC_CAMERA_STAGE_INIT: return "init";
        case RTC_CAMERA_STAGE_PEER_OPEN: return "peer_open";
        case RTC_CAMERA_STAGE_NEW_CONNECTION: return "new_connection";
        case RTC_CAMERA_STAGE_SEND_OFFER: return "send_offer";
        case RTC_CAMERA_STAGE_MAIN_LOOP: return "mainloop";
        case RTC_CAMERA_STAGE_MESSAGE: return "message";
        case RTC_CAMERA_STAGE_CHANNEL_OPEN: return "channel_open";
        case RTC_CAMERA_STAGE_SEND_DATA: return "send_data";
        default: return "idle";
    }
}

void rtc_camera_service_get_status(rtc_camera_service_status_t *status)
{
    if (status == NULL) return;
    portENTER_CRITICAL(&s_diag_mux);
    *status = s_diag;
    portEXIT_CRITICAL(&s_diag_mux);
    status->internal_free = (uint32_t)heap_caps_get_free_size(MALLOC_CAP_INTERNAL | MALLOC_CAP_8BIT);
    status->internal_largest = (uint32_t)heap_caps_get_largest_free_block(MALLOC_CAP_INTERNAL | MALLOC_CAP_8BIT);
    status->dma_free = (uint32_t)heap_caps_get_free_size(MALLOC_CAP_DMA | MALLOC_CAP_INTERNAL);
    status->dma_largest = (uint32_t)heap_caps_get_largest_free_block(MALLOC_CAP_DMA | MALLOC_CAP_INTERNAL);
}

static void write_be16(uint8_t *p, uint16_t value)
{
    p[0] = (uint8_t)(value >> 8);
    p[1] = (uint8_t)value;
}

static void write_be32(uint8_t *p, uint32_t value)
{
    p[0] = (uint8_t)(value >> 24);
    p[1] = (uint8_t)(value >> 16);
    p[2] = (uint8_t)(value >> 8);
    p[3] = (uint8_t)value;
}

static bool valid_token(const char *value, size_t expected_len)
{
    if (value == NULL || strlen(value) != expected_len) return false;
    for (size_t i = 0; i < expected_len; ++i) {
        const char ch = value[i];
        if (!((ch >= '0' && ch <= '9') || (ch >= 'a' && ch <= 'f'))) return false;
    }
    return true;
}

static bool send_signal(const char *type, const char *value)
{
    if (s_active_negotiation[0] == '\0') return false;
    return network_service_queue_rtc_signal(s_active_session, s_active_negotiation,
                                            type, value);
}

static int peer_state_handler(esp_peer_state_t state, void *ctx)
{
    (void)ctx;
    if (state == ESP_PEER_STATE_CONNECTED) s_peer_connected = true;
    if (state == ESP_PEER_STATE_DISCONNECTED || state == ESP_PEER_STATE_CONNECT_FAILED ||
        state == ESP_PEER_STATE_CLOSED) {
        s_peer_connected = false;
        s_channel_open = false;
    }
    if (state == ESP_PEER_STATE_DATA_CHANNEL_CLOSED ||
        state == ESP_PEER_STATE_DATA_CHANNEL_DISCONNECTED) s_channel_open = false;
    const bool changed = s_last_logged_peer_state != (int32_t)state;
    s_last_logged_peer_state = (int32_t)state;
    diag_state((int32_t)state);
    diag_peer_flags(s_peer != NULL, s_peer_connected, s_channel_open);
    if (changed) {
        ESP_LOGI(TAG, "peer_state_transition state=%d peer_connected=%d channel_open=%d",
                 (int)state, s_peer_connected, s_channel_open);
        if (state == ESP_PEER_STATE_CONNECTED ||
            state == ESP_PEER_STATE_DATA_CHANNEL_CONNECTED ||
            state == ESP_PEER_STATE_DATA_CHANNEL_OPENED) {
            log_heap_snapshot("peer_state_transition");
        }
    }
    return 0;
}

static int peer_message_handler(esp_peer_msg_t *message, void *ctx)
{
    (void)ctx;
    if (message == NULL || message->data == NULL || message->size <= 0 ||
        message->size > RTC_SIGNAL_VALUE_MAX) {
        diag_record(RTC_CAMERA_STAGE_MESSAGE, ESP_ERR_INVALID_ARG);
        return -1;
    }
    if (message->type == ESP_PEER_MSG_TYPE_SDP) {
        if (!s_active_offer_received) return -1;
        size_t length = (size_t)message->size;
        if (message->data[length - 1] == '\0') --length;
        if (length == 0 || length > RTC_SIGNAL_VALUE_MAX) return -1;
        char sdp[RTC_SIGNAL_VALUE_MAX + 1];
        memcpy(sdp, message->data, length);
        sdp[length] = '\0';
        if (!send_signal("answer", sdp)) {
            diag_record(RTC_CAMERA_STAGE_MESSAGE, ESP_FAIL);
            ESP_LOGW(TAG, "answer_signal_rejected");
            return -1;
        }
    } else if (message->type == ESP_PEER_MSG_TYPE_CANDIDATE) {
        size_t length = (size_t)message->size;
        if (message->data[length - 1] == '\0') --length;
        if (length == 0 || length > 1024) return -1;
        char candidate[1025];
        memcpy(candidate, message->data, length);
        candidate[length] = '\0';
        if (!send_signal("candidate", candidate)) {
            diag_record(RTC_CAMERA_STAGE_MESSAGE, ESP_FAIL);
            ESP_LOGW(TAG, "candidate_signal_rejected");
            return -1;
        }
    }
    diag_record(RTC_CAMERA_STAGE_MESSAGE, ESP_OK);
    return 0;
}

static int peer_data_handler(esp_peer_data_frame_t *frame, void *ctx)
{
    (void)frame;
    (void)ctx;
    return 0;
}

static int peer_channel_open_handler(esp_peer_data_channel_info_t *channel, void *ctx)
{
    (void)ctx;
    if (channel == NULL || channel->label == NULL || strcmp(channel->label, RTC_LABEL) != 0) {
        diag_record(RTC_CAMERA_STAGE_CHANNEL_OPEN, ESP_ERR_INVALID_ARG);
        return -1;
    }
    s_channel_stream_id = channel->stream_id;
    s_channel_open = true;
    diag_record(RTC_CAMERA_STAGE_CHANNEL_OPEN, ESP_OK);
    diag_peer_flags(s_peer != NULL, s_peer_connected, s_channel_open);
    ESP_LOGI(TAG, "data_channel_open");
    log_heap_snapshot("data_channel_open");
    return 0;
}

static int peer_channel_close_handler(esp_peer_data_channel_info_t *channel, void *ctx)
{
    (void)ctx;
    if (channel == NULL || channel->stream_id == s_channel_stream_id) s_channel_open = false;
    diag_peer_flags(s_peer != NULL, s_peer_connected, s_channel_open);
    return 0;
}

static void close_peer(void)
{
    s_peer_connected = false;
    s_channel_open = false;
    s_channel_stream_id = 0;
    if (s_peer != NULL) {
        const int close_rc = esp_peer_close(s_peer);
        s_peer = NULL;
        ESP_LOGI(TAG, "peer_close rc=%d", close_rc);
        if (close_rc != ESP_PEER_ERR_NONE && !s_close_rc_failure_logged) {
            s_close_rc_failure_logged = true;
            ESP_LOGW(TAG, "peer_close_nonzero rc=%d", close_rc);
        } else if (close_rc == ESP_PEER_ERR_NONE) {
            s_close_rc_failure_logged = false;
        }
    }
    diag_peer_flags(false, false, false);
    s_active_session[0] = '\0';
    s_active_negotiation[0] = '\0';
    s_remote_sdp[0] = '\0';
    s_active_offer_received = false;
    s_has_frame_sequence = false;
}

static bool release_conversation_lease(void)
{
    if (!s_conversation_lease && !s_lease_release_pending) return true;
    s_lease_release_pending = true;
    const esp_err_t stop_err = camera_preview_park_and_wait(6000);
    if (stop_err != ESP_OK) {
        diag_record(RTC_CAMERA_STAGE_SEND_DATA, stop_err);
        if (!s_lease_stop_failure_logged) {
            s_lease_stop_failure_logged = true;
            ESP_LOGW(TAG, "lease_release_camera_stop_failed rc=%ld",
                     (long)stop_err);
        }
        return false;
    }
    log_heap_snapshot("lease_release_before_peer_close");
    close_peer();
    /* Consume the wake token even when invalidation beat the first lease.
     * Park must succeed first so the wake owner cannot race the camera. */
    wake_service_conversation_lease_end();
    s_conversation_lease = false;
    diag_lease(false);
    s_lease_release_pending = false;
    if (s_lease_stop_failure_logged) {
        ESP_LOGI(TAG, "lease_release_camera_stop_recovered");
    }
    s_lease_stop_failure_logged = false;
    s_lease_expires_us = 0;
    s_lease_session[0] = '\0';
    s_lease_negotiation[0] = '\0';
    return true;
}

static esp_err_t open_offer(const rtc_command_t *command)
{
    close_peer();
    memcpy(s_active_session, command->session_id, sizeof(s_active_session));
    memcpy(s_active_negotiation, command->negotiation_id, sizeof(s_active_negotiation));
    memcpy(s_remote_sdp, command->sdp, strlen(command->sdp) + 1);
    s_active_offer_received = true;

    memset(&s_peer_extra, 0, sizeof(s_peer_extra));
    s_peer_extra.agent_recv_timeout = 100;
    s_peer_extra.max_candidates = 4;
    s_peer_extra.data_ch_cfg.recv_cache_size = RTC_DATA_CHANNEL_RECV_CACHE_BYTES;
    s_peer_extra.data_ch_cfg.send_cache_size = 128 * 1024;
    s_peer_extra.data_ch_cfg.cache_timeout = 500;

    esp_peer_cfg_t cfg = {
        .role = ESP_PEER_ROLE_CONTROLLED,
        .audio_dir = ESP_PEER_MEDIA_DIR_NONE,
        .video_dir = ESP_PEER_MEDIA_DIR_NONE,
        .no_auto_reconnect = true,
        .enable_data_channel = true,
        .manual_ch_create = true,
        .extra_cfg = &s_peer_extra,
        .extra_size = sizeof(s_peer_extra),
        .on_state = peer_state_handler,
        .on_msg = peer_message_handler,
        .on_data = peer_data_handler,
        .on_channel_open = peer_channel_open_handler,
        .on_channel_close = peer_channel_close_handler,
    };
    s_mainloop_failure_logged = false;
    s_last_logged_peer_state = -1;
    log_heap_snapshot("peer_open_before");
    const int open_result = esp_peer_open(&cfg, esp_peer_get_default_impl(), &s_peer);
    if (open_result != ESP_PEER_ERR_NONE || s_peer == NULL) {
        log_heap_snapshot("peer_open_failed");
        diag_record(RTC_CAMERA_STAGE_PEER_OPEN,
                    open_result != ESP_PEER_ERR_NONE ? open_result : ESP_FAIL);
        close_peer();
        return ESP_FAIL;
    }
    log_heap_snapshot("peer_open_after");
    diag_peer_flags(true, s_peer_connected, s_channel_open);
    const int connection_result = esp_peer_new_connection(s_peer);
    diag_record(RTC_CAMERA_STAGE_NEW_CONNECTION, connection_result);
    if (connection_result != ESP_PEER_ERR_NONE) {
        log_heap_snapshot("peer_new_connection_failed");
        close_peer();
        return ESP_FAIL;
    }
    log_heap_snapshot("peer_new_connection_after");
    esp_peer_msg_t remote_offer = {
        .type = ESP_PEER_MSG_TYPE_SDP,
        .data = (uint8_t *)s_remote_sdp,
        .size = (int)strlen(s_remote_sdp) + 1,
    };
    const int offer_result = esp_peer_send_msg(s_peer, &remote_offer);
    diag_record(RTC_CAMERA_STAGE_SEND_OFFER, offer_result);
    if (offer_result != ESP_PEER_ERR_NONE) {
        log_heap_snapshot("peer_send_offer_failed");
        close_peer();
        return ESP_FAIL;
    }
    log_heap_snapshot("peer_send_offer_after");
    return ESP_OK;
}

static bool send_frame(void)
{
    if (s_peer == NULL || !s_peer_connected || !s_channel_open || s_packet == NULL) return false;
    camera_preview_status_t preview = {0};
    camera_preview_get_status(&preview);
    if (!preview.requested || !preview.frame_ready) return false;

    uint8_t *jpeg = NULL;
    size_t length = 0;
    uint16_t width = 0, height = 0;
    uint32_t sequence = 0, age_ms = 0, checksum = 0;
    const esp_err_t copy_err = camera_preview_copy_frame(&jpeg, &length, &width, &height,
                                                          &sequence, &age_ms, &checksum);
    (void)checksum;
    if (copy_err != ESP_OK || jpeg == NULL) {
        diag_record(RTC_CAMERA_STAGE_SEND_DATA, copy_err);
        diag_send_failed();
        return false;
    }
    if (length == 0 || length > RTC_MAX_FRAME_BYTES || width != CAMERA_FRAME_WIDTH ||
        height != CAMERA_FRAME_HEIGHT || (s_has_frame_sequence && sequence == s_last_frame_sequence)) {
        heap_caps_free(jpeg);
        return false;
    }

    bool sent_all = true;
    for (size_t offset = 0; offset < length; offset += RTC_MAX_CHUNK_BYTES) {
        const size_t chunk_len = (length - offset) > RTC_MAX_CHUNK_BYTES
                                     ? RTC_MAX_CHUNK_BYTES : length - offset;
        uint8_t *header = s_packet;
        memcpy(header, "XDJ1", 4);
        header[4] = 1;
        header[5] = 0;
        write_be16(header + 6, RTC_FRAME_HEADER_BYTES);
        write_be32(header + 8, sequence);
        write_be32(header + 12, (uint32_t)length);
        write_be32(header + 16, (uint32_t)offset);
        write_be16(header + 20, width);
        write_be16(header + 22, height);
        write_be32(header + 24, age_ms);
        memcpy(header + RTC_FRAME_HEADER_BYTES, jpeg + offset, chunk_len);
        esp_peer_data_frame_t frame = {
            .type = ESP_PEER_DATA_CHANNEL_DATA,
            .stream_id = s_channel_stream_id,
            .data = header,
            .size = (int)(RTC_FRAME_HEADER_BYTES + chunk_len),
        };
        const int send_result = esp_peer_send_data(s_peer, &frame);
        diag_record(RTC_CAMERA_STAGE_SEND_DATA, send_result);
        if (send_result != ESP_PEER_ERR_NONE) {
            diag_send_failed();
            sent_all = false;
            break;
        }
        diag_packet_sent();
    }
    heap_caps_free(jpeg);
    if (sent_all) {
        s_last_frame_sequence = sequence;
        s_has_frame_sequence = true;
        diag_frame_sent();
    }
    return sent_all;
}

static void process_command(const rtc_command_t *command)
{
    if (atomic_load_explicit(&s_session_invalidate_pending, memory_order_acquire)) return;
    if (command->kind == RTC_COMMAND_LEASE) {
        if (command->lease_ms < 1000 || command->lease_ms > 15000 ||
            !network_service_camera_rtc_session_matches(command->session_id) ||
            s_lease_release_pending) return;
        if (!s_conversation_lease) {
            if (atomic_load_explicit(&s_session_invalidate_pending,
                                     memory_order_acquire)) return;
            if (!wake_service_conversation_lease_begin()) return;
            s_conversation_lease = true;
            diag_lease(true);
            memcpy(s_lease_session, command->session_id, sizeof(s_lease_session));
            memcpy(s_lease_negotiation, command->negotiation_id,
                   sizeof(s_lease_negotiation));
        }
        if (strcmp(command->session_id, s_lease_session) != 0 ||
            strcmp(command->negotiation_id, s_lease_negotiation) != 0) return;
        s_lease_expires_us = esp_timer_get_time() + (int64_t)command->lease_ms * 1000;
        return;
    }
    if (command->kind == RTC_COMMAND_CLOSE) {
        if (strcmp(command->session_id, s_lease_session) == 0 &&
            strcmp(command->negotiation_id, s_lease_negotiation) == 0) {
            (void)release_conversation_lease();
        }
        return;
    }
    if (command->kind == RTC_COMMAND_CANDIDATE) {
        if (s_peer == NULL || strcmp(command->session_id, s_active_session) != 0 ||
            strcmp(command->negotiation_id, s_active_negotiation) != 0) return;
        esp_peer_msg_t candidate = {
            .type = ESP_PEER_MSG_TYPE_CANDIDATE,
            .data = (uint8_t *)command->sdp,
            .size = (int)strlen(command->sdp) + 1,
        };
        const int candidate_result = esp_peer_send_msg(s_peer, &candidate);
        diag_record(RTC_CAMERA_STAGE_MESSAGE, candidate_result);
        if (candidate_result != ESP_PEER_ERR_NONE) {
            ESP_LOGW(TAG, "candidate_rejected");
        }
        return;
    }
    if (command->kind == RTC_COMMAND_OFFER) {
        if (!s_conversation_lease ||
            strcmp(command->session_id, s_lease_session) != 0 ||
            strcmp(command->negotiation_id, s_lease_negotiation) != 0) return;
        device_control_status_t control = {0};
        device_control_get_status(&control);
        if (!control.session_ready ||
            !network_service_camera_rtc_session_matches(command->session_id)) return;
        const esp_err_t err = open_offer(command);
        if (err != ESP_OK) {
            ESP_LOGW(TAG, "offer_open_failed err=%s", esp_err_to_name(err));
            (void)network_service_queue_rtc_signal(command->session_id,
                                                   command->negotiation_id, "close", NULL);
            (void)release_conversation_lease();
        }
    }
}

static void rtc_worker(void *argument)
{
    (void)argument;
    int64_t next_frame_us = 0;
    for (;;) {
        if (atomic_exchange_explicit(&s_session_invalidate_pending, false,
                                     memory_order_acq_rel)) {
            if (s_commands != NULL) (void)xQueueReset(s_commands);
            s_lease_release_pending = true;
        }
        if (s_lease_release_pending) {
            /* Pending network renewals/offers are fenced while park retries. */
            if (s_commands != NULL) (void)xQueueReset(s_commands);
            (void)release_conversation_lease();
            next_frame_us = esp_timer_get_time();
        } else if (s_command_scratch != NULL &&
            xQueueReceive(s_commands, s_command_scratch, 0) == pdTRUE) {
            if (atomic_exchange_explicit(&s_session_invalidate_pending, false,
                                         memory_order_acq_rel)) {
                if (s_commands != NULL) (void)xQueueReset(s_commands);
                s_lease_release_pending = true;
            } else {
                process_command(s_command_scratch);
            }
            next_frame_us = esp_timer_get_time();
        }
        if (s_peer != NULL && !s_lease_release_pending &&
            !atomic_load_explicit(&s_session_invalidate_pending,
                                  memory_order_acquire)) {
            if (!network_service_camera_rtc_session_matches(s_active_session)) {
                (void)release_conversation_lease();
                vTaskDelay(pdMS_TO_TICKS(20));
                continue;
            }
            const int peer_rc = esp_peer_main_loop(s_peer);
            diag_record(RTC_CAMERA_STAGE_MAIN_LOOP, peer_rc);
            if (peer_rc != ESP_PEER_ERR_NONE) {
                if (!s_mainloop_failure_logged) {
                    s_mainloop_failure_logged = true;
                    ESP_LOGW(TAG, "peer_main_loop_failed rc=%d", peer_rc);
                    log_heap_snapshot("peer_main_loop_failed");
                }
                (void)send_signal("close", NULL);
                (void)release_conversation_lease();
            }
            const int64_t now = esp_timer_get_time();
            if (now >= next_frame_us) {
                (void)send_frame();
                next_frame_us = now + (int64_t)RTC_FRAME_INTERVAL_MS * 1000;
            }
        }
        if (s_conversation_lease && !s_lease_release_pending &&
            esp_timer_get_time() >= s_lease_expires_us) {
            (void)send_signal("close", NULL);
            (void)release_conversation_lease();
        }
        vTaskDelay(pdMS_TO_TICKS(20));
    }
}

esp_err_t rtc_camera_service_init(void)
{
    if (s_worker != NULL) return ESP_OK;
    rtc_peer_allocator_link_anchor();
    diag_record(RTC_CAMERA_STAGE_INIT, ESP_OK);
    s_command_queue_storage = heap_caps_malloc(
        RTC_COMMAND_DEPTH * sizeof(rtc_command_t), MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);
    s_command_scratch = heap_caps_malloc(sizeof(rtc_command_t),
                                          MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);
    if (s_command_queue_storage == NULL || s_command_scratch == NULL) {
        heap_caps_free(s_command_queue_storage);
        heap_caps_free(s_command_scratch);
        s_command_queue_storage = NULL;
        s_command_scratch = NULL;
        diag_record(RTC_CAMERA_STAGE_INIT, ESP_ERR_NO_MEM);
        return ESP_ERR_NO_MEM;
    }
    memset(&s_command_queue_control, 0, sizeof(s_command_queue_control));
    s_commands = xQueueCreateStatic(RTC_COMMAND_DEPTH, sizeof(rtc_command_t),
                                     s_command_queue_storage, &s_command_queue_control);
    if (s_commands == NULL) {
        heap_caps_free(s_command_queue_storage);
        heap_caps_free(s_command_scratch);
        s_command_queue_storage = NULL;
        s_command_scratch = NULL;
        diag_record(RTC_CAMERA_STAGE_INIT, ESP_ERR_NO_MEM);
        return ESP_ERR_NO_MEM;
    }
    s_packet = heap_caps_malloc(RTC_PACKET_BYTES,
                                 MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);
    if (s_packet == NULL) {
        vQueueDelete(s_commands);
        s_commands = NULL;
        heap_caps_free(s_command_queue_storage);
        heap_caps_free(s_command_scratch);
        s_command_queue_storage = NULL;
        s_command_scratch = NULL;
        diag_record(RTC_CAMERA_STAGE_INIT, ESP_ERR_NO_MEM);
        return ESP_ERR_NO_MEM;
    }
    const uint32_t internal_free_before_worker =
        (uint32_t)heap_caps_get_free_size(MALLOC_CAP_INTERNAL | MALLOC_CAP_8BIT);
    const uint32_t internal_largest_before_worker =
        (uint32_t)heap_caps_get_largest_free_block(MALLOC_CAP_INTERNAL | MALLOC_CAP_8BIT);
    portENTER_CRITICAL(&s_diag_mux);
    s_diag.internal_free_before_worker = internal_free_before_worker;
    s_diag.internal_largest_before_worker = internal_largest_before_worker;
    portEXIT_CRITICAL(&s_diag_mux);
    if (xTaskCreatePinnedToCore(rtc_worker, "rtc_camera", RTC_WORKER_STACK_BYTES, NULL,
                                RTC_WORKER_PRIORITY, &s_worker,
                                SPHERIBOT_CORE_NETWORK) != pdPASS) {
        s_worker = NULL;
        heap_caps_free(s_packet);
        s_packet = NULL;
        vQueueDelete(s_commands);
        s_commands = NULL;
        heap_caps_free(s_command_queue_storage);
        heap_caps_free(s_command_scratch);
        s_command_queue_storage = NULL;
        s_command_scratch = NULL;
        diag_record(RTC_CAMERA_STAGE_INIT, ESP_ERR_NO_MEM);
        return ESP_ERR_NO_MEM;
    }
    s_available = true;
    diag_flags(true, false, false, false);
    diag_record(RTC_CAMERA_STAGE_IDLE, ESP_OK);
    return ESP_OK;
}

bool rtc_camera_service_available(void)
{
    return s_available;
}

bool rtc_camera_service_submit(const char *session_id, const char *negotiation_id,
                               const char *type, const char *value, size_t value_len)
{
    if (!s_available || session_id == NULL || strlen(session_id) == 0 ||
        strlen(session_id) > DEVICE_SESSION_ID_MAX ||
        !valid_token(negotiation_id, 32) || type == NULL || s_commands == NULL) return false;
    rtc_command_t *command = heap_caps_calloc(1, sizeof(*command),
                                               MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);
    if (command == NULL) return false;
    memcpy(command->session_id, session_id, strlen(session_id) + 1);
    memcpy(command->negotiation_id, negotiation_id, 33);
    if (strcmp(type, "offer") == 0) {
        if (value == NULL || value_len == 0 || value_len > RTC_SIGNAL_VALUE_MAX ||
            strlen(value) != value_len || value_len < 4 || memcmp(value, "v=0", 3) != 0) {
            heap_caps_free(command);
            return false;
        }
        command->kind = RTC_COMMAND_OFFER;
        memcpy(command->sdp, value, value_len);
        command->sdp[value_len] = '\0';
    } else if (strcmp(type, "close") == 0) {
        command->kind = RTC_COMMAND_CLOSE;
    } else if (strcmp(type, "lease") == 0) {
        if (value == NULL || value_len == 0 || value_len > 5 || strlen(value) != value_len) {
            heap_caps_free(command);
            return false;
        }
        char *end = NULL;
        const unsigned long lease_ms = strtoul(value, &end, 10);
        if (end == value || *end != '\0' || lease_ms < 1000 || lease_ms > 15000) {
            heap_caps_free(command);
            return false;
        }
        command->kind = RTC_COMMAND_LEASE;
        command->lease_ms = (uint32_t)lease_ms;
    } else if (strcmp(type, "candidate") == 0) {
        static const char candidate_prefix[] = "candidate:";
        if (value == NULL || value_len == 0 || value_len > 1024 ||
            strlen(value) != value_len || strncmp(value, candidate_prefix,
                                                    sizeof(candidate_prefix) - 1) != 0) {
            heap_caps_free(command);
            return false;
        }
        command->kind = RTC_COMMAND_CANDIDATE;
        memcpy(command->sdp, value, value_len);
        command->sdp[value_len] = '\0';
    } else {
        heap_caps_free(command);
        return false;
    }
    const bool queued = xQueueSend(s_commands, command, 0) == pdTRUE;
    heap_caps_free(command);
    return queued;
}

void rtc_camera_service_session_invalidated(void)
{
    atomic_store_explicit(&s_session_invalidate_pending, true, memory_order_release);
    if (s_commands != NULL) (void)xQueueReset(s_commands);
}
