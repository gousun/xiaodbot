#include "device_config.h"

#include <stdio.h>
#include <string.h>

#include "cJSON.h"
#include "esp_log.h"
#include "esp_rom_crc.h"
#include "freertos/FreeRTOS.h"
#include "freertos/semphr.h"
#include "nvs.h"

static const char *TAG = "devcfg";

#define DEVICE_CONFIG_MAGIC 0x53424746u /* "SBFG" */
#define DEVICE_CONFIG_VERSION 2

/* blob 头与负载一起落盘；crc 覆盖 payload 全字节（含 padding，
 * 因此写盘前必须 memset 保证 padding 确定）。 */
typedef struct {
    uint32_t magic;
    uint16_t version;
    uint16_t size;
    uint32_t crc32;
    device_config_t payload;
} device_config_blob_t;

static device_config_t s_config;
static bool s_loaded;
static SemaphoreHandle_t s_lock;

/* 定义在后面；init 的日志要用。 */
size_t device_config_persona_bytes(void);

static device_config_t defaults(void)
{
    device_config_t config;
    memset(&config, 0, sizeof(config));
    config.run_mode = (uint8_t)DEVICE_RUN_MODE_PC;
    config.vision_enabled = 1;
    return config;
}

static bool lock(void)
{
    if (s_lock == NULL) {
        s_lock = xSemaphoreCreateMutex();
        if (s_lock == NULL) return false;
    }
    return xSemaphoreTake(s_lock, portMAX_DELAY) == pdTRUE;
}

static void unlock(void)
{
    if (s_lock != NULL) xSemaphoreGive(s_lock);
}

static bool url_scheme_ok(const char *url)
{
    /* 允许留空表示“还没配”；一旦填了就必须是 https，凭据不能走明文。 */
    return url[0] == '\0' || strncmp(url, "https://", 8) == 0;
}

static bool payload_valid(const device_config_t *config)
{
    return (config->run_mode == (uint8_t)DEVICE_RUN_MODE_PC ||
            config->run_mode == (uint8_t)DEVICE_RUN_MODE_STANDALONE) &&
           config->vision_enabled <= 1 &&
           url_scheme_ok(config->asr_url) && url_scheme_ok(config->llm_url) &&
           url_scheme_ok(config->tts_url) &&
           memchr(config->asr_url, 0, sizeof(config->asr_url)) != NULL &&
           memchr(config->asr_key, 0, sizeof(config->asr_key)) != NULL &&
           memchr(config->llm_url, 0, sizeof(config->llm_url)) != NULL &&
           memchr(config->llm_key, 0, sizeof(config->llm_key)) != NULL &&
           memchr(config->tts_url, 0, sizeof(config->tts_url)) != NULL &&
           memchr(config->tts_key, 0, sizeof(config->tts_key)) != NULL &&
           memchr(config->tts_voice, 0, sizeof(config->tts_voice)) != NULL;
}

static esp_err_t store_locked(const device_config_t *config)
{
    device_config_blob_t blob;
    memset(&blob, 0, sizeof(blob));
    blob.magic = DEVICE_CONFIG_MAGIC;
    blob.version = DEVICE_CONFIG_VERSION;
    blob.size = (uint16_t)sizeof(device_config_t);
    blob.payload = *config;
    blob.crc32 = esp_rom_crc32_le(0, (const uint8_t *)&blob.payload, sizeof(blob.payload));

    nvs_handle_t handle;
    esp_err_t err = nvs_open(DEVICE_CONFIG_NAMESPACE, NVS_READWRITE, &handle);
    if (err != ESP_OK) return err;
    err = nvs_set_blob(handle, DEVICE_CONFIG_BLOB_KEY, &blob, sizeof(blob));
    if (err == ESP_OK) err = nvs_commit(handle);
    nvs_close(handle);
    if (err == ESP_OK) s_config = *config;
    return err;
}

esp_err_t device_config_init(void)
{
    if (!lock()) return ESP_ERR_NO_MEM;
    device_config_t loaded = defaults();
    nvs_handle_t handle;
    esp_err_t err = nvs_open(DEVICE_CONFIG_NAMESPACE, NVS_READONLY, &handle);
    if (err == ESP_ERR_NVS_NOT_FOUND) {
        /* 首次上电：把默认值写下去，后续读取路径不必再处理“没有配置”分支。 */
        err = store_locked(&loaded);
        if (err == ESP_OK) s_loaded = true;
        unlock();
        ESP_LOGI(TAG, "DEVCFG_INIT defaults_created rc=%s", esp_err_to_name(err));
        return err;
    }
    if (err != ESP_OK) {
        unlock();
        ESP_LOGW(TAG, "DEVCFG_INIT open_failed rc=%s", esp_err_to_name(err));
        return err;
    }
    device_config_blob_t blob;
    size_t length = sizeof(blob);
    err = nvs_get_blob(handle, DEVICE_CONFIG_BLOB_KEY, &blob, &length);
    nvs_close(handle);
    if (err == ESP_OK &&
        (length != sizeof(blob) || blob.magic != DEVICE_CONFIG_MAGIC ||
         blob.version != DEVICE_CONFIG_VERSION || blob.size != sizeof(device_config_t) ||
         blob.crc32 != esp_rom_crc32_le(0, (const uint8_t *)&blob.payload,
                                        sizeof(blob.payload)) ||
         !payload_valid(&blob.payload))) {
        err = ESP_ERR_INVALID_VERSION;
    }
    if (err == ESP_OK) {
        loaded = blob.payload;
    } else {
        /* 结构体一旦改版，旧 blob 的 crc/size 就对不上；此时回退默认值并重写，
         * 而不是让设备带着半可信的凭据启动。 */
        ESP_LOGW(TAG, "DEVCFG_INIT reset_required rc=%s", esp_err_to_name(err));
        memset(&blob, 0, sizeof(blob));
        const esp_err_t rewrite = store_locked(&loaded);
        if (rewrite == ESP_OK) s_loaded = true;
        unlock();
        if (rewrite != ESP_OK) return rewrite;
        ESP_LOGW(TAG, "DEVCFG_INIT defaults_restored");
        return ESP_OK;
    }
    s_config = loaded;
    s_loaded = true;
    unlock();
    char missing[96];
    const bool missing_any = device_config_cloud_missing(missing, sizeof(missing));
    ESP_LOGI(TAG, "DEVCFG_INIT mode=%s cloud_ready=%d missing=%s persona_bytes=%u",
             run_mode_name((device_run_mode_t)s_config.run_mode), missing_any ? 0 : 1,
             missing_any ? missing : "none", (unsigned)device_config_persona_bytes());
    return ESP_OK;
}

const device_config_t *device_config_get(void)
{
    return s_loaded ? &s_config : NULL;
}

void device_config_snapshot(device_config_t *out)
{
    if (out == NULL) return;
    if (!lock()) {
        *out = s_loaded ? s_config : defaults();
        return;
    }
    *out = s_loaded ? s_config : defaults();
    unlock();
}

esp_err_t device_config_save(const device_config_t *config)
{
    if (config == NULL || !payload_valid(config)) return ESP_ERR_INVALID_ARG;
    if (!lock()) return ESP_ERR_NO_MEM;
    const esp_err_t err = store_locked(config);
    unlock();
    if (err == ESP_OK) {
        s_loaded = true;
        ESP_LOGI(TAG, "DEVCFG_SAVE ok mode=%s cloud_ready=%d",
                 run_mode_name((device_run_mode_t)config->run_mode),
                 device_config_cloud_ready() ? 1 : 0);
    }
    return err;
}

esp_err_t device_config_update_run_mode(device_run_mode_t mode)
{
    if (mode != DEVICE_RUN_MODE_PC && mode != DEVICE_RUN_MODE_STANDALONE) {
        return ESP_ERR_INVALID_ARG;
    }
    if (!lock()) return ESP_ERR_NO_MEM;
    device_config_t candidate = s_loaded ? s_config : defaults();
    if (candidate.run_mode == (uint8_t)mode) {
        unlock();
        return ESP_OK;
    }
    candidate.run_mode = (uint8_t)mode;
    const esp_err_t err = store_locked(&candidate);
    unlock();
    if (err == ESP_OK) s_loaded = true;
    return err;
}

bool device_config_cloud_ready(void)
{
    char missing[96];
    return !device_config_cloud_missing(missing, sizeof(missing));
}

bool device_config_cloud_missing(char *out, size_t capacity)
{
    device_config_t config;
    device_config_snapshot(&config);
    struct {
        const char *name;
        const char *value;
    } fields[] = {
        {"asr_url", config.asr_url}, {"asr_key", config.asr_key},
        {"asr_model", config.asr_model}, {"llm_url", config.llm_url},
        {"llm_key", config.llm_key}, {"llm_model", config.llm_model},
        {"tts_url", config.tts_url}, {"tts_key", config.tts_key},
        {"tts_voice", config.tts_voice},
    };
    bool missing_any = false;
    size_t position = 0;
    if (out != NULL && capacity > 0) out[0] = '\0';
    for (size_t i = 0; i < sizeof(fields) / sizeof(fields[0]); ++i) {
        if (fields[i].value[0] != '\0') continue;
        missing_any = true;
        if (out == NULL || position >= capacity) continue;
        const int written = snprintf(out + position, capacity - position, "%s%s",
                                     position == 0 ? "" : ",", fields[i].name);
        if (written < 0 || (size_t)written >= capacity - position) break;
        position += (size_t)written;
    }
    return missing_any;
}

uint32_t device_config_fingerprint(void)
{
    device_config_t config;
    device_config_snapshot(&config);
    /* 字段顺序、'=' 与 0x1f 分隔符、vision 的 '0'/'1' 必须与 PC 端
     * cloud_endpoint.fingerprint() 完全一致，否则永远判定为“不一致”，
     * 每次切模式都会重写一次 NVS。 */
    static const char *const names[] = {
        "asr_url", "asr_key", "asr_model",
        "llm_url", "llm_key", "llm_model",
        "tts_url", "tts_key", "tts_resource", "tts_voice",
    };
    const char *const values[] = {
        config.asr_url, config.asr_key, config.asr_model,
        config.llm_url, config.llm_key, config.llm_model,
        config.tts_url, config.tts_key, config.tts_resource, config.tts_voice,
    };
    uint32_t digest = 2166136261u;
    for (size_t i = 0; i < sizeof(names) / sizeof(names[0]); ++i) {
        const char *const parts[] = {names[i], "=", values[i]};
        for (size_t p = 0; p < sizeof(parts) / sizeof(parts[0]); ++p) {
            for (const char *c = parts[p]; *c != '\0'; ++c) {
                digest = (digest ^ (uint8_t)*c) * 16777619u;
            }
        }
        digest = (digest ^ 0x1fu) * 16777619u;
    }
    const char *vision = config.vision_enabled ? "vision=1" : "vision=0";
    for (const char *c = vision; *c != '\0'; ++c) digest = (digest ^ (uint8_t)*c) * 16777619u;
    digest = (digest ^ 0x1fu) * 16777619u;
    return digest;
}

static bool copy_json_string(const cJSON *item, char *destination, size_t capacity)
{
    if (!cJSON_IsString(item) || item->valuestring == NULL) return false;
    const size_t length = strlen(item->valuestring);
    if (length >= capacity) return false;
    memcpy(destination, item->valuestring, length + 1);
    return true;
}

esp_err_t device_config_parse_json(const char *json, size_t length, device_config_t *out)
{
    if (json == NULL || out == NULL || length == 0 || length > DEVICE_CONFIG_JSON_MAX ||
        memchr(json, 0, length) != NULL) {
        return ESP_ERR_INVALID_ARG;
    }
    /* 与 net_config 一致：只接受扁平对象，避免 cJSON 在解析深度上失控。 */
    bool in_string = false;
    unsigned depth = 0;
    for (size_t i = 0; i < length; ++i) {
        if (in_string && json[i] == '\\') {
            if (i + 5 < length && json[i + 1] == 'u' && memcmp(json + i + 2, "0000", 4) == 0) {
                return ESP_ERR_INVALID_ARG;
            }
            ++i;
            continue;
        }
        if (json[i] == '"') { in_string = !in_string; continue; }
        if (in_string) continue;
        if (json[i] == '[' || json[i] == ']') return ESP_ERR_INVALID_ARG;
        if (json[i] == '{' && ++depth > 1) return ESP_ERR_INVALID_ARG;
        if (json[i] == '}') {
            if (depth == 0) return ESP_ERR_INVALID_ARG;
            --depth;
        }
    }
    char bounded[DEVICE_CONFIG_JSON_MAX + 1];
    memcpy(bounded, json, length);
    bounded[length] = '\0';
    cJSON *root = cJSON_ParseWithLengthOpts(bounded, length + 1, NULL, true);
    if (root == NULL || !cJSON_IsObject(root)) {
        cJSON_Delete(root);
        return ESP_ERR_INVALID_ARG;
    }
    device_config_t candidate;
    device_config_snapshot(&candidate);
    esp_err_t err = ESP_OK;
    for (const cJSON *item = root->child; item != NULL && err == ESP_OK; item = item->next) {
        const char *key = item->string;
        if (key == NULL) { err = ESP_ERR_INVALID_ARG; break; }
        if (strcmp(key, "asr_url") == 0) err = copy_json_string(item, candidate.asr_url, sizeof(candidate.asr_url)) ? ESP_OK : ESP_ERR_INVALID_ARG;
        else if (strcmp(key, "asr_key") == 0) err = copy_json_string(item, candidate.asr_key, sizeof(candidate.asr_key)) ? ESP_OK : ESP_ERR_INVALID_ARG;
        else if (strcmp(key, "asr_model") == 0) err = copy_json_string(item, candidate.asr_model, sizeof(candidate.asr_model)) ? ESP_OK : ESP_ERR_INVALID_ARG;
        else if (strcmp(key, "llm_url") == 0) err = copy_json_string(item, candidate.llm_url, sizeof(candidate.llm_url)) ? ESP_OK : ESP_ERR_INVALID_ARG;
        else if (strcmp(key, "llm_key") == 0) err = copy_json_string(item, candidate.llm_key, sizeof(candidate.llm_key)) ? ESP_OK : ESP_ERR_INVALID_ARG;
        else if (strcmp(key, "llm_model") == 0) err = copy_json_string(item, candidate.llm_model, sizeof(candidate.llm_model)) ? ESP_OK : ESP_ERR_INVALID_ARG;
        else if (strcmp(key, "tts_url") == 0) err = copy_json_string(item, candidate.tts_url, sizeof(candidate.tts_url)) ? ESP_OK : ESP_ERR_INVALID_ARG;
        else if (strcmp(key, "tts_key") == 0) err = copy_json_string(item, candidate.tts_key, sizeof(candidate.tts_key)) ? ESP_OK : ESP_ERR_INVALID_ARG;
        else if (strcmp(key, "tts_resource") == 0) err = copy_json_string(item, candidate.tts_resource, sizeof(candidate.tts_resource)) ? ESP_OK : ESP_ERR_INVALID_ARG;
        else if (strcmp(key, "tts_voice") == 0) err = copy_json_string(item, candidate.tts_voice, sizeof(candidate.tts_voice)) ? ESP_OK : ESP_ERR_INVALID_ARG;
        else if (strcmp(key, "run_mode") == 0) {
            device_run_mode_t mode;
            err = cJSON_IsString(item) && run_mode_parse(item->valuestring, &mode)
                      ? (candidate.run_mode = (uint8_t)mode, ESP_OK) : ESP_ERR_INVALID_ARG;
        } else if (strcmp(key, "vision") == 0) {
            err = cJSON_IsBool(item) ? (candidate.vision_enabled = cJSON_IsTrue(item) ? 1 : 0, ESP_OK)
                                     : ESP_ERR_INVALID_ARG;
        } else {
            err = ESP_ERR_NOT_SUPPORTED;
        }
    }
    cJSON_Delete(root);
    if (err != ESP_OK) return err;
    if (!payload_valid(&candidate)) return ESP_ERR_INVALID_ARG;
    *out = candidate;
    return ESP_OK;
}

esp_err_t device_config_json(char *out, size_t capacity)
{
    if (out == NULL || capacity == 0) return ESP_ERR_INVALID_ARG;
    device_config_t config;
    device_config_snapshot(&config);
    char missing[96];
    const bool missing_any = device_config_cloud_missing(missing, sizeof(missing));
    const int written = snprintf(out, capacity,
             "{\"run_mode\":\"%s\",\"fingerprint\":\"%08lx\",\"cloud_ready\":%s,\"missing\":\"%s\",\"vision\":%s,"
             "\"asr_url\":\"%s\",\"asr_model\":\"%s\",\"asr_key\":\"%s\","
             "\"llm_url\":\"%s\",\"llm_model\":\"%s\",\"llm_key\":\"%s\","
             "\"tts_url\":\"%s\",\"tts_resource\":\"%s\",\"tts_voice\":\"%s\",\"tts_key\":\"%s\","
             "\"persona_bytes\":%u}",
             run_mode_name((device_run_mode_t)config.run_mode),
             (unsigned long)device_config_fingerprint(),
             missing_any ? "false" : "true", missing,
             config.vision_enabled ? "true" : "false",
             config.asr_url, config.asr_model, config.asr_key[0] ? "set" : "unset",
             config.llm_url, config.llm_model, config.llm_key[0] ? "set" : "unset",
             config.tts_url, config.tts_resource, config.tts_voice,
             config.tts_key[0] ? "set" : "unset", (unsigned)device_config_persona_bytes());
    if (written < 0 || (size_t)written >= capacity) return ESP_ERR_INVALID_SIZE;
    return ESP_OK;
}

esp_err_t device_config_persona_write(const char *text, size_t length)
{
    if (text == NULL || length == 0 || length >= DEVICE_CONFIG_PERSONA_MAX) {
        return ESP_ERR_INVALID_ARG;
    }
    if (!lock()) return ESP_ERR_NO_MEM;
    nvs_handle_t handle;
    esp_err_t err = nvs_open(DEVICE_CONFIG_NAMESPACE, NVS_READWRITE, &handle);
    if (err == ESP_OK) {
        /* 连 NUL 一起存，读取路径可以直接当 C 字符串用。 */
        err = nvs_set_blob(handle, DEVICE_CONFIG_PERSONA_KEY, text, length + 1);
        if (err == ESP_OK) err = nvs_commit(handle);
        nvs_close(handle);
    }
    unlock();
    if (err == ESP_OK) ESP_LOGI(TAG, "DEVCFG_PERSONA bytes=%u", (unsigned)length);
    return err;
}

size_t device_config_persona_read(char *out, size_t capacity)
{
    if (out == NULL || capacity < 2) return 0;
    if (!lock()) return 0;
    nvs_handle_t handle;
    size_t length = capacity;
    esp_err_t err = nvs_open(DEVICE_CONFIG_NAMESPACE, NVS_READONLY, &handle);
    if (err == ESP_OK) {
        err = nvs_get_blob(handle, DEVICE_CONFIG_PERSONA_KEY, out, &length);
        nvs_close(handle);
    }
    unlock();
    if (err != ESP_OK || length == 0) return 0;
    if (out[length - 1] != '\0') {
        if (length >= capacity) return 0;
        out[length] = '\0';
    }
    return strlen(out);
}

size_t device_config_persona_bytes(void)
{
    if (!lock()) return 0;
    nvs_handle_t handle;
    size_t length = 0;
    esp_err_t err = nvs_open(DEVICE_CONFIG_NAMESPACE, NVS_READONLY, &handle);
    if (err == ESP_OK) {
        err = nvs_get_blob(handle, DEVICE_CONFIG_PERSONA_KEY, NULL, &length);
        nvs_close(handle);
    }
    unlock();
    return err == ESP_OK ? (length > 0 ? length - 1 : 0) : 0;
}

void device_config_report(void)
{
    char missing[96];
    device_config_t config;
    device_config_snapshot(&config);
    const bool missing_any = device_config_cloud_missing(missing, sizeof(missing));
    printf("CLOUD_CONFIG run_mode=%s cloud_ready=%d missing=%s vision=%d persona_bytes=%u\n",
           run_mode_name((device_run_mode_t)config.run_mode), missing_any ? 0 : 1,
           missing_any ? missing : "none", config.vision_enabled ? 1 : 0,
           (unsigned)device_config_persona_bytes());
    printf("CLOUD_ENDPOINTS asr_url=%s asr_model=%s asr_key=%s\n",
           config.asr_url[0] ? config.asr_url : "-", config.asr_model[0] ? config.asr_model : "-",
           config.asr_key[0] ? "set" : "unset");
    printf("CLOUD_ENDPOINTS llm_url=%s llm_model=%s llm_key=%s\n",
           config.llm_url[0] ? config.llm_url : "-", config.llm_model[0] ? config.llm_model : "-",
           config.llm_key[0] ? "set" : "unset");
    printf("CLOUD_ENDPOINTS tts_url=%s tts_resource=%s tts_voice=%s tts_key=%s\n",
           config.tts_url[0] ? config.tts_url : "-",
           config.tts_resource[0] ? config.tts_resource : "-",
           config.tts_voice[0] ? config.tts_voice : "-", config.tts_key[0] ? "set" : "unset");
}
