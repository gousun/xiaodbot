#pragma once

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

#include "esp_err.h"
#include "camera_test.h"

typedef enum {
    CAMERA_PREVIEW_STOPPED = 0,
    CAMERA_PREVIEW_STARTING,
    CAMERA_PREVIEW_RUNNING,
    CAMERA_PREVIEW_PAUSED,
    CAMERA_PREVIEW_STOPPING,
    CAMERA_PREVIEW_ERROR,
    CAMERA_PREVIEW_WARM_STANDBY,
} camera_preview_state_t;

typedef struct {
    camera_preview_state_t state;
    bool requested;
    bool frame_ready;
    bool driver_initialized;
    bool warm_standby;
    bool held_frame;
    bool capture_active;
    uint32_t sequence;
    uint16_t width;
    uint16_t height;
    uint32_t frame_bytes;
    uint32_t frame_age_ms;
    uint32_t dropped_frames;
    esp_err_t last_error;
    camera_diag_stage_t camera_init_stage;
    uint32_t internal_free_before_init;
    uint32_t internal_largest_before_init;
    uint32_t dma_free_before_init;
    uint32_t dma_largest_before_init;
} camera_preview_status_t;

esp_err_t camera_preview_init(void);
bool camera_preview_available(void);
esp_err_t camera_preview_start(uint32_t session_generation);
esp_err_t camera_preview_stop(void);
esp_err_t camera_preview_stop_and_wait(uint32_t timeout_ms);
esp_err_t camera_preview_park_and_wait(uint32_t timeout_ms);
esp_err_t camera_preview_prepare_standby(uint32_t timeout_ms);
void camera_preview_session_changed(uint32_t session_generation, bool valid);
void camera_preview_get_status(camera_preview_status_t *status);
esp_err_t camera_preview_copy_frame(uint8_t **jpeg, size_t *length,
                                    uint16_t *width, uint16_t *height,
                                    uint32_t *sequence, uint32_t *age_ms,
                                    uint32_t *fnv1a_out);

const char *camera_preview_state_name(camera_preview_state_t state);
