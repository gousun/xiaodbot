#pragma once

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

#include "esp_err.h"
#include "camera_signal_probe.h"

#define CAMERA_PROBE_ACK_CAPACITY 112
#define CAMERA_PROBE_ID_GROUPS 3

typedef enum {
    CAMERA_PROBE_PROFILE_BASIC = 0,
    CAMERA_PROBE_PROFILE_WAKE100,
    CAMERA_PROBE_PROFILE_WAKE500,
    CAMERA_PROBE_PROFILE_SOFT10,
    CAMERA_PROBE_PROFILE_SOFT25,
    CAMERA_PROBE_PROFILE_SOFT50,
    CAMERA_PROBE_PROFILE_SWAP10,
    CAMERA_PROBE_PROFILE_SIGNALS,
} camera_probe_profile_t;

typedef struct {
    bool attempted;
    bool bank_write_ack;
    bool bank_write_address_ack;
    bool bank_register_ack;
    bool bank_value_ack;
    bool write_address_ack[4];
    bool register_ack[4];
    bool read_address_ack[4];
    uint8_t read_attempt_mask;
    uint8_t values[4];
    uint8_t value_read_mask;
    uint8_t valid_mask;
    esp_err_t communication_rc;
} camera_probe_id_group_t;

typedef struct {
    camera_probe_profile_t profile;
    uint32_t nominal_scl_hz;
    int wake_delay_ms;
    bool direct_id_attempted;
    bool soft_id_attempted;
    camera_probe_id_group_t soft_id[CAMERA_PROBE_ID_GROUPS];
    bool soft_id_stable;
    bool detected;
    bool detected_attempted;
    camera_signal_probe_report_t signals;
    esp_err_t rc;
    bool cancelled;
    bool scan_started;
    bool scan_complete;
    esp_err_t scan_rc;
    uint8_t ack_addresses[CAMERA_PROBE_ACK_CAPACITY];
    size_t ack_count;
    bool pwdn_sampled;
    int pwdn_level;
    bool reset_sampled;
    int reset_level;
    bool sda_sampled;
    int sda_level;
    bool scl_sampled;
    int scl_level;
    bool id_read_attempted;
    uint8_t id_read_mask;
    uint8_t pid_high;
    uint8_t pid_low;
    uint8_t mid_high;
    uint8_t mid_low;
    bool id_valid;
    bool bank_saved;
    uint8_t saved_bank;
    bool bank_save_attempted;
    bool bank_save_ack[2][3];
    uint8_t bank_save_values[2];
    uint8_t bank_save_value_read_mask;
    uint8_t bank_save_valid_mask;
    uint8_t bank_save_read_attempt_mask;
    esp_err_t bank_save_rc;
    bool bank_restore_attempted;
    bool bank_restore_ok;
    bool bank_restore_ack[3];
    bool bank_restore_read_ack[3];
    esp_err_t bank_restore_rc;
    bool reset_recovery_attempted;
    bool reset_recovery_ok;
    bool cleanup_attempted;
    bool cleanup_ok;
    esp_err_t cleanup_rc;
} camera_probe_report_t;

typedef struct {
    uint8_t *jpeg;
    size_t length;
    uint16_t width;
    uint16_t height;
    uint16_t pid;
    uint8_t ver;
    uint8_t midh;
    uint8_t midl;
    uint32_t fnv1a;
    bool sensor_id_valid;
    bool cancelled;
    esp_err_t capture_rc;
    esp_err_t cleanup_rc;
    const char *stage;
} camera_capture_snapshot_t;

typedef bool (*camera_cancelled_fn_t)(void *context);

typedef enum {
    CAMERA_DIAG_STAGE_IDLE = 0,
    CAMERA_DIAG_STAGE_SCCB,
    CAMERA_DIAG_STAGE_INIT,
    CAMERA_DIAG_STAGE_CAPTURE,
    CAMERA_DIAG_STAGE_VALIDATE,
    CAMERA_DIAG_STAGE_COPY,
    CAMERA_DIAG_STAGE_CLEANUP,
    CAMERA_DIAG_STAGE_READY,
} camera_diag_stage_t;

typedef struct {
    camera_diag_stage_t stage;
    uint32_t internal_free_before_init;
    uint32_t internal_largest_before_init;
    uint32_t dma_free_before_init;
    uint32_t dma_largest_before_init;
} camera_test_preview_diag_t;

typedef struct {
    bool driver_initialized;
    bool warm_standby;
    bool held_frame;
    bool capture_active;
} camera_test_lifecycle_t;

esp_err_t camera_test_info(void);
esp_err_t camera_test_probe(void);
esp_err_t camera_test_probe_with_report(camera_probe_report_t *report);
esp_err_t camera_test_probe_profile(camera_probe_profile_t profile,
                                    camera_probe_report_t *report);
esp_err_t camera_test_capture(void);
esp_err_t camera_test_capture_snapshot(camera_capture_snapshot_t *snapshot);
esp_err_t camera_test_dump(void);
esp_err_t camera_test_off(void);
void camera_test_status(void);
esp_err_t camera_test_owner_init(void);
bool camera_test_owner_take(uint32_t timeout_ms);
void camera_test_owner_give(void);
bool camera_test_is_poisoned(void);
void camera_test_preview_get_diag(camera_test_preview_diag_t *diag);
const char *camera_test_preview_stage_name(camera_diag_stage_t stage);
esp_err_t camera_test_preview_capture_copy(camera_cancelled_fn_t cancelled,
                                           void *cancel_context,
                                           uint8_t **jpeg, size_t *length,
                                           uint16_t *width, uint16_t *height,
                                           uint32_t *fnv1a_out);
esp_err_t camera_test_preview_prepare_standby(camera_cancelled_fn_t cancelled,
                                              void *cancel_context);
void camera_test_preview_get_lifecycle(camera_test_lifecycle_t *state);
