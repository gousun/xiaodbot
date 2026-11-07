#pragma once

#include <stdbool.h>

#include "esp_err.h"

esp_err_t display_test_run(void);
esp_err_t display_test_boot(void);
esp_err_t display_test_clear(void);
esp_err_t display_test_white(void);
esp_err_t display_test_compat(void);
esp_err_t display_test_info(void);
void display_test_status(void);
esp_err_t display_test_lock_init(void);
esp_err_t display_test_lock(unsigned timeout_ms);
void display_test_unlock(void);

esp_err_t display_test_select_expression(unsigned expression, unsigned duration_ms);
void display_test_reset_expression(void);
void display_test_eyes_update(bool connected, bool manual_mode, bool capture_active, bool speaking);

void display_test_provisioning_pin(unsigned pin, bool visible);
