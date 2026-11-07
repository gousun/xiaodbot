#pragma once

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

#include "esp_err.h"

typedef enum {
    RTC_CAMERA_STAGE_IDLE = 0,
    RTC_CAMERA_STAGE_INIT,
    RTC_CAMERA_STAGE_PEER_OPEN,
    RTC_CAMERA_STAGE_NEW_CONNECTION,
    RTC_CAMERA_STAGE_SEND_OFFER,
    RTC_CAMERA_STAGE_MAIN_LOOP,
    RTC_CAMERA_STAGE_MESSAGE,
    RTC_CAMERA_STAGE_CHANNEL_OPEN,
    RTC_CAMERA_STAGE_SEND_DATA,
} rtc_camera_stage_t;

typedef struct {
    rtc_camera_stage_t stage;
    int32_t last_rc;
    int32_t last_state;
    bool available;
    bool peer_running;
    bool peer_connected;
    bool channel_open;
    bool conversation_lease_active;
    uint32_t frames_sent;
    uint32_t packets_sent;
    uint32_t send_failures;
    uint32_t internal_free;
    uint32_t internal_largest;
    uint32_t dma_free;
    uint32_t dma_largest;
    uint32_t internal_free_before_worker;
    uint32_t internal_largest_before_worker;
} rtc_camera_service_status_t;

esp_err_t rtc_camera_service_init(void);
bool rtc_camera_service_available(void);
void rtc_camera_service_get_status(rtc_camera_service_status_t *status);
const char *rtc_camera_service_stage_name(rtc_camera_stage_t stage);
bool rtc_camera_service_submit(const char *session_id, const char *negotiation_id,
                               const char *type, const char *value, size_t value_len);
void rtc_camera_service_session_invalidated(void);
