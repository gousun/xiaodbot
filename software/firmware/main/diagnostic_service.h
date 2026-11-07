#pragma once

#include <stdbool.h>

#include "camera_test.h"
#include "esp_err.h"

typedef struct {
    camera_probe_report_t report;
    esp_err_t rc;
    bool cancelled;
    bool stop_attempted;
    esp_err_t stop_rc;
} diagnostic_camera_probe_result_t;

esp_err_t diagnostic_service_init(void);
esp_err_t diagnostic_service_camera_probe_profile(camera_probe_profile_t profile,
                                                   diagnostic_camera_probe_result_t *result);

/* On success, jpeg ownership transfers to the caller, which must free it. */
typedef camera_capture_snapshot_t diagnostic_camera_capture_result_t;
esp_err_t diagnostic_service_camera_capture(diagnostic_camera_capture_result_t *result);
