#pragma once

#include <stdbool.h>
#include <stdint.h>

#include "esp_err.h"

typedef struct {
    bool sampled;
    uint32_t window_ms;
    int pclk_edges;
    int vsync_edges;
    esp_err_t rc;
    esp_err_t cleanup_rc;
} camera_signal_probe_report_t;

esp_err_t camera_signal_probe_sample(camera_signal_probe_report_t *report);
