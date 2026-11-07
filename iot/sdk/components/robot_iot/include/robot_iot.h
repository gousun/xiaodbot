#pragma once
#include <stdint.h>
#include "esp_err.h"
/* Configuration strings/key must remain valid for the library lifetime.
 * Call from one application task, never from a NimBLE callback. */
typedef struct {const char *device_id;const char *model;const char *fields_json;const uint8_t *key;} robot_iot_config_t;
esp_err_t robot_iot_init(const robot_iot_config_t *config);
/* hello returns ESP_OK only when registered; ESP_ERR_NOT_FOUND means pending. */
esp_err_t robot_iot_hello(void);
esp_err_t robot_iot_publish(const char *message_id,const char *field,const char *type,const char *json_value);
esp_err_t robot_iot_flush(void);
const char *robot_iot_last_message_id(void);
esp_err_t robot_iot_send_bool(const char *field,int value);
esp_err_t robot_iot_send_int(const char *field,int32_t value);
esp_err_t robot_iot_send_float(const char *field,double value);
esp_err_t robot_iot_send_text(const char *field,const char *value);
esp_err_t robot_iot_send_event(const char *field,const char *value);
