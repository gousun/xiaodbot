#include "network_service.h"
#include "json_boundary.h"
#include "ota_service.h"

#include <math.h>
#include <limits.h>
#include <stdio.h>
#include <stdatomic.h>
#include <string.h>

#include "cJSON.h"
#include "camera_preview.h"
#include "rtc_camera_service.h"
#include "device_control.h"
#include "display_test.h"
#include "eye_face.h"
#include "driver/gpio.h"
#include "esp_event.h"
#include "esp_heap_caps.h"
#include "esp_log.h"
#include "esp_netif.h"
#include "esp_system.h"
#include "esp_timer.h"
#include "esp_wifi.h"
#include "esp_websocket_client.h"
#include "freertos/FreeRTOS.h"
#include "freertos/queue.h"
#include "freertos/task.h"
#include "hardware_config.h"
#include "net_config.h"
#include "device_config.h"
#include "ble_provision.h"
#include "ble_iot.h"
#include "cloud_time.h"
#include "nvs.h"
#include "run_mode.h"
#include "voice_service.h"
#include "wake_service.h"
#include "task_layout.h"

#define NETWORK_TASK_STACK 16384
#define NETWORK_TASK_PRIORITY 5
#define DISPLAY_TASK_STACK 4096
#define DISPLAY_TASK_PRIORITY 2
#define WS_RX_MAX_BYTES 8192
#define NETWORK_TX_DEPTH 12
#define NETWORK_TX_BYTES 2048
#define STATUS_TX_BYTES 3072
/* Wi-Fi/BLE coexistence can briefly back up TCP even with a strong RSSI.
 * Keep this below the PC's 6 s status deadline; actuator TTLs are independent. */
#define WS_TX_TIMEOUT_MS 4000
#define RTC_SIGNAL_MAX_BYTES 2047
#define VOICE_BUTTON_GPIO GPIO_NUM_1
#define VOICE_BUTTON_DEBOUNCE_US 30000

typedef struct {
    bool wifi_connected;
    bool ws_connected;
    char ip[16];
    bool manual_mode;
    bool armed;
    bool estop;
    float linear;
    float turn;
    char error[48];
} display_status_snapshot_t;

typedef struct {
    uint32_t manual_rx_count;
    uint32_t last_manual_rx_gap_ms;
    uint32_t max_manual_rx_gap_ms;
    uint32_t max_manual_submit_us;
    uint32_t max_ws_tx_us;
    uint32_t tx_queue_drop_count;
    uint32_t wifi_disconnect_count;
    int32_t last_wifi_disconnect_reason;
    uint32_t ws_error_count;
    int32_t last_ws_error_type;
    int32_t last_ws_errno;
    uint32_t ws_disconnect_count;
    uint32_t ws_closed_count;
    int32_t last_ws_close_status_code;
    uint32_t send_text_fail_count;
    uint32_t send_text_short_count;
    uint32_t max_send_text_us;
} network_diagnostics_snapshot_t;

typedef struct {
    uint32_t wifi_disconnect_count;
    int32_t last_wifi_disconnect_reason;
    uint32_t ws_error_count;
    int32_t last_ws_error_type;
    int32_t last_ws_errno;
    uint32_t ws_disconnect_count;
    uint32_t ws_closed_count;
    int32_t last_ws_close_status_code;
    uint32_t send_text_fail_count;
    uint32_t send_text_short_count;
    uint32_t max_send_text_us;
} network_event_diagnostics_t;

typedef struct {
    network_diagnostics_snapshot_t values;
    network_event_diagnostics_t persistent;
    bool tracking_active;
    int64_t last_manual_rx_us;
    uint32_t generation;
} network_diagnostics_state_t;

/* net_diagnostics.transport positional contract (all uint32 values):
 * wifi_drop_count, wifi_reason, ws_error_count, ws_disconnect_count,
 * ws_closed_count, ws_error_type, ws_errno, ws_close_code,
 * ws_send_fail_count, ws_send_short_count, max_send_text_us.
 */

static const char *TAG = "network_service";
static TaskHandle_t s_network_task;
static TaskHandle_t s_display_task;
static QueueHandle_t s_tx_queue;
static StaticQueue_t s_tx_queue_control;
static uint8_t *s_tx_queue_storage;
static QueueHandle_t s_display_queue;
static esp_websocket_client_handle_t s_ws;
static net_config_t s_config;
static net_config_t s_candidate_config;
static bool s_candidate_pending;
static portMUX_TYPE s_config_mux = portMUX_INITIALIZER_UNLOCKED;
static atomic_uint s_config_generation;
static atomic_bool s_radio_requested=true;
static atomic_bool s_radio_off;
static bool s_wifi_initialized;

static bool s_configured;
static bool s_wifi_connected;
static bool s_wifi_started;
static bool s_ws_connected;
static char s_ip[16] = "0.0.0.0";
static char s_boot_id[17];
static char s_ready_session[DEVICE_SESSION_ID_MAX + 1];
static portMUX_TYPE s_rtc_session_mux = portMUX_INITIALIZER_UNLOCKED;
static _Atomic bool s_reconfigure_requested;
static char s_rx_buffer[WS_RX_MAX_BYTES + 1];
static size_t s_rx_length;
static size_t s_rx_expected;
static char s_last_network_error[48];
static int64_t s_next_wifi_retry_us;
static uint32_t s_wifi_retry_ms = 1000;
static portMUX_TYPE s_network_diagnostics_mux = portMUX_INITIALIZER_UNLOCKED;
static network_diagnostics_state_t s_network_diagnostics;
static int s_voice_button_raw_level = 1;
static int s_voice_button_stable_level = 1;
static int64_t s_voice_button_raw_since_us;
static _Atomic uint32_t s_voice_request_counter;
static bool s_voice_button_ready;
static _Atomic bool s_capture_display_active;

static bool queue_text(const char *text);

static uint32_t clamp_duration_us(int64_t duration_us)
{
    if (duration_us <= 0) return 0;
    return duration_us > UINT32_MAX ? UINT32_MAX : (uint32_t)duration_us;
}

static void network_diagnostics_clear_tracking(void)
{
    portENTER_CRITICAL(&s_network_diagnostics_mux);
    s_network_diagnostics.tracking_active = false;
    s_network_diagnostics.last_manual_rx_us = 0;
    portEXIT_CRITICAL(&s_network_diagnostics_mux);
}

static void network_diagnostics_start_manual_segment(int64_t rx_us,
                                                      uint32_t submit_us)
{
    portENTER_CRITICAL(&s_network_diagnostics_mux);
    ++s_network_diagnostics.generation;
    s_network_diagnostics.tracking_active = true;
    s_network_diagnostics.last_manual_rx_us = rx_us;
    s_network_diagnostics.values.manual_rx_count = 0;
    s_network_diagnostics.values.last_manual_rx_gap_ms = 0;
    s_network_diagnostics.values.max_manual_rx_gap_ms = 0;
    s_network_diagnostics.values.max_manual_submit_us = 0;
    s_network_diagnostics.values.max_ws_tx_us = 0;
    s_network_diagnostics.values.tx_queue_drop_count = 0;
    s_network_diagnostics.values.manual_rx_count = 1;
    s_network_diagnostics.values.max_manual_submit_us = submit_us;
    portEXIT_CRITICAL(&s_network_diagnostics_mux);
}

static void network_diagnostics_record_manual(int64_t rx_us,
                                               uint32_t submit_us)
{
    portENTER_CRITICAL(&s_network_diagnostics_mux);
    if (s_network_diagnostics.tracking_active) {
        network_diagnostics_snapshot_t *values = &s_network_diagnostics.values;
        if (values->manual_rx_count != UINT32_MAX) ++values->manual_rx_count;
        uint32_t gap_ms = 0;
        if (s_network_diagnostics.last_manual_rx_us > 0 &&
            rx_us > s_network_diagnostics.last_manual_rx_us) {
            gap_ms = clamp_duration_us(rx_us - s_network_diagnostics.last_manual_rx_us) / 1000;
        }
        values->last_manual_rx_gap_ms = gap_ms;
        if (gap_ms > values->max_manual_rx_gap_ms) {
            values->max_manual_rx_gap_ms = gap_ms;
        }
        if (submit_us > values->max_manual_submit_us) {
            values->max_manual_submit_us = submit_us;
        }
        s_network_diagnostics.last_manual_rx_us = rx_us;
    }
    portEXIT_CRITICAL(&s_network_diagnostics_mux);
}

static bool network_diagnostics_tx_begin(uint32_t *generation)
{
    bool active;
    portENTER_CRITICAL(&s_network_diagnostics_mux);
    active = s_network_diagnostics.tracking_active;
    if (generation != NULL) *generation = s_network_diagnostics.generation;
    portEXIT_CRITICAL(&s_network_diagnostics_mux);
    return active;
}

static void network_diagnostics_record_tx(uint32_t generation, bool tracked,
                                           int64_t started_us)
{
    if (!tracked) return;
    const uint32_t duration_us = clamp_duration_us(esp_timer_get_time() - started_us);
    portENTER_CRITICAL(&s_network_diagnostics_mux);
    if (generation == s_network_diagnostics.generation &&
        duration_us > s_network_diagnostics.values.max_ws_tx_us) {
        s_network_diagnostics.values.max_ws_tx_us = duration_us;
    }
    portEXIT_CRITICAL(&s_network_diagnostics_mux);
}

static void network_diagnostics_record_tx_drop(void)
{
    portENTER_CRITICAL(&s_network_diagnostics_mux);
    if (s_network_diagnostics.tracking_active &&
        s_network_diagnostics.values.tx_queue_drop_count != UINT32_MAX) {
        ++s_network_diagnostics.values.tx_queue_drop_count;
    }
    portEXIT_CRITICAL(&s_network_diagnostics_mux);
}

static void network_diagnostics_snapshot(network_diagnostics_snapshot_t *snapshot)
{
    if (snapshot == NULL) return;
    portENTER_CRITICAL(&s_network_diagnostics_mux);
    *snapshot = s_network_diagnostics.values;
    snapshot->wifi_disconnect_count = s_network_diagnostics.persistent.wifi_disconnect_count;
    snapshot->last_wifi_disconnect_reason = s_network_diagnostics.persistent.last_wifi_disconnect_reason;
    snapshot->ws_error_count = s_network_diagnostics.persistent.ws_error_count;
    snapshot->last_ws_error_type = s_network_diagnostics.persistent.last_ws_error_type;
    snapshot->last_ws_errno = s_network_diagnostics.persistent.last_ws_errno;
    snapshot->ws_disconnect_count = s_network_diagnostics.persistent.ws_disconnect_count;
    snapshot->ws_closed_count = s_network_diagnostics.persistent.ws_closed_count;
    snapshot->last_ws_close_status_code = s_network_diagnostics.persistent.last_ws_close_status_code;
    snapshot->send_text_fail_count = s_network_diagnostics.persistent.send_text_fail_count;
    snapshot->send_text_short_count = s_network_diagnostics.persistent.send_text_short_count;
    snapshot->max_send_text_us = s_network_diagnostics.persistent.max_send_text_us;
    portEXIT_CRITICAL(&s_network_diagnostics_mux);
}

static void network_diagnostics_increment(uint32_t *value)
{
    if (*value != UINT32_MAX) ++*value;
}

static uint32_t network_diagnostics_nonnegative_code(int32_t value, uint32_t maximum)
{
    if (value <= 0) return 0;
    return (uint32_t)value > maximum ? maximum : (uint32_t)value;
}

static void network_diagnostics_record_send_result(int sent, size_t expected,
                                                    int64_t started_us)
{
    const uint32_t duration_us = clamp_duration_us(esp_timer_get_time() - started_us);
    portENTER_CRITICAL(&s_network_diagnostics_mux);
    network_event_diagnostics_t *diag = &s_network_diagnostics.persistent;
    if (duration_us > diag->max_send_text_us) diag->max_send_text_us = duration_us;
    if (sent < 0) network_diagnostics_increment(&diag->send_text_fail_count);
    else if ((size_t)sent < expected) network_diagnostics_increment(&diag->send_text_short_count);
    portEXIT_CRITICAL(&s_network_diagnostics_mux);
}

static void poll_voice_button(int64_t now_us)
{
    if (!s_voice_button_ready) return;
    const int level = gpio_get_level(VOICE_BUTTON_GPIO);
    static int64_t held_since;
    static bool long_sent;
    if (level != 0) { held_since=0; long_sent=false; }
    else {
        if (held_since==0) held_since=now_us;
        if (!long_sent && now_us-held_since >= 5000000) {
            long_sent=true;
            voice_service_cancel();
            device_control_local_stop(false);
            (void)ble_provision_open();
        }
    }
    if (level != s_voice_button_raw_level) {
        s_voice_button_raw_level = level;
        s_voice_button_raw_since_us = now_us;
    }
    if (level == s_voice_button_stable_level ||
        now_us - s_voice_button_raw_since_us < VOICE_BUTTON_DEBOUNCE_US) return;
    s_voice_button_stable_level = level;
    if (level != 0) return;

    device_control_status_t status;
    device_control_get_status(&status);
    bool voice_busy = false;
    voice_service_get_status(&voice_busy, NULL, NULL, 0);
    const bool conversation_lease = wake_service_conversation_lease_active();
    const bool voice_session_active = conversation_lease || voice_busy;
    const bool cancel_active = voice_session_active || status.action_active;
    if (cancel_active) {
        /* Stop local outputs immediately; RTC worker parks the camera before
         * releasing the wake owner. Never wait for that park in this task. */
        voice_service_cancel();
        device_control_local_stop(false);
        rtc_camera_service_session_invalidated();
    }
    if (!s_ws_connected || s_ws == NULL ||
        !esp_websocket_client_is_connected(s_ws)) return;
    if (cancel_active && !voice_session_active) return;
    if (!cancel_active &&
        (strcmp(status.last_error, "state_busy") == 0 || !status.session_ready ||
         status.manual_mode || status.armed)) return;
    char request[192];
    const uint32_t request_number = atomic_fetch_add_explicit(
        &s_voice_request_counter, 1U, memory_order_relaxed) + 1U;
    const int written = snprintf(request, sizeof(request),
             "{\"type\":\"voice.request\",\"proto\":1,\"request_id\":\"%s-%lu\",\"action\":\"toggle\",\"local_cancel_requested\":%s}",
             s_boot_id, (unsigned long)request_number,
             cancel_active ? "true" : "false");
    if (written > 0 && (size_t)written < sizeof(request)) {
        if (!cancel_active && network_service_voice_wake_allowed())
            (void)wake_service_note_button_wake();
        if (!queue_text(request) && !cancel_active)
            wake_service_conversation_lease_end();
    }
}

bool network_service_queue_iot_message(const char *json)
{
 if(!json||strlen(json)>2047||!s_ws_connected)return false;
 bool ready=false;portENTER_CRITICAL(&s_rtc_session_mux);ready=s_ready_session[0]!=0;portEXIT_CRITICAL(&s_rtc_session_mux);
 return ready&&queue_text(json);
}

static bool valid_id(const char *value, size_t maximum)
{
    if (value == NULL || value[0] == '\0' || strlen(value) > maximum) return false;
    for (size_t i = 0; value[i] != '\0'; ++i) {
        const char ch = value[i];
        if (!((ch >= 'a' && ch <= 'z') || (ch >= 'A' && ch <= 'Z') ||
              (ch >= '0' && ch <= '9') || ch == '-' || ch == '_')) return false;
    }
    return true;
}

static bool valid_rtc_token(const char *value)
{
    if (value == NULL || strlen(value) != 32) return false;
    for (size_t i = 0; i < 32; ++i) {
        if (!((value[i] >= '0' && value[i] <= '9') ||
              (value[i] >= 'a' && value[i] <= 'f'))) return false;
    }
    return true;
}

static bool get_u32(const cJSON *object, const char *key, uint32_t *value)
{
    const cJSON *item = cJSON_GetObjectItemCaseSensitive(object, key);
    if (!cJSON_IsNumber(item) || !isfinite(item->valuedouble) || item->valuedouble < 0 ||
        item->valuedouble > UINT32_MAX || floor(item->valuedouble) != item->valuedouble) return false;
    *value = (uint32_t)item->valuedouble;
    return true;
}

static bool get_finite_number(const cJSON *object, const char *key, float *value)
{
    const cJSON *item = cJSON_GetObjectItemCaseSensitive(object, key);
    if (!cJSON_IsNumber(item) || !isfinite(item->valuedouble) ||
        item->valuedouble < -1.0 || item->valuedouble > 1.0) return false;
    *value = (float)item->valuedouble;
    return true;
}

static bool queue_text(const char *text)
{
    if (s_tx_queue == NULL || text == NULL) return false;
    char item[NETWORK_TX_BYTES];
    const size_t length = strlen(text);
    if (length >= sizeof(item)) {
        network_diagnostics_record_tx_drop();
        return false;
    }
    memcpy(item, text, length + 1);
    if (xQueueSend(s_tx_queue, item, 0) != pdTRUE) {
        network_diagnostics_record_tx_drop();
        return false;
    }
    return true;
}

bool network_service_camera_rtc_session_matches(const char *session_id)
{
    if (session_id == NULL || session_id[0] == '\0') return false;
    bool matches;
    portENTER_CRITICAL(&s_rtc_session_mux);
    matches = s_ws_connected && s_ready_session[0] != '\0' &&
              strcmp(s_ready_session, session_id) == 0;
    portEXIT_CRITICAL(&s_rtc_session_mux);
    return matches;
}

bool network_service_queue_rtc_signal(const char *session_id, const char *negotiation_id,
                                      const char *kind, const char *value)
{
    if (!network_service_camera_rtc_session_matches(session_id) ||
        !valid_rtc_token(negotiation_id) || kind == NULL ||
        (strcmp(kind, "answer") != 0 && strcmp(kind, "candidate") != 0 &&
         strcmp(kind, "close") != 0)) return false;
    cJSON *root = cJSON_CreateObject();
    cJSON *signal = cJSON_CreateObject();
    if (root == NULL || signal == NULL) {
        cJSON_Delete(root);
        cJSON_Delete(signal);
        return false;
    }
    cJSON_AddStringToObject(root, "type", "camera.rtc.signal");
    cJSON_AddNumberToObject(root, "proto", 1);
    cJSON_AddStringToObject(root, "negotiation_id", negotiation_id);
    cJSON_AddStringToObject(signal, "type", kind);
        if (strcmp(kind, "answer") == 0 || strcmp(kind, "candidate") == 0) {
        if (value == NULL || strlen(value) == 0 || strlen(value) > RTC_SIGNAL_MAX_BYTES) {
            cJSON_Delete(root);
            cJSON_Delete(signal);
            return false;
        }
        cJSON_AddStringToObject(signal, strcmp(kind, "answer") == 0 ? "sdp" : "candidate", value);
        if (strcmp(kind, "candidate") == 0) {
            /* The RTC camera transport has exactly one application m-line. */
            cJSON_AddStringToObject(signal, "sdpMid", "0");
            cJSON_AddNumberToObject(signal, "sdpMLineIndex", 0);
        }
    }
    if (!cJSON_AddItemToObject(root, "signal", signal)) {
        cJSON_Delete(root);
        cJSON_Delete(signal);
        return false;
    }
    char *serialized = cJSON_PrintUnformatted(root);
    cJSON_Delete(root);
    if (serialized == NULL) return false;
    const size_t length = strlen(serialized);
    const bool accepted = length <= RTC_SIGNAL_MAX_BYTES &&
                          network_service_camera_rtc_session_matches(session_id);
    const bool queued = accepted && queue_text(serialized);
    cJSON_free(serialized);
    return queued;
}

static void queue_ack(const char *command_id, uint32_t seq, uint32_t epoch, esp_err_t err)
{
    if (!valid_id(command_id, DEVICE_COMMAND_ID_MAX)) return;
    char output[256];
    const char *status = err == ESP_OK ? "accepted" : "error";
    int written;
    if (err == ESP_OK) {
        written = snprintf(output, sizeof(output),
                 "{\"type\":\"device.ack\",\"proto\":1,\"command_id\":\"%s\",\"seq\":%lu,\"epoch\":%lu,\"status\":\"%s\",\"error\":null}",
                 command_id, (unsigned long)seq, (unsigned long)epoch, status);
    } else {
        written = snprintf(output, sizeof(output),
                 "{\"type\":\"device.ack\",\"proto\":1,\"command_id\":\"%s\",\"seq\":%lu,\"epoch\":%lu,\"status\":\"error\",\"error\":\"%s\",\"retryable\":%s}",
                 command_id, (unsigned long)seq, (unsigned long)epoch,
                 esp_err_to_name(err), err == ESP_ERR_NOT_FINISHED ? "true" : "false");
    }
    if (written < 0 || (size_t)written >= sizeof(output)) {
        ESP_LOGE(TAG, "ACK JSON overflow; frame omitted");
        return;
    }
    queue_text(output);
}

static void report_action_result(const char *command_id, uint32_t seq, uint32_t epoch,
                                 const char *status, esp_err_t error)
{
    if (!valid_id(command_id, DEVICE_COMMAND_ID_MAX)) return;
    char output[256];
    int written;
    if (error == ESP_OK) {
        written = snprintf(output, sizeof(output),
                           "{\"type\":\"device.ack\",\"proto\":1,\"command_id\":\"%s\",\"seq\":%lu,\"epoch\":%lu,\"status\":\"%s\",\"error\":null}",
                           command_id, (unsigned long)seq, (unsigned long)epoch, status);
    } else {
        written = snprintf(output, sizeof(output),
                           "{\"type\":\"device.ack\",\"proto\":1,\"command_id\":\"%s\",\"seq\":%lu,\"epoch\":%lu,\"status\":\"%s\",\"error\":\"%s\"}",
                           command_id, (unsigned long)seq, (unsigned long)epoch, status,
                           esp_err_to_name(error));
    }
    if (written < 0 || (size_t)written >= sizeof(output)) {
        ESP_LOGE(TAG, "ACTION_ACK JSON overflow; frame omitted");
        return;
    }
    queue_text(output);
}

static int joint_index(const char *name)
{
    static const char *const names[DEVICE_JOINT_COUNT] = {
        "left_arm_lift", "left_arm_abduct", "right_arm_lift",
        "right_arm_abduct", "head_yaw", "head_lift",
    };
    for (int i = 0; i < DEVICE_JOINT_COUNT; ++i) {
        if (strcmp(name, names[i]) == 0) return i;
    }
    return -1;
}

static esp_err_t parse_action(const cJSON *payload, device_action_t *action)
{
    memset(action, 0, sizeof(*action));
    const cJSON *action_object = cJSON_GetObjectItemCaseSensitive(payload, "action");
    if (!cJSON_IsObject(action_object)) return ESP_ERR_INVALID_ARG;
    const cJSON *turn_id = cJSON_GetObjectItemCaseSensitive(payload, "turn_id");
    const cJSON *ttl = cJSON_GetObjectItemCaseSensitive(payload, "ttl_ms");
    uint32_t duration = 0;
    const cJSON *frames = cJSON_GetObjectItemCaseSensitive(action_object, "keyframes");
    const cJSON *name = cJSON_GetObjectItemCaseSensitive(action_object, "name");
    const cJSON *label = cJSON_GetObjectItemCaseSensitive(action_object, "label");
    const cJSON *loop = cJSON_GetObjectItemCaseSensitive(action_object, "loop");
    const cJSON *hold_head = cJSON_GetObjectItemCaseSensitive(action_object, "hold_head");
    if (hold_head != NULL && !cJSON_IsBool(hold_head)) return ESP_ERR_INVALID_ARG;
    action->hold_head = cJSON_IsTrue(hold_head);
    if (!cJSON_IsString(turn_id) || !valid_id(turn_id->valuestring, DEVICE_COMMAND_ID_MAX) ||
        !cJSON_IsObject(action_object) || !cJSON_IsString(name) || !cJSON_IsString(label) ||
        !cJSON_IsBool(loop) || cJSON_IsTrue(loop) ||
        !get_u32(action_object, "duration_ms", &duration) || duration == 0 || duration > 10000 ||
        !cJSON_IsArray(frames) || cJSON_GetArraySize(frames) < 1 ||
        cJSON_GetArraySize(frames) > DEVICE_ACTION_MAX_FRAMES || !cJSON_IsNumber(ttl) ||
        !isfinite(ttl->valuedouble) || ttl->valuedouble < 1 || ttl->valuedouble > 30000 ||
        floor(ttl->valuedouble) != ttl->valuedouble) return ESP_ERR_INVALID_ARG;
    action->duration_ms = duration;
    action->ttl_ms = (uint32_t)ttl->valuedouble;
    memcpy(action->turn_id, turn_id->valuestring, strlen(turn_id->valuestring) + 1);

    float previous_joints[DEVICE_JOINT_COUNT];
    for (unsigned i = 0; i < DEVICE_JOINT_COUNT; ++i) previous_joints[i] = 90.0f;
    float previous_linear = 0.0f;
    float previous_turn = 0.0f;
    uint32_t previous_t = 0;
    const cJSON *frame = NULL;
    unsigned index = 0;
    cJSON_ArrayForEach(frame, frames) {
        device_action_frame_t *out = &action->frames[index];
        uint32_t t_ms = 0;
        if (!cJSON_IsObject(frame) || !get_u32(frame, "t", &t_ms) || t_ms > duration ||
            (index > 0 && t_ms <= previous_t)) return ESP_ERR_INVALID_ARG;
        const cJSON *joints = cJSON_GetObjectItemCaseSensitive(frame, "joints");
        if (joints != NULL) {
            if (!cJSON_IsObject(joints)) return ESP_ERR_INVALID_ARG;
            const cJSON *joint = NULL;
            cJSON_ArrayForEach(joint, joints) {
                const int id = joint->string != NULL ? joint_index(joint->string) : -1;
                if (id < 0 || !cJSON_IsNumber(joint) || !isfinite(joint->valuedouble) ||
                    joint->valuedouble < 0 || joint->valuedouble > 180) {
                    return ESP_ERR_INVALID_ARG;
                }
                previous_joints[id] = (float)joint->valuedouble;
                action->joint_mask |= (uint8_t)(1U << id);
            }
        }
        const cJSON *tracks = cJSON_GetObjectItemCaseSensitive(frame, "tracks");
        if (tracks != NULL) {
            if (!cJSON_IsObject(tracks)) return ESP_ERR_INVALID_ARG;
            const cJSON *track = NULL;
            cJSON_ArrayForEach(track, tracks) {
                if (!cJSON_IsNumber(track) || !isfinite(track->valuedouble) ||
                    track->valuedouble < -1.0 || track->valuedouble > 1.0 || track->string == NULL) {
                    return ESP_ERR_INVALID_ARG;
                }
                if (strcmp(track->string, "linear") == 0) previous_linear = (float)track->valuedouble;
                else if (strcmp(track->string, "turn") == 0) previous_turn = (float)track->valuedouble;
                else return ESP_ERR_INVALID_ARG;
            }
        }
        out->t_ms = t_ms;
        memcpy(out->joints, previous_joints, sizeof(out->joints));
        out->linear = previous_linear;
        out->turn = previous_turn;
        previous_t = t_ms;
        ++index;
    }
    action->frame_count = (uint8_t)index;
    return ESP_OK;
}

/* 把命令里的 config 子对象交给 device_config 的解析器。
 * 那里已有一整套长度、扁平度与 https 校验，这里不重复实现，只做一次
 * 序列化中转（命令信封里有多余键，不能整体当成配置解析）。 */
static esp_err_t parse_cloud_config_item(const cJSON *item, device_config_t *out)
{
    if (!cJSON_IsObject(item)) return ESP_ERR_INVALID_ARG;
    char *text = cJSON_PrintUnformatted(item);
    if (text == NULL) return ESP_ERR_NO_MEM;
    const esp_err_t err = device_config_parse_json(text, strlen(text), out);
    cJSON_free(text);
    return err;
}

static esp_err_t parse_command(const cJSON *root, device_command_t *command)
{
    memset(command, 0, sizeof(*command));
    const cJSON *session = cJSON_GetObjectItemCaseSensitive(root, "session_id");
    const cJSON *command_id = cJSON_GetObjectItemCaseSensitive(root, "command_id");
    const cJSON *op = cJSON_GetObjectItemCaseSensitive(root, "op");
    const cJSON *payload = cJSON_GetObjectItemCaseSensitive(root, "payload");
    if (!cJSON_IsString(session) || !valid_id(session->valuestring, DEVICE_SESSION_ID_MAX) ||
        !cJSON_IsString(command_id) || !valid_id(command_id->valuestring, DEVICE_COMMAND_ID_MAX) ||
        !cJSON_IsString(op) || !cJSON_IsObject(payload) ||
        !get_u32(root, "seq", &command->seq) ||
        !get_u32(root, "epoch", &command->epoch)) return ESP_ERR_INVALID_ARG;
    memcpy(command->session_id, session->valuestring, strlen(session->valuestring) + 1);
    memcpy(command->command_id, command_id->valuestring, strlen(command_id->valuestring) + 1);
    if (strcmp(op->valuestring, "mode") == 0) {
        command->op = DEVICE_OP_MODE;
        const cJSON *manual = cJSON_GetObjectItemCaseSensitive(payload, "manual");
        const cJSON *armed = cJSON_GetObjectItemCaseSensitive(payload, "armed");
        const cJSON *voice = cJSON_GetObjectItemCaseSensitive(payload, "voice_enabled");
        if (!cJSON_IsBool(manual) || !cJSON_IsBool(armed) || cJSON_IsTrue(armed) ||
            !cJSON_IsBool(voice) || (cJSON_IsTrue(manual) && cJSON_IsTrue(voice))) {
            return ESP_ERR_INVALID_ARG;
        }
        command->mode_manual = cJSON_IsTrue(manual);
    } else if (strcmp(op->valuestring, "manual") == 0) {
        command->op = DEVICE_OP_MANUAL;
        if (!get_finite_number(payload, "linear", &command->linear) ||
            !get_finite_number(payload, "turn", &command->turn) ||
            !get_u32(payload, "ttl_ms", &command->ttl_ms)) return ESP_ERR_INVALID_ARG;
        const cJSON *arm = cJSON_GetObjectItemCaseSensitive(payload, "arm");
        const cJSON *estop = cJSON_GetObjectItemCaseSensitive(payload, "estop");
        if (arm != NULL) {
            if (!cJSON_IsBool(arm)) return ESP_ERR_INVALID_ARG;
            command->arm = cJSON_IsTrue(arm);
        }
        if (estop != NULL) {
            if (!cJSON_IsBool(estop)) return ESP_ERR_INVALID_ARG;
            command->estop = cJSON_IsTrue(estop);
        }
        const cJSON *led = cJSON_GetObjectItemCaseSensitive(payload, "led");
        if (led != NULL) {
            if (!cJSON_IsString(led)) return ESP_ERR_INVALID_ARG;
            if (strcmp(led->valuestring, "breathe") == 0) command->led_breathe = true;
            else if (strcmp(led->valuestring, "off") == 0) command->led_off = true;
            else return ESP_ERR_INVALID_ARG;
        }
        const cJSON *joints = cJSON_GetObjectItemCaseSensitive(payload, "joints");
        if (joints != NULL) {
            if (!cJSON_IsObject(joints)) return ESP_ERR_INVALID_ARG;
            const cJSON *joint = NULL;
            cJSON_ArrayForEach(joint, joints) {
                const int index = joint_index(joint->string);
                if (index < 0 || !cJSON_IsNumber(joint) || !isfinite(joint->valuedouble) ||
                    joint->valuedouble < 0.0 || joint->valuedouble > 180.0) {
                    return ESP_ERR_INVALID_ARG;
                }
                command->joint_mask |= (uint8_t)(1U << index);
                command->joints[index] = (float)joint->valuedouble;
            }
        }
    } else if (strcmp(op->valuestring, "stop") == 0) {
        command->op = DEVICE_OP_STOP;
    } else if (strcmp(op->valuestring, "eyes") == 0) {
        command->op = DEVICE_OP_EYES;
        const cJSON *name = cJSON_GetObjectItemCaseSensitive(payload, "name");
        if (!cJSON_IsString(name) || !get_u32(payload, "duration_ms", &command->eye_duration_ms) ||
            !get_u32(payload, "ttl_ms", &command->ttl_ms) || command->ttl_ms == 0 || command->ttl_ms > 2000)
            return ESP_ERR_INVALID_ARG;
        const int expression = eye_expression_from_name(name->valuestring);
        if (expression < 0 || command->eye_duration_ms < 1000 || command->eye_duration_ms > 60000)
            return ESP_ERR_INVALID_ARG;
        command->eye_expression = (uint8_t)expression;
    } else if (strcmp(op->valuestring, "action") == 0) {
        command->op = DEVICE_OP_ACTION;
        return parse_action(payload, &command->action);
    } else if (strcmp(op->valuestring, "run_mode") == 0) {
        command->op = DEVICE_OP_RUN_MODE;
        const cJSON *mode = cJSON_GetObjectItemCaseSensitive(payload, "mode");
        device_run_mode_t parsed;
        if (!cJSON_IsString(mode) || !run_mode_parse(mode->valuestring, &parsed)) {
            return ESP_ERR_INVALID_ARG;
        }
        command->run_mode = (uint8_t)parsed;
        /* 可选：控制台发现设备凭据与自己不一致时，把新配置一并带下来。
         * 先落盘凭据再切模式，避免“已经按独立模式跑，但还用着旧 key”。 */
        const cJSON *config = cJSON_GetObjectItemCaseSensitive(payload, "config");
        if (config != NULL) {
            const esp_err_t config_err = parse_cloud_config_item(config, &command->cloud);
            if (config_err != ESP_OK) return config_err;
            command->cloud_present = true;
        }
    } else if (strcmp(op->valuestring, "cloud_config") == 0) {
        command->op = DEVICE_OP_CLOUD_CONFIG;
        const cJSON *config = cJSON_GetObjectItemCaseSensitive(payload, "config");
        const esp_err_t config_err = parse_cloud_config_item(config, &command->cloud);
        if (config_err != ESP_OK) return config_err;
        command->cloud_present = true;
    } else {
        return ESP_ERR_INVALID_ARG;
    }
    return ESP_OK;
}

/* `op="persona"` 单独处理，不进 device_command_t。
 * 原因是这个结构体按值在 WS 任务栈上传递，人设最长 4KB，塞进去等于每条命令
 * 都多拷一次 4KB；而人设是幂等状态，也不需要走动作那套 seq/epoch 严格闸门。
 * 仍然校验 session：否则同一局域网里任何连上来的客户端都能改掉机器人人格。 */
static void apply_persona_command(const cJSON *root)
{
    const cJSON *session = cJSON_GetObjectItemCaseSensitive(root, "session_id");
    const cJSON *command_id = cJSON_GetObjectItemCaseSensitive(root, "command_id");
    const cJSON *payload = cJSON_GetObjectItemCaseSensitive(root, "payload");
    uint32_t seq = 0;
    uint32_t epoch = 0;
    esp_err_t err = ESP_OK;
    if (!cJSON_IsString(session) || s_ready_session[0] == '\0' ||
        strcmp(session->valuestring, s_ready_session) != 0 ||
        !cJSON_IsString(command_id) || !valid_id(command_id->valuestring, DEVICE_COMMAND_ID_MAX) ||
        !cJSON_IsObject(payload) || !get_u32(root, "seq", &seq) || !get_u32(root, "epoch", &epoch)) {
        err = ESP_ERR_INVALID_ARG;
    } else {
        const cJSON *text = cJSON_GetObjectItemCaseSensitive(payload, "text");
        if (!cJSON_IsString(text) || text->valuestring == NULL || text->valuestring[0] == '\0') {
            err = ESP_ERR_INVALID_ARG;
        } else if (strlen(text->valuestring) >= DEVICE_CONFIG_PERSONA_MAX) {
            err = ESP_ERR_INVALID_SIZE;
        } else {
            err = device_config_persona_write(text->valuestring, strlen(text->valuestring));
        }
    }
    if (cJSON_IsString(command_id)) queue_ack(command_id->valuestring, seq, epoch, err);
    ESP_LOGI(TAG, "WS_PERSONA %s bytes=%u", esp_err_to_name(err),
             (unsigned)device_config_persona_bytes());
}

static void handle_json_message(const char *message, size_t length, int64_t rx_us)
{
    cJSON *root = json_text_within_depth(message, length, 16) ?
        cJSON_ParseWithLengthOpts(message, length + 1, NULL, true) : NULL;
    if (root == NULL || !cJSON_IsObject(root)) {
        cJSON_Delete(root);
        ESP_LOGW(TAG, "ignored malformed WebSocket JSON frame");
        return;
    }
    const cJSON *type = cJSON_GetObjectItemCaseSensitive(root, "type");
    uint32_t proto = 0;
    if (!cJSON_IsString(type) || !get_u32(root, "proto", &proto) || proto != 1) {
        cJSON_Delete(root);
        return;
    }
    if (strcmp(type->valuestring, "ready") == 0) {
        const cJSON *session = cJSON_GetObjectItemCaseSensitive(root, "session_id");
        uint32_t epoch = 0;
        uint32_t watchdog_ms = 0;
        esp_err_t err = (!cJSON_IsString(session) ||
                         !valid_id(session->valuestring, DEVICE_SESSION_ID_MAX) ||
                         !get_u32(root, "epoch", &epoch) ||
                         !get_u32(root, "watchdog_ms", &watchdog_ms))
                            ? ESP_ERR_INVALID_ARG
                            : device_control_on_ready(session->valuestring, epoch, watchdog_ms);
        portENTER_CRITICAL(&s_rtc_session_mux);
        if (err == ESP_OK && session != NULL && cJSON_IsString(session)) {
            snprintf(s_ready_session, sizeof(s_ready_session), "%s", session->valuestring);
        } else {
            s_ready_session[0] = '\0';
        }
        portEXIT_CRITICAL(&s_rtc_session_mux);
        if (err != ESP_OK) rtc_camera_service_session_invalidated();
        if (err == ESP_OK) ota_service_set_session_token(session->valuestring);
        else ota_service_clear_session_token();
        ESP_LOGI(TAG, "WS_READY rc=%s session_valid=%d", esp_err_to_name(err), err == ESP_OK);
    } else if (strcmp(type->valuestring, "camera.rtc.signal") == 0) {
        const cJSON *session = cJSON_GetObjectItemCaseSensitive(root, "session_id");
        const cJSON *negotiation = cJSON_GetObjectItemCaseSensitive(root, "negotiation_id");
        const cJSON *signal = cJSON_GetObjectItemCaseSensitive(root, "signal");
        const cJSON *signal_type = cJSON_IsObject(signal)
                                       ? cJSON_GetObjectItemCaseSensitive(signal, "type") : NULL;
        const cJSON *sdp = cJSON_IsObject(signal)
                               ? cJSON_GetObjectItemCaseSensitive(signal, "sdp") : NULL;
        if (!cJSON_IsString(session) || !valid_id(session->valuestring, DEVICE_SESSION_ID_MAX) ||
            !cJSON_IsString(negotiation) || !valid_rtc_token(negotiation->valuestring) ||
            !cJSON_IsString(signal_type) ||
            !network_service_camera_rtc_session_matches(session->valuestring)) {
            cJSON_Delete(root);
            return;
        }
        if (strcmp(signal_type->valuestring, "offer") == 0 && cJSON_IsString(sdp)) {
            const size_t sdp_len = strlen(sdp->valuestring);
            if (sdp_len <= RTC_SIGNAL_MAX_BYTES &&
                !rtc_camera_service_submit(session->valuestring, negotiation->valuestring,
                                           "offer", sdp->valuestring, sdp_len)) {
                ESP_LOGW(TAG, "offer_rejected");
            }
        } else if (strcmp(signal_type->valuestring, "candidate") == 0) {
            const cJSON *candidate = cJSON_GetObjectItemCaseSensitive(signal, "candidate");
            if (cJSON_IsString(candidate) && strlen(candidate->valuestring) <= 1024) {
                (void)rtc_camera_service_submit(session->valuestring, negotiation->valuestring,
                                                "candidate", candidate->valuestring,
                                                strlen(candidate->valuestring));
            }
        } else if (strcmp(signal_type->valuestring, "lease") == 0) {
            const cJSON *lease_ms = cJSON_GetObjectItemCaseSensitive(signal, "lease_ms");
            if (cJSON_IsNumber(lease_ms) && lease_ms->valuedouble >= 1000 &&
                lease_ms->valuedouble <= 15000 && floor(lease_ms->valuedouble) == lease_ms->valuedouble) {
                char lease_value[8];
                const int length = snprintf(lease_value, sizeof(lease_value), "%u",
                                            (unsigned)lease_ms->valuedouble);
                if (length > 0 && (size_t)length < sizeof(lease_value)) {
                    (void)rtc_camera_service_submit(session->valuestring,
                                                    negotiation->valuestring, "lease",
                                                    lease_value, (size_t)length);
                }
            }
        } else if (strcmp(signal_type->valuestring, "close") == 0) {
            (void)rtc_camera_service_submit(session->valuestring, negotiation->valuestring,
                                            "close", NULL, 0);
        }
    } else if (strcmp(type->valuestring, "iot.result") == 0) {
        const cJSON *session=cJSON_GetObjectItemCaseSensitive(root,"session_id");
        if(cJSON_IsString(session)&&network_service_camera_rtc_session_matches(session->valuestring))
            ble_iot_result(cJSON_GetObjectItemCaseSensitive(root,"reply"));
    } else if (strcmp(type->valuestring, "device.command") == 0) {
        const cJSON *persona_op = cJSON_GetObjectItemCaseSensitive(root, "op");
        if (cJSON_IsString(persona_op) && strcmp(persona_op->valuestring, "persona") == 0) {
            apply_persona_command(root);
            cJSON_Delete(root);
            return;
        }
        device_command_t command;
        esp_err_t err = parse_command(root, &command);
        if (err == ESP_OK && command.op == DEVICE_OP_MANUAL) {
            const int64_t submit_started_us = esp_timer_get_time();
            err = device_control_submit(&command);
            const uint32_t submit_us = clamp_duration_us(esp_timer_get_time() - submit_started_us);
            if (command.arm && err == ESP_OK) {
                network_diagnostics_start_manual_segment(rx_us, submit_us);
            } else {
                network_diagnostics_record_manual(rx_us, submit_us);
            }
        } else if (err == ESP_OK) {
            if (command.op == DEVICE_OP_MODE && command.mode_manual) {
                bool voice_busy = false;
                voice_service_get_status(&voice_busy, NULL, NULL, 0);
                if (voice_busy) voice_service_cancel();
            }
            err = device_control_submit(&command);
            if (err == ESP_OK &&
                (command.op == DEVICE_OP_MODE || command.op == DEVICE_OP_STOP)) {
                network_diagnostics_clear_tracking();
            }
        }
        if (command.command_id[0] != '\0') {
            queue_ack(command.command_id, command.seq, command.epoch, err);
        }
        if (err != ESP_OK) ESP_LOGW(TAG, "WS_COMMAND rejected error=%s", esp_err_to_name(err));
    }
    cJSON_Delete(root);
}

static void ws_event_handler(void *handler_args, esp_event_base_t base,
                             int32_t event_id, void *event_data)
{
    (void)handler_args;
    (void)base;
    esp_websocket_event_data_t *event = (esp_websocket_event_data_t *)event_data;
    if (event_id == WEBSOCKET_EVENT_ERROR) {
        portENTER_CRITICAL(&s_network_diagnostics_mux);
        network_event_diagnostics_t *diag = &s_network_diagnostics.persistent;
        network_diagnostics_increment(&diag->ws_error_count);
        diag->last_ws_error_type = event != NULL ? (int32_t)event->error_handle.error_type : 0;
        diag->last_ws_errno = event != NULL ? (int32_t)event->error_handle.esp_transport_sock_errno : 0;
        portEXIT_CRITICAL(&s_network_diagnostics_mux);
    } else if (event_id == WEBSOCKET_EVENT_CONNECTED) {
        portENTER_CRITICAL(&s_rtc_session_mux);
        s_ready_session[0] = '\0';
        s_ws_connected = true;
        portEXIT_CRITICAL(&s_rtc_session_mux);
        rtc_camera_service_session_invalidated();
        network_diagnostics_clear_tracking();
        ota_service_clear_session_token();
        device_control_on_ws_connected();
        char hello[576];
        const int hello_len = snprintf(hello, sizeof(hello),
                 "{\"type\":\"hello\",\"proto\":1,\"device_id\":\"%s\",\"boot_id\":\"%s\",\"sample_rate\":%d,\"channels\":1,\"format\":\"pcm_s16le\",\"audio_pcm\":false,\"capabilities\":[\"manual\",\"action\",\"debug_display\",\"eyes_v1\",\"ota\",\"voice\",\"auto_capture\",\"ble_provision_v1\",\"ble_iot_v1\",\"run_mode_v1\",\"cloud_config_v1\",\"persona_v1\"%s%s%s]}",
                 DEVICE_ID, s_boot_id, AUDIO_SAMPLE_RATE,
                 wake_service_ready() ? ",\"wake_word\"" : "",
                 camera_preview_available() ? ",\"camera\",\"camera_audio_concurrent\"" : "",
                 rtc_camera_service_available() ? ",\"camera_rtc\"" : "");
        if (hello_len > 0 && (size_t)hello_len < sizeof(hello)) queue_text(hello);
        else ESP_LOGE(TAG, "HELLO JSON overflow; frame omitted");
        ESP_LOGI(TAG, "WS_CONNECTED hello_sent; session remains locked until ready");
    } else if (event_id == WEBSOCKET_EVENT_DISCONNECTED || event_id == WEBSOCKET_EVENT_CLOSED) {
        portENTER_CRITICAL(&s_network_diagnostics_mux);
        network_event_diagnostics_t *diag = &s_network_diagnostics.persistent;
        if (event_id == WEBSOCKET_EVENT_DISCONNECTED) network_diagnostics_increment(&diag->ws_disconnect_count);
        else network_diagnostics_increment(&diag->ws_closed_count);
        if (event != NULL) diag->last_ws_close_status_code = (int32_t)event->close_status_code;
        portEXIT_CRITICAL(&s_network_diagnostics_mux);
        network_diagnostics_clear_tracking();
        voice_service_cancel();
        portENTER_CRITICAL(&s_rtc_session_mux);
        s_ws_connected = false;
        s_ready_session[0] = '\0';
        portEXIT_CRITICAL(&s_rtc_session_mux);
        rtc_camera_service_session_invalidated();
        ota_service_clear_session_token();
        device_control_on_ws_disconnected();
        ESP_LOGW(TAG, "WS_DISCONNECTED; outputs locked");
    } else if (event_id == WEBSOCKET_EVENT_DATA && event != NULL &&
               event->op_code == WS_TRANSPORT_OPCODES_TEXT && event->data_ptr != NULL &&
               event->data_len >= 0 && event->payload_len >= 0 && event->payload_offset >= 0) {
        const size_t offset = (size_t)event->payload_offset;
        const size_t payload_len = (size_t)event->payload_len;
        const size_t data_len = (size_t)event->data_len;
        if (offset == 0) {
            s_rx_length = 0;
            s_rx_expected = payload_len;
        }
        if (payload_len > WS_RX_MAX_BYTES || offset != s_rx_length ||
            data_len > WS_RX_MAX_BYTES - s_rx_length) {
            s_rx_length = 0;
            s_rx_expected = 0;
            ESP_LOGW(TAG, "WS frame rejected: oversized or fragmented out of order");
        } else {
            memcpy(s_rx_buffer + s_rx_length, event->data_ptr, data_len);
            s_rx_length += data_len;
            if (s_rx_length == s_rx_expected) {
                s_rx_buffer[s_rx_length] = '\0';
                handle_json_message(s_rx_buffer, s_rx_length, esp_timer_get_time());
                s_rx_length = 0;
                s_rx_expected = 0;
            }
        }
    }
}

static esp_err_t start_ws_client(void)
{
    if (s_ws != NULL || !s_configured) return ESP_OK;
    const esp_websocket_client_config_t config = {
        .uri = s_config.ws_url,
        /* Keep a complete status (up to STATUS_TX_BYTES) in one WS frame.
         * The default 1 KiB buffer fragments every periodic status message. */
        .buffer_size = 4096,
        .task_stack = 8192,
        .task_core_id_set = true,
        .task_core_id = SPHERIBOT_CORE_NETWORK,
        .network_timeout_ms = 5000,
        .reconnect_timeout_ms = 3000,
        .disable_auto_reconnect = false,
        .enable_close_reconnect = true,
    };
    s_ws = esp_websocket_client_init(&config);
    if (s_ws == NULL) return ESP_ERR_NO_MEM;
    esp_err_t err = esp_websocket_register_events(s_ws, WEBSOCKET_EVENT_ANY,
                                                   ws_event_handler, NULL);
    if (err == ESP_OK) err = esp_websocket_client_start(s_ws);
    if (err != ESP_OK) {
        ESP_LOGE(TAG, "WS_START error=%s", esp_err_to_name(err));
        (void)esp_websocket_client_destroy(s_ws);
        s_ws = NULL;
    }
    return err;
}

static void stop_ws_client(void)
{
    if (s_ws == NULL) return;
    voice_service_cancel();
    ota_service_clear_session_token();
    device_control_on_ws_disconnected();
    portENTER_CRITICAL(&s_rtc_session_mux);
    s_ws_connected = false;
    s_ready_session[0] = '\0';
    portEXIT_CRITICAL(&s_rtc_session_mux);
    rtc_camera_service_session_invalidated();
    (void)esp_websocket_client_stop(s_ws);
    (void)esp_websocket_client_destroy(s_ws);
    s_ws = NULL;
}

static esp_err_t apply_wifi_candidate(const net_config_t *candidate)
{
    net_config_t loaded;
    esp_err_t err = candidate ? (loaded = *candidate, ESP_OK) : net_config_load(&loaded);
    if (err != ESP_OK) {
        s_configured = false;
        ESP_LOGI(TAG, "NET_CONFIG status=NOT_CONFIGURED error=%s", esp_err_to_name(err));
        return err;
    }
    portENTER_CRITICAL(&s_config_mux);
    s_config = loaded;
    portEXIT_CRITICAL(&s_config_mux);
    s_configured = true;
    wifi_config_t wifi = {0};
    memcpy(wifi.sta.ssid, s_config.ssid, strlen(s_config.ssid));
    memcpy(wifi.sta.password, s_config.password, strlen(s_config.password));
    wifi.sta.threshold.authmode = WIFI_AUTH_OPEN;
    err = esp_wifi_set_config(WIFI_IF_STA, &wifi);
    if (err != ESP_OK) return err;
    err = esp_wifi_connect();
    ESP_LOGI(TAG, "WIFI_CONNECT requested; credentials omitted");
    return err;
}

static void wifi_event_handler(void *arg, esp_event_base_t event_base,
                               int32_t event_id, void *event_data)
{
    (void)arg;
    if (event_base == WIFI_EVENT && event_id == WIFI_EVENT_STA_DISCONNECTED) {
        portENTER_CRITICAL(&s_network_diagnostics_mux);
        network_event_diagnostics_t *diag = &s_network_diagnostics.persistent;
        network_diagnostics_increment(&diag->wifi_disconnect_count);
        if (event_data != NULL) {
            diag->last_wifi_disconnect_reason =
                (int32_t)((wifi_event_sta_disconnected_t *)event_data)->reason;
        }
        portEXIT_CRITICAL(&s_network_diagnostics_mux);
        network_diagnostics_clear_tracking();
        voice_service_cancel();
        s_wifi_connected = false;
        strcpy(s_ip, "0.0.0.0");
        device_control_on_ws_disconnected();
        s_next_wifi_retry_us = esp_timer_get_time() + (int64_t)s_wifi_retry_ms * 1000;
        if (s_wifi_retry_ms < 15000) s_wifi_retry_ms *= 2;
        if (s_wifi_retry_ms > 15000) s_wifi_retry_ms = 15000;
        ESP_LOGW(TAG, "WIFI_DISCONNECTED; outputs locked");
    } else if (event_base == IP_EVENT && event_id == IP_EVENT_STA_GOT_IP) {
        if (!atomic_load(&s_radio_requested)) return;
        ip_event_got_ip_t *event = (ip_event_got_ip_t *)event_data;
        const int ip_len = snprintf(s_ip, sizeof(s_ip), IPSTR, IP2STR(&event->ip_info.ip));
        if (ip_len < 0 || (size_t)ip_len >= sizeof(s_ip)) strcpy(s_ip, "0.0.0.0");
        s_wifi_connected = true;
        s_wifi_retry_ms = 1000;
        s_next_wifi_retry_us = 0;
        ESP_LOGI(TAG, "WIFI_GOT_IP ip=%s", s_ip);
        /* 有 IP 才谈得上 DNS 与 TLS。SNTP 在这里启动是唯一正确的时机：
         * 早了没有出网路由，晚了 HTTPS 会因为证书“尚未生效”而失败。 */
        cloud_time_start();
        esp_err_t err = start_ws_client();
        if (err != ESP_OK) ESP_LOGE(TAG, "WS_INIT error=%s", esp_err_to_name(err));
    }
}

static void send_status(void)
{
    if (s_ws == NULL || !s_ws_connected || !esp_websocket_client_is_connected(s_ws)) return;
    device_control_status_t status;
    device_control_get_status(&status);
    wifi_ap_record_t ap = {0};
    int rssi = 0;
    if (esp_wifi_sta_get_ap_info(&ap) == ESP_OK) rssi = ap.rssi;
    char output[STATUS_TX_BYTES];
    char joints[192];
    char error_json[96];
    char action_error_json[64];
    size_t position = 0;
    int written = snprintf(joints, sizeof(joints), "{");
    if (written < 0 || (size_t)written >= sizeof(joints)) return;
    position = (size_t)written;
    static const char *const names[DEVICE_JOINT_COUNT] = {
        "left_arm_lift", "left_arm_abduct", "right_arm_lift",
        "right_arm_abduct", "head_yaw", "head_lift",
    };
    for (unsigned i = 0; i < DEVICE_JOINT_COUNT; ++i) {
        written = snprintf(joints + position, sizeof(joints) - position,
                           "%s\"%s\":", i == 0 ? "" : ",", names[i]);
        if (written < 0 || (size_t)written >= sizeof(joints) - position) return;
        position += (size_t)written;
        const char *value = "null";
        if ((status.target_valid_mask & (1U << i)) != 0) {
            written = snprintf(joints + position, sizeof(joints) - position, "%.1f", status.joints[i]);
        } else {
            written = snprintf(joints + position, sizeof(joints) - position, "%s", value);
        }
        if (written < 0 || (size_t)written >= sizeof(joints) - position) return;
        position += (size_t)written;
    }
    if (position + 2 >= sizeof(joints)) return;
    joints[position++] = '}';
    joints[position] = '\0';
    const char *error_value = "null";
    if (status.last_error[0] != '\0') {
        const int error_json_len = snprintf(error_json, sizeof(error_json), "\"%s\"", status.last_error);
        if (error_json_len < 0 || (size_t)error_json_len >= sizeof(error_json)) return;
        error_value = error_json;
    }
    const char *action_error_value = "null";
    if (status.action_error[0] != '\0') {
        const int action_error_len = snprintf(action_error_json, sizeof(action_error_json),
                                              "\"%s\"", status.action_error);
        if (action_error_len < 0 || (size_t)action_error_len >= sizeof(action_error_json)) return;
        action_error_value = action_error_json;
    }
    network_diagnostics_snapshot_t net_diagnostics;
    network_diagnostics_snapshot(&net_diagnostics);
    wake_service_diag_t wake_diag;
    wake_service_get_diagnostics(&wake_diag);
    char wake_json[1536];
    const bool candidate_probability_valid = isfinite(wake_diag.candidate_probability) &&
        wake_diag.candidate_probability >= 0.0f && wake_diag.candidate_probability <= 1.0f;
    const int wake_len = snprintf(wake_json, sizeof(wake_json),
             "{\"ready\":%s,\"init_result\":%ld,\"backend\":\"%s\",\"phrase\":\"%s\",\"owner_state\":\"%s\",\"commands_registered\":%s,\"commands_count\":%lu,\"peak_5s\":%lu,\"mean_abs_5s\":%lu,\"chunks_5s\":%lu,\"detect_5s\":%lu,\"detect_total\":%llu,\"timeouts\":%llu,\"cleans\":%llu,\"frame_rms\":%lu,\"frame_rms_max\":%lu,\"last_detect_us\":%lu,\"detect_total_us\":%llu,\"audio_ms\":%llu,\"elapsed_ms\":%llu,\"detect_load_permille\":%lu,\"candidate_id\":%ld,\"candidate_phrase_id\":%ld,\"candidate_probability\":%.3f,\"candidate_num\":%ld,\"last_detected_count\":%llu,\"last_detected_uptime_ms\":%llu,\"last_detected_id\":%ld,\"last_detected_phrase_id\":%ld,\"last_detected_probability\":%.3f,\"last_detected_num\":%ld,\"candidate_source\":\"%s\",\"syllable_source\":\"%s\",\"result_text_len\":%lu,\"target_syllable_mask\":%lu,\"target_sequence_match\":%s}",
             wake_diag.ready ? "true" : "false", (long)wake_diag.init_result,
             wake_diag.backend, wake_diag.phrase, wake_diag.owner_state,
             wake_diag.commands_registered ? "true" : "false",
             (unsigned long)wake_diag.commands_count,
             (unsigned long)wake_diag.pcm_peak_5s,
             (unsigned long)wake_diag.pcm_mean_abs_5s,
             (unsigned long)wake_diag.pcm_chunks_5s,
             (unsigned long)wake_diag.detect_calls_5s,
             (unsigned long long)wake_diag.detect_calls_total,
             (unsigned long long)wake_diag.timeout_count,
             (unsigned long long)wake_diag.clean_count,
             (unsigned long)wake_diag.latest_frame_rms,
             (unsigned long)wake_diag.highest_frame_rms,
             (unsigned long)wake_diag.last_detect_us,
             (unsigned long long)wake_diag.detect_total_us,
             (unsigned long long)wake_diag.audio_ms_total,
             (unsigned long long)wake_diag.elapsed_ms,
             (unsigned long)wake_diag.detect_load_permille,
             (long)wake_diag.candidate_id,
             (long)wake_diag.candidate_phrase_id,
             candidate_probability_valid ? (double)wake_diag.candidate_probability : 0.0,
             (long)wake_diag.candidate_num,
             (unsigned long long)wake_diag.last_detected_count,
             (unsigned long long)wake_diag.last_detected_uptime_ms,
             (long)wake_diag.last_detected_id,
             (long)wake_diag.last_detected_phrase_id,
             isfinite(wake_diag.last_detected_probability) &&
                     wake_diag.last_detected_probability >= 0.0f &&
                     wake_diag.last_detected_probability <= 1.0f ?
                 (double)wake_diag.last_detected_probability : 0.0,
             (long)wake_diag.last_detected_num, wake_diag.candidate_source,
             wake_diag.syllable_source,
             (unsigned long)wake_diag.result_text_len,
             (unsigned long)wake_diag.target_syllable_mask,
             wake_diag.target_sequence_match ? "true" : "false");
    if (wake_len < 0 || (size_t)wake_len >= sizeof(wake_json)) return;
    char provisioning[400];
    ble_provision_status_json(provisioning,sizeof(provisioning));
    const int output_len = snprintf(output, sizeof(output),
             "{\"type\":\"device.status\",\"proto\":1,\"device_id\":\"%s\",\"boot_id\":\"%s\",\"uptime_ms\":%lu,\"mode\":\"%s\",\"run_mode\":\"%s\",\"cloud_ready\":%s,\"cloud_fp\":\"%08lx\",\"armed\":%s,\"estop\":%s,\"stop_pending\":%s,\"manual_ready\":%s,\"linear\":%.3f,\"turn\":%.3f,\"joints\":%s,\"wifi_rssi\":%d,\"ip\":\"%s\",\"epoch\":%lu,\"last_seq\":%lu,\"watchdog_ms\":%lu,\"action_active\":%s,\"action_turn_id\":\"%s\",\"action_status\":\"%s\",\"action_error\":%s,\"last_error\":%s,\"control_busy\":%s,\"head_hold_active\":%s,\"net_diagnostics\":{\"manual_rx_count\":%lu,\"last_manual_rx_gap_ms\":%lu,\"max_manual_rx_gap_ms\":%lu,\"max_manual_submit_us\":%lu,\"max_ws_tx_us\":%lu,\"tx_queue_drop_count\":%lu,\"transport\":[%lu,%lu,%lu,%lu,%lu,%lu,%lu,%lu,%lu,%lu,%lu]},\"wake_diagnostics\":%s,%s}",
             DEVICE_ID, s_boot_id, (unsigned long)(esp_timer_get_time() / 1000),
             status.manual_mode ? "manual" : "ai",
             run_mode_name(run_mode_get()),
             device_config_cloud_ready() ? "true" : "false",
             (unsigned long)device_config_fingerprint(),
             status.armed ? "true" : "false",
             status.estop ? "true" : "false",
             status.stop_pending ? "true" : "false",
             status.manual_ready ? "true" : "false",
             status.linear, status.turn, joints, rssi,
             s_ip, (unsigned long)status.epoch, (unsigned long)status.last_seq,
             (unsigned long)status.watchdog_ms, status.action_active ? "true" : "false",
             status.action_turn_id, status.action_status, action_error_value, error_value,
             device_control_actions_blocked() ? "true" : "false",
             status.head_hold_active ? "true" : "false",
             (unsigned long)net_diagnostics.manual_rx_count,
             (unsigned long)net_diagnostics.last_manual_rx_gap_ms,
             (unsigned long)net_diagnostics.max_manual_rx_gap_ms,
             (unsigned long)net_diagnostics.max_manual_submit_us,
             (unsigned long)net_diagnostics.max_ws_tx_us,
             (unsigned long)net_diagnostics.tx_queue_drop_count,
             (unsigned long)net_diagnostics.wifi_disconnect_count,
             (unsigned long)network_diagnostics_nonnegative_code(net_diagnostics.last_wifi_disconnect_reason, 65535U),
             (unsigned long)net_diagnostics.ws_error_count,
             (unsigned long)net_diagnostics.ws_disconnect_count,
             (unsigned long)net_diagnostics.ws_closed_count,
             (unsigned long)network_diagnostics_nonnegative_code(net_diagnostics.last_ws_error_type, 4U),
             (unsigned long)network_diagnostics_nonnegative_code(net_diagnostics.last_ws_errno, UINT32_MAX),
             (unsigned long)network_diagnostics_nonnegative_code(net_diagnostics.last_ws_close_status_code, 65535U),
             (unsigned long)net_diagnostics.send_text_fail_count,
             (unsigned long)net_diagnostics.send_text_short_count,
             (unsigned long)net_diagnostics.max_send_text_us,
             wake_json, provisioning);
    if (output_len < 0 || (size_t)output_len >= sizeof(output)) {
        ESP_LOGE(TAG, "WS_STATUS JSON overflow; frame omitted");
        return;
    }
    uint32_t tx_generation = 0;
    const bool tx_tracked = network_diagnostics_tx_begin(&tx_generation);
    const int64_t tx_started_us = esp_timer_get_time();
    const int sent = esp_websocket_client_send_text(s_ws, output, output_len,
                                                    pdMS_TO_TICKS(WS_TX_TIMEOUT_MS));
    network_diagnostics_record_send_result(sent, (size_t)output_len, tx_started_us);
    network_diagnostics_record_tx(tx_generation, tx_tracked, tx_started_us);
    if (sent < 0 || (size_t)sent < (size_t)output_len) {
        ESP_LOGW(TAG, "WS_STATUS send failed");
    }
}

static void display_status_task(void *argument)
{
    (void)argument;
    bool logged_first_render = false;
    bool have_snapshot = false;
    display_status_snapshot_t snapshot;
    TickType_t next_frame = 0;
    for (;;) {
        TickType_t now_tick = xTaskGetTickCount();
        int32_t remaining = (int32_t)(next_frame - now_tick);
        (void)ulTaskNotifyTake(pdTRUE, remaining > 0 ? (TickType_t)remaining : pdMS_TO_TICKS(160));
        if (s_display_queue == NULL) continue;
        display_status_snapshot_t latest;
        while (xQueueReceive(s_display_queue, &latest, 0) == pdTRUE) {
            snapshot = latest;
            have_snapshot = true;
        }
        if (!have_snapshot) continue;
        now_tick = xTaskGetTickCount();
        if ((int32_t)(next_frame - now_tick) > 0) continue;
        next_frame = now_tick + pdMS_TO_TICKS(160);
        const int64_t started_us = esp_timer_get_time();
        bool voice_busy = false;
        char voice_phase[32] = {0};
        voice_service_get_status(&voice_busy, NULL, voice_phase, sizeof(voice_phase));
        const bool speaking = voice_busy && (strstr(voice_phase, "play") != NULL || strstr(voice_phase, "stream") != NULL);
        display_test_eyes_update(snapshot.ws_connected, snapshot.manual_mode,
            atomic_load_explicit(&s_capture_display_active, memory_order_acquire), speaking);
        const int64_t elapsed_us = esp_timer_get_time() - started_us;
        if (!logged_first_render || elapsed_us > 300000) {
            ESP_LOGI(TAG, "DISPLAY_DEBUG_RENDER duration_ms=%lld slow=%s",
                     (long long)(elapsed_us / 1000), elapsed_us > 300000 ? "yes" : "no");
            logged_first_render = true;
        }
    }
}

void network_service_capture_display_set(bool active)
{
    const bool was_active = atomic_exchange_explicit(&s_capture_display_active, active,
                                                      memory_order_acq_rel);
    if (was_active != active && s_display_task != NULL) xTaskNotifyGive(s_display_task);
}

static void start_display_status_task(void)
{
    s_display_queue = xQueueCreate(1, sizeof(display_status_snapshot_t));
    if (s_display_queue == NULL) {
        ESP_LOGE(TAG, "DISPLAY_DEBUG disabled reason=queue_allocation_failed");
        return;
    }
    if (xTaskCreatePinnedToCore(display_status_task, "display_status", DISPLAY_TASK_STACK, NULL,
                    DISPLAY_TASK_PRIORITY, &s_display_task,
                    SPHERIBOT_CORE_NETWORK) != pdPASS) {
        vQueueDelete(s_display_queue);
        s_display_queue = NULL;
        ESP_LOGE(TAG, "DISPLAY_DEBUG disabled reason=task_creation_failed");
    }
}

static void queue_debug_display_update(void)
{
    static int64_t last_update_us;
    if (s_display_queue == NULL) return;
    const int64_t now = esp_timer_get_time();
    if (now - last_update_us < 2000000) return;
    last_update_us = now;

    device_control_status_t status;
    device_control_get_status(&status);
    display_status_snapshot_t snapshot = {
        .wifi_connected = s_wifi_connected,
        .ws_connected = s_ws_connected,
        .manual_mode = status.manual_mode,
        .armed = status.armed,
        .estop = status.estop,
        .linear = status.linear,
        .turn = status.turn,
    };
    (void)snprintf(snapshot.ip, sizeof(snapshot.ip), "%s", s_ip);
    (void)snprintf(snapshot.error, sizeof(snapshot.error), "%s", status.last_error);
    if (xQueueOverwrite(s_display_queue, &snapshot) == pdTRUE && s_display_task != NULL) {
        xTaskNotifyGive(s_display_task);
    }
}

static void network_task(void *argument)
{
    (void)argument;
    start_display_status_task();
    uint32_t random_a = esp_random();
    uint32_t random_b = esp_random();
    const int boot_id_len = snprintf(s_boot_id, sizeof(s_boot_id), "%08lx%08lx",
                                     (unsigned long)random_a, (unsigned long)random_b);
    if (boot_id_len != 16) strcpy(s_boot_id, "0000000000000000");
    esp_err_t err = esp_netif_init();
    if (err == ESP_OK || err == ESP_ERR_INVALID_STATE) {
        err = esp_event_loop_create_default();
        if (err == ESP_ERR_INVALID_STATE) err = ESP_OK;
    }
    if (err == ESP_OK) {
        esp_netif_t *sta_netif = esp_netif_create_default_wifi_sta();
        if (sta_netif == NULL) err = ESP_FAIL;
    }
    if (err == ESP_OK) {
        const esp_err_t ota_err = ota_service_start();
        if (ota_err != ESP_OK) ESP_LOGE(TAG, "OTA_SERVICE_INIT error=%s", esp_err_to_name(ota_err));
    }
    if (err == ESP_OK) err = esp_event_handler_register(WIFI_EVENT, ESP_EVENT_ANY_ID,
                                                        wifi_event_handler, NULL);
    if (err == ESP_OK) err = esp_event_handler_register(IP_EVENT, IP_EVENT_STA_GOT_IP,
                                                        wifi_event_handler, NULL);
    bool infrastructure_ready = err == ESP_OK;

    int64_t last_status_us = 0;
    char outgoing[NETWORK_TX_BYTES];
    for (;;) {
        bool requested=atomic_load(&s_radio_requested);
        if (!requested && !atomic_load(&s_radio_off)) {
            stop_ws_client();
            s_wifi_started=false;
            (void)esp_wifi_disconnect();
            (void)esp_wifi_stop();
            esp_err_t released=esp_wifi_deinit();
            if (released==ESP_OK || released==ESP_ERR_WIFI_NOT_INIT) {
                s_wifi_initialized=false;s_wifi_connected=false;
                atomic_store(&s_radio_off,true);
                ESP_LOGI(TAG,"RADIO_MODE wifi_off");
            } else ESP_LOGE(TAG,"RADIO_SWITCH wifi_stop_failed code=%d",(int)released);
        }
        if (requested && !s_wifi_initialized && infrastructure_ready) {
            atomic_store(&s_radio_off,false);
            wifi_init_config_t cfg=WIFI_INIT_CONFIG_DEFAULT();
            err=esp_wifi_init(&cfg);
            if (err==ESP_OK) { s_wifi_initialized=true;err=esp_wifi_set_storage(WIFI_STORAGE_RAM); }
            if (err==ESP_OK) err=esp_wifi_set_mode(WIFI_MODE_STA);
            if (err==ESP_OK) err=esp_wifi_start();
            if (err==ESP_OK) {
                s_wifi_started=true;
                (void)esp_wifi_set_ps(WIFI_PS_NONE);
                network_service_request_reconfigure();
                ESP_LOGI(TAG,"RADIO_MODE wifi_on");
            } else {
                (void)snprintf(s_last_network_error,sizeof(s_last_network_error),"wifi_init:%s",esp_err_to_name(err));
                ESP_LOGE(TAG,"WIFI_INIT error=%s",esp_err_to_name(err));
                /* Avoid repeatedly leaking a partially initialized driver. */
                (void)esp_wifi_deinit();s_wifi_initialized=false;
                vTaskDelay(pdMS_TO_TICKS(1000));
            }
        }
        if (requested && s_wifi_started && atomic_exchange_explicit(&s_reconfigure_requested, false, memory_order_acq_rel)) {
            stop_ws_client();
            (void)esp_wifi_disconnect();
            net_config_t candidate;
            portENTER_CRITICAL(&s_config_mux);
            bool has_candidate = s_candidate_pending;
            candidate = s_candidate_config;
            s_candidate_pending = false;
            memset(&s_candidate_config,0,sizeof(s_candidate_config));
            portEXIT_CRITICAL(&s_config_mux);
            err = apply_wifi_candidate(has_candidate ? &candidate : NULL);
            memset(&candidate,0,sizeof(candidate));
            atomic_fetch_add_explicit(&s_config_generation,1,memory_order_release);
            if (err != ESP_OK && err != ESP_ERR_NVS_NOT_FOUND) {
                ESP_LOGE(TAG, "NET_CONFIG apply error=%s", esp_err_to_name(err));
            }
        }
        const int64_t now = esp_timer_get_time();
        poll_voice_button(now);
        if (s_wifi_started && s_configured && !s_wifi_connected &&
            now >= s_next_wifi_retry_us) {
            esp_err_t reconnect_err = esp_wifi_connect();
            if (reconnect_err != ESP_OK) {
                ESP_LOGW(TAG, "WIFI_RECONNECT error=%s retry_in_ms=%lu",
                         esp_err_to_name(reconnect_err), (unsigned long)s_wifi_retry_ms);
            }
            s_next_wifi_retry_us = now + (int64_t)s_wifi_retry_ms * 1000;
            if (s_wifi_retry_ms < 15000) s_wifi_retry_ms *= 2;
            if (s_wifi_retry_ms > 15000) s_wifi_retry_ms = 15000;
        }
        if (s_tx_queue != NULL && xQueueReceive(s_tx_queue, outgoing, pdMS_TO_TICKS(50)) == pdTRUE) {
            if (s_ws != NULL && s_ws_connected && esp_websocket_client_is_connected(s_ws)) {
                uint32_t tx_generation = 0;
                const bool tx_tracked = network_diagnostics_tx_begin(&tx_generation);
                const int64_t tx_started_us = esp_timer_get_time();
                const int sent = esp_websocket_client_send_text(s_ws, outgoing, strlen(outgoing),
                                                                 pdMS_TO_TICKS(WS_TX_TIMEOUT_MS));
                network_diagnostics_record_send_result(sent, strlen(outgoing), tx_started_us);
                network_diagnostics_record_tx(tx_generation, tx_tracked, tx_started_us);
                if (sent < 0 || (size_t)sent < strlen(outgoing)) {
                    network_diagnostics_record_tx_drop();
                    ESP_LOGW(TAG, "WS_TX error");
                }
            } else {
                network_diagnostics_record_tx_drop();
            }
        }
        if (now - last_status_us >= 500000) {
            last_status_us = now;
            send_status();
            queue_debug_display_update();
        }
    }
}

esp_err_t network_service_start(void)
{
    if (s_network_task != NULL) return ESP_ERR_INVALID_STATE;
    device_control_set_action_reporter(report_action_result);
    const esp_err_t rtc_err = rtc_camera_service_init();
    if (rtc_err != ESP_OK) {
        ESP_LOGW(TAG, "RTC_CAMERA_INIT unavailable error=%s", esp_err_to_name(rtc_err));
    }
    const gpio_config_t button_config = {
        .pin_bit_mask = 1ULL << VOICE_BUTTON_GPIO,
        .mode = GPIO_MODE_INPUT,
        .pull_up_en = GPIO_PULLUP_ENABLE,
        .pull_down_en = GPIO_PULLDOWN_DISABLE,
        .intr_type = GPIO_INTR_DISABLE,
    };
    const esp_err_t button_err = gpio_config(&button_config);
    if (button_err == ESP_OK) {
        s_voice_button_ready = true;
        s_voice_button_raw_level = gpio_get_level(VOICE_BUTTON_GPIO);
        s_voice_button_stable_level = s_voice_button_raw_level;
        s_voice_button_raw_since_us = esp_timer_get_time();
    } else {
        ESP_LOGW(TAG, "VOICE_BUTTON_INIT error=%s", esp_err_to_name(button_err));
    }
    /* Task-only JSON queue: keep its 24 KiB payload in PSRAM so radio/DMA
     * allocations retain internal RAM. Queue control and task stacks stay internal. */
    s_tx_queue_storage = heap_caps_calloc(NETWORK_TX_DEPTH, NETWORK_TX_BYTES,
                                        MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);
    if (s_tx_queue_storage == NULL) return ESP_ERR_NO_MEM;
    s_tx_queue = xQueueCreateStatic(NETWORK_TX_DEPTH, NETWORK_TX_BYTES,
                                    s_tx_queue_storage, &s_tx_queue_control);
    if (s_tx_queue == NULL) {
        heap_caps_free(s_tx_queue_storage);
        s_tx_queue_storage = NULL;
        return ESP_ERR_NO_MEM;
    }
    if (xTaskCreatePinnedToCore(network_task, "network_service", NETWORK_TASK_STACK,
                    NULL, NETWORK_TASK_PRIORITY, &s_network_task,
                    SPHERIBOT_CORE_NETWORK) != pdPASS) {
        vQueueDelete(s_tx_queue);
        s_tx_queue = NULL;
        heap_caps_free(s_tx_queue_storage);
        s_tx_queue_storage = NULL;
        return ESP_ERR_NO_MEM;
    }
    return ESP_OK;
}

void network_service_request_reconfigure(void)
{
    atomic_store_explicit(&s_reconfigure_requested, true, memory_order_release);
}

void network_service_status(void)
{
    device_control_status_t control;
    device_control_get_status(&control);
    printf("NET_STATUS configured=%s wifi=%s ws=%s ip=%s error=%s\n",
           s_configured ? "yes" : "no", s_wifi_connected ? "connected" : "disconnected",
           s_ws_connected ? "connected" : "disconnected", s_ip,
           s_last_network_error[0] != '\0' ? s_last_network_error : "none");
    printf("CONTROL_STATUS mode=%s armed=%d estop=%d action_active=%d epoch=%lu last_seq=%lu watchdog_ms=%lu linear=%.3f turn=%.3f action_status=%s action_turn_id=%s last_error=%s action_error=%s\n",
           control.manual_mode ? "manual" : "ai", control.armed ? 1 : 0,
           control.estop ? 1 : 0, control.action_active ? 1 : 0,
           (unsigned long)control.epoch, (unsigned long)control.last_seq,
           (unsigned long)control.watchdog_ms, control.linear, control.turn,
           control.action_status[0] ? control.action_status : "none",
           control.action_turn_id[0] ? control.action_turn_id : "none",
           control.last_error[0] ? control.last_error : "none",
           control.action_error[0] ? control.action_error : "none");
}

bool network_service_voice_wake_allowed(void)
{
    /* 独立模式没有 PC，也就没有 session_ready 和 WS 连接——但唤醒词必须照常进
     * 云端会话，否则整套流程起不来。这里只保留本地安全条件：手动模式、
     * 动作 arm、诊断、OTA 仍然阻止唤醒，因为它们会和麦克风/算力抢资源。 */
    if (run_mode_get() == DEVICE_RUN_MODE_STANDALONE) {
        device_control_status_t standalone_status;
        device_control_get_status(&standalone_status);
        return !standalone_status.manual_mode && !standalone_status.armed &&
               !device_control_diagnostics_is_active() && !device_control_ota_is_active();
    }
    if (!s_ws_connected || s_ws == NULL || !esp_websocket_client_is_connected(s_ws)) return false;
    device_control_status_t status;
    device_control_get_status(&status);
    return status.session_ready && !status.manual_mode && !status.armed &&
           strcmp(status.last_error, "state_busy") != 0 &&
           !device_control_diagnostics_is_active() && !device_control_ota_is_active();
}

bool network_service_send_voice_wake(void)
{
    if (!network_service_voice_wake_allowed()) return false;
    char request[192];
    const uint32_t request_number = atomic_fetch_add_explicit(
        &s_voice_request_counter, 1U, memory_order_relaxed) + 1U;
    const int written = snprintf(request, sizeof(request),
        "{\"type\":\"voice.request\",\"proto\":1,\"request_id\":\"%s-wake-%lu\",\"action\":\"wake\"}",
        s_boot_id, (unsigned long)request_number);
    if (written <= 0 || (size_t)written >= sizeof(request)) return false;
    queue_text(request);
    return true;
}

uint32_t network_service_config_generation(void)
{
    return atomic_load_explicit(&s_config_generation,memory_order_acquire);
}
esp_err_t network_service_try_config(const net_config_t *config, uint32_t *generation)
{
    if (!config || !generation) return ESP_ERR_INVALID_ARG;
    portENTER_CRITICAL(&s_config_mux);
    if (s_candidate_pending) { portEXIT_CRITICAL(&s_config_mux); return ESP_ERR_INVALID_STATE; }
    s_candidate_config=*config;
    s_candidate_pending=true;
    *generation=network_service_config_generation()+1;
    portEXIT_CRITICAL(&s_config_mux);
    network_service_request_reconfigure();
    return ESP_OK;
}
bool network_service_config_connected(const net_config_t *config,uint32_t generation)
{
    if (!config || network_service_config_generation()<generation || !s_wifi_connected || !s_ws_connected) return false;
    portENTER_CRITICAL(&s_config_mux);
    bool matches=memcmp(&s_config,config,sizeof(s_config))==0;
    portEXIT_CRITICAL(&s_config_mux);
    portENTER_CRITICAL(&s_rtc_session_mux);
    bool ready=s_ready_session[0]!=0;
    portEXIT_CRITICAL(&s_rtc_session_mux);
    return matches && ready;
}

bool network_service_wifi_connected(void)
{
    return s_wifi_connected;
}

void network_service_radio_enable(bool enabled)
{
    if (!enabled) { voice_service_cancel();device_control_local_stop(false); }
    atomic_store(&s_radio_requested,enabled);
}
bool network_service_radio_off(void) { return atomic_load(&s_radio_off); }
void network_service_restore_config(void)
{
    portENTER_CRITICAL(&s_config_mux);
    s_candidate_pending=false;memset(&s_candidate_config,0,sizeof(s_candidate_config));
    portEXIT_CRITICAL(&s_config_mux);
    network_service_request_reconfigure();
}
