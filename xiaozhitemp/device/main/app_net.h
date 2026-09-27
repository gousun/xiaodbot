#pragma once

#include "esp_err.h"

/* WiFi STA + WebSocket 客户端，成功后设备 IP 会回调到 session/UI */
esp_err_t app_net_init(void);
