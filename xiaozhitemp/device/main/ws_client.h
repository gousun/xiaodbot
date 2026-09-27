#pragma once

#include <stdint.h>
#include <stdbool.h>
#include <stddef.h>
#include "esp_err.h"

typedef void (*ws_open_cb_t)(void *arg);
typedef void (*ws_msg_cb_t)(void *arg, const uint8_t *data, size_t len, bool is_text);
typedef void (*ws_closed_cb_t)(void *arg);

typedef struct {
    const char *host;
    uint16_t port;
    const char *path;          /* 默认 "/" */
    int reconnect_min_ms;      /* 重连退避下限，默认 1000 */
    int reconnect_max_ms;      /* 重连退避上限，默认 15000 */
    ws_open_cb_t on_open;
    ws_msg_cb_t on_msg;
    ws_closed_cb_t on_closed;
    void *arg;
} ws_client_cfg_t;

/* 启动后台任务：连接→握手→收发；断开自动重连 */
esp_err_t ws_client_start(const ws_client_cfg_t *cfg);
void ws_client_stop(void);

bool ws_client_connected(void);
esp_err_t ws_client_send_text(const char *text);
esp_err_t ws_client_send_binary(const void *data, size_t len);
