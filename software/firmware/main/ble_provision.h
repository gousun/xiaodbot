#pragma once
#include "esp_err.h"
#include <stddef.h>
esp_err_t ble_provision_start(void);
esp_err_t ble_provision_open(void);
void ble_provision_status_json(char *output,size_t capacity);
esp_err_t ble_provision_close(void);
