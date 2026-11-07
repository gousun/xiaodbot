#include "camera_preview.h"

#include <stdio.h>
#include <stdatomic.h>
#include <stdlib.h>
#include <string.h>

#include "camera_test.h"
#include "device_control.h"
#include "esp_heap_caps.h"
#include "esp_timer.h"
#include "freertos/FreeRTOS.h"
#include "freertos/semphr.h"
#include "freertos/task.h"
#include "task_layout.h"
#include "voice_service.h"
#include "wake_service.h"

#define PREVIEW_TASK_STACK_BYTES 6144
#define PREVIEW_TASK_PRIORITY 2
#define PREVIEW_INTERVAL_MS 500
#define PREVIEW_POLL_MS 50
#define PREVIEW_IDLE_STOP_MS 30000

static SemaphoreHandle_t s_lock;
static SemaphoreHandle_t s_wake;
static SemaphoreHandle_t s_worker_stopped;
static TaskHandle_t s_task;
static camera_preview_state_t s_state = CAMERA_PREVIEW_STOPPED;
static bool s_requested;
static bool s_warm_requested;
static bool s_hard_release_requested;
static bool s_hard_release_latched;
static bool s_session_valid;
static _Atomic bool s_owner_held;
static uint32_t s_session_generation;
static uint32_t s_preview_generation;
static uint8_t *s_latest_jpeg;
static size_t s_latest_length;
static uint16_t s_latest_width;
static uint16_t s_latest_height;
static uint32_t s_latest_sequence;
static uint32_t s_latest_fnv1a;
static int64_t s_latest_captured_us;
static int64_t s_last_frame_request_us;
static uint32_t s_dropped_frames;
static esp_err_t s_last_error = ESP_OK;
static esp_err_t s_cleanup_error = ESP_OK;
static _Atomic bool s_forced_stop;
static _Atomic bool s_session_valid_atomic;
static _Atomic uint32_t s_session_generation_atomic;
static _Atomic uint32_t s_preview_generation_atomic;

static bool priority_work_active(void);

static bool preview_cancelled(void *context)
{
    (void)context;
    if (s_lock == NULL || xSemaphoreTake(s_lock, pdMS_TO_TICKS(10)) != pdTRUE) return true;
    const bool stop = !s_requested || !s_session_valid ||
                      s_preview_generation != s_session_generation ||
                      atomic_load_explicit(&s_forced_stop, memory_order_acquire) ||
                      !atomic_load_explicit(&s_session_valid_atomic, memory_order_acquire) ||
                      atomic_load_explicit(&s_preview_generation_atomic, memory_order_relaxed) !=
                          atomic_load_explicit(&s_session_generation_atomic, memory_order_relaxed);
    xSemaphoreGive(s_lock);
    return stop || priority_work_active();
}

static bool output_priority_work_active(void)
{
    if (device_control_is_manual_mode() || device_control_motion_active() ||
        device_control_camera_exclusive_active()) return true;
    bool voice_busy = false;
    char phase[20] = {0};
    voice_service_get_status(&voice_busy, NULL, phase, sizeof(phase));
    voice_stream_status_t stream = {0};
    voice_service_get_stream_status(&stream);
    /* Microphone capture shares the camera stream. Playback owns network and
     * DMA bandwidth until its stream has fully drained. */
    if (stream.active) return true;
    if (!voice_busy) return false;
    return strcmp(phase,"capturing") != 0 &&
           strcmp(phase,"capturing_stream") != 0 &&
           strcmp(phase,"capturing_auto") != 0;
}

static bool priority_work_active(void)
{
    if (output_priority_work_active()) return true;
    /* Trial firmware is wake-only: no valid lease means wake detection owns the camera budget. */
    return !wake_service_conversation_lease_active();
}

static bool preview_standby_cancelled(void *context)
{
    (void)context;
    if (s_lock == NULL || xSemaphoreTake(s_lock, pdMS_TO_TICKS(10)) != pdTRUE) return true;
    const bool stop = !s_warm_requested || s_hard_release_requested;
    xSemaphoreGive(s_lock);
    /* A parked camera may prepare a held frame without a wake lease, but
     * never compete with active motors, audio, or an actual diagnostic job. */
    return stop || output_priority_work_active();
}

static void signal_worker_stopped(void)
{
    if (s_worker_stopped != NULL) (void)xSemaphoreGive(s_worker_stopped);
}

static void clear_latest_locked(void)
{
    uint8_t *old = s_latest_jpeg;
    s_latest_jpeg = NULL;
    s_latest_length = 0;
    s_latest_width = 0;
    s_latest_height = 0;
    s_latest_fnv1a = 0;
    s_latest_captured_us = 0;
    if (old != NULL) heap_caps_free(old);
}

static void publish_frame(uint8_t *jpeg, size_t length, uint16_t width,
                          uint16_t height, uint32_t fnv1a)
{
    if (xSemaphoreTake(s_lock, pdMS_TO_TICKS(20)) != pdTRUE) {
        heap_caps_free(jpeg);
        return;
    }
    if (!s_requested || !s_session_valid || s_preview_generation != s_session_generation ||
        atomic_load_explicit(&s_forced_stop, memory_order_acquire) ||
        atomic_load_explicit(&s_preview_generation_atomic, memory_order_relaxed) !=
            atomic_load_explicit(&s_session_generation_atomic, memory_order_relaxed) ||
        !atomic_load_explicit(&s_session_valid_atomic, memory_order_acquire)) {
        heap_caps_free(jpeg);
        xSemaphoreGive(s_lock);
        return;
    }
    uint8_t *old = s_latest_jpeg;
    if (old != NULL) s_dropped_frames++;
    s_latest_jpeg = jpeg;
    s_latest_length = length;
    s_latest_width = width;
    s_latest_height = height;
    s_latest_fnv1a = fnv1a;
    s_latest_captured_us = esp_timer_get_time();
    s_latest_sequence++;
    s_state = CAMERA_PREVIEW_RUNNING;
    s_last_error = ESP_OK;
    xSemaphoreGive(s_lock);
    if (old != NULL) heap_caps_free(old);
}

static esp_err_t release_camera(void)
{
    if (!s_owner_held) return ESP_OK;
    esp_err_t err = camera_test_off();
    if (err == ESP_OK && camera_test_is_poisoned()) err = ESP_ERR_INVALID_STATE;
    if (err == ESP_OK) {
        s_owner_held = false;
        camera_test_owner_give();
    }
    return err;
}

static void set_worker_state(camera_preview_state_t state, esp_err_t err)
{
    if (xSemaphoreTake(s_lock, pdMS_TO_TICKS(20)) != pdTRUE) return;
    s_state = state;
    if (err != ESP_OK) s_last_error = err;
    xSemaphoreGive(s_lock);
}

static bool want_preview(void)
{
    if (xSemaphoreTake(s_lock, pdMS_TO_TICKS(10)) != pdTRUE) return false;
    const bool wanted = s_requested && s_session_valid &&
                        s_preview_generation == s_session_generation &&
                        atomic_load_explicit(&s_session_valid_atomic, memory_order_acquire) &&
                        s_preview_generation == atomic_load_explicit(
                            &s_session_generation_atomic, memory_order_relaxed) &&
                        !atomic_load_explicit(&s_forced_stop, memory_order_acquire);
    xSemaphoreGive(s_lock);
    return wanted;
}

static void preview_worker(void *argument)
{
    (void)argument;
    int64_t next_capture_us = 0;
    for (;;) {
        bool warm_requested = false;
        bool hard_release = false;
        if (xSemaphoreTake(s_lock, pdMS_TO_TICKS(20)) == pdTRUE) {
            warm_requested = s_warm_requested;
            hard_release = s_hard_release_requested;
            xSemaphoreGive(s_lock);
        }

        if (hard_release) {
            if (xSemaphoreTake(s_lock, pdMS_TO_TICKS(20)) == pdTRUE) {
                clear_latest_locked();
                xSemaphoreGive(s_lock);
            }
            const esp_err_t cleanup = release_camera();
            if (xSemaphoreTake(s_lock, pdMS_TO_TICKS(20)) == pdTRUE) {
                s_hard_release_requested = false;
                s_cleanup_error = cleanup;
                s_state = cleanup == ESP_OK ? CAMERA_PREVIEW_STOPPED : CAMERA_PREVIEW_ERROR;
                if (cleanup != ESP_OK) s_last_error = cleanup;
                xSemaphoreGive(s_lock);
            }
            signal_worker_stopped();
            (void)xSemaphoreTake(s_wake, pdMS_TO_TICKS(PREVIEW_POLL_MS));
            continue;
        }

        if (!warm_requested) {
            if (s_owner_held) {
                set_worker_state(CAMERA_PREVIEW_ERROR,
                                 s_cleanup_error != ESP_OK ? s_cleanup_error : ESP_ERR_INVALID_STATE);
            } else {
                set_worker_state(CAMERA_PREVIEW_STOPPED, ESP_OK);
            }
            signal_worker_stopped();
            (void)xSemaphoreTake(s_wake, pdMS_TO_TICKS(PREVIEW_POLL_MS));
            continue;
        }

        if (!s_owner_held) {
            if (!camera_test_owner_take(0)) {
                set_worker_state(CAMERA_PREVIEW_PAUSED, ESP_OK);
                (void)xSemaphoreTake(s_wake, pdMS_TO_TICKS(PREVIEW_POLL_MS));
                continue;
            }
            s_owner_held = true;
            next_capture_us = 0;
        }

        if (output_priority_work_active()) {
            set_worker_state(CAMERA_PREVIEW_PAUSED, ESP_OK);
            signal_worker_stopped();
            (void)xSemaphoreTake(s_wake, pdMS_TO_TICKS(PREVIEW_POLL_MS));
            continue;
        }

        camera_test_lifecycle_t lifecycle = {0};
        camera_test_preview_get_lifecycle(&lifecycle);
        esp_err_t camera_err = ESP_OK;
        if (!lifecycle.driver_initialized || !lifecycle.held_frame) {
            camera_err = camera_test_preview_prepare_standby(preview_standby_cancelled, NULL);
        }
        if (camera_err != ESP_OK) {
            if (preview_standby_cancelled(NULL) && !camera_test_is_poisoned()) {
                set_worker_state(CAMERA_PREVIEW_PAUSED, ESP_OK);
                signal_worker_stopped();
                (void)xSemaphoreTake(s_wake, pdMS_TO_TICKS(PREVIEW_POLL_MS));
                continue;
            }
            const esp_err_t cleanup = release_camera();
            if (xSemaphoreTake(s_lock, pdMS_TO_TICKS(20)) == pdTRUE) {
                s_warm_requested = false;
                s_requested = false;
                s_cleanup_error = cleanup;
                s_last_error = camera_err;
                s_state = CAMERA_PREVIEW_ERROR;
                clear_latest_locked();
                xSemaphoreGive(s_lock);
            }
            signal_worker_stopped();
            (void)xSemaphoreTake(s_wake, pdMS_TO_TICKS(PREVIEW_POLL_MS));
            continue;
        }

        const bool active_request = want_preview();
        if (!active_request || priority_work_active()) {
            if (active_request && priority_work_active()) {
                if (xSemaphoreTake(s_lock, pdMS_TO_TICKS(20)) == pdTRUE) {
                    clear_latest_locked();
                    s_state = CAMERA_PREVIEW_PAUSED;
                    xSemaphoreGive(s_lock);
                }
            } else {
                set_worker_state(CAMERA_PREVIEW_WARM_STANDBY, ESP_OK);
            }
            signal_worker_stopped();
            (void)xSemaphoreTake(s_wake, pdMS_TO_TICKS(PREVIEW_POLL_MS));
            continue;
        }

        if (xSemaphoreTake(s_lock, pdMS_TO_TICKS(10)) == pdTRUE) {
            const int64_t idle_us = esp_timer_get_time() - s_last_frame_request_us;
            xSemaphoreGive(s_lock);
            if (idle_us >= (int64_t)PREVIEW_IDLE_STOP_MS * 1000) {
                (void)camera_preview_stop();
                continue;
            }
        }

        const int64_t now_us = esp_timer_get_time();
        if (next_capture_us > now_us) {
            (void)xSemaphoreTake(s_wake, pdMS_TO_TICKS(PREVIEW_POLL_MS));
            continue;
        }

        uint8_t *jpeg = NULL;
        size_t length = 0;
        uint16_t width = 0;
        uint16_t height = 0;
        uint32_t fnv1a = 0;
        const esp_err_t capture = camera_test_preview_capture_copy(
            preview_cancelled, NULL, &jpeg, &length, &width, &height, &fnv1a);
        if (capture == ESP_OK) {
            publish_frame(jpeg, length, width, height, fnv1a);
            next_capture_us = now_us + (int64_t)PREVIEW_INTERVAL_MS * 1000;
            continue;
        }
        if (jpeg != NULL) heap_caps_free(jpeg);
        if (preview_cancelled(NULL)) {
            if (xSemaphoreTake(s_lock, pdMS_TO_TICKS(20)) == pdTRUE) {
                clear_latest_locked();
                xSemaphoreGive(s_lock);
            }
            continue;
        }

        const esp_err_t cleanup = release_camera();
        if (xSemaphoreTake(s_lock, pdMS_TO_TICKS(20)) == pdTRUE) {
            s_warm_requested = false;
            s_requested = false;
            s_cleanup_error = cleanup;
            s_last_error = capture != ESP_OK ? capture : cleanup;
            s_state = CAMERA_PREVIEW_ERROR;
            clear_latest_locked();
            xSemaphoreGive(s_lock);
        }
        signal_worker_stopped();
        (void)xSemaphoreTake(s_wake, pdMS_TO_TICKS(PREVIEW_POLL_MS));
    }
}

esp_err_t camera_preview_init(void)
{
    if (s_task != NULL) return ESP_OK;
    if (s_lock == NULL) s_lock = xSemaphoreCreateMutex();
    if (s_wake == NULL) s_wake = xSemaphoreCreateBinary();
    if (s_worker_stopped == NULL) s_worker_stopped = xSemaphoreCreateBinary();
    if (s_lock == NULL || s_wake == NULL || s_worker_stopped == NULL) return ESP_ERR_NO_MEM;
    if (camera_test_owner_init() != ESP_OK) return ESP_ERR_NO_MEM;
    if (xTaskCreatePinnedToCore(preview_worker, "camera_preview", PREVIEW_TASK_STACK_BYTES,
                                NULL, PREVIEW_TASK_PRIORITY, &s_task,
                                SPHERIBOT_CORE_NETWORK) != pdPASS) {
        s_task = NULL;
        return ESP_ERR_NO_MEM;
    }
    return ESP_OK;
}

bool camera_preview_available(void)
{
    return s_task != NULL;
}

esp_err_t camera_preview_start(uint32_t session_generation)
{
    if (camera_preview_init() != ESP_OK) return ESP_ERR_NO_MEM;
    if (xSemaphoreTake(s_lock, pdMS_TO_TICKS(50)) != pdTRUE) return ESP_ERR_TIMEOUT;
    s_session_generation = atomic_load_explicit(&s_session_generation_atomic,
                                                 memory_order_relaxed);
    s_session_valid = atomic_load_explicit(&s_session_valid_atomic, memory_order_acquire);
    if (!s_session_valid || s_session_generation != session_generation) {
        xSemaphoreGive(s_lock);
        return ESP_ERR_INVALID_STATE;
    }
    if (s_state == CAMERA_PREVIEW_STOPPING) {
        xSemaphoreGive(s_lock);
        return ESP_ERR_INVALID_STATE;
    }
    if (s_state == CAMERA_PREVIEW_ERROR) {
        /* A capture error is retryable only after a confirmed clean driver
         * release. A failed deinit poisons ownership and must remain sticky. */
        if (s_cleanup_error != ESP_OK) {
            const esp_err_t err = s_cleanup_error;
            xSemaphoreGive(s_lock);
            return err;
        }
        clear_latest_locked();
    }
    if (s_requested && s_preview_generation == session_generation &&
        (s_state == CAMERA_PREVIEW_STARTING || s_state == CAMERA_PREVIEW_RUNNING ||
         s_state == CAMERA_PREVIEW_PAUSED)) {
        xSemaphoreGive(s_lock);
        return ESP_OK;
    }
    s_preview_generation = session_generation;
    atomic_store_explicit(&s_preview_generation_atomic, session_generation, memory_order_relaxed);
    atomic_store_explicit(&s_forced_stop, false, memory_order_release);
    s_warm_requested = true;
    s_hard_release_requested = false;
    s_hard_release_latched = false;
    s_last_error = ESP_OK;
    s_cleanup_error = ESP_OK;
    s_requested = true;
    s_state = CAMERA_PREVIEW_STARTING;
    s_last_error = ESP_OK;
    s_cleanup_error = ESP_OK;
    s_last_frame_request_us = esp_timer_get_time();
    xSemaphoreGive(s_lock);
    (void)xSemaphoreGive(s_wake);
    return ESP_OK;
}

esp_err_t camera_preview_stop(void)
{
    if (s_lock == NULL) return ESP_OK;
    if (xSemaphoreTake(s_lock, pdMS_TO_TICKS(50)) != pdTRUE) return ESP_ERR_TIMEOUT;
    const bool active = s_state != CAMERA_PREVIEW_STOPPED || s_requested || s_owner_held;
    s_requested = false;
    atomic_store_explicit(&s_forced_stop, true, memory_order_release);
    clear_latest_locked();
    if (active) s_state = CAMERA_PREVIEW_STOPPING;
    xSemaphoreGive(s_lock);
    if (active && s_wake != NULL) (void)xSemaphoreGive(s_wake);
    return ESP_OK;
}

esp_err_t camera_preview_stop_and_wait(uint32_t timeout_ms)
{
    if (s_lock == NULL) return ESP_OK;
    while (xSemaphoreTake(s_worker_stopped, 0) == pdTRUE) {}
    if (xSemaphoreTake(s_lock, pdMS_TO_TICKS(50)) != pdTRUE) return ESP_ERR_TIMEOUT;
    s_requested = false;
    s_warm_requested = false;
    s_hard_release_requested = true;
    s_hard_release_latched = true;
    atomic_store_explicit(&s_forced_stop, true, memory_order_release);
    clear_latest_locked();
    if (s_state != CAMERA_PREVIEW_STOPPED) s_state = CAMERA_PREVIEW_STOPPING;
    xSemaphoreGive(s_lock);
    if (s_wake != NULL) (void)xSemaphoreGive(s_wake);
    const TickType_t deadline = xTaskGetTickCount() + pdMS_TO_TICKS(timeout_ms);
    for (;;) {
        if (xSemaphoreTake(s_lock, pdMS_TO_TICKS(20)) == pdTRUE) {
            const camera_preview_state_t state = s_state;
            const bool held = s_owner_held;
            const esp_err_t cleanup = s_cleanup_error;
            xSemaphoreGive(s_lock);
            if (!held && (state == CAMERA_PREVIEW_STOPPED || state == CAMERA_PREVIEW_ERROR)) {
                return cleanup;
            }
            if (state == CAMERA_PREVIEW_ERROR && cleanup != ESP_OK) return cleanup;
        }
        if (xTaskGetTickCount() >= deadline) return ESP_ERR_TIMEOUT;
        (void)xSemaphoreTake(s_worker_stopped, pdMS_TO_TICKS(20));
    }
}

esp_err_t camera_preview_park_and_wait(uint32_t timeout_ms)
{
    if (s_lock == NULL) return ESP_OK;
    while (xSemaphoreTake(s_worker_stopped, 0) == pdTRUE) {}
    if (xSemaphoreTake(s_lock, pdMS_TO_TICKS(50)) != pdTRUE) return ESP_ERR_TIMEOUT;
    s_requested = false;
    atomic_store_explicit(&s_forced_stop, true, memory_order_release);
    clear_latest_locked();
    if (!s_hard_release_latched) s_warm_requested = true;
    if (s_owner_held) s_state = CAMERA_PREVIEW_STOPPING;
    xSemaphoreGive(s_lock);
    if (s_wake != NULL) (void)xSemaphoreGive(s_wake);
    const TickType_t deadline = xTaskGetTickCount() + pdMS_TO_TICKS(timeout_ms);
    for (;;) {
        camera_test_lifecycle_t lifecycle = {0};
        camera_test_preview_get_lifecycle(&lifecycle);
        if (xSemaphoreTake(s_lock, pdMS_TO_TICKS(20)) == pdTRUE) {
            const camera_preview_state_t state = s_state;
            const bool owner_held = s_owner_held;
            const esp_err_t cleanup = s_cleanup_error;
            xSemaphoreGive(s_lock);
            if (!owner_held && !lifecycle.driver_initialized) return ESP_OK;
            if (owner_held && lifecycle.driver_initialized && lifecycle.held_frame &&
                !lifecycle.capture_active && (state == CAMERA_PREVIEW_WARM_STANDBY ||
                                               state == CAMERA_PREVIEW_PAUSED ||
                                               state == CAMERA_PREVIEW_ERROR)) {
                return state == CAMERA_PREVIEW_ERROR ? cleanup : ESP_OK;
            }
            if (state == CAMERA_PREVIEW_ERROR && cleanup != ESP_OK) return cleanup;
        }
        if (xTaskGetTickCount() >= deadline) return ESP_ERR_TIMEOUT;
        (void)xSemaphoreTake(s_worker_stopped, pdMS_TO_TICKS(20));
    }
}

esp_err_t camera_preview_prepare_standby(uint32_t timeout_ms)
{
    if (camera_preview_init() != ESP_OK) return ESP_ERR_NO_MEM;
    if (xSemaphoreTake(s_lock, pdMS_TO_TICKS(50)) != pdTRUE) return ESP_ERR_TIMEOUT;
    s_hard_release_latched = false;
    s_hard_release_requested = false;
    s_warm_requested = true;
    s_requested = false;
    s_last_error = ESP_OK;
    s_cleanup_error = ESP_OK;
    if (s_state == CAMERA_PREVIEW_ERROR) s_state = CAMERA_PREVIEW_STARTING;
    atomic_store_explicit(&s_forced_stop, true, memory_order_release);
    xSemaphoreGive(s_lock);
    if (s_wake != NULL) (void)xSemaphoreGive(s_wake);
    const TickType_t deadline = xTaskGetTickCount() + pdMS_TO_TICKS(timeout_ms);
    for (;;) {
        camera_test_lifecycle_t lifecycle = {0};
        camera_test_preview_get_lifecycle(&lifecycle);
        if (xSemaphoreTake(s_lock, pdMS_TO_TICKS(20)) == pdTRUE) {
            const camera_preview_state_t state = s_state;
            const esp_err_t error = s_last_error;
            xSemaphoreGive(s_lock);
            if (state == CAMERA_PREVIEW_ERROR) return error == ESP_OK ? ESP_FAIL : error;
            if (lifecycle.driver_initialized && lifecycle.warm_standby &&
                lifecycle.held_frame && !lifecycle.capture_active &&
                state == CAMERA_PREVIEW_WARM_STANDBY) return ESP_OK;
        }
        if (xTaskGetTickCount() >= deadline) return ESP_ERR_TIMEOUT;
        vTaskDelay(pdMS_TO_TICKS(20));
    }
}

void camera_preview_session_changed(uint32_t session_generation, bool valid)
{
    atomic_store_explicit(&s_session_generation_atomic, session_generation, memory_order_relaxed);
    atomic_store_explicit(&s_session_valid_atomic, valid, memory_order_release);
    const bool changed = !valid ||
        atomic_load_explicit(&s_preview_generation_atomic, memory_order_relaxed) != session_generation;
    if (changed) atomic_store_explicit(&s_forced_stop, true, memory_order_release);
    if (s_lock != NULL && xSemaphoreTake(s_lock, 0) == pdTRUE) {
        s_session_generation = session_generation;
        s_session_valid = valid;
        if (changed && s_requested) {
            s_requested = false;
            s_state = CAMERA_PREVIEW_STOPPING;
            clear_latest_locked();
        }
        xSemaphoreGive(s_lock);
    }
    if (changed && s_wake != NULL) (void)xSemaphoreGive(s_wake);
}

void camera_preview_get_status(camera_preview_status_t *status)
{
    if (status == NULL) return;
    memset(status, 0, sizeof(*status));
    camera_test_preview_diag_t diag = {0};
    camera_test_preview_get_diag(&diag);
    camera_test_lifecycle_t lifecycle = {0};
    camera_test_preview_get_lifecycle(&lifecycle);
    status->camera_init_stage = diag.stage;
    status->internal_free_before_init = diag.internal_free_before_init;
    status->internal_largest_before_init = diag.internal_largest_before_init;
    status->dma_free_before_init = diag.dma_free_before_init;
    status->dma_largest_before_init = diag.dma_largest_before_init;
    status->driver_initialized = lifecycle.driver_initialized;
    status->warm_standby = lifecycle.warm_standby;
    status->held_frame = lifecycle.held_frame;
    status->capture_active = lifecycle.capture_active;
    if (s_lock == NULL || xSemaphoreTake(s_lock, pdMS_TO_TICKS(20)) != pdTRUE) {
        status->state = CAMERA_PREVIEW_ERROR;
        status->last_error = ESP_ERR_TIMEOUT;
        return;
    }
    status->state = atomic_load_explicit(&s_forced_stop, memory_order_acquire) &&
                    s_state != CAMERA_PREVIEW_STOPPED && s_state != CAMERA_PREVIEW_ERROR &&
                    s_state != CAMERA_PREVIEW_WARM_STANDBY
                        ? CAMERA_PREVIEW_STOPPING : s_state;
    const bool session_current = !atomic_load_explicit(&s_forced_stop, memory_order_acquire) &&
        atomic_load_explicit(&s_session_valid_atomic, memory_order_acquire) &&
        atomic_load_explicit(&s_preview_generation_atomic, memory_order_relaxed) ==
            atomic_load_explicit(&s_session_generation_atomic, memory_order_relaxed);
    status->requested = s_requested && session_current;
    status->frame_ready = session_current && s_latest_jpeg != NULL;
    status->sequence = session_current ? s_latest_sequence : 0;
    status->width = status->frame_ready ? s_latest_width : 0;
    status->height = status->frame_ready ? s_latest_height : 0;
    status->frame_bytes = status->frame_ready
                              ? (s_latest_length > UINT32_MAX ? UINT32_MAX : (uint32_t)s_latest_length)
                              : 0;
    status->dropped_frames = s_dropped_frames;
    status->last_error = s_last_error;
    if (status->frame_ready && s_latest_captured_us > 0) {
        const int64_t age_ms = (esp_timer_get_time() - s_latest_captured_us) / 1000;
        status->frame_age_ms = age_ms > UINT32_MAX ? UINT32_MAX : (uint32_t)age_ms;
    }
    xSemaphoreGive(s_lock);
}

esp_err_t camera_preview_copy_frame(uint8_t **jpeg, size_t *length,
                                    uint16_t *width, uint16_t *height,
                                    uint32_t *sequence, uint32_t *age_ms,
                                    uint32_t *fnv1a_out)
{
    if (jpeg == NULL || length == NULL || width == NULL || height == NULL ||
        sequence == NULL || age_ms == NULL || fnv1a_out == NULL) return ESP_ERR_INVALID_ARG;
    *jpeg = NULL;
    *length = 0;
    /* Do not serve stale imagery once higher-priority audio/control takes over.
     * This check is deliberately outside the cache mutex to preserve lock order. */
    if (priority_work_active()) return ESP_ERR_INVALID_STATE;
    if (atomic_load_explicit(&s_forced_stop, memory_order_acquire)) return ESP_ERR_INVALID_STATE;
    if (s_lock == NULL || xSemaphoreTake(s_lock, pdMS_TO_TICKS(50)) != pdTRUE) {
        return ESP_ERR_TIMEOUT;
    }
    if (atomic_load_explicit(&s_forced_stop, memory_order_acquire) ||
        !atomic_load_explicit(&s_session_valid_atomic, memory_order_acquire) ||
        atomic_load_explicit(&s_preview_generation_atomic, memory_order_relaxed) !=
            atomic_load_explicit(&s_session_generation_atomic, memory_order_relaxed) ||
        s_state != CAMERA_PREVIEW_RUNNING || s_latest_jpeg == NULL) {
        const esp_err_t err = s_state == CAMERA_PREVIEW_STARTING ||
                              s_state == CAMERA_PREVIEW_RUNNING
                                  ? ESP_ERR_NOT_FOUND : ESP_ERR_INVALID_STATE;
        xSemaphoreGive(s_lock);
        return err;
    }
    uint8_t *copy = heap_caps_malloc(s_latest_length, MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);
    if (copy == NULL) copy = malloc(s_latest_length);
    if (copy == NULL) {
        xSemaphoreGive(s_lock);
        return ESP_ERR_NO_MEM;
    }
    memcpy(copy, s_latest_jpeg, s_latest_length);
    if (atomic_load_explicit(&s_forced_stop, memory_order_acquire) ||
        atomic_load_explicit(&s_preview_generation_atomic, memory_order_relaxed) !=
            atomic_load_explicit(&s_session_generation_atomic, memory_order_relaxed)) {
        heap_caps_free(copy);
        xSemaphoreGive(s_lock);
        return ESP_ERR_INVALID_STATE;
    }
    *jpeg = copy;
    *length = s_latest_length;
    *width = s_latest_width;
    *height = s_latest_height;
    *sequence = s_latest_sequence;
    const int64_t age = (esp_timer_get_time() - s_latest_captured_us) / 1000;
    *age_ms = age > UINT32_MAX ? UINT32_MAX : (uint32_t)age;
    *fnv1a_out = s_latest_fnv1a;
    s_last_frame_request_us = esp_timer_get_time();
    xSemaphoreGive(s_lock);
    return ESP_OK;
}

const char *camera_preview_state_name(camera_preview_state_t state)
{
    switch (state) {
    case CAMERA_PREVIEW_STOPPED: return "stopped";
    case CAMERA_PREVIEW_STARTING: return "starting";
    case CAMERA_PREVIEW_RUNNING: return "running";
    case CAMERA_PREVIEW_PAUSED: return "paused";
    case CAMERA_PREVIEW_STOPPING: return "stopping";
    case CAMERA_PREVIEW_ERROR: return "error";
    case CAMERA_PREVIEW_WARM_STANDBY: return "warm_standby";
    default: return "error";
    }
}
