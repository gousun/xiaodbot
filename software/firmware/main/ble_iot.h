#pragma once
#include <stdbool.h>
#include <stdint.h>
#include "esp_err.h"
#include "cJSON.h"
struct ble_gatt_svc_def;
const struct ble_gatt_svc_def *ble_iot_services(void);
esp_err_t ble_iot_start(void);
void ble_iot_connected(uint16_t connection);
void ble_iot_disconnected(void);
void ble_iot_result(const cJSON *reply);
