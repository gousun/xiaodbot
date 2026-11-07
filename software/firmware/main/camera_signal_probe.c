#include "camera_signal_probe.h"

#include <string.h>

#include "driver/gpio.h"
#include "driver/pulse_cnt.h"
#include "esp_timer.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "hardware_config.h"

#define SIGNAL_PROBE_WINDOW_US 100000LL
#define SIGNAL_PCNT_HIGH_LIMIT 30000
#define SIGNAL_PCNT_LOW_LIMIT (-30000)
#define SIGNAL_PROBE_UNIT_COUNT 2

typedef struct {
    pcnt_unit_handle_t unit;
    pcnt_channel_handle_t channel;
    bool high_watchpoint;
    bool low_watchpoint;
    bool enabled;
    bool started;
} signal_counter_t;

static void keep_first_error(esp_err_t *slot, esp_err_t err)
{
    if (slot != NULL && *slot == ESP_OK && err != ESP_OK) {
        *slot = err;
    }
}

static void cleanup_counters(signal_counter_t counters[SIGNAL_PROBE_UNIT_COUNT],
                             camera_signal_probe_report_t *report)
{
    for (int i = 0; i < SIGNAL_PROBE_UNIT_COUNT; ++i) {
        if (counters[i].started) {
            esp_err_t err = pcnt_unit_stop(counters[i].unit);
            keep_first_error(&report->cleanup_rc, err);
            if (err == ESP_OK) counters[i].started = false;
        }
    }
    for (int i = 0; i < SIGNAL_PROBE_UNIT_COUNT; ++i) {
        if (counters[i].enabled) {
            esp_err_t err = pcnt_unit_disable(counters[i].unit);
            keep_first_error(&report->cleanup_rc, err);
            if (err == ESP_OK) counters[i].enabled = false;
        }
    }
    for (int i = 0; i < SIGNAL_PROBE_UNIT_COUNT; ++i) {
        if (counters[i].high_watchpoint) {
            esp_err_t err = pcnt_unit_remove_watch_point(counters[i].unit, SIGNAL_PCNT_HIGH_LIMIT);
            keep_first_error(&report->cleanup_rc, err);
            if (err == ESP_OK) counters[i].high_watchpoint = false;
        }
        if (counters[i].low_watchpoint) {
            esp_err_t err = pcnt_unit_remove_watch_point(counters[i].unit, SIGNAL_PCNT_LOW_LIMIT);
            keep_first_error(&report->cleanup_rc, err);
            if (err == ESP_OK) counters[i].low_watchpoint = false;
        }
    }
    for (int i = 0; i < SIGNAL_PROBE_UNIT_COUNT; ++i) {
        if (counters[i].channel != NULL) {
            esp_err_t err = pcnt_del_channel(counters[i].channel);
            keep_first_error(&report->cleanup_rc, err);
            if (err == ESP_OK) counters[i].channel = NULL;
        }
    }
    for (int i = 0; i < SIGNAL_PROBE_UNIT_COUNT; ++i) {
        if (counters[i].unit != NULL) {
            esp_err_t err = pcnt_del_unit(counters[i].unit);
            keep_first_error(&report->cleanup_rc, err);
            if (err == ESP_OK) counters[i].unit = NULL;
        }
    }
}

esp_err_t camera_signal_probe_sample(camera_signal_probe_report_t *report)
{
    if (report == NULL) return ESP_ERR_INVALID_ARG;

    memset(report, 0, sizeof(*report));
    report->rc = ESP_OK;
    report->cleanup_rc = ESP_OK;

    signal_counter_t counters[SIGNAL_PROBE_UNIT_COUNT] = {0};
    const gpio_config_t signal_gpio = {
        .pin_bit_mask = (1ULL << CAMERA_PIN_PCLK) | (1ULL << CAMERA_PIN_VSYNC),
        .mode = GPIO_MODE_INPUT,
        .pull_up_en = GPIO_PULLUP_DISABLE,
        .pull_down_en = GPIO_PULLDOWN_DISABLE,
        .intr_type = GPIO_INTR_DISABLE,
    };

    if (diagnostics_cancelled()) {
        report->rc = ESP_ERR_INVALID_STATE;
        goto cleanup;
    }

    report->rc = gpio_config(&signal_gpio);
    if (report->rc != ESP_OK) goto cleanup;

    for (int i = 0; i < SIGNAL_PROBE_UNIT_COUNT; ++i) {
        if (diagnostics_cancelled()) {
            report->rc = ESP_ERR_INVALID_STATE;
            goto cleanup;
        }

        const pcnt_unit_config_t unit_config = {
            .group_id = 0,
            .low_limit = SIGNAL_PCNT_LOW_LIMIT,
            .high_limit = SIGNAL_PCNT_HIGH_LIMIT,
            .flags.accum_count = true,
        };
        report->rc = pcnt_new_unit(&unit_config, &counters[i].unit);
        if (report->rc != ESP_OK) goto cleanup;

        const pcnt_chan_config_t channel_config = {
            .edge_gpio_num = (i == 0) ? CAMERA_PIN_PCLK : CAMERA_PIN_VSYNC,
            .level_gpio_num = -1,
        };
        report->rc = pcnt_new_channel(counters[i].unit, &channel_config, &counters[i].channel);
        if (report->rc != ESP_OK) goto cleanup;
        report->rc = pcnt_channel_set_edge_action(counters[i].channel,
                                                  PCNT_CHANNEL_EDGE_ACTION_INCREASE,
                                                  PCNT_CHANNEL_EDGE_ACTION_HOLD);
        if (report->rc != ESP_OK) goto cleanup;

        report->rc = pcnt_unit_add_watch_point(counters[i].unit, SIGNAL_PCNT_HIGH_LIMIT);
        if (report->rc != ESP_OK) goto cleanup;
        counters[i].high_watchpoint = true;
        report->rc = pcnt_unit_add_watch_point(counters[i].unit, SIGNAL_PCNT_LOW_LIMIT);
        if (report->rc != ESP_OK) goto cleanup;
        counters[i].low_watchpoint = true;
    }

    for (int i = 0; i < SIGNAL_PROBE_UNIT_COUNT; ++i) {
        if (diagnostics_cancelled()) {
            report->rc = ESP_ERR_INVALID_STATE;
            goto cleanup;
        }
        report->rc = pcnt_unit_enable(counters[i].unit);
        if (report->rc != ESP_OK) goto cleanup;
        counters[i].enabled = true;
        report->rc = pcnt_unit_clear_count(counters[i].unit);
        if (report->rc != ESP_OK) goto cleanup;
    }

    if (diagnostics_cancelled()) {
        report->rc = ESP_ERR_INVALID_STATE;
        goto cleanup;
    }

    const int64_t window_start_us = esp_timer_get_time();
    for (int i = 0; i < SIGNAL_PROBE_UNIT_COUNT; ++i) {
        report->rc = pcnt_unit_start(counters[i].unit);
        if (report->rc != ESP_OK) goto cleanup;
        counters[i].started = true;
    }

    const int64_t window_end_us = window_start_us + SIGNAL_PROBE_WINDOW_US;
    const TickType_t poll_ticks = (pdMS_TO_TICKS(1) > 0) ? pdMS_TO_TICKS(1) : 1;
    while (esp_timer_get_time() < window_end_us) {
        if (diagnostics_cancelled()) {
            report->rc = ESP_ERR_INVALID_STATE;
            break;
        }
        vTaskDelay(poll_ticks);
    }

    for (int i = 0; i < SIGNAL_PROBE_UNIT_COUNT; ++i) {
        if (counters[i].started) {
            esp_err_t err = pcnt_unit_stop(counters[i].unit);
            keep_first_error(&report->cleanup_rc, err);
            if (err == ESP_OK) counters[i].started = false;
            keep_first_error(&report->rc, err);
        }
    }
    const int64_t window_actual_us = esp_timer_get_time() - window_start_us;
    if (window_actual_us > 0) {
        report->window_ms = (uint32_t)((window_actual_us + 500) / 1000);
    }

    if (report->rc == ESP_OK && diagnostics_cancelled()) {
        report->rc = ESP_ERR_INVALID_STATE;
    }
    if (report->rc == ESP_OK) {
        int pclk_edges = 0;
        int vsync_edges = 0;
        esp_err_t read_rc = pcnt_unit_get_count(counters[0].unit, &pclk_edges);
        if (read_rc == ESP_OK) {
            read_rc = pcnt_unit_get_count(counters[1].unit, &vsync_edges);
        }
        if (read_rc != ESP_OK) {
            report->rc = read_rc;
        } else if (pclk_edges < 0 || vsync_edges < 0) {
            report->rc = ESP_FAIL;
        } else if (diagnostics_cancelled()) {
            report->rc = ESP_ERR_INVALID_STATE;
        } else {
            report->pclk_edges = pclk_edges;
            report->vsync_edges = vsync_edges;
            report->sampled = true;
        }
    }

cleanup:
    cleanup_counters(counters, report);
    return report->rc;
}
