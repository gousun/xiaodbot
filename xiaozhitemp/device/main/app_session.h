#pragma once

#include <stdint.h>
#include <stddef.h>
#include <stdbool.h>
#include "esp_err.h"

typedef enum {
    APP_STATE_BOOT = 0,
    APP_STATE_WIFI,
    APP_STATE_WS,
    APP_STATE_IDLE,
    APP_STATE_LISTENING,
    APP_STATE_THINKING,
    APP_STATE_SPEAKING,
} app_state_t;

esp_err_t app_session_init(void);
app_state_t app_session_state(void);

/* 按键（app_button 回调上下文） */
void app_session_button_short(void);
void app_session_button_long(void);

/* 网络回调（ws 任务上下文） */
void app_session_on_ws_open(void *arg);
void app_session_on_ws_closed(void *arg);
void app_session_on_ws_msg(void *arg, const uint8_t *data, size_t len, bool is_text);

/* 网络状态上报（app_net 上下文） */
void app_session_set_wifi_up(bool up);
void app_session_set_ip(const char *ip);
