#pragma once

#include "esp_err.h"

typedef void (*app_button_cb_t)(void *arg);

esp_err_t app_button_init(app_button_cb_t on_short, app_button_cb_t on_long, void *arg);
