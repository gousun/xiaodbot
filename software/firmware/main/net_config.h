#pragma once

#include "esp_err.h"
#include <stddef.h>

#define NET_CONFIG_SSID_MAX 32
#define NET_CONFIG_PASSWORD_MAX 63
#define NET_CONFIG_WS_URL_MAX 255

typedef struct {
    char ssid[NET_CONFIG_SSID_MAX + 1];
    char password[NET_CONFIG_PASSWORD_MAX + 1];
    char ws_url[NET_CONFIG_WS_URL_MAX + 1];
} net_config_t;

esp_err_t net_config_init(void);
esp_err_t net_config_load(net_config_t *config);
esp_err_t net_config_store_base64(const char *encoded);
esp_err_t net_config_parse_json(const char *json, size_t length, net_config_t *config);
esp_err_t net_config_store(const net_config_t *config);
