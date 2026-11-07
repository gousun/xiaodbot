#pragma once

#include "esp_err.h"
#include <stdbool.h>

esp_err_t network_service_start(void);
void network_service_request_reconfigure(void);
void network_service_status(void);
bool network_service_voice_wake_allowed(void);
bool network_service_send_voice_wake(void);
bool network_service_camera_rtc_session_matches(const char *session_id);
bool network_service_queue_rtc_signal(const char *session_id, const char *negotiation_id,
                                      const char *kind, const char *value);
void network_service_capture_display_set(bool active);

#include "net_config.h"
#include <stdint.h>
uint32_t network_service_config_generation(void);
esp_err_t network_service_try_config(const net_config_t *config, uint32_t *generation);
bool network_service_config_connected(const net_config_t *config, uint32_t generation);

/* Used to sequence the BLE controller after Wi-Fi startup allocations. */
bool network_service_wifi_connected(void);

void network_service_radio_enable(bool enabled);
bool network_service_radio_off(void);
void network_service_restore_config(void);

/* Bounded authenticated-session relay; never logs IoT payloads. */
bool network_service_queue_iot_message(const char *json);
