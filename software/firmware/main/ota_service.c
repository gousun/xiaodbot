#include "ota_service.h"
#include "voice_stream_config.h"
#include "json_boundary.h"
#include "rtc_camera_service.h"
#include "task_layout.h"

#include <stdbool.h>
#include <inttypes.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/time.h>

#include "cJSON.h"
#include "audio_test.h"
#include "camera_preview.h"
#include "diagnostic_service.h"
#include "device_control.h"
#include "esp_app_desc.h"
#include "esp_http_server.h"
#include "esp_heap_caps.h"
#include "esp_log.h"
#include "esp_ota_ops.h"
#include "esp_partition.h"
#include "esp_system.h"
#include "esp_timer.h"
#include "freertos/FreeRTOS.h"
#include "freertos/semphr.h"
#include "freertos/task.h"
#include "lwip/sockets.h"
#include "mbedtls/md.h"
#include "voice_service.h"
#include "wake_service.h"
#include "nvs.h"
#include "nvs_flash.h"

#define OTA_MAX_IMAGE_SIZE (3U * 1024U * 1024U)
#define OTA_CONFIRM_TIMEOUT_MS 90000U
#define OTA_UPLOAD_TIMEOUT_MS 120000U
#define OTA_RECV_CHUNK_SIZE 4096U
#define OTA_TOKEN_MAX 63

static const char *TAG = "ota_service";
static const char *META_NAMESPACE = "ota_meta";
static httpd_handle_t s_httpd;
static SemaphoreHandle_t s_mutex;
static char s_session_token[OTA_TOKEN_MAX + 1];
static uint32_t s_session_generation;
static bool s_busy;

static esp_err_t ota_http_open(httpd_handle_t server, int sockfd)
{
    (void)server;
    const int enabled = 1;
    if (setsockopt(sockfd, IPPROTO_TCP, TCP_NODELAY, &enabled, sizeof(enabled)) != 0) {
        ESP_LOGW(TAG, "could not enable TCP_NODELAY for HTTP session");
    }
    return ESP_OK;
}

typedef struct {
    char target_label[17];
    char file_sha256[65];
    char app_elf_sha256[65];
} ota_metadata_t;

static void sha256_to_hex(const unsigned char digest[32], char output[65])
{
    static const char hex[] = "0123456789abcdef";
    for (unsigned i = 0; i < 32; ++i) {
        output[i * 2] = hex[digest[i] >> 4];
        output[i * 2 + 1] = hex[digest[i] & 0x0f];
    }
    output[64] = '\0';
}

static bool parse_sha256(const char *text, unsigned char output[32])
{
    if (text == NULL || strlen(text) != 64) return false;
    for (unsigned i = 0; i < 32; ++i) {
        unsigned char a = (unsigned char)text[i * 2];
        unsigned char b = (unsigned char)text[i * 2 + 1];
        if (!((a >= '0' && a <= '9') || (a >= 'a' && a <= 'f') ||
              (a >= 'A' && a <= 'F')) ||
            !((b >= '0' && b <= '9') || (b >= 'a' && b <= 'f') ||
              (b >= 'A' && b <= 'F'))) return false;
        const unsigned hi = a <= '9' ? a - '0' : ((a | 0x20) - 'a' + 10);
        const unsigned lo = b <= '9' ? b - '0' : ((b | 0x20) - 'a' + 10);
        output[i] = (unsigned char)((hi << 4) | lo);
    }
    return true;
}

static bool authorized_session(httpd_req_t *request, uint32_t *generation)
{
    char supplied[OTA_TOKEN_MAX + 1];
    if (httpd_req_get_hdr_value_len(request, "X-OTA-Token") == 0 ||
        httpd_req_get_hdr_value_str(request, "X-OTA-Token", supplied,
                                    sizeof(supplied)) != ESP_OK) return false;
    if (xSemaphoreTake(s_mutex, pdMS_TO_TICKS(100)) != pdTRUE) return false;
    const size_t expected_len = strlen(s_session_token);
    const size_t supplied_len = strlen(supplied);
    unsigned char diff = (unsigned char)(expected_len ^ supplied_len);
    for (size_t i = 0; i < sizeof(s_session_token); ++i) {
        const unsigned char expected = i < expected_len ? (unsigned char)s_session_token[i] : 0;
        const unsigned char actual = i < supplied_len ? (unsigned char)supplied[i] : 0;
        diff |= expected ^ actual;
    }
    if (expected_len > 0 && diff == 0 && generation != NULL) {
        *generation = s_session_generation;
    }
    xSemaphoreGive(s_mutex);
    return expected_len > 0 && diff == 0;
}

static bool authorized(httpd_req_t *request)
{
    return authorized_session(request, NULL);
}

static bool authorized_generation_current(httpd_req_t *request, uint32_t expected)
{
    uint32_t current = 0;
    return authorized_session(request, &current) && current == expected;
}

static bool metadata_read(ota_metadata_t *metadata)
{
    nvs_handle_t handle;
    size_t size = sizeof(*metadata);
    if (nvs_open(META_NAMESPACE, NVS_READONLY, &handle) != ESP_OK) return false;
    const esp_err_t err = nvs_get_blob(handle, "image", metadata, &size);
    nvs_close(handle);
    if (err != ESP_OK || size != sizeof(*metadata)) return false;
    metadata->target_label[sizeof(metadata->target_label) - 1] = '\0';
    metadata->file_sha256[sizeof(metadata->file_sha256) - 1] = '\0';
    metadata->app_elf_sha256[sizeof(metadata->app_elf_sha256) - 1] = '\0';
    return true;
}

static esp_err_t metadata_write(const ota_metadata_t *metadata)
{
    nvs_handle_t handle;
    esp_err_t err = nvs_open(META_NAMESPACE, NVS_READWRITE, &handle);
    if (err != ESP_OK) return err;
    err = nvs_set_blob(handle, "image", metadata, sizeof(*metadata));
    if (err == ESP_OK) err = nvs_commit(handle);
    nvs_close(handle);
    return err;
}

static bool current_app_metadata(ota_metadata_t *metadata,
                                 const esp_partition_t *running)
{
    if (running == NULL || !metadata_read(metadata) ||
        strcmp(metadata->target_label, running->label) != 0) return false;
    const esp_app_desc_t *desc = esp_app_get_description();
    char elf_hex[65];
    sha256_to_hex(desc->app_elf_sha256, elf_hex);
    return strcmp(metadata->app_elf_sha256, elf_hex) == 0;
}

static esp_err_t send_json(httpd_req_t *request, int status,
                           const char *json)
{
    httpd_resp_set_type(request, "application/json");
    switch (status) {
    case 200: httpd_resp_set_status(request, "200 OK"); break;
    case 400: httpd_resp_set_status(request, "400 Bad Request"); break;
    case 401: httpd_resp_set_status(request, "401 Unauthorized"); break;
    case 409: httpd_resp_set_status(request, "409 Conflict"); break;
    case 413: httpd_resp_set_status(request, "413 Content Too Large"); break;
    case 429: httpd_resp_set_status(request, "429 Too Many Requests"); break;
    case 503: httpd_resp_set_status(request, "503 Service Unavailable"); break;
    default: httpd_resp_set_status(request, "500 Internal Server Error"); break;
    }
    return httpd_resp_sendstr(request, json);
}

static esp_err_t send_error(httpd_req_t *request, int status, const char *message)
{
    cJSON *root = cJSON_CreateObject();
    if (root == NULL) return httpd_resp_send_err(request, HTTPD_500_INTERNAL_SERVER_ERROR,
                                                  "out of memory");
    cJSON_AddBoolToObject(root, "ok", false);
    cJSON_AddStringToObject(root, "error", message);
    char *body = cJSON_PrintUnformatted(root);
    cJSON_Delete(root);
    if (body == NULL) return httpd_resp_send_err(request, HTTPD_500_INTERNAL_SERVER_ERROR,
                                                  "out of memory");
    const esp_err_t err = send_json(request, status, body);
    cJSON_free(body);
    return err;
}

static esp_err_t send_error_close(httpd_req_t *request, int status,
                                  const char *message)
{
    (void)httpd_resp_set_hdr(request, "Connection", "close");
    (void)send_error(request, status, message);
    (void)httpd_sess_trigger_close(s_httpd, httpd_req_to_sockfd(request));
    return ESP_FAIL;
}

static esp_err_t info_handler(httpd_req_t *request)
{
    if (!authorized(request)) return send_error(request, 401, "unauthorized");
    const esp_partition_t *running = esp_ota_get_running_partition();
    const esp_partition_t *boot = esp_ota_get_boot_partition();
    const esp_app_desc_t *desc = esp_app_get_description();
    esp_ota_img_states_t state = ESP_OTA_IMG_UNDEFINED;
    const bool pending = running != NULL &&
        esp_ota_get_state_partition(running, &state) == ESP_OK &&
        state == ESP_OTA_IMG_PENDING_VERIFY;
    char elf_sha[65];
    sha256_to_hex(desc->app_elf_sha256, elf_sha);
    ota_metadata_t metadata = {0};
    const bool has_file_sha = current_app_metadata(&metadata, running);
    bool busy = false;
    if (xSemaphoreTake(s_mutex, pdMS_TO_TICKS(100)) == pdTRUE) {
        busy = s_busy;
        xSemaphoreGive(s_mutex);
    }

    cJSON *root = cJSON_CreateObject();
    if (root == NULL) return send_error(request, 500, "out_of_memory");
    cJSON_AddBoolToObject(root, "ok", true);
    cJSON_AddBoolToObject(root, "ota_supported",
        esp_partition_find_first(ESP_PARTITION_TYPE_APP, ESP_PARTITION_SUBTYPE_APP_OTA_0, NULL) != NULL &&
        esp_partition_find_first(ESP_PARTITION_TYPE_APP, ESP_PARTITION_SUBTYPE_APP_OTA_1, NULL) != NULL);
    cJSON_AddStringToObject(root, "running_partition", running ? running->label : "unknown");
    cJSON_AddStringToObject(root, "boot_partition", boot ? boot->label : "unknown");
    cJSON_AddNumberToObject(root, "max_size", OTA_MAX_IMAGE_SIZE);
    cJSON_AddStringToObject(root, "project_name", desc->project_name);
    cJSON_AddStringToObject(root, "version", desc->version);
    cJSON_AddStringToObject(root, "app_elf_sha256", elf_sha);
    cJSON_AddBoolToObject(root, "pending_verify", pending);
    cJSON_AddNumberToObject(root, "confirmation_timeout_ms", OTA_CONFIRM_TIMEOUT_MS);
    cJSON_AddBoolToObject(root, "busy", busy);
    if (has_file_sha) cJSON_AddStringToObject(root, "running_upload_sha256", metadata.file_sha256);
    else cJSON_AddNullToObject(root, "running_upload_sha256");
    char *body = cJSON_PrintUnformatted(root);
    cJSON_Delete(root);
    if (body == NULL) return send_error(request, 500, "out_of_memory");
    const esp_err_t err = send_json(request, 200, body);
    cJSON_free(body);
    return err;
}

static esp_err_t update_handler(httpd_req_t *request)
{
    if (!authorized(request)) return send_error_close(request, 401, "unauthorized");
    if (request->content_len <= 0 || (uint32_t)request->content_len > OTA_MAX_IMAGE_SIZE) {
        return send_error_close(request, 413, "invalid_content_length");
    }
    const esp_partition_t *running = esp_ota_get_running_partition();
    esp_ota_img_states_t initial_state = ESP_OTA_IMG_UNDEFINED;
    if (running != NULL && esp_ota_get_state_partition(running, &initial_state) == ESP_OK &&
        initial_state == ESP_OTA_IMG_PENDING_VERIFY) {
        return send_error_close(request, 409, "confirmation_pending");
    }
    unsigned char expected_sha[32];
    char expected_text[65];
    if (httpd_req_get_hdr_value_str(request, "X-Firmware-SHA256", expected_text,
                                    sizeof(expected_text)) != ESP_OK ||
        !parse_sha256(expected_text, expected_sha)) {
        return send_error_close(request, 400, "invalid_firmware_sha256");
    }

    if (xSemaphoreTake(s_mutex, pdMS_TO_TICKS(100)) != pdTRUE) {
        return send_error_close(request, 409, "busy");
    }
    if (s_busy) {
        xSemaphoreGive(s_mutex);
        return send_error_close(request, 409, "busy");
    }
    s_busy = true;
    xSemaphoreGive(s_mutex);

    esp_ota_handle_t ota_handle = 0;
    bool handle_open = false;
    bool maintenance_ready = false;
    bool ota_begin_attempted = false;
    bool camera_stop_failed = false;
    bool warmup_hold = false;
    esp_err_t err = wake_service_camera_warmup_hold(true, 2500);
    if (err != ESP_OK) {
        camera_stop_failed = true;
        goto fail_early;
    }
    warmup_hold = true;
    err = camera_preview_stop_and_wait(5000);
    if (err != ESP_OK) {
        camera_stop_failed = true;
        goto fail_early;
    }
    (void)wake_service_camera_warmup_hold(false, 0);
    warmup_hold = false;
    ota_begin_attempted = true;
    err = device_control_ota_begin(10000);
    const esp_partition_t *target = esp_ota_get_next_update_partition(NULL);
    maintenance_ready = err == ESP_OK;
    if (err != ESP_OK || target == NULL || target == running ||
        target->size < (uint32_t)request->content_len) {
        if (err == ESP_OK) err = ESP_ERR_INVALID_STATE;
        goto fail_early;
    }

    err = esp_ota_begin(target, (size_t)request->content_len, &ota_handle);
    if (err != ESP_OK) goto fail_early;
    handle_open = true;

    mbedtls_md_context_t hash_ctx;
    mbedtls_md_init(&hash_ctx);
    const mbedtls_md_info_t *sha_info = mbedtls_md_info_from_type(MBEDTLS_MD_SHA256);
    err = sha_info != NULL && mbedtls_md_setup(&hash_ctx, sha_info, 0) == 0 &&
          mbedtls_md_starts(&hash_ctx) == 0 ? ESP_OK : ESP_FAIL;
    if (err != ESP_OK) {
        mbedtls_md_free(&hash_ctx);
        (void)esp_ota_abort(ota_handle);
        handle_open = false;
        goto fail_early;
    }

    unsigned char *buffer = malloc(OTA_RECV_CHUNK_SIZE);
    if (buffer == NULL) {
        mbedtls_md_free(&hash_ctx);
        (void)esp_ota_abort(ota_handle);
        handle_open = false;
        err = ESP_ERR_NO_MEM;
        goto fail_early;
    }
    const int64_t started = esp_timer_get_time();
    size_t received_total = 0;
    bool image_magic_valid = false;
    while (received_total < (size_t)request->content_len) {
        if ((esp_timer_get_time() - started) / 1000 > OTA_UPLOAD_TIMEOUT_MS) {
            err = ESP_ERR_TIMEOUT;
            break;
        }
        const size_t remaining = (size_t)request->content_len - received_total;
        const int received = httpd_req_recv(request, (char *)buffer,
                    remaining < OTA_RECV_CHUNK_SIZE ? remaining : OTA_RECV_CHUNK_SIZE);
        if (received <= 0) {
            err = received == HTTPD_SOCK_ERR_TIMEOUT ? ESP_ERR_TIMEOUT : ESP_FAIL;
            break;
        }
        if (received_total == 0) image_magic_valid = buffer[0] == 0xe9;
        if (mbedtls_md_update(&hash_ctx, buffer, (size_t)received) != 0) {
            err = ESP_FAIL;
            break;
        }
        err = esp_ota_write(ota_handle, buffer, (size_t)received);
        if (err != ESP_OK) break;
        received_total += (size_t)received;
    }
    unsigned char actual_sha[32] = {0};
    if (err == ESP_OK && received_total == (size_t)request->content_len &&
        mbedtls_md_finish(&hash_ctx, actual_sha) != 0) err = ESP_FAIL;
    mbedtls_md_free(&hash_ctx);
    free(buffer);
    if (err == ESP_OK && !image_magic_valid) err = ESP_ERR_INVALID_RESPONSE;
    if (err == ESP_OK && memcmp(expected_sha, actual_sha, sizeof(actual_sha)) != 0) {
        err = ESP_ERR_INVALID_CRC;
    }
    if (err != ESP_OK) {
        (void)esp_ota_abort(ota_handle);
        handle_open = false;
        goto fail_early;
    }

    err = esp_ota_end(ota_handle);
    handle_open = false;
    if (err != ESP_OK) goto fail_early;
    esp_app_desc_t image_desc;
    err = esp_ota_get_partition_description(target, &image_desc);
    if (err != ESP_OK) goto fail_early;
    const esp_app_desc_t *current_desc = esp_app_get_description();
    if (strcmp(image_desc.project_name, current_desc->project_name) != 0) {
        err = ESP_ERR_INVALID_VERSION;
        goto fail_early;
    }

    ota_metadata_t metadata = {0};
    snprintf(metadata.target_label, sizeof(metadata.target_label), "%s", target->label);
    sha256_to_hex(actual_sha, metadata.file_sha256);
    sha256_to_hex(image_desc.app_elf_sha256, metadata.app_elf_sha256);
    err = metadata_write(&metadata);
    if (err != ESP_OK) goto fail_early;
    err = esp_ota_set_boot_partition(target);
    if (err != ESP_OK) goto fail_early;

    {
        cJSON *root = cJSON_CreateObject();
        if (root == NULL) {
            vTaskDelay(pdMS_TO_TICKS(300));
            esp_restart();
            return ESP_FAIL;
        }
        cJSON_AddBoolToObject(root, "ok", true);
        cJSON_AddStringToObject(root, "sha256", metadata.file_sha256);
        cJSON_AddStringToObject(root, "partition", target->label);
        cJSON_AddStringToObject(root, "app_elf_sha256", metadata.app_elf_sha256);
        cJSON_AddBoolToObject(root, "rebooting", true);
        char *body = cJSON_PrintUnformatted(root);
        cJSON_Delete(root);
        if (body == NULL) {
            vTaskDelay(pdMS_TO_TICKS(300));
            esp_restart();
            return ESP_FAIL;
        }
        const esp_err_t send_err = send_json(request, 200, body);
        cJSON_free(body);
        vTaskDelay(pdMS_TO_TICKS(300));
        esp_restart();
        return send_err;
    }

fail_early:
    if (handle_open) (void)esp_ota_abort(ota_handle);
    if (warmup_hold && !camera_stop_failed) {
        (void)wake_service_camera_warmup_hold(false, 0);
    }
    ESP_LOGW(TAG, "OTA upload rejected error=%s", esp_err_to_name(err));
    if (xSemaphoreTake(s_mutex, pdMS_TO_TICKS(100)) == pdTRUE) {
        s_busy = false;
        xSemaphoreGive(s_mutex);
    }
    if (maintenance_ready || ota_begin_attempted) device_control_ota_set_maintenance(false);
    return send_error_close(request, camera_stop_failed ? 503 : err == ESP_ERR_TIMEOUT ? 400 :
                      (err == ESP_ERR_INVALID_CRC || err == ESP_ERR_INVALID_RESPONSE ||
                       err == ESP_ERR_INVALID_VERSION) ? 400 : 500, esp_err_to_name(err));
}

static esp_err_t confirm_handler(httpd_req_t *request)
{
    if (!authorized(request)) return send_error_close(request, 401, "unauthorized");
    if (request->content_len <= 0 || request->content_len > 256) {
        return send_error_close(request, 400, "invalid_body");
    }
    char body[257];
    size_t used = 0;
    while (used < (size_t)request->content_len) {
        const int count = httpd_req_recv(request, body + used,
            (size_t)request->content_len - used);
        if (count <= 0) return send_error_close(request, 400, "incomplete_body");
        used += (size_t)count;
    }
    body[used] = '\0';
    cJSON *root = json_text_within_depth(body, used, 1) ?
        cJSON_ParseWithLengthOpts(body, used + 1, NULL, true) : NULL;
    const cJSON *sha = root ? cJSON_GetObjectItemCaseSensitive(root, "sha256") : NULL;
    unsigned char requested_digest[32];
    if (!cJSON_IsObject(root) || !cJSON_IsString(sha) ||
        !parse_sha256(sha->valuestring, requested_digest)) {
        cJSON_Delete(root);
        return send_error_close(request, 400, "invalid_sha256");
    }
    cJSON_Delete(root);

    const esp_partition_t *running = esp_ota_get_running_partition();
    ota_metadata_t metadata = {0};
    unsigned char stored_digest[32];
    if (!current_app_metadata(&metadata, running) ||
        !parse_sha256(metadata.file_sha256, stored_digest) ||
        memcmp(requested_digest, stored_digest, sizeof(stored_digest)) != 0) {
        return send_error_close(request, 409, "running_image_sha256_mismatch");
    }

    if (xSemaphoreTake(s_mutex, portMAX_DELAY) != pdTRUE) {
        return send_error_close(request, 500, "ota_state_lock_failed");
    }
    esp_ota_img_states_t state = ESP_OTA_IMG_UNDEFINED;
    const esp_err_t state_err = esp_ota_get_state_partition(running, &state);
    if (state_err == ESP_OK && state == ESP_OTA_IMG_PENDING_VERIFY) {
        const esp_err_t err = esp_ota_mark_app_valid_cancel_rollback();
        if (err != ESP_OK) {
            xSemaphoreGive(s_mutex);
            return send_error_close(request, 500, esp_err_to_name(err));
        }
    } else if (state_err != ESP_OK || state != ESP_OTA_IMG_VALID) {
        xSemaphoreGive(s_mutex);
        return send_error_close(request, 409, "image_not_pending_confirmation");
    }
    device_control_ota_set_maintenance(false);
    xSemaphoreGive(s_mutex);
    return send_json(request, 200, "{\"ok\":true,\"confirmed\":true}");
}

static void json_add_err_name(cJSON *object, const char *key, esp_err_t err,
                              bool present)
{
    if (present) cJSON_AddStringToObject(object, key, esp_err_to_name(err));
    else cJSON_AddNullToObject(object, key);
}

static void json_add_sampled_int(cJSON *object, const char *key, bool sampled,
                                 int value)
{
    if (sampled) cJSON_AddNumberToObject(object, key, value);
    else cJSON_AddNullToObject(object, key);
}

static void json_add_sampled_byte(cJSON *object, const char *key, bool sampled,
                                  uint8_t value)
{
    if (sampled) cJSON_AddNumberToObject(object, key, value);
    else cJSON_AddNullToObject(object, key);
}

static const char *camera_profile_name(camera_probe_profile_t profile)
{
    switch (profile) {
    case CAMERA_PROBE_PROFILE_BASIC: return "basic";
    case CAMERA_PROBE_PROFILE_WAKE100: return "wake100";
    case CAMERA_PROBE_PROFILE_WAKE500: return "wake500";
    case CAMERA_PROBE_PROFILE_SOFT10: return "soft10";
    case CAMERA_PROBE_PROFILE_SOFT25: return "soft25";
    case CAMERA_PROBE_PROFILE_SOFT50: return "soft50";
    case CAMERA_PROBE_PROFILE_SWAP10: return "swap10";
    case CAMERA_PROBE_PROFILE_SIGNALS: return "signals";
    default: return "unknown";
    }
}

static bool parse_camera_probe_profile(httpd_req_t *request,
                                       camera_probe_profile_t *profile)
{
    const size_t query_len = httpd_req_get_url_query_len(request);
    if (query_len == 0) {
        *profile = CAMERA_PROBE_PROFILE_BASIC;
        return true;
    }
    char query[32];
    if (query_len >= sizeof(query) ||
        httpd_req_get_url_query_str(request, query, sizeof(query)) != ESP_OK) {
        return false;
    }
    if (strcmp(query, "profile=basic") == 0) *profile = CAMERA_PROBE_PROFILE_BASIC;
    else if (strcmp(query, "profile=wake100") == 0) *profile = CAMERA_PROBE_PROFILE_WAKE100;
    else if (strcmp(query, "profile=wake500") == 0) *profile = CAMERA_PROBE_PROFILE_WAKE500;
    else if (strcmp(query, "profile=soft10") == 0) *profile = CAMERA_PROBE_PROFILE_SOFT10;
    else if (strcmp(query, "profile=soft25") == 0) *profile = CAMERA_PROBE_PROFILE_SOFT25;
    else if (strcmp(query, "profile=soft50") == 0) *profile = CAMERA_PROBE_PROFILE_SOFT50;
    else if (strcmp(query, "profile=swap10") == 0) *profile = CAMERA_PROBE_PROFILE_SWAP10;
    else if (strcmp(query, "profile=signals") == 0) *profile = CAMERA_PROBE_PROFILE_SIGNALS;
    else return false;
    return true;
}

static bool camera_profile_is_soft(camera_probe_profile_t profile)
{
    return profile >= CAMERA_PROBE_PROFILE_SOFT10 &&
           profile <= CAMERA_PROBE_PROFILE_SWAP10;
}

static void add_id_group_json(cJSON *array, const camera_probe_id_group_t *group)
{
    if (!group->attempted) {
        cJSON_AddItemToArray(array, cJSON_CreateNull());
        return;
    }
    static const uint8_t registers[] = {0x0a, 0x0b, 0x1c, 0x1d};
    cJSON *item = cJSON_CreateObject();
    cJSON *reads = cJSON_CreateArray();
    if (item == NULL || reads == NULL) {
        cJSON_Delete(item);
        cJSON_Delete(reads);
        cJSON_AddItemToArray(array, cJSON_CreateNull());
        return;
    }
    cJSON_AddBoolToObject(item, "bank_write_ack", group->bank_write_ack);
    cJSON_AddBoolToObject(item, "bank_write_address_ack", group->bank_write_address_ack);
    cJSON_AddBoolToObject(item, "bank_register_ack", group->bank_register_ack);
    cJSON_AddBoolToObject(item, "bank_value_ack", group->bank_value_ack);
    for (size_t i = 0; i < 4; ++i) {
        cJSON *read = cJSON_CreateObject();
        if (read == NULL) continue;
        cJSON_AddNumberToObject(read, "reg", registers[i]);
        if (group->read_attempt_mask & (1U << i)) {
            cJSON_AddBoolToObject(read, "write_address_ack", group->write_address_ack[i]);
            cJSON_AddBoolToObject(read, "register_ack", group->register_ack[i]);
            cJSON_AddBoolToObject(read, "read_address_ack", group->read_address_ack[i]);
        } else {
            cJSON_AddNullToObject(read, "write_address_ack");
            cJSON_AddNullToObject(read, "register_ack");
            cJSON_AddNullToObject(read, "read_address_ack");
        }
        json_add_sampled_byte(read, "value",
                              (group->value_read_mask & (1U << i)) != 0,
                              group->values[i]);
        cJSON_AddItemToArray(reads, read);
    }
    cJSON_AddItemToObject(item, "reads", reads);
    json_add_err_name(item, "communication_rc", group->communication_rc, true);
    cJSON_AddItemToArray(array, item);
}

static esp_err_t camera_probe_handler(httpd_req_t *request)
{
    if (!authorized(request)) return send_error_close(request, 401, "unauthorized");
    if (request->content_len != 0 ||
        httpd_req_get_hdr_value_len(request, "Transfer-Encoding") > 0) {
        return send_error_close(request, 400, "body_must_be_empty");
    }

    camera_probe_profile_t profile;
    if (!parse_camera_probe_profile(request, &profile)) {
        return send_error_close(request, 400, "invalid_profile_or_query");
    }

    diagnostic_camera_probe_result_t result;
    const esp_err_t service_err = diagnostic_service_camera_probe_profile(profile, &result);
    if (service_err != ESP_OK) {
        if (service_err == ESP_ERR_INVALID_STATE) {
            return send_error_close(request, 409, "diagnostic_busy");
        }
        return send_error_close(request, 503, "diagnostic_unavailable");
    }

    cJSON *root = cJSON_CreateObject();
    cJSON *report = cJSON_CreateObject();
    cJSON *acks = cJSON_CreateArray();
    if (root == NULL || report == NULL || acks == NULL) {
        cJSON_Delete(root);
        cJSON_Delete(report);
        cJSON_Delete(acks);
        return send_error(request, 500, "out_of_memory");
    }
    const camera_probe_report_t *probe = &result.report;
    bool camera_ack = false;
    for (size_t i = 0; i < probe->ack_count; ++i) {
        if (probe->ack_addresses[i] == 0x30) camera_ack = true;
    }
    cJSON_AddBoolToObject(root, "ok", result.rc == ESP_OK && !result.cancelled);
    cJSON_AddStringToObject(root, "rc", esp_err_to_name(result.rc));
    cJSON_AddBoolToObject(root, "cancelled", result.cancelled);
    json_add_err_name(root, "stop_rc", result.stop_rc, result.stop_attempted);

    cJSON_AddStringToObject(report, "profile", camera_profile_name(probe->profile));
    if (probe->nominal_scl_hz != 0) cJSON_AddNumberToObject(report, "nominal_scl_hz", probe->nominal_scl_hz);
    else cJSON_AddNullToObject(report, "nominal_scl_hz");
    if (probe->profile != CAMERA_PROBE_PROFILE_SIGNALS) cJSON_AddNumberToObject(report, "wake_delay_ms", probe->wake_delay_ms);
    else cJSON_AddNullToObject(report, "wake_delay_ms");
    if (probe->profile == CAMERA_PROBE_PROFILE_BASIC ||
        probe->profile == CAMERA_PROBE_PROFILE_WAKE100 ||
        probe->profile == CAMERA_PROBE_PROFILE_WAKE500) {
        cJSON_AddBoolToObject(report, "direct_id_attempted", probe->direct_id_attempted);
    } else {
        cJSON_AddNullToObject(report, "direct_id_attempted");
    }
    cJSON_AddBoolToObject(report, "scan_started", probe->scan_started);
    cJSON_AddBoolToObject(report, "scan_complete", probe->scan_complete);
    json_add_err_name(report, "scan_rc", probe->scan_rc, probe->scan_started);
    for (size_t i = 0; i < probe->ack_count; ++i) {
        cJSON_AddItemToArray(acks, cJSON_CreateNumber(probe->ack_addresses[i]));
    }
    cJSON_AddItemToObject(report, "ack_addresses", acks);
    if (probe->scan_started) cJSON_AddBoolToObject(report, "camera_ack", camera_ack);
    else cJSON_AddNullToObject(report, "camera_ack");
    json_add_sampled_int(report, "pwdn_level", probe->pwdn_sampled, probe->pwdn_level);
    json_add_sampled_int(report, "reset_level", probe->reset_sampled, probe->reset_level);
    json_add_sampled_int(report, "sda_level", probe->sda_sampled, probe->sda_level);
    json_add_sampled_int(report, "scl_level", probe->scl_sampled, probe->scl_level);
    if (probe->direct_id_attempted) cJSON_AddBoolToObject(report, "id_read_attempted", probe->id_read_attempted);
    else cJSON_AddNullToObject(report, "id_read_attempted");
    if (probe->direct_id_attempted) cJSON_AddBoolToObject(report, "id_valid", probe->id_valid);
    else cJSON_AddNullToObject(report, "id_valid");
    if (probe->detected_attempted) cJSON_AddBoolToObject(report, "ov2640_detected", probe->detected);
    else cJSON_AddNullToObject(report, "ov2640_detected");
    if (camera_profile_is_soft(probe->profile)) cJSON_AddBoolToObject(report, "soft_id_attempted", probe->soft_id_attempted);
    else cJSON_AddNullToObject(report, "soft_id_attempted");
    if (camera_profile_is_soft(probe->profile) && probe->soft_id_attempted) {
        cJSON *groups = cJSON_CreateArray();
        if (groups == NULL) {
            cJSON_Delete(report);
            cJSON_Delete(root);
            return send_error(request, 500, "out_of_memory");
        }
        for (size_t i = 0; i < CAMERA_PROBE_ID_GROUPS; ++i) {
            add_id_group_json(groups, &probe->soft_id[i]);
        }
        cJSON_AddItemToObject(report, "soft_id_groups", groups);
    } else {
        cJSON_AddNullToObject(report, "soft_id_groups");
    }
    if (probe->detected_attempted) cJSON_AddBoolToObject(report, "soft_id_stable", probe->soft_id_stable);
    else cJSON_AddNullToObject(report, "soft_id_stable");
    cJSON_AddBoolToObject(report, "detected_attempted", probe->detected_attempted);
    json_add_sampled_byte(report, "pid_high", (probe->id_read_mask & 0x01) != 0,
                          probe->pid_high);
    json_add_sampled_byte(report, "pid_low", (probe->id_read_mask & 0x02) != 0,
                          probe->pid_low);
    json_add_sampled_byte(report, "mid_high", (probe->id_read_mask & 0x04) != 0,
                          probe->mid_high);
    json_add_sampled_byte(report, "mid_low", (probe->id_read_mask & 0x08) != 0,
                          probe->mid_low);
    cJSON_AddBoolToObject(report, "bank_saved", probe->bank_saved);
    json_add_sampled_byte(report, "saved_bank", probe->bank_saved, probe->saved_bank);
    cJSON_AddBoolToObject(report, "bank_restore_attempted", probe->bank_restore_attempted);
    if (probe->bank_restore_attempted) cJSON_AddBoolToObject(report, "bank_restore_ok", probe->bank_restore_ok);
    else cJSON_AddNullToObject(report, "bank_restore_ok");
    cJSON_AddBoolToObject(report, "cleanup_attempted", probe->cleanup_attempted);
    if (probe->cleanup_attempted) cJSON_AddBoolToObject(report, "cleanup_ok", probe->cleanup_ok);
    else cJSON_AddNullToObject(report, "cleanup_ok");
    json_add_err_name(report, "cleanup_rc", probe->cleanup_rc, probe->cleanup_attempted);

    if (camera_profile_is_soft(probe->profile)) cJSON_AddBoolToObject(report, "bank_save_attempted", probe->bank_save_attempted);
    else cJSON_AddNullToObject(report, "bank_save_attempted");
    if (camera_profile_is_soft(probe->profile) && probe->bank_save_attempted) {
        cJSON *save_ack = cJSON_CreateArray();
        cJSON *save_values = cJSON_CreateArray();
        if (save_ack == NULL || save_values == NULL) {
            cJSON_Delete(save_ack);
            cJSON_Delete(save_values);
            cJSON_Delete(report);
            cJSON_Delete(root);
            return send_error(request, 500, "out_of_memory");
        }
        for (size_t i = 0; i < 2; ++i) {
            cJSON *phases = cJSON_CreateArray();
            if (phases == NULL) continue;
            for (size_t phase = 0; phase < 3; ++phase) {
                if (probe->bank_save_read_attempt_mask & (1U << i)) {
                    cJSON_AddItemToArray(phases, cJSON_CreateBool(probe->bank_save_ack[i][phase]));
                } else {
                    cJSON_AddItemToArray(phases, cJSON_CreateNull());
                }
            }
            cJSON_AddItemToArray(save_ack, phases);
            if (probe->bank_save_value_read_mask & (1U << i)) {
                cJSON_AddItemToArray(save_values, cJSON_CreateNumber(probe->bank_save_values[i]));
            } else {
                cJSON_AddItemToArray(save_values, cJSON_CreateNull());
            }
        }
        cJSON_AddItemToObject(report, "bank_save_ack", save_ack);
        cJSON_AddItemToObject(report, "bank_save_values", save_values);
        json_add_err_name(report, "bank_save_rc", probe->bank_save_rc, true);
    } else {
        cJSON_AddNullToObject(report, "bank_save_ack");
        cJSON_AddNullToObject(report, "bank_save_values");
        cJSON_AddNullToObject(report, "bank_save_rc");
    }
    if (camera_profile_is_soft(probe->profile)) {
        cJSON_AddBoolToObject(report, "reset_recovery_attempted", probe->reset_recovery_attempted);
        if (probe->reset_recovery_attempted) cJSON_AddBoolToObject(report, "reset_recovery_ok", probe->reset_recovery_ok);
        else cJSON_AddNullToObject(report, "reset_recovery_ok");
    } else {
        cJSON_AddNullToObject(report, "reset_recovery_attempted");
        cJSON_AddNullToObject(report, "reset_recovery_ok");
    }
    if (probe->bank_restore_attempted) {
        cJSON *restore_ack = cJSON_CreateArray();
        if (restore_ack == NULL) {
            cJSON_Delete(report);
            cJSON_Delete(root);
            return send_error(request, 500, "out_of_memory");
        }
        for (size_t i = 0; i < 3; ++i) {
            cJSON_AddItemToArray(restore_ack, cJSON_CreateBool(probe->bank_restore_ack[i]));
        }
        cJSON_AddItemToObject(report, "bank_restore_ack", restore_ack);
        cJSON *restore_read_ack = cJSON_CreateArray();
        if (restore_read_ack == NULL) {
            cJSON_Delete(report);
            cJSON_Delete(root);
            return send_error(request, 500, "out_of_memory");
        }
        for (size_t i = 0; i < 3; ++i) {
            cJSON_AddItemToArray(restore_read_ack, cJSON_CreateBool(probe->bank_restore_read_ack[i]));
        }
        cJSON_AddItemToObject(report, "bank_restore_read_ack", restore_read_ack);
        json_add_err_name(report, "bank_restore_rc", probe->bank_restore_rc, true);
    } else {
        cJSON_AddNullToObject(report, "bank_restore_ack");
        cJSON_AddNullToObject(report, "bank_restore_read_ack");
        cJSON_AddNullToObject(report, "bank_restore_rc");
    }

    if (probe->profile == CAMERA_PROBE_PROFILE_SIGNALS) {
        cJSON *signals = cJSON_CreateObject();
        if (signals == NULL) {
            cJSON_Delete(report);
            cJSON_Delete(root);
            return send_error(request, 500, "out_of_memory");
        }
        cJSON_AddBoolToObject(signals, "sampled", probe->signals.sampled);
        cJSON_AddNumberToObject(signals, "window_ms", probe->signals.window_ms);
        if (probe->signals.sampled) {
            cJSON_AddNumberToObject(signals, "pclk_edges", probe->signals.pclk_edges);
            cJSON_AddNumberToObject(signals, "vsync_edges", probe->signals.vsync_edges);
        } else {
            cJSON_AddNullToObject(signals, "pclk_edges");
            cJSON_AddNullToObject(signals, "vsync_edges");
        }
        json_add_err_name(signals, "rc", probe->signals.rc, true);
        json_add_err_name(signals, "cleanup_rc", probe->signals.cleanup_rc, true);
        cJSON_AddItemToObject(report, "signals", signals);
    } else {
        cJSON_AddNullToObject(report, "signals");
    }

    cJSON_AddItemToObject(root, "report", report);
    char *body = cJSON_PrintUnformatted(root);
    cJSON_Delete(root);
    if (body == NULL) return send_error(request, 500, "out_of_memory");
    const esp_err_t err = send_json(request, 200, body);
    cJSON_free(body);
    return err;
}

static esp_err_t send_camera_capture_error(httpd_req_t *request, int status,
                                           const char *stage, esp_err_t rc,
                                           esp_err_t capture_rc,
                                           bool cancelled,
                                           esp_err_t cleanup_rc,
                                           bool cleanup_attempted,
                                           const diagnostic_camera_capture_result_t *capture)
{
    cJSON *root = cJSON_CreateObject();
    if (root == NULL) return send_error(request, status, "out_of_memory");
    cJSON_AddBoolToObject(root, "ok", false);
    cJSON_AddStringToObject(root, "stage", stage != NULL ? stage : "unknown");
    cJSON_AddStringToObject(root, "rc", esp_err_to_name(rc));
    cJSON_AddStringToObject(root, "capture_rc", esp_err_to_name(capture_rc));
    cJSON_AddBoolToObject(root, "cancelled", cancelled);
    json_add_err_name(root, "cleanup_rc", cleanup_rc, cleanup_attempted);
    if (capture != NULL && capture->sensor_id_valid) {
        cJSON_AddNumberToObject(root, "width", capture->width);
        cJSON_AddNumberToObject(root, "height", capture->height);
        cJSON_AddNumberToObject(root, "pid", capture->pid);
        cJSON_AddNumberToObject(root, "ver", capture->ver);
        cJSON_AddNumberToObject(root, "midh", capture->midh);
        cJSON_AddNumberToObject(root, "midl", capture->midl);
    }
    char *body = cJSON_PrintUnformatted(root);
    cJSON_Delete(root);
    if (body == NULL) return send_error(request, status, "out_of_memory");
    const esp_err_t err = send_json(request, status, body);
    cJSON_free(body);
    return err;
}

static esp_err_t camera_capture_handler(httpd_req_t *request)
{
    if (!authorized(request)) return send_error_close(request, 401, "unauthorized");
    if (request->content_len != 0 ||
        httpd_req_get_hdr_value_len(request, "Transfer-Encoding") > 0) {
        return send_error_close(request, 400, "body_must_be_empty");
    }
    bool is_auto_mode = false;
    const size_t query_len = httpd_req_get_url_query_len(request);
    if (query_len > 0) {
        char query_kind[192];
        if (query_len >= sizeof(query_kind) ||
            httpd_req_get_url_query_str(request, query_kind, sizeof(query_kind)) != ESP_OK) {
            return send_error_close(request, 400, "invalid_capture_query");
        }
        is_auto_mode = strncmp(query_kind, "mode=", 5) == 0;
    }
    if (is_auto_mode) {
        return send_error_close(request, 400, "query_not_allowed");
    }

    diagnostic_camera_capture_result_t capture = {0};
    const esp_err_t service_err = diagnostic_service_camera_capture(&capture);
    if (service_err != ESP_OK) {
        const int status = service_err == ESP_ERR_INVALID_STATE ? 409 : 503;
        const char *stage = service_err == ESP_ERR_TIMEOUT ? "timeout" : "queue";
        return send_camera_capture_error(request, status, stage, service_err,
                                         service_err, false,
                                         ESP_ERR_INVALID_STATE, false, NULL);
    }
    if (capture.cancelled || capture.capture_rc != ESP_OK || capture.cleanup_rc != ESP_OK ||
        capture.jpeg == NULL || capture.length == 0) {
        const esp_err_t rc = capture.cancelled ? ESP_ERR_INVALID_STATE :
                             capture.capture_rc != ESP_OK ? capture.capture_rc :
                             capture.cleanup_rc != ESP_OK ? capture.cleanup_rc :
                             ESP_ERR_INVALID_RESPONSE;
        const char *stage = capture.cancelled ? "cancelled" : capture.stage;
        const esp_err_t err = send_camera_capture_error(
            request, 500, stage, rc, capture.capture_rc, capture.cancelled,
            capture.cleanup_rc, true, &capture);
        if (capture.jpeg != NULL) heap_caps_free(capture.jpeg);
        return err;
    }

    char width[8];
    char height[8];
    char length[16];
    char checksum[9];
    char pid[8];
    char ver[8];
    char midh[8];
    char midl[8];
    snprintf(width, sizeof(width), "%u", (unsigned)capture.width);
    snprintf(height, sizeof(height), "%u", (unsigned)capture.height);
    snprintf(length, sizeof(length), "%u", (unsigned)capture.length);
    snprintf(checksum, sizeof(checksum), "%08lx", (unsigned long)capture.fnv1a);
    snprintf(pid, sizeof(pid), "0x%04x", (unsigned)capture.pid);
    snprintf(ver, sizeof(ver), "0x%02x", (unsigned)capture.ver);
    snprintf(midh, sizeof(midh), "0x%02x", (unsigned)capture.midh);
    snprintf(midl, sizeof(midl), "0x%02x", (unsigned)capture.midl);
    esp_err_t err = httpd_resp_set_type(request, "image/jpeg");
    if (err == ESP_OK) err = httpd_resp_set_hdr(request, "X-Image-Width", width);
    if (err == ESP_OK) err = httpd_resp_set_hdr(request, "X-Image-Height", height);
    if (err == ESP_OK) err = httpd_resp_set_hdr(request, "X-JPEG-Length", length);
    if (err == ESP_OK) err = httpd_resp_set_hdr(request, "X-JPEG-FNV1A", checksum);
    if (err == ESP_OK) err = httpd_resp_set_hdr(request, "X-Camera-PID", pid);
    if (err == ESP_OK) err = httpd_resp_set_hdr(request, "X-Camera-VER", ver);
    if (err == ESP_OK) err = httpd_resp_set_hdr(request, "X-Camera-MIDH", midh);
    if (err == ESP_OK) err = httpd_resp_set_hdr(request, "X-Camera-MIDL", midl);
    if (err == ESP_OK) err = httpd_resp_send(request, (const char *)capture.jpeg,
                                              (ssize_t)capture.length);
    heap_caps_free(capture.jpeg);
    return err;
}

static bool camera_preview_request_shape_valid(httpd_req_t *request)
{
    return request->content_len == 0 &&
           httpd_req_get_hdr_value_len(request, "Transfer-Encoding") == 0 &&
           httpd_req_get_url_query_len(request) == 0;
}

static esp_err_t send_camera_preview_state_error(httpd_req_t *request, uint32_t generation,
                                                 int status, const char *error)
{
    camera_preview_status_t state;
    camera_preview_get_status(&state);
    cJSON *root = cJSON_CreateObject();
    if (root == NULL) return send_error(request, 500, "out_of_memory");
    cJSON_AddBoolToObject(root, "ok", false);
    cJSON_AddStringToObject(root, "state", camera_preview_state_name(state.state));
    cJSON_AddStringToObject(root, "error", error);
    char *body = cJSON_PrintUnformatted(root);
    cJSON_Delete(root);
    if (body == NULL) return send_error(request, 500, "out_of_memory");
    if (!authorized_generation_current(request, generation)) {
        cJSON_free(body);
        return send_error_close(request, 401, "session_changed");
    }
    const esp_err_t err = send_json(request, status, body);
    cJSON_free(body);
    return err;
}

static esp_err_t camera_preview_start_handler(httpd_req_t *request)
{
    uint32_t generation = 0;
    if (!authorized_session(request, &generation)) return send_error_close(request, 401, "unauthorized");
    if (!camera_preview_request_shape_valid(request)) {
        return send_error_close(request, 400, "invalid_camera_start_request");
    }
    if (!wake_service_conversation_lease_active()) {
        return send_camera_preview_state_error(request, generation, 409, "wake_required");
    }
    const esp_err_t err = camera_preview_start(generation);
    if (err != ESP_OK) {
        return send_camera_preview_state_error(request, generation,
                    err == ESP_ERR_INVALID_STATE ? 409 : 503,
                                                    err == ESP_ERR_INVALID_STATE ? "camera_start_rejected" : esp_err_to_name(err));
    }
    if (!authorized_generation_current(request, generation)) {
        (void)camera_preview_stop();
        return send_error_close(request, 401, "session_changed");
    }
    camera_preview_status_t state;
    camera_preview_get_status(&state);
    cJSON *root = cJSON_CreateObject();
    if (root == NULL) return send_error(request, 500, "out_of_memory");
    cJSON_AddBoolToObject(root, "ok", true);
    cJSON_AddStringToObject(root, "state", camera_preview_state_name(state.state));
    cJSON_AddBoolToObject(root, "requested", state.requested);
    char *body = cJSON_PrintUnformatted(root);
    cJSON_Delete(root);
    if (body == NULL) return send_error(request, 500, "out_of_memory");
    const esp_err_t send_err = send_json(request, 200, body);
    cJSON_free(body);
    return send_err;
}

static esp_err_t camera_preview_stop_handler(httpd_req_t *request)
{
    uint32_t generation = 0;
    if (!authorized_session(request, &generation)) return send_error_close(request, 401, "unauthorized");
    if (!camera_preview_request_shape_valid(request)) {
        return send_error_close(request, 400, "invalid_camera_stop_request");
    }
    const esp_err_t err = camera_preview_park_and_wait(6000);
    if (err != ESP_OK) {
        return send_camera_preview_state_error(request, generation, 503, esp_err_to_name(err));
    }
    if (!authorized_generation_current(request, generation)) {
        return send_error_close(request, 401, "session_changed");
    }
    camera_preview_status_t state;
    camera_preview_get_status(&state);
    cJSON *root = cJSON_CreateObject();
    if (root == NULL) return send_error(request, 500, "out_of_memory");
    cJSON_AddBoolToObject(root, "ok", true);
    cJSON_AddStringToObject(root, "state", camera_preview_state_name(state.state));
    char *body = cJSON_PrintUnformatted(root);
    cJSON_Delete(root);
    if (body == NULL) return send_error(request, 500, "out_of_memory");
    const esp_err_t send_err = send_json(request, 200, body);
    cJSON_free(body);
    return send_err;
}

static esp_err_t camera_preview_status_handler(httpd_req_t *request)
{
    uint32_t generation = 0;
    if (!authorized_session(request, &generation)) return send_error_close(request, 401, "unauthorized");
    if (!camera_preview_request_shape_valid(request)) {
        return send_error_close(request, 400, "invalid_camera_status_request");
    }
    camera_preview_status_t state;
    camera_preview_get_status(&state);
    cJSON *root = cJSON_CreateObject();
    if (root == NULL) return send_error(request, 500, "out_of_memory");
    cJSON_AddBoolToObject(root, "ok", true);
    cJSON_AddStringToObject(root, "state", camera_preview_state_name(state.state));
    cJSON_AddBoolToObject(root, "requested", state.requested);
    cJSON_AddBoolToObject(root, "frame_ready", state.frame_ready);
    cJSON_AddBoolToObject(root, "driver_initialized", state.driver_initialized);
    cJSON_AddBoolToObject(root, "warm_standby", state.warm_standby);
    cJSON_AddBoolToObject(root, "held_frame", state.held_frame);
    cJSON_AddBoolToObject(root, "capture_active", state.capture_active);
    cJSON_AddNumberToObject(root, "sequence", state.sequence);
    cJSON_AddNumberToObject(root, "width", state.width);
    cJSON_AddNumberToObject(root, "height", state.height);
    cJSON_AddNumberToObject(root, "frame_bytes", state.frame_bytes);
    cJSON_AddNumberToObject(root, "frame_age_ms", state.frame_age_ms);
    cJSON_AddNumberToObject(root, "dropped_frames", state.dropped_frames);
    cJSON_AddStringToObject(root, "last_error", esp_err_to_name(state.last_error));
    cJSON_AddStringToObject(root, "camera_init_stage",
                            camera_test_preview_stage_name(state.camera_init_stage));
    cJSON_AddNumberToObject(root, "internal_free_before_init",
                            state.internal_free_before_init);
    cJSON_AddNumberToObject(root, "internal_largest_before_init",
                            state.internal_largest_before_init);
    cJSON_AddNumberToObject(root, "dma_free_before_init", state.dma_free_before_init);
    cJSON_AddNumberToObject(root, "dma_largest_before_init",
                            state.dma_largest_before_init);
    rtc_camera_service_status_t rtc_status = {0};
    rtc_camera_service_get_status(&rtc_status);
    cJSON *rtc = cJSON_CreateObject();
    if (rtc != NULL) {
        cJSON_AddBoolToObject(rtc, "available", rtc_status.available);
        cJSON_AddStringToObject(rtc, "stage",
                                rtc_camera_service_stage_name(rtc_status.stage));
        cJSON_AddNumberToObject(rtc, "last_rc", rtc_status.last_rc);
        cJSON_AddNumberToObject(rtc, "last_state", rtc_status.last_state);
        cJSON_AddBoolToObject(rtc, "peer_running", rtc_status.peer_running);
        cJSON_AddBoolToObject(rtc, "peer_connected", rtc_status.peer_connected);
        cJSON_AddBoolToObject(rtc, "channel_open", rtc_status.channel_open);
        cJSON_AddBoolToObject(rtc, "conversation_lease_active",
                              rtc_status.conversation_lease_active);
        cJSON_AddNumberToObject(rtc, "frames_sent", rtc_status.frames_sent);
        cJSON_AddNumberToObject(rtc, "packets_sent", rtc_status.packets_sent);
        cJSON_AddNumberToObject(rtc, "send_failures", rtc_status.send_failures);
        cJSON_AddNumberToObject(rtc, "internal_free", rtc_status.internal_free);
        cJSON_AddNumberToObject(rtc, "internal_largest", rtc_status.internal_largest);
        cJSON_AddNumberToObject(rtc, "dma_free", rtc_status.dma_free);
        cJSON_AddNumberToObject(rtc, "dma_largest", rtc_status.dma_largest);
        cJSON_AddNumberToObject(rtc, "internal_free_before_worker",
                                rtc_status.internal_free_before_worker);
        cJSON_AddNumberToObject(rtc, "internal_largest_before_worker",
                                rtc_status.internal_largest_before_worker);
        if (!cJSON_AddItemToObject(root, "rtc", rtc)) cJSON_Delete(rtc);
    }
    char *body = cJSON_PrintUnformatted(root);
    cJSON_Delete(root);
    if (body == NULL) return send_error(request, 500, "out_of_memory");
    if (!authorized_generation_current(request, generation)) {
        cJSON_free(body);
        return send_error_close(request, 401, "session_changed");
    }
    const esp_err_t err = send_json(request, 200, body);
    cJSON_free(body);
    return err;
}

static esp_err_t camera_preview_frame_handler(httpd_req_t *request)
{
    uint32_t generation = 0;
    if (!authorized_session(request, &generation)) return send_error_close(request, 401, "unauthorized");
    if (!camera_preview_request_shape_valid(request)) {
        return send_error_close(request, 400, "invalid_camera_frame_request");
    }
    uint8_t *jpeg = NULL;
    size_t length = 0;
    uint16_t width = 0, height = 0;
    uint32_t sequence = 0, age_ms = 0, checksum = 0;
    const esp_err_t copy_err = camera_preview_copy_frame(&jpeg, &length, &width, &height,
                                                          &sequence, &age_ms, &checksum);
    if (copy_err != ESP_OK) {
        camera_preview_status_t state;
        camera_preview_get_status(&state);
        const bool waiting = copy_err == ESP_ERR_NOT_FOUND ||
                             state.state == CAMERA_PREVIEW_STARTING ||
                             (state.state == CAMERA_PREVIEW_RUNNING && !state.frame_ready);
        return send_camera_preview_state_error(request, generation, waiting ? 503 : 409,
                                                waiting ? "frame_not_ready" :
                                                state.state == CAMERA_PREVIEW_ERROR
                                                    ? esp_err_to_name(state.last_error)
                                                    : "camera_not_running");
    }
    if (!authorized_generation_current(request, generation)) {
        heap_caps_free(jpeg);
        return send_error_close(request, 401, "session_changed");
    }
    char width_text[8];
    char height_text[8];
    char length_text[16];
    char sequence_text[16];
    char age_text[16];
    char checksum_text[9];
    esp_err_t err = httpd_resp_set_type(request, "image/jpeg");
    snprintf(width_text, sizeof(width_text), "%u", (unsigned)width);
    if (err == ESP_OK) err = httpd_resp_set_hdr(request, "X-Image-Width", width_text);
    snprintf(height_text, sizeof(height_text), "%u", (unsigned)height);
    if (err == ESP_OK) err = httpd_resp_set_hdr(request, "X-Image-Height", height_text);
    snprintf(length_text, sizeof(length_text), "%u", (unsigned)length);
    if (err == ESP_OK) err = httpd_resp_set_hdr(request, "X-JPEG-Length", length_text);
    snprintf(sequence_text, sizeof(sequence_text), "%lu", (unsigned long)sequence);
    if (err == ESP_OK) err = httpd_resp_set_hdr(request, "X-JPEG-Sequence", sequence_text);
    snprintf(age_text, sizeof(age_text), "%lu", (unsigned long)age_ms);
    if (err == ESP_OK) err = httpd_resp_set_hdr(request, "X-Frame-Age-Ms", age_text);
    snprintf(checksum_text, sizeof(checksum_text), "%08lx", (unsigned long)checksum);
    if (err == ESP_OK) err = httpd_resp_set_hdr(request, "X-JPEG-FNV1A", checksum_text);
    if (err == ESP_OK && !authorized_generation_current(request, generation)) {
        heap_caps_free(jpeg);
        return send_error_close(request, 401, "session_changed");
    }
    if (err == ESP_OK) {
        const int sockfd = httpd_req_to_sockfd(request);
        struct timeval original_timeout = {0};
        socklen_t original_timeout_len = sizeof(original_timeout);
        struct timeval frame_timeout = {.tv_sec = 0, .tv_usec = 250000};
        if (sockfd < 0 ||
            getsockopt(sockfd, SOL_SOCKET, SO_SNDTIMEO,
                       &original_timeout, &original_timeout_len) != 0 ||
            setsockopt(sockfd, SOL_SOCKET, SO_SNDTIMEO,
                       &frame_timeout, sizeof(frame_timeout)) != 0) {
            if (sockfd >= 0) (void)httpd_sess_trigger_close(s_httpd, sockfd);
            err = ESP_FAIL;
        } else {
            err = httpd_resp_send(request, (const char *)jpeg, (ssize_t)length);
            if (setsockopt(sockfd, SOL_SOCKET, SO_SNDTIMEO,
                           &original_timeout, sizeof(original_timeout)) != 0) {
                ESP_LOGW(TAG, "camera frame send timeout restore failed; closing session");
                (void)httpd_sess_trigger_close(s_httpd, sockfd);
                err = ESP_FAIL;
            } else if (err != ESP_OK) {
                (void)httpd_sess_trigger_close(s_httpd, sockfd);
            }
        }
    }
    heap_caps_free(jpeg);
    return err;
}

static esp_err_t voice_status_handler(httpd_req_t *request)
{
    if (!authorized(request)) return send_error_close(request, 401, "unauthorized");
    if (httpd_req_get_url_query_len(request) > 0) {
        return send_error_close(request, 400, "query_not_allowed");
    }
    bool busy = false;
    bool audio_ready = false;
    char phase[24];
    voice_service_get_status(&busy, &audio_ready, phase, sizeof(phase));
    voice_stream_status_t stream;
    voice_service_get_stream_status(&stream);
    cJSON *root = cJSON_CreateObject();
    if (root == NULL) return send_error(request, 500, "out_of_memory");
    cJSON_AddBoolToObject(root, "ok", true);
    cJSON_AddStringToObject(root, "phase", phase);
    cJSON_AddBoolToObject(root, "busy", busy);
    cJSON_AddBoolToObject(root, "audio_ready", audio_ready);
    cJSON_AddNumberToObject(root, "volume", audio_test_get_output_volume());
    cJSON_AddBoolToObject(root, "stream_active", stream.active);
    if (stream.stream_id[0] != '\0') {
        cJSON_AddStringToObject(root, "stream_id", stream.stream_id);
    } else {
        cJSON_AddNullToObject(root, "stream_id");
    }
    cJSON_AddNumberToObject(root, "received_bytes", stream.received_bytes);
    cJSON_AddNumberToObject(root, "played_bytes", stream.played_bytes);
    cJSON_AddNumberToObject(root, "received_chunks", stream.received_chunks);
    cJSON_AddNumberToObject(root, "queue_depth", stream.queue_depth);
    cJSON_AddNumberToObject(root, "pending_bytes", stream.pending_bytes);
    cJSON_AddNumberToObject(root, "buffered_bytes", stream.buffered_bytes);
    cJSON_AddNumberToObject(root, "underrun_count", stream.underrun_count);
    cJSON_AddNumberToObject(root, "max_slot_count", stream.max_slot_count);
    if (stream.first_play_valid) cJSON_AddNumberToObject(root, "first_play_ms", stream.first_play_ms);
    else cJSON_AddNullToObject(root, "first_play_ms");
    cJSON_AddBoolToObject(root, "producer_done", stream.producer_done);
    if (stream.stream_error[0] != '\0') {
        cJSON_AddStringToObject(root, "stream_error", stream.stream_error);
    } else {
        cJSON_AddNullToObject(root, "stream_error");
    }
    /* R19-R2 bounded chunk-receive diagnostics. Stage 3 (ACK send failure) has
     * no HTTP response left, so this status poll is its only output path. */
    cJSON_AddBoolToObject(root, "rx_valid", stream.rx_valid == 1);
    if (stream.rx_valid == 1) {
        cJSON_AddNumberToObject(root, "rx_seq", stream.rx_seq);
        cJSON_AddNumberToObject(root, "rx_expected_bytes", stream.rx_expected_bytes);
        cJSON_AddNumberToObject(root, "rx_received_bytes", stream.rx_received_bytes);
        cJSON_AddNumberToObject(root, "rx_timeouts", stream.rx_timeouts);
        cJSON_AddNumberToObject(root, "rx_stage", stream.rx_stage);
        cJSON_AddNumberToObject(root, "rx_err", stream.rx_err);
    }
    char *body = cJSON_PrintUnformatted(root);
    cJSON_Delete(root);
    if (body == NULL) return send_error(request, 500, "out_of_memory");
    const esp_err_t err = send_json(request, 200, body);
    cJSON_free(body);
    return err;
}

static esp_err_t voice_volume_handler(httpd_req_t *request)
{
    if (!authorized(request)) return send_error_close(request, 401, "unauthorized");
    if (httpd_req_get_url_query_len(request) != 0 ||
        httpd_req_get_hdr_value_len(request, "Transfer-Encoding") != 0 ||
        request->content_len < 2 || request->content_len > 64) {
        return send_error_close(request, 400, "invalid_volume_request");
    }
    char content_type[64];
    if (httpd_req_get_hdr_value_str(request, "Content-Type", content_type,
                                    sizeof(content_type)) != ESP_OK ||
        strcmp(content_type, "application/json") != 0) {
        return send_error_close(request, 400, "invalid_content_type");
    }
    char body[65];
    size_t received_total = 0;
    while (received_total < (size_t)request->content_len) {
        const int received = httpd_req_recv(request, body + received_total,
            (size_t)request->content_len - received_total);
        if (received <= 0) return send_error_close(request, 400, "invalid_volume_body");
        received_total += (size_t)received;
    }
    body[received_total] = '\0';
    if (memchr(body, '\0', received_total) != NULL) {
        return send_error_close(request, 400, "invalid_volume_body");
    }
    cJSON *root = json_text_within_depth(body, received_total, 1) ?
        cJSON_ParseWithLengthOpts(body, received_total + 1, NULL, true) : NULL;
    if (root == NULL || !cJSON_IsObject(root) || cJSON_GetArraySize(root) != 1) {
        cJSON_Delete(root);
        return send_error_close(request, 400, "invalid_volume_body");
    }
    const cJSON *volume_item = cJSON_GetObjectItemCaseSensitive(root, "volume");
    if (!cJSON_IsNumber(volume_item) || volume_item->valuedouble < 0.0 ||
        volume_item->valuedouble > 100.0 ||
        (double)volume_item->valueint != volume_item->valuedouble) {
        cJSON_Delete(root);
        return send_error_close(request, 400, "volume_out_of_range");
    }
    const int volume = volume_item->valueint;
    cJSON_Delete(root);
    const esp_err_t err = audio_test_set_output_volume(volume);
    if (err != ESP_OK) return send_error_close(request, 400, "volume_out_of_range");
    char response[48];
    snprintf(response, sizeof(response), "{\"ok\":true,\"volume\":%d}", volume);
    return send_json(request, 200, response);
}

static bool parse_voice_capture_duration(httpd_req_t *request, uint32_t *duration_ms)
{
    *duration_ms = 3000;
    const size_t query_len = httpd_req_get_url_query_len(request);
    if (query_len == 0) return true;
    char query[32];
    if (query_len >= sizeof(query) ||
        httpd_req_get_url_query_str(request, query, sizeof(query)) != ESP_OK ||
        strncmp(query, "duration_ms=", 12) != 0) return false;
    const char *digits = query + 12;
    if (*digits == '\0') return false;
    uint32_t value = 0;
    for (const char *p = digits; *p != '\0'; ++p) {
        if (*p < '0' || *p > '9') return false;
        const uint32_t digit = (uint32_t)(*p - '0');
        if (value > (8000U - digit) / 10U) return false;
        value = value * 10U + digit;
    }
    if (value < 1000U) return false;
    *duration_ms = value;
    return true;
}

static bool parse_decimal_u32(const char *text, uint32_t *value)
{
    if (text == NULL || *text == '\0' || value == NULL) return false;
    uint32_t parsed = 0;
    for (const char *p = text; *p != '\0'; ++p) {
        if (*p < '0' || *p > '9') return false;
        const uint32_t digit = (uint32_t)(*p - '0');
        if (parsed > (UINT32_MAX - digit) / 10U) return false;
        parsed = parsed * 10U + digit;
    }
    *value = parsed;
    return true;
}

static bool parse_capture_id(const char *text, char output[33])
{
    if (text == NULL || strlen(text) != 32) return false;
    for (size_t i = 0; i < 32; ++i) {
        const char ch = text[i];
        if (!((ch >= '0' && ch <= '9') || (ch >= 'a' && ch <= 'f') ||
              (ch >= 'A' && ch <= 'F'))) return false;
        output[i] = (ch >= 'A' && ch <= 'F') ? (char)(ch - 'A' + 'a') : ch;
    }
    output[32] = '\0';
    return true;
}

static bool parse_voice_auto_query(httpd_req_t *request, char capture_id[33],
                                   uint32_t *max_duration_ms,
                                   uint32_t *speech_wait_ms)
{
    const size_t query_len = httpd_req_get_url_query_len(request);
    if (query_len == 0 || query_len >= 192) return false;
    char query[192];
    if (httpd_req_get_url_query_str(request, query, sizeof(query)) != ESP_OK) return false;
    bool have_mode = false, have_id = false, have_max = false, have_wait = false;
    char *part = query;
    while (part != NULL) {
        char *next = strchr(part, '&');
        if (next != NULL) *next++ = '\0';
        char *equals = strchr(part, '=');
        if (equals == NULL) return false;
        *equals++ = '\0';
        if (strcmp(part, "mode") == 0 && !have_mode) {
            have_mode = strcmp(equals, "auto") == 0;
            if (!have_mode) return false;
        } else if (strcmp(part, "capture_id") == 0 && !have_id) {
            have_id = parse_capture_id(equals, capture_id);
            if (!have_id) return false;
        } else if (strcmp(part, "max_duration_ms") == 0 && !have_max) {
            have_max = parse_decimal_u32(equals, max_duration_ms);
            if (!have_max) return false;
        } else if (strcmp(part, "speech_wait_ms") == 0 && !have_wait) {
            have_wait = parse_decimal_u32(equals, speech_wait_ms);
            if (!have_wait) return false;
        } else {
            return false;
        }
        part = next;
    }
    return have_mode && have_id && have_max && have_wait &&
           *max_duration_ms >= 1000U && *max_duration_ms <= 20000U &&
           *speech_wait_ms <= 5000U;
}

static bool parse_capture_status_query(httpd_req_t *request, char capture_id[33])
{
    const size_t query_len = httpd_req_get_url_query_len(request);
    if (query_len == 0 || query_len >= 48) return false;
    char query[48];
    if (httpd_req_get_url_query_str(request, query, sizeof(query)) != ESP_OK ||
        strncmp(query, "capture_id=", 11) != 0 || strchr(query, '&') != NULL) return false;
    return parse_capture_id(query + 11, capture_id);
}

static bool parse_voice_stream_query(httpd_req_t *request, bool need_seq,
                                     char stream_id[33], uint32_t *seq)
{
    const size_t query_len = httpd_req_get_url_query_len(request);
    if (query_len == 0 || query_len >= 128) return false;
    char query[128];
    if (httpd_req_get_url_query_str(request, query, sizeof(query)) != ESP_OK) return false;
    bool have_id = false;
    bool have_seq = false;
    char *part = query;
    while (part != NULL) {
        if (*part == '\0') return false;
        char *next = strchr(part, '&');
        if (next != NULL) {
            *next++ = '\0';
            if (*next == '\0') return false;
        }
        char *equals = strchr(part, '=');
        if (equals == NULL) return false;
        *equals++ = '\0';
        if (strcmp(part, "stream_id") == 0) {
            if (have_id || strlen(equals) != 32) return false;
            for (size_t i = 0; i < 32; ++i) {
                const char c = equals[i];
                if (!((c >= '0' && c <= '9') || (c >= 'a' && c <= 'f') ||
                      (c >= 'A' && c <= 'F'))) return false;
            }
            for (size_t i = 0; i < 32; ++i) {
                const char c = equals[i];
                stream_id[i] = (c >= 'A' && c <= 'F') ? (char)(c - 'A' + 'a') : c;
            }
            stream_id[32] = '\0';
            have_id = true;
        } else if (strcmp(part, "seq") == 0 && need_seq) {
            if (have_seq || *equals == '\0') return false;
            uint32_t value = 0;
            for (const char *p = equals; *p != '\0'; ++p) {
                if (*p < '0' || *p > '9') return false;
                const uint32_t digit = (uint32_t)(*p - '0');
                if (value > (UINT32_MAX - digit) / 10U) return false;
                value = value * 10U + digit;
            }
            *seq = value;
            have_seq = true;
        } else {
            return false;
        }
        part = next;
    }
    return have_id && have_seq == need_seq;
}

static bool request_is_empty_body(httpd_req_t *request)
{
    return request->content_len == 0 &&
           httpd_req_get_hdr_value_len(request, "Transfer-Encoding") == 0;
}

static esp_err_t voice_stream_start_handler(httpd_req_t *request)
{
    uint32_t generation = 0;
    if (!authorized_session(request, &generation)) {
        return send_error_close(request, 401, "unauthorized");
    }
    if (httpd_req_get_url_query_len(request) != 0 || !request_is_empty_body(request)) {
        return send_error_close(request, 400, "empty_request_required");
    }
    char stream_id[33];
    const esp_err_t err = voice_service_stream_start(generation, stream_id);
    if (err != ESP_OK) {
        return send_error_close(request, err == ESP_ERR_INVALID_STATE ? 409 : 503,
                                err == ESP_ERR_INVALID_STATE ? "busy" : "stream_unavailable");
    }
    char json[192];
    snprintf(json, sizeof(json),
             "{\"ok\":true,\"stream_id\":\"%s\",\"max_chunk_bytes\":%u,\"next_seq\":0,\"persistent_http\":true,\"chunk_encoding\":\"mulaw\",\"max_pcm_chunk_bytes\":%u}",
             stream_id, VOICE_STREAM_MAX_CHUNK_BYTES, VOICE_STREAM_MAX_PCM_CHUNK_BYTES);
    return send_json(request, 200, json);
}

static esp_err_t voice_stream_chunk_handler(httpd_req_t *request)
{
    uint32_t generation = 0;
    if (!authorized_session(request, &generation)) {
        return send_error_close(request, 401, "unauthorized");
    }
    char stream_id[33];
    uint32_t seq = 0;
    if (!parse_voice_stream_query(request, true, stream_id, &seq)) {
        return send_error_close(request, 400, "invalid_stream_query");
    }
    if (httpd_req_get_hdr_value_len(request, "Transfer-Encoding") > 0) {
        return send_error_close(request, 400, "transfer_encoding_not_allowed");
    }
    bool mulaw = false;
    const size_t format_length = httpd_req_get_hdr_value_len(request, "X-Audio-Format");
    if (format_length > 0) {
        char format[16];
        if (format_length >= sizeof(format) ||
            httpd_req_get_hdr_value_str(request, "X-Audio-Format", format, sizeof(format)) != ESP_OK ||
            (strcmp(format, "mulaw") != 0 && strcmp(format, "pcm_s16le") != 0)) {
            return send_error_close(request, 400, "invalid_audio_format");
        }
        mulaw = strcmp(format, "mulaw") == 0;
    }
    size_t decoded_bytes = 0;
    if (!voice_stream_chunk_length(request->content_len, mulaw, &decoded_bytes)) {
        return send_error_close(request, 413, "invalid_pcm_length");
    }
    char content_type[64];
    if (httpd_req_get_hdr_value_str(request, "Content-Type", content_type,
                                    sizeof(content_type)) != ESP_OK ||
        strcmp(content_type, "application/octet-stream") != 0) {
        return send_error_close(request, 400, "invalid_content_type");
    }
    const esp_err_t err = voice_service_stream_chunk_async(
        request, generation, stream_id, seq, request->content_len, mulaw);
    if (err == ESP_OK) return ESP_OK;
    const int status = err == ESP_ERR_INVALID_ARG ? 400 :
                       err == ESP_ERR_INVALID_STATE ? 409 : 503;
    return send_error_close(request, status,
                            status == 409 ? "stream_state_or_sequence" : "stream_unavailable");
}

static esp_err_t voice_stream_end_handler(httpd_req_t *request)
{
    uint32_t generation = 0;
    if (!authorized_session(request, &generation)) {
        return send_error_close(request, 401, "unauthorized");
    }
    char stream_id[33];
    if (!parse_voice_stream_query(request, false, stream_id, NULL) ||
        !request_is_empty_body(request)) {
        return send_error_close(request, 400, "invalid_end_request");
    }
    const esp_err_t err = voice_service_stream_end(generation, stream_id);
    if (err != ESP_OK) {
        return send_error_close(request, err == ESP_ERR_INVALID_STATE ? 409 : 503,
                                err == ESP_ERR_INVALID_STATE ? "stream_state" : "stream_busy");
    }
    return send_json(request, 200, "{\"ok\":true,\"phase\":\"draining\"}");
}

static esp_err_t voice_capture_stream_handler(httpd_req_t *request)
{
    uint32_t generation = 0;
    if (!authorized_session(request, &generation)) return send_error_close(request, 401, "unauthorized");
    if (httpd_req_get_url_query_len(request) > 0) {
        char capture_id[33];
        uint32_t max_duration_ms = 0, speech_wait_ms = 0;
        if (!parse_voice_auto_query(request, capture_id, &max_duration_ms,
                                    &speech_wait_ms) || !request_is_empty_body(request)) {
            return send_error_close(request, 400, "invalid_auto_capture_request");
        }
        const esp_err_t auto_err = voice_service_capture_auto_async(
            request, generation, capture_id, max_duration_ms, speech_wait_ms);
        if (auto_err == ESP_OK) return ESP_OK;
        const int status = auto_err == ESP_ERR_INVALID_STATE ? 409 :
                           auto_err == ESP_ERR_INVALID_ARG ? 400 : 503;
        return send_error_close(request, status,
            status == 409 ? "busy" : status == 400 ? "invalid_auto_capture_request" : "audio_unavailable");
    }
    uint32_t duration_ms = 3000;
    if (!parse_voice_capture_duration(request, &duration_ms) ||
        !request_is_empty_body(request)) {
        return send_error_close(request, 400, "invalid_capture_request");
    }
    const esp_err_t err = voice_service_capture_stream_async(request, duration_ms);
    if (err == ESP_OK) return ESP_OK;
    const int status = err == ESP_ERR_INVALID_STATE ? 409 : 503;
    return send_error_close(request, status,
                            err == ESP_ERR_INVALID_STATE ? "busy" : "audio_unavailable");
}

static esp_err_t voice_capture_end_handler(httpd_req_t *request)
{
    uint32_t generation = 0;
    if (!authorized_session(request, &generation)) return send_error_close(request, 401, "unauthorized");
    if (httpd_req_get_url_query_len(request) != 0 || request->content_len < 2 ||
        request->content_len > 160 ||
        httpd_req_get_hdr_value_len(request, "Transfer-Encoding") > 0) {
        return send_error_close(request, 400, "invalid_capture_end_request");
    }
    char body[161];
    size_t received_total = 0;
    while (received_total < (size_t)request->content_len) {
        const int received = httpd_req_recv(request, body + received_total,
            (size_t)request->content_len - received_total);
        if (received <= 0) return send_error_close(request, 400, "invalid_capture_end_body");
        received_total += (size_t)received;
    }
    body[received_total] = '\0';
    if (memchr(body, '\0', received_total) != NULL) return send_error_close(request, 400, "invalid_capture_end_body");
    cJSON *root = json_text_within_depth(body, received_total, 1) ?
        cJSON_ParseWithLengthOpts(body, received_total + 1, NULL, true) : NULL;
    const cJSON *id = root != NULL ? cJSON_GetObjectItemCaseSensitive(root, "capture_id") : NULL;
    const cJSON *reason = root != NULL ? cJSON_GetObjectItemCaseSensitive(root, "reason") : NULL;
    char capture_id[33];
    const bool valid = root != NULL && cJSON_IsObject(root) && cJSON_GetArraySize(root) == 2 &&
        cJSON_IsString(id) && parse_capture_id(id->valuestring, capture_id) &&
        cJSON_IsString(reason) && (strcmp(reason->valuestring, "endpoint") == 0 ||
                                   strcmp(reason->valuestring, "no_speech") == 0);
    if (!valid) {
        cJSON_Delete(root);
        return send_error_close(request, 400, "invalid_capture_end_body");
    }
    const esp_err_t err = voice_service_capture_end(generation, capture_id, reason->valuestring);
    cJSON_Delete(root);
    if (err != ESP_OK) return send_error_close(request, err == ESP_ERR_INVALID_STATE ? 409 : 503,
                                                err == ESP_ERR_INVALID_STATE ? "capture_mismatch" : "capture_busy");
    return send_json(request, 200, "{\"ok\":true,\"phase\":\"ending\"}");
}

static esp_err_t voice_capture_status_handler(httpd_req_t *request)
{
    uint32_t generation = 0;
    if (!authorized_session(request, &generation)) return send_error_close(request, 401, "unauthorized");
    char capture_id[33];
    if (!parse_capture_status_query(request, capture_id) || request->content_len != 0 ||
        httpd_req_get_hdr_value_len(request, "Transfer-Encoding") > 0) {
        return send_error_close(request, 400, "invalid_capture_status_request");
    }
    voice_capture_status_t status;
    if (!voice_service_capture_status(generation, capture_id, &status)) {
        return send_error_close(request, 404, "capture_not_found");
    }
    char json[192];
    snprintf(json, sizeof(json),
        "{\"ok\":true,\"capture_id\":\"%s\",\"phase\":\"%s\",\"reason\":\"%s\",\"captured_bytes\":%" PRIu32 "}",
        status.capture_id, status.phase, status.reason, status.captured_bytes);
    return send_json(request, 200, json);
}

static esp_err_t voice_capture_handler(httpd_req_t *request)
{
    if (!authorized(request)) return send_error_close(request, 401, "unauthorized");
    uint32_t duration_ms = 3000;
    if (!parse_voice_capture_duration(request, &duration_ms)) {
        return send_error_close(request, 400, "invalid_duration");
    }
    if (request->content_len != 0 ||
        httpd_req_get_hdr_value_len(request, "Transfer-Encoding") > 0) {
        return send_error_close(request, 400, "body_must_be_empty");
    }
    const esp_err_t err = voice_service_capture_async(request, duration_ms);
    if (err == ESP_OK) return ESP_OK;
    const int status = err == ESP_ERR_INVALID_STATE ? 409 : 503;
    return send_error_close(request, status,
                            err == ESP_ERR_INVALID_STATE ? "busy" : "audio_unavailable");
}

static esp_err_t voice_play_handler(httpd_req_t *request)
{
    if (!authorized(request)) return send_error_close(request, 401, "unauthorized");
    if (httpd_req_get_url_query_len(request) > 0 ||
        httpd_req_get_hdr_value_len(request, "Transfer-Encoding") > 0) {
        return send_error_close(request, 400, "invalid_request_framing");
    }
    if (request->content_len == 0 || (request->content_len & 1U) != 0 ||
        request->content_len > 1280000U) {
        return send_error_close(request, 413, "invalid_pcm_length");
    }
    char content_type[64];
    if (httpd_req_get_hdr_value_str(request, "Content-Type", content_type,
                                    sizeof(content_type)) != ESP_OK ||
        strcmp(content_type, "application/octet-stream") != 0) {
        return send_error_close(request, 400, "invalid_content_type");
    }
    const esp_err_t err = voice_service_play_async(request, request->content_len);
    if (err == ESP_OK) return ESP_OK;
    const int status = err == ESP_ERR_INVALID_STATE ? 409 : 503;
    return send_error_close(request, status,
                            err == ESP_ERR_INVALID_STATE ? "busy" : "audio_unavailable");
}

static esp_err_t voice_stop_handler(httpd_req_t *request)
{
    if (!authorized(request)) return send_error_close(request, 401, "unauthorized");
    if (request->content_len != 0 ||
        httpd_req_get_hdr_value_len(request, "Transfer-Encoding") > 0 ||
        httpd_req_get_url_query_len(request) > 0) {
        return send_error_close(request, 400, "empty_request_required");
    }
    voice_service_cancel();
    bool busy = false;
    char phase[24];
    voice_service_get_status(&busy, NULL, phase, sizeof(phase));
    char json[96];
    snprintf(json, sizeof(json), "{\"ok\":true,\"phase\":\"%s\",\"busy\":%s}",
             phase, busy ? "true" : "false");
    return send_json(request, 200, json);
}

static void pending_rollback_task(void *argument)
{
    (void)argument;
    vTaskDelay(pdMS_TO_TICKS(OTA_CONFIRM_TIMEOUT_MS));
    if (s_mutex != NULL && xSemaphoreTake(s_mutex, portMAX_DELAY) == pdTRUE) {
        const esp_partition_t *running = esp_ota_get_running_partition();
        esp_ota_img_states_t state = ESP_OTA_IMG_UNDEFINED;
        if (running != NULL && esp_ota_get_state_partition(running, &state) == ESP_OK &&
            state == ESP_OTA_IMG_PENDING_VERIFY) {
            ESP_LOGE(TAG, "OTA confirmation timed out; requesting rollback");
            const esp_err_t err = esp_ota_mark_app_invalid_rollback_and_reboot();
            ESP_LOGE(TAG, "OTA rollback request failed error=%s", esp_err_to_name(err));
        }
        xSemaphoreGive(s_mutex);
    }
    vTaskDelete(NULL);
}

void ota_service_set_session_token(const char *session_id)
{
    if (s_mutex == NULL) return;
    if (xSemaphoreTake(s_mutex, pdMS_TO_TICKS(100)) != pdTRUE) return;
    char next_token[OTA_TOKEN_MAX + 1] = {0};
    if (session_id != NULL && session_id[0] != '\0' && strlen(session_id) <= OTA_TOKEN_MAX) {
        snprintf(next_token, sizeof(next_token), "%s", session_id);
    }
    if (strcmp(s_session_token, next_token) != 0) s_session_generation++;
    s_session_token[0] = '\0';
    snprintf(s_session_token, sizeof(s_session_token), "%s", next_token);
    const uint32_t generation = s_session_generation;
    const bool valid = next_token[0] != '\0';
    xSemaphoreGive(s_mutex);
    camera_preview_session_changed(generation, valid);
}

void ota_service_clear_session_token(void)
{
    ota_service_set_session_token(NULL);
}

esp_err_t ota_service_start(void)
{
    if (s_httpd != NULL) return ESP_ERR_INVALID_STATE;
    esp_err_t preview_err = camera_preview_init();
    if (preview_err != ESP_OK) return preview_err;
    s_mutex = xSemaphoreCreateMutex();
    if (s_mutex == NULL) return ESP_ERR_NO_MEM;

    const esp_partition_t *running = esp_ota_get_running_partition();
    esp_ota_img_states_t state = ESP_OTA_IMG_UNDEFINED;
    if (running != NULL && esp_ota_get_state_partition(running, &state) == ESP_OK &&
        state == ESP_OTA_IMG_PENDING_VERIFY) {
        device_control_ota_set_maintenance(true);
        if (xTaskCreatePinnedToCore(pending_rollback_task, "ota_rollback", 3072, NULL,
                                    4, NULL, SPHERIBOT_CORE_NETWORK) != pdPASS) {
            ESP_LOGE(TAG, "could not start OTA confirmation timeout task");
            const esp_err_t rollback_err = esp_ota_mark_app_invalid_rollback_and_reboot();
            ESP_LOGE(TAG, "immediate rollback request failed error=%s",
                     esp_err_to_name(rollback_err));
            return ESP_ERR_NO_MEM;
        }
    }

    httpd_config_t config = HTTPD_DEFAULT_CONFIG();
    config.server_port = 80;
    config.ctrl_port = 32768;
    config.stack_size = 8192;
    config.core_id = SPHERIBOT_CORE_NETWORK;
    config.max_uri_handlers = 24;
    config.max_open_sockets = 4;
    config.recv_wait_timeout = 10;
    config.send_wait_timeout = 10;
    config.open_fn = ota_http_open;
    esp_err_t err = httpd_start(&s_httpd, &config);
    if (err != ESP_OK) return err;
    const httpd_uri_t info = {.uri = "/ota/info", .method = HTTP_GET, .handler = info_handler};
    const httpd_uri_t update = {.uri = "/ota/update", .method = HTTP_POST, .handler = update_handler};
    const httpd_uri_t confirm = {.uri = "/ota/confirm", .method = HTTP_POST, .handler = confirm_handler};
    const httpd_uri_t camera_probe = {.uri = "/diagnostics/camera/probe", .method = HTTP_POST,
                                      .handler = camera_probe_handler};
    const httpd_uri_t camera_capture = {.uri = "/diagnostics/camera/capture", .method = HTTP_POST,
                                        .handler = camera_capture_handler};
    const httpd_uri_t camera_start = {.uri = "/camera/start", .method = HTTP_POST,
                                      .handler = camera_preview_start_handler};
    const httpd_uri_t camera_stop = {.uri = "/camera/stop", .method = HTTP_POST,
                                     .handler = camera_preview_stop_handler};
    const httpd_uri_t camera_status = {.uri = "/camera/status", .method = HTTP_GET,
                                       .handler = camera_preview_status_handler};
    const httpd_uri_t camera_frame = {.uri = "/camera/frame", .method = HTTP_GET,
                                      .handler = camera_preview_frame_handler};
    const httpd_uri_t voice_status = {.uri = "/voice/status", .method = HTTP_GET,
                                      .handler = voice_status_handler};
    const httpd_uri_t voice_volume = {.uri = "/voice/volume", .method = HTTP_POST,
                                      .handler = voice_volume_handler};
    const httpd_uri_t voice_capture = {.uri = "/voice/capture", .method = HTTP_POST,
                                       .handler = voice_capture_handler};
    const httpd_uri_t voice_play = {.uri = "/voice/play", .method = HTTP_POST,
                                    .handler = voice_play_handler};
    const httpd_uri_t voice_stop = {.uri = "/voice/stop", .method = HTTP_POST,
                                    .handler = voice_stop_handler};
    const httpd_uri_t voice_stream_start = {.uri = "/voice/stream/start", .method = HTTP_POST,
                                            .handler = voice_stream_start_handler};
    const httpd_uri_t voice_stream_chunk = {.uri = "/voice/stream/chunk", .method = HTTP_POST,
                                            .handler = voice_stream_chunk_handler};
    const httpd_uri_t voice_stream_end = {.uri = "/voice/stream/end", .method = HTTP_POST,
                                          .handler = voice_stream_end_handler};
    const httpd_uri_t voice_capture_stream = {.uri = "/voice/capture/stream", .method = HTTP_POST,
                                              .handler = voice_capture_stream_handler};
    const httpd_uri_t voice_capture_end = {.uri = "/voice/capture/end", .method = HTTP_POST,
                                           .handler = voice_capture_end_handler};
    const httpd_uri_t voice_capture_status = {.uri = "/voice/capture/status", .method = HTTP_GET,
                                              .handler = voice_capture_status_handler};
    err = httpd_register_uri_handler(s_httpd, &info);
    if (err == ESP_OK) err = httpd_register_uri_handler(s_httpd, &update);
    if (err == ESP_OK) err = httpd_register_uri_handler(s_httpd, &confirm);
    if (err == ESP_OK) err = httpd_register_uri_handler(s_httpd, &camera_probe);
    if (err == ESP_OK) err = httpd_register_uri_handler(s_httpd, &camera_capture);
    if (err == ESP_OK) err = httpd_register_uri_handler(s_httpd, &camera_start);
    if (err == ESP_OK) err = httpd_register_uri_handler(s_httpd, &camera_stop);
    if (err == ESP_OK) err = httpd_register_uri_handler(s_httpd, &camera_status);
    if (err == ESP_OK) err = httpd_register_uri_handler(s_httpd, &camera_frame);
    if (err == ESP_OK) err = httpd_register_uri_handler(s_httpd, &voice_status);
    if (err == ESP_OK) err = httpd_register_uri_handler(s_httpd, &voice_volume);
    if (err == ESP_OK) err = httpd_register_uri_handler(s_httpd, &voice_capture);
    if (err == ESP_OK) err = httpd_register_uri_handler(s_httpd, &voice_play);
    if (err == ESP_OK) err = httpd_register_uri_handler(s_httpd, &voice_stop);
    if (err == ESP_OK) err = httpd_register_uri_handler(s_httpd, &voice_stream_start);
    if (err == ESP_OK) err = httpd_register_uri_handler(s_httpd, &voice_stream_chunk);
    if (err == ESP_OK) err = httpd_register_uri_handler(s_httpd, &voice_stream_end);
    if (err == ESP_OK) err = httpd_register_uri_handler(s_httpd, &voice_capture_stream);
    if (err == ESP_OK) err = httpd_register_uri_handler(s_httpd, &voice_capture_end);
    if (err == ESP_OK) err = httpd_register_uri_handler(s_httpd, &voice_capture_status);
    if (err != ESP_OK) {
        (void)httpd_stop(s_httpd);
        s_httpd = NULL;
        return err;
    }
    ESP_LOGI(TAG, "HTTP OTA endpoints ready on port 80");
    return ESP_OK;
}
