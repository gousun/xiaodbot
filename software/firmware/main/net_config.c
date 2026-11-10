#include "net_config.h"

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include <string.h>

#include "cJSON.h"
#include "nvs.h"
#include "nvs_flash.h"

#define NETCFG_NAMESPACE "netcfg"
#define NETCFG_JSON_MAX 700

/* PC 直连用 ws://；经反向代理或未来上 TLS 时用 wss://。
 * 两种都必须是“scheme + 非空 host”。 */
static bool ws_url_valid(const char *url)
{
    const char *rest;
    if (strncmp(url, "wss://", 6) == 0) rest = url + 6;
    else if (strncmp(url, "ws://", 5) == 0) rest = url + 5;
    else return false;
    return rest[0] != '\0';
}

static esp_err_t decode_base64(const char *input, uint8_t *output,
                               size_t output_capacity, size_t *output_length)
{
    static const char alphabet[] =
        "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";
    if (input == NULL || output == NULL || output_length == NULL) return ESP_ERR_INVALID_ARG;
    const size_t input_length = strlen(input);
    if (input_length == 0 || (input_length % 4) != 0) return ESP_ERR_INVALID_ARG;

    size_t produced = 0;
    for (size_t i = 0; i < input_length; i += 4) {
        uint32_t block = 0;
        unsigned padding = 0;
        for (unsigned j = 0; j < 4; ++j) {
            const char ch = input[i + j];
            if (ch == '=') {
                ++padding;
                block <<= 6;
                if (i + 4 != input_length || j < 2 || padding > 2) return ESP_ERR_INVALID_ARG;
                continue;
            }
            if (padding != 0) return ESP_ERR_INVALID_ARG;
            const char *found = strchr(alphabet, ch);
            if (found == NULL) return ESP_ERR_INVALID_ARG;
            block = (block << 6) | (uint32_t)(found - alphabet);
        }
        const size_t bytes = 3U - padding;
        if (produced + bytes > output_capacity) return ESP_ERR_INVALID_SIZE;
        output[produced++] = (uint8_t)(block >> 16);
        if (bytes > 1) output[produced++] = (uint8_t)(block >> 8);
        if (bytes > 2) output[produced++] = (uint8_t)block;
    }
    *output_length = produced;
    return ESP_OK;
}

esp_err_t net_config_init(void)
{
    return nvs_flash_init();
}

static esp_err_t read_string(nvs_handle_t handle, const char *key,
                             char *destination, size_t capacity)
{
    size_t length = capacity;
    esp_err_t err = nvs_get_str(handle, key, destination, &length);
    if (err == ESP_OK && (length == 0 || length > capacity)) return ESP_ERR_INVALID_SIZE;
    return err;
}

esp_err_t net_config_load(net_config_t *config)
{
    if (config == NULL) return ESP_ERR_INVALID_ARG;
    memset(config, 0, sizeof(*config));
    nvs_handle_t handle;
    esp_err_t err = nvs_open(NETCFG_NAMESPACE, NVS_READONLY, &handle);
    if (err != ESP_OK) return err;
    size_t blob_length = sizeof(*config);
    err = nvs_get_blob(handle, "config_v1", config, &blob_length);
    if (err == ESP_OK) {
        nvs_close(handle);
        if (blob_length != sizeof(*config) ||
            memchr(config->ssid, 0, sizeof(config->ssid)) == NULL ||
            memchr(config->password, 0, sizeof(config->password)) == NULL ||
            memchr(config->ws_url, 0, sizeof(config->ws_url)) == NULL ||
            config->ssid[0] == 0 || !ws_url_valid(config->ws_url))
            return ESP_ERR_INVALID_RESPONSE;
        return ESP_OK;
    }
    if (err != ESP_ERR_NVS_NOT_FOUND) { nvs_close(handle); return err; }
    err = read_string(handle, "ssid", config->ssid, sizeof(config->ssid));
    if (err == ESP_OK) err = read_string(handle, "password", config->password, sizeof(config->password));
    if (err == ESP_OK) err = read_string(handle, "ws_url", config->ws_url, sizeof(config->ws_url));
    nvs_close(handle);
    if (err == ESP_OK && (config->ssid[0] == '\0' || config->ws_url[0] == '\0')) {
        return ESP_ERR_INVALID_RESPONSE;
    }
    return err;
}

static bool copy_json_string(const cJSON *object, const char *key,
                             char *destination, size_t capacity, bool allow_empty)
{
    const cJSON *item = cJSON_GetObjectItemCaseSensitive(object, key);
    if (!cJSON_IsString(item) || item->valuestring == NULL) return false;
    const size_t length = strlen(item->valuestring);
    if ((!allow_empty && length == 0) || length >= capacity) return false;
    memcpy(destination, item->valuestring, length + 1);
    return true;
}

esp_err_t net_config_parse_json(const char *json, size_t length, net_config_t *config)
{
    if (json == NULL || config == NULL || length == 0 || length > NETCFG_JSON_MAX ||
        memchr(json, 0, length) != NULL) return ESP_ERR_INVALID_ARG;
    /* cJSON represents strings as C strings; reject escaped NUL before decoding
       so an SSID, password, URL, or key cannot silently truncate. */
    bool in_string = false;
    unsigned depth = 0;
    for (size_t i = 0; i < length; ++i) {
        if (in_string && json[i] == '\\') {
            if (i + 5 < length && json[i + 1] == 'u' &&
                memcmp(json + i + 2, "0000", 4) == 0) return ESP_ERR_INVALID_ARG;
            ++i; /* Skip escaped quotes and backslashes. */
            continue;
        }
        if (json[i] == '"') { in_string = !in_string; continue; }
        if (in_string) continue;
        /* Only a flat object of strings is accepted; bound parser stack use. */
        if (json[i] == '[' || json[i] == ']') return ESP_ERR_INVALID_ARG;
        if (json[i] == '{' && ++depth > 1) return ESP_ERR_INVALID_ARG;
        if (json[i] == '}') {
            if (depth == 0) return ESP_ERR_INVALID_ARG;
            --depth;
        }
    }
    char bounded[NETCFG_JSON_MAX + 1];
    memcpy(bounded, json, length); bounded[length] = 0;
    cJSON *root = cJSON_ParseWithLengthOpts(bounded, length + 1, NULL, true);
    if (root == NULL || !cJSON_IsObject(root)) { cJSON_Delete(root); return ESP_ERR_INVALID_ARG; }
    unsigned fields = 0;
    for (const cJSON *item = root->child; item != NULL; item = item->next) {
        unsigned bit = item->string && strcmp(item->string, "ssid") == 0 ? 1 :
                       item->string && strcmp(item->string, "password") == 0 ? 2 :
                       item->string && strcmp(item->string, "ws_url") == 0 ? 4 : 0;
        if (bit == 0 || (fields & bit)) { cJSON_Delete(root); return ESP_ERR_INVALID_ARG; }
        fields |= bit;
    }
    net_config_t candidate = {0};
    bool valid = copy_json_string(root,"ssid",candidate.ssid,sizeof(candidate.ssid),false) &&
                 copy_json_string(root,"password",candidate.password,sizeof(candidate.password),true);
    if (valid && cJSON_GetObjectItemCaseSensitive(root,"ws_url") != NULL)
        valid = copy_json_string(root,"ws_url",candidate.ws_url,sizeof(candidate.ws_url),false);
    else if (valid) {
        net_config_t previous;
        valid = net_config_load(&previous) == ESP_OK;
        if (valid) memcpy(candidate.ws_url,previous.ws_url,sizeof(candidate.ws_url));
        memset(&previous,0,sizeof(previous));
    }
    valid = valid && ws_url_valid(candidate.ws_url);
    cJSON_Delete(root);
    if (!valid) { memset(&candidate,0,sizeof(candidate)); return ESP_ERR_INVALID_ARG; }
    *config = candidate;
    return ESP_OK;
}

esp_err_t net_config_store(const net_config_t *config)
{
    if (config == NULL || config->ssid[0] == 0 ||
        memchr(config->ssid,0,sizeof(config->ssid)) == NULL ||
        memchr(config->password,0,sizeof(config->password)) == NULL ||
        memchr(config->ws_url,0,sizeof(config->ws_url)) == NULL ||
        !ws_url_valid(config->ws_url)) return ESP_ERR_INVALID_ARG;
    nvs_handle_t handle;
    esp_err_t err = nvs_open(NETCFG_NAMESPACE,NVS_READWRITE,&handle);
    if (err != ESP_OK) return err;
    /* One blob replaces one atomic NVS key; legacy keys remain for downgrade recovery. */
    err = nvs_set_blob(handle,"config_v1",config,sizeof(*config));
    if (err == ESP_OK) err = nvs_commit(handle);
    nvs_close(handle);
    return err;
}

esp_err_t net_config_store_base64(const char *encoded)
{
    uint8_t decoded[NETCFG_JSON_MAX + 1];
    size_t decoded_length = 0;
    esp_err_t err = decode_base64(encoded, decoded, NETCFG_JSON_MAX, &decoded_length);
    if (err != ESP_OK || decoded_length == 0) return err == ESP_OK ? ESP_ERR_INVALID_ARG : err;
    decoded[decoded_length] = '\0';
    if (memchr(decoded, '\0', decoded_length) != NULL) return ESP_ERR_INVALID_ARG;

    net_config_t config = {0};
    err = net_config_parse_json((const char *)decoded,decoded_length,&config);
    memset(decoded,0,sizeof(decoded));
    if (err == ESP_OK) err = net_config_store(&config);
    memset(&config,0,sizeof(config));
    return err;
}
