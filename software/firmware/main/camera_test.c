#include "camera_test.h"

#include <stdbool.h>
#include <stdatomic.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>

#include "driver/i2c_master.h"
#include "driver/gpio.h"
#include "esp_camera.h"
#include "esp_cache.h"
#include "esp_err.h"
#include "esp_heap_caps.h"
#include "esp_psram.h"
#include "esp_rom_sys.h"
#include "esp_timer.h"
#include "sdkconfig.h"
#include "freertos/FreeRTOS.h"
#include "freertos/semphr.h"
#include "freertos/task.h"
#include "hardware_config.h"

#define CAMERA_CAPTURE_TIMEOUT_MS 4000
#define CAMERA_PROBE_TIMEOUT_MS 50
#define CAMERA_PROBE_FIRST_ADDRESS 0x08
#define CAMERA_PROBE_LAST_ADDRESS 0x77
#define OV2640_SCCB_ADDRESS 0x30
#define CAMERA_SCCB_WRITE_MAX_ATTEMPTS 5U

#if CONFIG_CAMERA_PSRAM_DMA
#define CAMERA_PSRAM_DMA_TEXT "enabled"
#else
#define CAMERA_PSRAM_DMA_TEXT "disabled"
#endif

_Static_assert(CAMERA_SCCB_FREQUENCY_HZ == CONFIG_SCCB_CLK_FREQ,
               "camera SCCB probe and driver clock settings must match");

static i2c_master_bus_handle_t s_sccb_bus;
static i2c_master_dev_handle_t s_probe_device;
static camera_fb_t *s_frame;
static camera_fb_t *s_idle_frame;
static _Atomic bool s_driver_ready;
static _Atomic bool s_warm_standby;
static _Atomic bool s_capture_active;
static bool s_camera_poisoned;
static bool s_deinit_failed;
static esp_err_t s_last_error = ESP_OK;
static SemaphoreHandle_t s_camera_owner_mutex;
static camera_cancelled_fn_t s_cancelled_fn;
static void *s_cancel_context;
static portMUX_TYPE s_preview_diag_mux = portMUX_INITIALIZER_UNLOCKED;
static camera_test_preview_diag_t s_preview_diag = {0};
static camera_diag_stage_t s_preview_failed_stage = CAMERA_DIAG_STAGE_IDLE;
static _Atomic(TaskHandle_t) s_camera_init_owner;
static _Atomic bool s_camera_init_scope;

static bool camera_operation_cancelled(void);
static esp_err_t camera_init_if_needed(void);

extern int __real_SCCB_Write(uint8_t slv_addr, uint8_t reg, uint8_t data);

int __wrap_SCCB_Write(uint8_t slv_addr, uint8_t reg, uint8_t data)
{
    if (!atomic_load_explicit(&s_camera_init_scope, memory_order_acquire) ||
        atomic_load_explicit(&s_camera_init_owner, memory_order_acquire) != xTaskGetCurrentTaskHandle() ||
        slv_addr != OV2640_SCCB_ADDRESS) {
        return __real_SCCB_Write(slv_addr, reg, data);
    }

    int result = __real_SCCB_Write(slv_addr, reg, data);
    if (result == 0) return 0;

    for (unsigned attempt = 2; attempt <= CAMERA_SCCB_WRITE_MAX_ATTEMPTS; ++attempt) {
        if (camera_operation_cancelled()) {
            printf("CAMERA_SCCB_RETRY cancelled addr=0x%02X reg=0x%02X attempts=%u\n",
                   slv_addr, reg, attempt - 1);
            return -1;
        }
        if (s_sccb_bus == NULL) {
            printf("CAMERA_SCCB_BUS_RESET failed addr=0x%02X reg=0x%02X attempt=%u error=%d\n",
                   slv_addr, reg, attempt, (int)ESP_ERR_INVALID_STATE);
            return ESP_ERR_INVALID_STATE;
        }
        const esp_err_t reset_err = i2c_master_bus_reset(s_sccb_bus);
        if (reset_err != ESP_OK) {
            printf("CAMERA_SCCB_BUS_RESET failed addr=0x%02X reg=0x%02X attempt=%u error=%d\n",
                   slv_addr, reg, attempt, (int)reset_err);
            return reset_err;
        }
        printf("CAMERA_SCCB_BUS_RESET ok addr=0x%02X reg=0x%02X attempt=%u\n",
               slv_addr, reg, attempt);
        vTaskDelay(attempt - 1);
        if (camera_operation_cancelled()) {
            printf("CAMERA_SCCB_RETRY cancelled addr=0x%02X reg=0x%02X attempts=%u\n",
                   slv_addr, reg, attempt - 1);
            return -1;
        }
        result = __real_SCCB_Write(slv_addr, reg, data);
        if (result == 0) {
            printf("CAMERA_SCCB_RETRY recovered addr=0x%02X reg=0x%02X attempts=%u\n",
                   slv_addr, reg, attempt);
            return 0;
        }
    }
    printf("CAMERA_SCCB_RETRY exhausted addr=0x%02X reg=0x%02X attempts=%u error=%d\n",
           slv_addr, reg, CAMERA_SCCB_WRITE_MAX_ATTEMPTS, result);
    return result;
}

static void camera_preview_diag_begin_attempt(bool driver_ready)
{
    portENTER_CRITICAL(&s_preview_diag_mux);
    s_preview_diag.stage = driver_ready ? CAMERA_DIAG_STAGE_CAPTURE : CAMERA_DIAG_STAGE_IDLE;
    s_preview_failed_stage = CAMERA_DIAG_STAGE_IDLE;
    if (!driver_ready) {
        s_preview_diag.internal_free_before_init = 0;
        s_preview_diag.internal_largest_before_init = 0;
        s_preview_diag.dma_free_before_init = 0;
        s_preview_diag.dma_largest_before_init = 0;
    }
    portEXIT_CRITICAL(&s_preview_diag_mux);
}

static void camera_preview_diag_set(camera_diag_stage_t stage, esp_err_t err)
{
    portENTER_CRITICAL(&s_preview_diag_mux);
    if (err != ESP_OK) {
        if (s_preview_failed_stage == CAMERA_DIAG_STAGE_IDLE) {
            s_preview_failed_stage = stage;
            s_preview_diag.stage = stage;
        }
    } else if (s_preview_failed_stage == CAMERA_DIAG_STAGE_IDLE) {
        s_preview_diag.stage = stage;
    }
    portEXIT_CRITICAL(&s_preview_diag_mux);
}

static void camera_preview_diag_snapshot_heap(void)
{
    const uint32_t internal_free = (uint32_t)heap_caps_get_free_size(
        MALLOC_CAP_INTERNAL | MALLOC_CAP_8BIT);
    const uint32_t internal_largest = (uint32_t)heap_caps_get_largest_free_block(
        MALLOC_CAP_INTERNAL | MALLOC_CAP_8BIT);
    const uint32_t dma_free = (uint32_t)heap_caps_get_free_size(MALLOC_CAP_DMA);
    const uint32_t dma_largest = (uint32_t)heap_caps_get_largest_free_block(MALLOC_CAP_DMA);
    portENTER_CRITICAL(&s_preview_diag_mux);
    s_preview_diag.internal_free_before_init = internal_free;
    s_preview_diag.internal_largest_before_init = internal_largest;
    s_preview_diag.dma_free_before_init = dma_free;
    s_preview_diag.dma_largest_before_init = dma_largest;
    portEXIT_CRITICAL(&s_preview_diag_mux);
}

void camera_test_preview_get_diag(camera_test_preview_diag_t *diag)
{
    if (diag == NULL) return;
    portENTER_CRITICAL(&s_preview_diag_mux);
    *diag = s_preview_diag;
    portEXIT_CRITICAL(&s_preview_diag_mux);
}

const char *camera_test_preview_stage_name(camera_diag_stage_t stage)
{
    switch (stage) {
    case CAMERA_DIAG_STAGE_IDLE: return "idle";
    case CAMERA_DIAG_STAGE_SCCB: return "sccb";
    case CAMERA_DIAG_STAGE_INIT: return "init";
    case CAMERA_DIAG_STAGE_CAPTURE: return "capture";
    case CAMERA_DIAG_STAGE_VALIDATE: return "validate";
    case CAMERA_DIAG_STAGE_COPY: return "copy";
    case CAMERA_DIAG_STAGE_CLEANUP: return "cleanup";
    case CAMERA_DIAG_STAGE_READY: return "ready";
    default: return "idle";
    }
}

static bool camera_operation_cancelled(void)
{
    return s_cancelled_fn != NULL ? s_cancelled_fn(s_cancel_context)
                                  : diagnostics_cancelled();
}

esp_err_t camera_test_owner_init(void)
{
    if (s_camera_owner_mutex != NULL) return ESP_OK;
    s_camera_owner_mutex = xSemaphoreCreateMutex();
    return s_camera_owner_mutex != NULL ? ESP_OK : ESP_ERR_NO_MEM;
}

bool camera_test_owner_take(uint32_t timeout_ms)
{
    return s_camera_owner_mutex != NULL &&
           xSemaphoreTake(s_camera_owner_mutex, pdMS_TO_TICKS(timeout_ms)) == pdTRUE;
}

void camera_test_owner_give(void)
{
    if (s_camera_owner_mutex != NULL) (void)xSemaphoreGive(s_camera_owner_mutex);
}

bool camera_test_is_poisoned(void)
{
    return s_camera_poisoned || s_deinit_failed;
}

static esp_err_t camera_read_register(i2c_master_dev_handle_t device, uint8_t reg, uint8_t *value)
{
    esp_err_t repeated_err = i2c_master_transmit_receive(device, &reg, 1, value, 1,
                                                         CAMERA_PROBE_TIMEOUT_MS);
    if (repeated_err == ESP_OK) {
        return ESP_OK;
    }
    printf("CAMERA_REG_READ reg=0x%02X repeated_start_error=%s; trying stop_start\n",
           reg, esp_err_to_name(repeated_err));
    esp_err_t err = i2c_master_transmit(device, &reg, 1, CAMERA_PROBE_TIMEOUT_MS);
    if (err != ESP_OK) {
        printf("CAMERA_REG_READ reg=0x%02X address_phase_error=%s repeated_start_error=%s\n",
               reg, esp_err_to_name(err), esp_err_to_name(repeated_err));
        return err;
    }
    err = i2c_master_receive(device, value, 1, CAMERA_PROBE_TIMEOUT_MS);
    if (err != ESP_OK) {
        printf("CAMERA_REG_READ reg=0x%02X data_phase_error=%s repeated_start_error=%s\n",
               reg, esp_err_to_name(err), esp_err_to_name(repeated_err));
        return err;
    }
    printf("CAMERA_REG_READ reg=0x%02X stop_start_fallback=OK repeated_start_error=%s\n",
           reg, esp_err_to_name(repeated_err));
    return ESP_OK;
}

static esp_err_t camera_write_register(i2c_master_dev_handle_t device, uint8_t reg,
                                       uint8_t value)
{
    const uint8_t tx[2] = {reg, value};
    return i2c_master_transmit(device, tx, sizeof(tx), CAMERA_PROBE_TIMEOUT_MS);
}

static uint32_t fnv1a(const uint8_t *data, size_t length)
{
    uint32_t hash = 2166136261u;
    for (size_t i = 0; i < length; ++i) {
        hash = (hash ^ data[i]) * 16777619u;
    }
    return hash;
}

static esp_err_t create_sccb_bus(void)
{
    if (s_sccb_bus != NULL) {
        return ESP_OK;
    }

    const i2c_master_bus_config_t bus_config = {
        .i2c_port = CAMERA_SCCB_PORT,
        .sda_io_num = CAMERA_PIN_SCCB_SDA,
        .scl_io_num = CAMERA_PIN_SCCB_SCL,
        .clk_source = I2C_CLK_SRC_DEFAULT,
        .glitch_ignore_cnt = 7,
        .flags.enable_internal_pullup = true,
    };
    esp_err_t err = i2c_new_master_bus(&bus_config, &s_sccb_bus);
    if (err != ESP_OK) {
        printf("CAMERA_I2C_INIT port=1 sda=%d scl=%d error=%s\n",
               CAMERA_PIN_SCCB_SDA, CAMERA_PIN_SCCB_SCL, esp_err_to_name(err));
    }
    return err;
}

static esp_err_t probe_report_finish(camera_probe_report_t *report, esp_err_t err)
{
    if (report != NULL) {
        report->rc = err;
        report->cancelled = camera_operation_cancelled();
    }
    return err;
}

static bool camera_probe_delay_ms(uint32_t duration_ms)
{
    while (duration_ms > 0) {
        if (camera_operation_cancelled()) return false;
        const uint32_t step = duration_ms > 10 ? 10 : duration_ms;
        vTaskDelay(pdMS_TO_TICKS(step));
        duration_ms -= step;
    }
    return !camera_operation_cancelled();
}

static esp_err_t camera_test_probe_direct(camera_probe_report_t *report)
{
    const camera_probe_profile_t profile = report->profile;
    const uint32_t nominal_scl_hz = report->nominal_scl_hz;
    const int wake_delay_ms = report->wake_delay_ms;
    memset(report, 0, sizeof(*report));
    report->profile = profile;
    report->nominal_scl_hz = nominal_scl_hz;
    report->wake_delay_ms = wake_delay_ms;
    report->rc = ESP_ERR_INVALID_STATE;
    report->scan_rc = ESP_ERR_INVALID_STATE;
    report->cleanup_rc = ESP_ERR_INVALID_STATE;
    report->bank_save_rc = ESP_ERR_INVALID_STATE;
    report->bank_restore_rc = ESP_ERR_INVALID_STATE;
    if (s_driver_ready || s_sccb_bus != NULL || s_probe_device != NULL ||
        s_camera_poisoned || s_deinit_failed) {
        printf("CAMERA_PROBE refused driver=%s bus=%s poisoned=%d\n",
               s_driver_ready ? "READY" : "OFF", s_sccb_bus ? "OWNED" : "NONE",
               (s_camera_poisoned || s_deinit_failed) ? 1 : 0);
        return probe_report_finish(report, ESP_ERR_INVALID_STATE);
    }
    if (camera_operation_cancelled()) {
        return probe_report_finish(report, ESP_ERR_INVALID_STATE);
    }

    const gpio_config_t bus_gpio = {
        .pin_bit_mask = (1ULL << CAMERA_PIN_SCCB_SDA) | (1ULL << CAMERA_PIN_SCCB_SCL),
        .mode = GPIO_MODE_INPUT,
        .pull_up_en = GPIO_PULLUP_DISABLE,
        .pull_down_en = GPIO_PULLDOWN_DISABLE,
        .intr_type = GPIO_INTR_DISABLE,
    };
    esp_err_t err = gpio_config(&bus_gpio);
    if (err != ESP_OK) {
        printf("CAMERA_PROBE GPIO_CONFIG sccb_error=%s\n", esp_err_to_name(err));
        return probe_report_finish(report, err);
    }
    const gpio_config_t control_gpio = {
        .pin_bit_mask = (1ULL << CAMERA_PIN_PWDN) | (1ULL << CAMERA_PIN_RESET),
        .mode = GPIO_MODE_INPUT_OUTPUT,
        .pull_up_en = GPIO_PULLUP_DISABLE,
        .pull_down_en = GPIO_PULLDOWN_DISABLE,
        .intr_type = GPIO_INTR_DISABLE,
    };
    err = gpio_config(&control_gpio);
    if (err != ESP_OK) {
        printf("CAMERA_PROBE GPIO_CONFIG control_error=%s\n", esp_err_to_name(err));
        return probe_report_finish(report, err);
    }
    const gpio_config_t sample_gpio = {
        .pin_bit_mask = (1ULL << CAMERA_PIN_PCLK) | (1ULL << CAMERA_PIN_VSYNC),
        .mode = GPIO_MODE_INPUT,
        .pull_up_en = GPIO_PULLUP_DISABLE,
        .pull_down_en = GPIO_PULLDOWN_DISABLE,
        .intr_type = GPIO_INTR_DISABLE,
    };
    err = gpio_config(&sample_gpio);
    if (err != ESP_OK) {
        printf("CAMERA_PROBE GPIO_CONFIG sample_error=%s\n", esp_err_to_name(err));
        return probe_report_finish(report, err);
    }
    if (wake_delay_ms > 0) {
        (void)gpio_set_level(CAMERA_PIN_PWDN, 1);
        if (!camera_probe_delay_ms(20)) {
            (void)gpio_set_level(CAMERA_PIN_PWDN, 0);
            return probe_report_finish(report, ESP_ERR_INVALID_STATE);
        }
        (void)gpio_set_level(CAMERA_PIN_PWDN, 0);
        (void)gpio_set_level(CAMERA_PIN_RESET, 0);
        if (!camera_probe_delay_ms(20)) {
            (void)gpio_set_level(CAMERA_PIN_RESET, 1);
            return probe_report_finish(report, ESP_ERR_INVALID_STATE);
        }
        (void)gpio_set_level(CAMERA_PIN_RESET, 1);
        if (!camera_probe_delay_ms((uint32_t)wake_delay_ms)) {
            return probe_report_finish(report, ESP_ERR_INVALID_STATE);
        }
    } else {
        (void)gpio_set_level(CAMERA_PIN_PWDN, 0);
        (void)gpio_set_level(CAMERA_PIN_RESET, 0);
        vTaskDelay(pdMS_TO_TICKS(10));
        (void)gpio_set_level(CAMERA_PIN_RESET, 1);
        vTaskDelay(pdMS_TO_TICKS(20));
    }
    printf("CAMERA_PROBE PIN_SAMPLE PWDN=%d RESET=%d PCLK=%d VSYNC=%d (instantaneous levels only; not clock evidence)\n",
           gpio_get_level(CAMERA_PIN_PWDN), gpio_get_level(CAMERA_PIN_RESET),
           gpio_get_level(CAMERA_PIN_PCLK), gpio_get_level(CAMERA_PIN_VSYNC));
    report->pwdn_sampled = true;
    report->pwdn_level = gpio_get_level(CAMERA_PIN_PWDN);
    report->reset_sampled = true;
    report->reset_level = gpio_get_level(CAMERA_PIN_RESET);
    if (camera_operation_cancelled()) {
        return probe_report_finish(report, ESP_ERR_INVALID_STATE);
    }

    err = create_sccb_bus();
    if (err != ESP_OK) {
        s_last_error = err;
        return probe_report_finish(report, err);
    }
    report->sda_sampled = true;
    report->sda_level = gpio_get_level(CAMERA_PIN_SCCB_SDA);
    report->scl_sampled = true;
    report->scl_level = gpio_get_level(CAMERA_PIN_SCCB_SCL);
    printf("CAMERA_PROBE SCCB_LEVELS after_internal_pullups=1 SDA(GPIO%d)=%d SCL(GPIO%d)=%d\n",
           CAMERA_PIN_SCCB_SDA, gpio_get_level(CAMERA_PIN_SCCB_SDA),
           CAMERA_PIN_SCCB_SCL, gpio_get_level(CAMERA_PIN_SCCB_SCL));
    bool scan_complete = true;
    bool camera_ack = false;
    report->scan_started = true;
    report->scan_rc = ESP_OK;
    printf("CAMERA_PROBE_SCAN begin range=0x%02X..0x%02X port=1\n",
           CAMERA_PROBE_FIRST_ADDRESS, CAMERA_PROBE_LAST_ADDRESS);
    for (uint8_t address = CAMERA_PROBE_FIRST_ADDRESS;
         address <= CAMERA_PROBE_LAST_ADDRESS; ++address) {
        if (camera_operation_cancelled()) {
            err = ESP_ERR_INVALID_STATE;
            report->scan_rc = err;
            scan_complete = false;
            printf("CAMERA_PROBE_SCAN cancelled\n");
            break;
        }
        esp_err_t probe_err = i2c_master_probe(s_sccb_bus, address, CAMERA_PROBE_TIMEOUT_MS);
        if (probe_err == ESP_OK) {
            printf("CAMERA_PROBE_FOUND address=0x%02X\n", address);
            if (report->ack_count < CAMERA_PROBE_ACK_CAPACITY) {
                report->ack_addresses[report->ack_count++] = address;
            }
            if (address == OV2640_SCCB_ADDRESS) camera_ack = true;
        } else if (probe_err == ESP_ERR_NOT_FOUND) {
            continue;
        } else {
            err = probe_err;
            report->scan_rc = probe_err;
            scan_complete = false;
            printf("CAMERA_PROBE_SCAN_ABORT address=0x%02X error=%s\n",
                   address, esp_err_to_name(probe_err));
            break;
        }
    }
    report->scan_complete = scan_complete;

    if (scan_complete && !camera_ack) {
        err = ESP_ERR_NOT_FOUND;
        printf("CAMERA_PROBE_SENSOR address=0x%02X status=MISSING\n", OV2640_SCCB_ADDRESS);
    } else if (scan_complete && camera_ack) {
        const i2c_device_config_t device_config = {
            .dev_addr_length = I2C_ADDR_BIT_LEN_7,
            .device_address = OV2640_SCCB_ADDRESS,
            .scl_speed_hz = CAMERA_SCCB_FREQUENCY_HZ,
        };
        err = i2c_master_bus_add_device(s_sccb_bus, &device_config, &s_probe_device);
        if (err != ESP_OK) {
            printf("CAMERA_PROBE_DEVICE_ADD address=0x%02X error=%s\n",
                   OV2640_SCCB_ADDRESS, esp_err_to_name(err));
        } else {
            uint8_t saved_bank = 0;
            err = camera_read_register(s_probe_device, 0xFF, &saved_bank);
            if (err != ESP_OK) {
                printf("CAMERA_PROBE_BANK_SAVE error=%s; bank unchanged\n", esp_err_to_name(err));
            } else {
                report->bank_saved = true;
                report->saved_bank = saved_bank;
                printf("CAMERA_PROBE_BANK saved=0x%02X\n", saved_bank);
                esp_err_t select_err = camera_write_register(s_probe_device, 0xFF, 0x01);
                if (select_err != ESP_OK) {
                    printf("CAMERA_PROBE_BANK select_bank1_error=%s; attempting restore\n",
                           esp_err_to_name(select_err));
                    err = select_err;
                } else {
                    uint8_t selected_bank = 0;
                    select_err = camera_read_register(s_probe_device, 0xFF, &selected_bank);
                    if (select_err != ESP_OK || selected_bank != 0x01) {
                        printf("CAMERA_PROBE_BANK select_verify_error=%s observed=%s",
                               select_err == ESP_OK ? "MISMATCH" : esp_err_to_name(select_err),
                               select_err == ESP_OK ? "READ_OK" : "UNAVAILABLE");
                        if (select_err == ESP_OK) printf(" value=0x%02X", selected_bank);
                        putchar('\n');
                        err = select_err == ESP_OK ? ESP_ERR_INVALID_RESPONSE : select_err;
                    } else {
                        const uint8_t id_registers[] = {0x0A, 0x0B, 0x1C, 0x1D};
                        uint8_t id_values[sizeof(id_registers)] = {0};
                        esp_err_t id_err = ESP_OK;
                        report->id_read_attempted = true;
                        report->direct_id_attempted = true;
                        for (size_t i = 0; i < sizeof(id_registers); ++i) {
                            if (camera_operation_cancelled()) {
                                id_err = ESP_ERR_INVALID_STATE;
                                break;
                            }
                            esp_err_t read_err = camera_read_register(s_probe_device,
                                                                     id_registers[i], &id_values[i]);
                            if (read_err == ESP_OK) {
                                report->id_read_mask |= (uint8_t)(1U << i);
                                if (i == 0) report->pid_high = id_values[i];
                                else if (i == 1) report->pid_low = id_values[i];
                                else if (i == 2) report->mid_high = id_values[i];
                                else report->mid_low = id_values[i];
                                printf("CAMERA_PROBE_ID reg=0x%02X value=0x%02X\n",
                                       id_registers[i], id_values[i]);
                            } else {
                                printf("CAMERA_PROBE_ID reg=0x%02X error=%s\n",
                                       id_registers[i], esp_err_to_name(read_err));
                                id_err = read_err;
                            }
                        }
                        if (id_err == ESP_OK) {
                            report->id_valid = report->id_read_mask == 0x0f;
                            printf("CAMERA_PROBE_RAW_ID bank=1 PID=0x%02X%02X MID=0x%02X%02X\n",
                                   id_values[0], id_values[1], id_values[2], id_values[3]);
                        } else {
                            printf("CAMERA_PROBE_RAW_ID unavailable (one or more register reads failed)\n");
                            err = id_err;
                        }
                    }
                }

                report->bank_restore_attempted = true;
                esp_err_t restore_err = camera_write_register(s_probe_device, 0xFF, saved_bank);
                if (restore_err != ESP_OK) {
                    printf("CAMERA_PROBE_BANK restore_write_error=%s\n", esp_err_to_name(restore_err));
                    err = restore_err;
                } else {
                    uint8_t restored_bank = 0;
                    restore_err = camera_read_register(s_probe_device, 0xFF, &restored_bank);
                    if (restore_err != ESP_OK) {
                        printf("CAMERA_PROBE_BANK restore_readback_error=%s\n",
                               esp_err_to_name(restore_err));
                        err = restore_err;
                    } else if (restored_bank != saved_bank) {
                        printf("CAMERA_PROBE_BANK restore_mismatch expected=0x%02X actual=0x%02X\n",
                               saved_bank, restored_bank);
                        err = ESP_ERR_INVALID_RESPONSE;
                    } else {
                        report->bank_restore_ok = true;
                        printf("CAMERA_PROBE_BANK restored=0x%02X readback=OK\n", restored_bank);
                    }
                }
            }
        }
    }

    if (s_probe_device != NULL || s_sccb_bus != NULL) {
        report->cleanup_attempted = true;
        report->cleanup_rc = ESP_OK;
    }
    if (s_probe_device != NULL) {
        esp_err_t remove_err = i2c_master_bus_rm_device(s_probe_device);
        if (remove_err == ESP_OK) {
            s_probe_device = NULL;
        } else {
            printf("CAMERA_PROBE_DEVICE_REMOVE error=%s\n", esp_err_to_name(remove_err));
            s_camera_poisoned = true;
            report->cleanup_rc = remove_err;
            if (err == ESP_OK) err = remove_err;
        }
    }
    if (s_probe_device == NULL && s_sccb_bus != NULL) {
        esp_err_t delete_err = i2c_del_master_bus(s_sccb_bus);
        if (delete_err == ESP_OK) {
            s_sccb_bus = NULL;
        } else {
            printf("CAMERA_PROBE_BUS_DELETE error=%s\n", esp_err_to_name(delete_err));
            s_camera_poisoned = true;
            report->cleanup_rc = delete_err;
            if (err == ESP_OK) err = delete_err;
        }
    }
    if (report->cleanup_attempted) {
        report->cleanup_ok = s_sccb_bus == NULL && s_probe_device == NULL &&
                             report->cleanup_rc == ESP_OK;
    }
    if (err == ESP_OK && scan_complete) {
        printf("CAMERA_PROBE_DONE camera_ack=%d bank_restore=OK\n", camera_ack ? 1 : 0);
    } else {
        printf("CAMERA_PROBE_DONE status=ERROR error=%s cleanup=%s\n",
               esp_err_to_name(err), s_sccb_bus == NULL && s_probe_device == NULL ? "RELEASED" : "RETAINED_ERROR");
    }
    s_last_error = err;
    return probe_report_finish(report, err);
}

typedef struct {
    gpio_num_t sda;
    gpio_num_t scl;
    uint32_t half_period_us;
} soft_sccb_t;

static bool soft_sccb_cancelled(void)
{
    return camera_operation_cancelled();
}

static esp_err_t soft_sccb_scl_release(const soft_sccb_t *bus)
{
    esp_err_t err = gpio_set_level(bus->scl, 1);
    if (err != ESP_OK) return err;
    const int64_t deadline = esp_timer_get_time() + 1000;
    while (gpio_get_level(bus->scl) == 0) {
        if (soft_sccb_cancelled()) return ESP_ERR_INVALID_STATE;
        if (esp_timer_get_time() >= deadline) return ESP_ERR_TIMEOUT;
        esp_rom_delay_us(5);
    }
    return ESP_OK;
}

static esp_err_t soft_sccb_start(const soft_sccb_t *bus)
{
    if (soft_sccb_cancelled()) return ESP_ERR_INVALID_STATE;
    esp_err_t err = gpio_set_level(bus->sda, 1);
    if (err == ESP_OK) err = soft_sccb_scl_release(bus);
    if (err != ESP_OK) return err;
    esp_rom_delay_us(bus->half_period_us);
    err = gpio_set_level(bus->sda, 0);
    if (err != ESP_OK) return err;
    esp_rom_delay_us(bus->half_period_us);
    return gpio_set_level(bus->scl, 0);
}

static esp_err_t soft_sccb_stop(const soft_sccb_t *bus)
{
    esp_err_t err = gpio_set_level(bus->sda, 0);
    if (err != ESP_OK) return err;
    esp_rom_delay_us(bus->half_period_us);
    err = soft_sccb_scl_release(bus);
    if (err != ESP_OK) return err;
    esp_rom_delay_us(bus->half_period_us);
    err = gpio_set_level(bus->sda, 1);
    if (err == ESP_OK) esp_rom_delay_us(bus->half_period_us);
    return err;
}

static esp_err_t soft_sccb_write_byte(const soft_sccb_t *bus, uint8_t value,
                                     bool *ack)
{
    for (int bit = 7; bit >= 0; --bit) {
        if (soft_sccb_cancelled()) return ESP_ERR_INVALID_STATE;
        esp_err_t err = gpio_set_level(bus->sda, (value >> bit) & 1U);
        if (err != ESP_OK) return err;
        esp_rom_delay_us(bus->half_period_us);
        err = soft_sccb_scl_release(bus);
        if (err != ESP_OK) return err;
        esp_rom_delay_us(bus->half_period_us);
        err = gpio_set_level(bus->scl, 0);
        if (err != ESP_OK) return err;
    }
    if (soft_sccb_cancelled()) return ESP_ERR_INVALID_STATE;
    esp_err_t err = gpio_set_level(bus->sda, 1);
    if (err != ESP_OK) return err;
    esp_rom_delay_us(bus->half_period_us);
    err = soft_sccb_scl_release(bus);
    if (err != ESP_OK) return err;
    esp_rom_delay_us(bus->half_period_us / 2U + 1U);
    *ack = gpio_get_level(bus->sda) == 0;
    err = gpio_set_level(bus->scl, 0);
    if (err == ESP_OK) esp_rom_delay_us(bus->half_period_us / 2U + 1U);
    return err;
}

static esp_err_t soft_sccb_read_byte(const soft_sccb_t *bus, uint8_t *value)
{
    uint8_t result = 0;
    esp_err_t err = gpio_set_level(bus->sda, 1);
    if (err != ESP_OK) return err;
    for (unsigned bit = 0; bit < 8; ++bit) {
        if (soft_sccb_cancelled()) return ESP_ERR_INVALID_STATE;
        esp_rom_delay_us(bus->half_period_us);
        err = soft_sccb_scl_release(bus);
        if (err != ESP_OK) return err;
        esp_rom_delay_us(bus->half_period_us / 2U + 1U);
        result = (uint8_t)((result << 1) | (gpio_get_level(bus->sda) ? 1U : 0U));
        esp_rom_delay_us(bus->half_period_us / 2U + 1U);
        err = gpio_set_level(bus->scl, 0);
        if (err != ESP_OK) return err;
    }
    // Master NACK terminates a single-byte read.
    err = gpio_set_level(bus->sda, 1);
    if (err != ESP_OK) return err;
    esp_rom_delay_us(bus->half_period_us);
    err = soft_sccb_scl_release(bus);
    if (err != ESP_OK) return err;
    esp_rom_delay_us(bus->half_period_us);
    err = gpio_set_level(bus->scl, 0);
    if (err == ESP_OK) *value = result;
    return err;
}

static esp_err_t soft_sccb_write_reg(const soft_sccb_t *bus, uint8_t reg,
                                     uint8_t value, bool *address_ack,
                                     bool *register_ack, bool *value_ack)
{
    esp_err_t err = soft_sccb_start(bus);
    bool address_ok = false, register_ok = false, value_ok = false;
    if (err == ESP_OK) err = soft_sccb_write_byte(bus, 0x60, &address_ok);
    if (err == ESP_OK) err = soft_sccb_write_byte(bus, reg, &register_ok);
    if (err == ESP_OK) err = soft_sccb_write_byte(bus, value, &value_ok);
    const esp_err_t stop_err = soft_sccb_stop(bus);
    if (address_ack != NULL) *address_ack = address_ok;
    if (register_ack != NULL) *register_ack = register_ok;
    if (value_ack != NULL) *value_ack = value_ok;
    return err != ESP_OK ? err : stop_err;
}

static esp_err_t soft_sccb_read_reg(const soft_sccb_t *bus, uint8_t reg,
                                    bool *write_address_ack, bool *register_ack,
                                    bool *read_address_ack, uint8_t *value)
{
    bool write_ack = false, reg_ack = false, read_ack = false;
    esp_err_t err = soft_sccb_start(bus);
    if (err == ESP_OK) err = soft_sccb_write_byte(bus, 0x60, &write_ack);
    if (err == ESP_OK) err = soft_sccb_write_byte(bus, reg, &reg_ack);
    const esp_err_t first_stop_err = soft_sccb_stop(bus);
    if (err == ESP_OK) err = first_stop_err;

    // Keep the read phase independent so a NACK in the write phase is recorded
    // but does not suppress the requested register read attempt.
    esp_err_t read_err = soft_sccb_start(bus);
    if (read_err == ESP_OK) read_err = soft_sccb_write_byte(bus, 0x61, &read_ack);
    if (read_err == ESP_OK) read_err = soft_sccb_read_byte(bus, value);
    const esp_err_t second_stop_err = soft_sccb_stop(bus);
    if (read_err == ESP_OK) read_err = second_stop_err;

    if (write_address_ack != NULL) *write_address_ack = write_ack;
    if (register_ack != NULL) *register_ack = reg_ack;
    if (read_address_ack != NULL) *read_address_ack = read_ack;
    return err != ESP_OK ? err : read_err;
}

static esp_err_t soft_sccb_probe_address(const soft_sccb_t *bus, uint8_t address,
                                         bool *ack)
{
    esp_err_t err = soft_sccb_start(bus);
    bool address_ack = false;
    if (err == ESP_OK) err = soft_sccb_write_byte(bus, (uint8_t)(address << 1),
                                                  &address_ack);
    const esp_err_t stop_err = soft_sccb_stop(bus);
    if (ack != NULL) *ack = address_ack;
    return err != ESP_OK ? err : stop_err;
}

static bool byte_is_floating(uint8_t value)
{
    return value == 0x00 || value == 0xff;
}

static esp_err_t camera_test_probe_soft(camera_probe_profile_t profile,
                                        camera_probe_report_t *report)
{
    if (s_driver_ready || s_sccb_bus != NULL || s_probe_device != NULL ||
        s_camera_poisoned || s_deinit_failed) {
        return probe_report_finish(report, ESP_ERR_INVALID_STATE);
    }
    const bool swapped = profile == CAMERA_PROBE_PROFILE_SWAP10;
    const uint32_t nominal_hz = profile == CAMERA_PROBE_PROFILE_SOFT25 ? 25000U :
                                profile == CAMERA_PROBE_PROFILE_SOFT50 ? 50000U : 10000U;
    const soft_sccb_t bus = {
        .sda = swapped ? CAMERA_PIN_SCCB_SCL : CAMERA_PIN_SCCB_SDA,
        .scl = swapped ? CAMERA_PIN_SCCB_SDA : CAMERA_PIN_SCCB_SCL,
        .half_period_us = (500000U + nominal_hz - 1U) / nominal_hz,
    };
    report->nominal_scl_hz = nominal_hz;
    report->wake_delay_ms = 100;
    const gpio_config_t gpio_cfg = {
        .pin_bit_mask = (1ULL << CAMERA_PIN_SCCB_SDA) | (1ULL << CAMERA_PIN_SCCB_SCL),
        .mode = GPIO_MODE_INPUT_OUTPUT_OD,
        .pull_up_en = GPIO_PULLUP_ENABLE,
        .pull_down_en = GPIO_PULLDOWN_DISABLE,
        .intr_type = GPIO_INTR_DISABLE,
    };
    esp_err_t err = gpio_config(&gpio_cfg);
    if (err != ESP_OK) return probe_report_finish(report, err);
    report->cleanup_attempted = true;
    report->cleanup_rc = ESP_OK;

    const gpio_config_t control_cfg = {
        .pin_bit_mask = (1ULL << CAMERA_PIN_PWDN) | (1ULL << CAMERA_PIN_RESET),
        .mode = GPIO_MODE_INPUT_OUTPUT,
        .pull_up_en = GPIO_PULLUP_DISABLE,
        .pull_down_en = GPIO_PULLDOWN_DISABLE,
        .intr_type = GPIO_INTR_DISABLE,
    };
    err = gpio_config(&control_cfg);
    if (err != ESP_OK) goto soft_cleanup;
    (void)gpio_set_level(CAMERA_PIN_PWDN, 1);
    if (!camera_probe_delay_ms(20)) { err = ESP_ERR_INVALID_STATE; goto soft_cleanup; }
    (void)gpio_set_level(CAMERA_PIN_PWDN, 0);
    (void)gpio_set_level(CAMERA_PIN_RESET, 0);
    if (!camera_probe_delay_ms(20)) { err = ESP_ERR_INVALID_STATE; goto soft_cleanup; }
    (void)gpio_set_level(CAMERA_PIN_RESET, 1);
    if (!camera_probe_delay_ms(100)) {
        err = ESP_ERR_INVALID_STATE;
        goto soft_cleanup;
    }

    (void)gpio_set_level(bus.sda, 1);
    err = soft_sccb_scl_release(&bus);
    if (err != ESP_OK) goto soft_cleanup;
    report->pwdn_sampled = true;
    report->pwdn_level = gpio_get_level(CAMERA_PIN_PWDN);
    report->reset_sampled = true;
    report->reset_level = gpio_get_level(CAMERA_PIN_RESET);
    report->sda_sampled = true;
    report->sda_level = gpio_get_level(bus.sda);
    report->scl_sampled = true;
    report->scl_level = gpio_get_level(bus.scl);
    if (gpio_get_level(bus.sda) == 0) {
        for (unsigned i = 0; i < 9 && gpio_get_level(bus.sda) == 0; ++i) {
            if (soft_sccb_cancelled()) { err = ESP_ERR_INVALID_STATE; goto soft_cleanup; }
            (void)gpio_set_level(bus.scl, 0);
            esp_rom_delay_us(bus.half_period_us);
            err = soft_sccb_scl_release(&bus);
            if (err != ESP_OK) goto soft_cleanup;
            esp_rom_delay_us(bus.half_period_us);
        }
    }
    err = soft_sccb_stop(&bus);
    if (err != ESP_OK) goto soft_cleanup;

    report->scan_started = true;
    report->scan_rc = ESP_OK;
    report->scan_complete = true;
    bool camera_ack = false;
    for (uint8_t address = CAMERA_PROBE_FIRST_ADDRESS;
         address <= CAMERA_PROBE_LAST_ADDRESS; ++address) {
        if (soft_sccb_cancelled()) {
            err = ESP_ERR_INVALID_STATE;
            report->scan_complete = false;
            report->scan_rc = err;
            goto soft_cleanup;
        }
        bool ack = false;
        err = soft_sccb_probe_address(&bus, address, &ack);
        if (err != ESP_OK) {
            report->scan_complete = false;
            report->scan_rc = err;
            goto soft_cleanup;
        }
        if (ack) {
            if (report->ack_count < CAMERA_PROBE_ACK_CAPACITY) {
                report->ack_addresses[report->ack_count++] = address;
            }
            if (address == OV2640_SCCB_ADDRESS) camera_ack = true;
        }
    }

    report->bank_save_attempted = true;
    bool save_ack_a = false, save_reg_a = false, save_value_a = false;
    bool save_ack_b = false, save_reg_b = false, save_value_b = false;
    uint8_t bank_a = 0, bank_b = 0;
    report->bank_save_read_attempt_mask |= 0x01;
    esp_err_t save_err_a = soft_sccb_read_reg(&bus, 0xff, &save_ack_a,
        &save_reg_a, &save_value_a, &bank_a);
    report->bank_save_read_attempt_mask |= 0x02;
    esp_err_t save_err_b = soft_sccb_read_reg(&bus, 0xff, &save_ack_b,
        &save_reg_b, &save_value_b, &bank_b);
    report->bank_save_ack[0][0] = save_ack_a;
    report->bank_save_ack[0][1] = save_reg_a;
    report->bank_save_ack[0][2] = save_value_a;
    report->bank_save_ack[1][0] = save_ack_b;
    report->bank_save_ack[1][1] = save_reg_b;
    report->bank_save_ack[1][2] = save_value_b;
    report->bank_save_rc = save_err_a != ESP_OK ? save_err_a : save_err_b;
    if (save_err_a == ESP_OK && save_value_a) {
        report->bank_save_values[0] = bank_a;
        report->bank_save_value_read_mask |= 0x01;
    }
    if (save_err_b == ESP_OK && save_value_b) {
        report->bank_save_values[1] = bank_b;
        report->bank_save_value_read_mask |= 0x02;
    }
    if (save_err_a == ESP_OK && save_ack_a && save_reg_a && save_value_a) {
        report->bank_save_valid_mask |= 0x01;
    }
    if (save_err_b == ESP_OK && save_ack_b && save_reg_b && save_value_b) {
        report->bank_save_valid_mask |= 0x02;
    }
    if (save_err_a == ESP_OK && save_err_b == ESP_OK && save_ack_a && save_reg_a &&
        save_value_a && save_ack_b && save_reg_b && save_value_b &&
        bank_a == bank_b && !byte_is_floating(bank_a)) {
        report->bank_saved = true;
        report->saved_bank = bank_a;
    }

    report->soft_id_attempted = true;
    esp_err_t id_communication_rc = ESP_OK;
    for (size_t group = 0; group < CAMERA_PROBE_ID_GROUPS; ++group) {
        camera_probe_id_group_t *id = &report->soft_id[group];
        id->attempted = true;
        id->communication_rc = ESP_OK;
        bool b_addr = false, b_reg = false, b_val = false;
        esp_err_t group_err = soft_sccb_write_reg(&bus, 0xff, 0x01,
            &b_addr, &b_reg, &b_val);
        id->bank_write_address_ack = b_addr;
        id->bank_register_ack = b_reg;
        id->bank_value_ack = b_val;
        id->bank_write_ack = b_addr && b_reg && b_val;
        if (group_err != ESP_OK) {
            id->communication_rc = group_err;
            if (id_communication_rc == ESP_OK) id_communication_rc = group_err;
        }
        for (size_t reg = 0; reg < 4; ++reg) {
            if (soft_sccb_cancelled()) {
                id->communication_rc = ESP_ERR_INVALID_STATE;
                err = ESP_ERR_INVALID_STATE;
                goto soft_restore;
            }
            id->read_attempt_mask |= (uint8_t)(1U << reg);
            bool write_ack = false, register_ack = false, read_ack = false;
            uint8_t value = 0;
            esp_err_t read_err = soft_sccb_read_reg(&bus,
                (const uint8_t[]){0x0a, 0x0b, 0x1c, 0x1d}[reg],
                &write_ack, &register_ack, &read_ack, &value);
            id->write_address_ack[reg] = write_ack;
            id->register_ack[reg] = register_ack;
            id->read_address_ack[reg] = read_ack;
            if (read_err == ESP_OK) {
                id->values[reg] = value;
                id->value_read_mask |= (uint8_t)(1U << reg);
                id->valid_mask |= (uint8_t)(1U << reg);
            } else if (id->communication_rc == ESP_OK && read_err != ESP_OK) {
                id->communication_rc = read_err;
                if (id_communication_rc == ESP_OK) id_communication_rc = read_err;
            }
        }
        if (soft_sccb_cancelled()) {
            err = ESP_ERR_INVALID_STATE;
            goto soft_restore;
        }
    }
    report->detected_attempted = true;
    report->soft_id_stable = true;
    for (size_t group = 0; group < CAMERA_PROBE_ID_GROUPS; ++group) {
        if (report->soft_id[group].valid_mask != 0x0f) report->soft_id_stable = false;
    }
    if (report->soft_id_stable) {
        for (size_t group = 1; group < CAMERA_PROBE_ID_GROUPS; ++group) {
            if (memcmp(report->soft_id[0].values, report->soft_id[group].values, 4) != 0) {
                report->soft_id_stable = false;
            }
        }
    }
    if (report->soft_id_stable) {
        const uint8_t *id = report->soft_id[0].values;
        report->detected = id[0] == 0x26 && !byte_is_floating(id[1]) &&
                           !byte_is_floating(id[2]) && !byte_is_floating(id[3]);
    }
    err = report->detected ? ESP_OK :
          (id_communication_rc != ESP_OK ? id_communication_rc :
           (camera_ack ? ESP_ERR_INVALID_RESPONSE : ESP_ERR_NOT_FOUND));

soft_restore:
    if (report->bank_saved) {
        report->bank_restore_attempted = true;
        bool addr_ack = false, reg_ack = false, val_ack = false;
        esp_err_t restore_err = soft_sccb_write_reg(&bus, 0xff, report->saved_bank,
            &addr_ack, &reg_ack, &val_ack);
        report->bank_restore_ack[0] = addr_ack;
        report->bank_restore_ack[1] = reg_ack;
        report->bank_restore_ack[2] = val_ack;
        report->bank_restore_rc = restore_err;
        report->bank_restore_ok = restore_err == ESP_OK && addr_ack && reg_ack && val_ack;
        if (restore_err == ESP_OK && !report->bank_restore_ok) {
            report->bank_restore_rc = ESP_ERR_INVALID_RESPONSE;
        }
        if (report->bank_restore_ok) {
            bool wa = false, ra = false, rda = false;
            uint8_t restored = 0;
            restore_err = soft_sccb_read_reg(&bus, 0xff, &wa, &ra, &rda, &restored);
            report->bank_restore_read_ack[0] = wa;
            report->bank_restore_read_ack[1] = ra;
            report->bank_restore_read_ack[2] = rda;
            if (restore_err != ESP_OK) report->bank_restore_rc = restore_err;
            else if (!(wa && ra && rda)) report->bank_restore_rc = ESP_ERR_INVALID_RESPONSE;
            report->bank_restore_ok = restore_err == ESP_OK && wa && ra && rda &&
                                      restored == report->saved_bank;
            if (restore_err == ESP_OK && wa && ra && rda && restored != report->saved_bank) {
                report->bank_restore_rc = ESP_ERR_INVALID_RESPONSE;
            }
        }
        if (!report->bank_restore_ok && err == ESP_OK) err = ESP_ERR_INVALID_RESPONSE;
        if (!report->bank_restore_ok) {
            report->reset_recovery_attempted = true;
            esp_err_t reset_err = gpio_set_level(CAMERA_PIN_RESET, 0);
            if (!camera_probe_delay_ms(20)) reset_err = ESP_ERR_INVALID_STATE;
            const esp_err_t high_err = gpio_set_level(CAMERA_PIN_RESET, 1);
            if (reset_err == ESP_OK) reset_err = high_err;
            if (reset_err == ESP_OK && !camera_probe_delay_ms(20)) {
                reset_err = ESP_ERR_INVALID_STATE;
            }
            report->reset_recovery_ok = reset_err == ESP_OK;
            if (!report->reset_recovery_ok && err == ESP_OK) err = reset_err;
        }
    } else {
        report->reset_recovery_attempted = true;
        esp_err_t reset_err = gpio_set_level(CAMERA_PIN_RESET, 0);
        if (!camera_probe_delay_ms(20)) reset_err = ESP_ERR_INVALID_STATE;
        const esp_err_t high_err = gpio_set_level(CAMERA_PIN_RESET, 1);
        if (reset_err == ESP_OK) reset_err = high_err;
        if (reset_err == ESP_OK && !camera_probe_delay_ms(20)) reset_err = ESP_ERR_INVALID_STATE;
        report->reset_recovery_ok = reset_err == ESP_OK;
        if (!report->reset_recovery_ok && err == ESP_OK) err = reset_err;
    }

soft_cleanup:
    {
    esp_err_t stop_err = soft_sccb_stop(&bus);
    esp_err_t release_sda_err = gpio_set_level(bus.sda, 1);
    esp_err_t release_scl_err = gpio_set_level(bus.scl, 1);
    esp_err_t pwdn_safe_err = gpio_set_level(CAMERA_PIN_PWDN, 0);
    esp_err_t reset_safe_err = gpio_set_level(CAMERA_PIN_RESET, 1);
    esp_err_t reset_sda_err = gpio_reset_pin(CAMERA_PIN_SCCB_SDA);
    esp_err_t reset_scl_err = gpio_reset_pin(CAMERA_PIN_SCCB_SCL);
    report->cleanup_rc = stop_err != ESP_OK ? stop_err :
                         (release_sda_err != ESP_OK ? release_sda_err :
                          (release_scl_err != ESP_OK ? release_scl_err :
                           (pwdn_safe_err != ESP_OK ? pwdn_safe_err :
                            (reset_safe_err != ESP_OK ? reset_safe_err :
                             (reset_sda_err != ESP_OK ? reset_sda_err : reset_scl_err)))));
    report->cleanup_ok = report->cleanup_rc == ESP_OK;
    if (!report->cleanup_ok && err == ESP_OK) err = report->cleanup_rc;
    }
    if (report->scan_started && !report->scan_complete && report->scan_rc != ESP_OK) {
        err = report->scan_rc;
    }
    if (report->detected && !camera_operation_cancelled()) err = ESP_OK;
    s_last_error = err;
    return probe_report_finish(report, err);
}

esp_err_t camera_test_probe_profile(camera_probe_profile_t profile,
                                    camera_probe_report_t *report)
{
    if (report == NULL) return ESP_ERR_INVALID_ARG;
    if (profile < CAMERA_PROBE_PROFILE_BASIC || profile > CAMERA_PROBE_PROFILE_SIGNALS) {
        return ESP_ERR_INVALID_ARG;
    }
    memset(report, 0, sizeof(*report));
    report->profile = profile;
    report->rc = ESP_ERR_INVALID_STATE;
    report->scan_rc = ESP_ERR_INVALID_STATE;
    report->cleanup_rc = ESP_ERR_INVALID_STATE;
    report->signals.rc = ESP_ERR_INVALID_STATE;
    report->signals.cleanup_rc = ESP_ERR_INVALID_STATE;
    report->bank_save_rc = ESP_ERR_INVALID_STATE;
    report->bank_restore_rc = ESP_ERR_INVALID_STATE;
    switch (profile) {
    case CAMERA_PROBE_PROFILE_WAKE100: report->nominal_scl_hz = CAMERA_SCCB_FREQUENCY_HZ; report->wake_delay_ms = 100; break;
    case CAMERA_PROBE_PROFILE_WAKE500: report->nominal_scl_hz = CAMERA_SCCB_FREQUENCY_HZ; report->wake_delay_ms = 500; break;
    case CAMERA_PROBE_PROFILE_SOFT10: report->nominal_scl_hz = 10000; report->wake_delay_ms = 100; break;
    case CAMERA_PROBE_PROFILE_SOFT25: report->nominal_scl_hz = 25000; report->wake_delay_ms = 100; break;
    case CAMERA_PROBE_PROFILE_SOFT50: report->nominal_scl_hz = 50000; report->wake_delay_ms = 100; break;
    case CAMERA_PROBE_PROFILE_SWAP10: report->nominal_scl_hz = 10000; report->wake_delay_ms = 100; break;
    case CAMERA_PROBE_PROFILE_SIGNALS: report->nominal_scl_hz = 0; report->wake_delay_ms = 0; break;
    default: report->nominal_scl_hz = CAMERA_SCCB_FREQUENCY_HZ; report->wake_delay_ms = 0; break;
    }
    if (profile == CAMERA_PROBE_PROFILE_SIGNALS) {
        const esp_err_t err = camera_signal_probe_sample(&report->signals);
        report->detected_attempted = false;
        return probe_report_finish(report, err);
    }
    if (profile >= CAMERA_PROBE_PROFILE_SOFT10 && profile <= CAMERA_PROBE_PROFILE_SWAP10) {
        return camera_test_probe_soft(profile, report);
    }
    return camera_test_probe_direct(report);
}

esp_err_t camera_test_probe_with_report(camera_probe_report_t *report)
{
    return camera_test_probe_profile(CAMERA_PROBE_PROFILE_BASIC, report);
}

esp_err_t camera_test_probe(void)
{
    camera_probe_report_t report;
    return camera_test_probe_with_report(&report);
}

static esp_err_t release_frame(void)
{
    if (s_frame != NULL) {
        esp_camera_fb_return(s_frame);
        s_frame = NULL;
    }
    return ESP_OK;
}

static esp_err_t release_idle_frame(void)
{
    camera_fb_t *frame = s_idle_frame;
    if (frame == NULL) return ESP_OK;
    s_idle_frame = NULL;
    atomic_store_explicit(&s_warm_standby, false, memory_order_release);
    if (!s_driver_ready) return ESP_ERR_INVALID_STATE;
    esp_camera_fb_return(frame);
    return ESP_OK;
}

static esp_err_t hold_current_frame(void)
{
    if (s_frame == NULL || s_idle_frame != NULL || !s_driver_ready) {
        return ESP_ERR_INVALID_STATE;
    }
    if (s_frame->buf == NULL || s_frame->len < 4 || s_frame->len > CAMERA_JPEG_MAX_BYTES ||
        s_frame->format != PIXFORMAT_JPEG) {
        return ESP_ERR_INVALID_RESPONSE;
    }
    memset(s_frame->buf, 0, s_frame->len);
    const esp_err_t cache_err = esp_cache_msync(
        s_frame->buf, s_frame->len,
        ESP_CACHE_MSYNC_FLAG_DIR_C2M | ESP_CACHE_MSYNC_FLAG_INVALIDATE |
            ESP_CACHE_MSYNC_FLAG_UNALIGNED);
    if (cache_err != ESP_OK) return cache_err;
    s_idle_frame = s_frame;
    s_frame = NULL;
    atomic_store_explicit(&s_warm_standby, true, memory_order_release);
    return ESP_OK;
}

esp_err_t camera_test_preview_prepare_standby(camera_cancelled_fn_t cancelled,
                                              void *cancel_context)
{
    if (cancelled == NULL) return ESP_ERR_INVALID_ARG;
    if (s_cancelled_fn != NULL) return ESP_ERR_INVALID_STATE;
    /* Preview owns its cancellation scope, including initialization and the
     * first standby frame. A previous motor/stop command may have cancelled a
     * diagnostic job; that sticky diagnostic flag does not cancel this owner. */
    s_cancelled_fn = cancelled;
    s_cancel_context = cancel_context;
    esp_err_t err = camera_init_if_needed();
    if (err != ESP_OK) goto done;
    if (s_idle_frame != NULL) goto done;
    if (s_frame == NULL) {
        err = camera_test_capture();
        if (err != ESP_OK) goto done;
    }
    err = hold_current_frame();
    if (err == ESP_OK) {
        printf("CAMERA_WARM_STANDBY ready driver_initialized=1 held_frame=1 dma_idle=1\n");
    }
done:
    s_cancelled_fn = NULL;
    s_cancel_context = NULL;
    return err;
}


void camera_test_preview_get_lifecycle(camera_test_lifecycle_t *state)
{
    if (state == NULL) return;
    state->driver_initialized = atomic_load_explicit(&s_driver_ready, memory_order_acquire);
    state->warm_standby = atomic_load_explicit(&s_warm_standby, memory_order_acquire);
    state->held_frame = state->warm_standby;
    state->capture_active = atomic_load_explicit(&s_capture_active, memory_order_acquire);
}

static esp_err_t camera_init_if_needed(void)
{
    if (s_driver_ready) {
        return ESP_OK;
    }
    if (s_camera_poisoned) {
        printf("CAMERA_INIT refused state=ERROR reason=cleanup_incomplete; run camera off or reboot\n");
        return ESP_ERR_INVALID_STATE;
    }
    if (camera_operation_cancelled()) {
        return ESP_ERR_INVALID_STATE;
    }

    camera_preview_diag_set(CAMERA_DIAG_STAGE_SCCB, ESP_OK);
    esp_err_t err = create_sccb_bus();
    if (err != ESP_OK) {
        camera_preview_diag_set(CAMERA_DIAG_STAGE_SCCB, err);
        s_last_error = err;
        return err;
    }

    const camera_config_t config = {
        .pin_pwdn = CAMERA_PIN_PWDN,
        .pin_reset = CAMERA_PIN_RESET,
        .pin_xclk = -1,
        .pin_sccb_sda = -1,
        .pin_sccb_scl = -1,
        .pin_d0 = CAMERA_PIN_D0,
        .pin_d1 = CAMERA_PIN_D1,
        .pin_d2 = CAMERA_PIN_D2,
        .pin_d3 = CAMERA_PIN_D3,
        .pin_d4 = CAMERA_PIN_D4,
        .pin_d5 = CAMERA_PIN_D5,
        .pin_d6 = CAMERA_PIN_D6,
        .pin_d7 = CAMERA_PIN_D7,
        .pin_pclk = CAMERA_PIN_PCLK,
        .pin_href = CAMERA_PIN_HREF,
        .pin_vsync = CAMERA_PIN_VSYNC,
        .xclk_freq_hz = CAMERA_XCLK_ASSUMED_HZ,
        .ledc_timer = LEDC_TIMER_0,
        .ledc_channel = LEDC_CHANNEL_0,
        .pixel_format = PIXFORMAT_JPEG,
        .frame_size = FRAMESIZE_VGA,
        .jpeg_quality = CAMERA_JPEG_QUALITY,
        .fb_count = 1,
        .fb_location = CAMERA_FB_IN_PSRAM,
        .grab_mode = CAMERA_GRAB_WHEN_EMPTY,
        .sccb_i2c_port = CAMERA_SCCB_PORT,
        .jpeg_buffer_size = CAMERA_JPEG_MAX_BYTES,
    };

    printf("CAMERA_INIT begin interface=DVP sccb=I2C1 pins=%d/%d sccb_hz=%d xclk_gpio=-1 assumed_xclk_hz=%d size=%dx%d jpeg_quality=%d jpeg_buffer=%d fb=PSRAM psram_dma=%s\n",
           CAMERA_PIN_SCCB_SDA, CAMERA_PIN_SCCB_SCL, CAMERA_SCCB_FREQUENCY_HZ, CAMERA_XCLK_ASSUMED_HZ,
           CAMERA_FRAME_WIDTH, CAMERA_FRAME_HEIGHT, CAMERA_JPEG_QUALITY,
           CAMERA_JPEG_MAX_BYTES, CAMERA_PSRAM_DMA_TEXT);
    camera_preview_diag_snapshot_heap();
    camera_preview_diag_set(CAMERA_DIAG_STAGE_INIT, ESP_OK);
    if (!esp_psram_is_initialized()) {
        const esp_err_t no_psram = ESP_ERR_NO_MEM;
        camera_preview_diag_set(CAMERA_DIAG_STAGE_INIT, no_psram);
        s_last_error = no_psram;
        printf("CAMERA_INIT error=%s reason=psram_unavailable fb=PSRAM fallback=disabled\n",
               esp_err_to_name(no_psram));
        return no_psram;
    }
    atomic_store_explicit(&s_camera_init_owner, xTaskGetCurrentTaskHandle(), memory_order_relaxed);
    atomic_store_explicit(&s_camera_init_scope, true, memory_order_release);
    atomic_store_explicit(&s_capture_active, true, memory_order_release);
    err = esp_camera_init(&config);
    atomic_store_explicit(&s_capture_active, false, memory_order_release);
    atomic_store_explicit(&s_camera_init_scope, false, memory_order_release);
    atomic_store_explicit(&s_camera_init_owner, NULL, memory_order_relaxed);
    if (err != ESP_OK) {
        camera_preview_diag_set(CAMERA_DIAG_STAGE_INIT, err);
        printf("CAMERA_INIT error=%s\n", esp_err_to_name(err));
        /* cam_init() releases its partial internal object on early failure;
         * esp_camera_init() deinitializes later probe/config failures. Do not
         * deinit again here: cam_obj==NULL returns ESP_FAIL by design. The
         * externally-created SCCB bus is still ours to remove below. */
        esp_err_t bus_err = i2c_del_master_bus(s_sccb_bus);
        if (bus_err == ESP_OK) {
            s_sccb_bus = NULL;
        } else {
            printf("CAMERA_I2C_CLEANUP error=%s\n", esp_err_to_name(bus_err));
            s_camera_poisoned = true;
        }
        s_last_error = err;
        return err;
    }

    s_driver_ready = true;
    atomic_store_explicit(&s_warm_standby, false, memory_order_release);
    s_last_error = ESP_OK;
    printf("CAMERA_INIT API_OK (DVP/SCCB API success does not prove image quality)\n");
    return ESP_OK;
}

esp_err_t camera_test_info(void)
{
    esp_err_t err = camera_init_if_needed();
    if (err != ESP_OK) {
        return err;
    }
    sensor_t *sensor = esp_camera_sensor_get();
    if (sensor == NULL) {
        s_last_error = ESP_ERR_INVALID_STATE;
        printf("CAMERA_INFO sensor=UNAVAILABLE\n");
        return s_last_error;
    }
    printf("CAMERA_INFO sensor_detected=1 PID=0x%04X VER=0x%02X MIDH=0x%02X MIDL=0x%02X width=%d height=%d format=JPEG sccb=I2C1(%d/%d) xclk_gpio=-1 assumed_xclk_hz=%d\n",
           sensor->id.PID, sensor->id.VER, sensor->id.MIDH, sensor->id.MIDL,
           CAMERA_FRAME_WIDTH, CAMERA_FRAME_HEIGHT,
           CAMERA_PIN_SCCB_SDA, CAMERA_PIN_SCCB_SCL, CAMERA_XCLK_ASSUMED_HZ);
    printf("CAMERA_INFO note=driver_sensor_identity_and_config_only_visual_quality_not_verified\n");
    return ESP_OK;
}

esp_err_t camera_test_capture(void)
{
    esp_err_t err = camera_init_if_needed();
    if (err != ESP_OK) {
        return err;
    }

    /* A new attempt invalidates the previous image, even if this attempt fails. */
    (void)release_frame();
    err = release_idle_frame();
    if (err != ESP_OK) return err;
    if (camera_operation_cancelled()) {
        return ESP_ERR_INVALID_STATE;
    }

    printf("CAMERA_CAPTURE begin timeout_ms=%d exposure_discard_frames=0\n",
           CAMERA_CAPTURE_TIMEOUT_MS);
    camera_preview_diag_set(CAMERA_DIAG_STAGE_CAPTURE, ESP_OK);
    atomic_store_explicit(&s_capture_active, true, memory_order_release);
    s_frame = esp_camera_fb_get();
    atomic_store_explicit(&s_capture_active, false, memory_order_release);
    if (s_frame == NULL) {
        s_last_error = camera_operation_cancelled() ? ESP_ERR_INVALID_STATE : ESP_ERR_TIMEOUT;
        camera_preview_diag_set(CAMERA_DIAG_STAGE_CAPTURE, s_last_error);
        printf("CAMERA_CAPTURE error=%s old_frame=discarded\n", esp_err_to_name(s_last_error));
        return s_last_error;
    }

    if (camera_operation_cancelled()) {
        release_frame();
        s_last_error = ESP_ERR_INVALID_STATE;
        camera_preview_diag_set(CAMERA_DIAG_STAGE_CAPTURE, s_last_error);
        printf("CAMERA_CAPTURE cancelled frame_released=1\n");
        return s_last_error;
    }
    camera_preview_diag_set(CAMERA_DIAG_STAGE_VALIDATE, ESP_OK);
    if (s_frame->format != PIXFORMAT_JPEG || s_frame->width != CAMERA_FRAME_WIDTH ||
        s_frame->height != CAMERA_FRAME_HEIGHT || s_frame->buf == NULL ||
        s_frame->len < 4 || s_frame->len > CAMERA_JPEG_MAX_BYTES ||
        s_frame->buf[0] != 0xFF || s_frame->buf[1] != 0xD8 ||
        s_frame->buf[s_frame->len - 2] != 0xFF || s_frame->buf[s_frame->len - 1] != 0xD9) {
        printf("CAMERA_CAPTURE invalid_frame width=%u height=%u format=%d bytes=%u jpeg_limit=%u\n",
               (unsigned)s_frame->width, (unsigned)s_frame->height, (int)s_frame->format,
               (unsigned)s_frame->len, CAMERA_JPEG_MAX_BYTES);
        release_frame();
        s_last_error = ESP_ERR_INVALID_RESPONSE;
        camera_preview_diag_set(CAMERA_DIAG_STAGE_VALIDATE, s_last_error);
        return s_last_error;
    }

    s_last_error = ESP_OK;
    printf("CAMERA_CAPTURE_OK width=%u height=%u format=JPEG bytes=%u fnv1a=%08lx frame_held=1\n",
           (unsigned)s_frame->width, (unsigned)s_frame->height, (unsigned)s_frame->len,
           (unsigned long)fnv1a(s_frame->buf, s_frame->len));
    printf("CAMERA_CAPTURE note=single_frame_not_exposure_or_visual_quality_validation\n");
    return ESP_OK;
}

esp_err_t camera_test_capture_snapshot(camera_capture_snapshot_t *snapshot)
{
    if (snapshot == NULL) return ESP_ERR_INVALID_ARG;
    memset(snapshot, 0, sizeof(*snapshot));
    snapshot->capture_rc = ESP_ERR_INVALID_STATE;
    snapshot->cleanup_rc = ESP_ERR_INVALID_STATE;
    snapshot->stage = "init";
    esp_err_t err = camera_init_if_needed();
    if (err == ESP_OK) {
        sensor_t *sensor = esp_camera_sensor_get();
        if (sensor == NULL) {
            err = ESP_ERR_INVALID_STATE;
            snapshot->stage = "metadata";
        } else {
            snapshot->sensor_id_valid = true;
            snapshot->pid = sensor->id.PID;
            snapshot->ver = sensor->id.VER;
            snapshot->midh = sensor->id.MIDH;
            snapshot->midl = sensor->id.MIDL;
            snapshot->stage = "capture";
            err = camera_test_capture();
        }
    }
    if (err == ESP_OK && camera_operation_cancelled()) {
        err = ESP_ERR_INVALID_STATE;
        snapshot->cancelled = true;
        snapshot->stage = "cancelled";
    }
    if (err == ESP_OK) {
        if (s_frame == NULL || s_frame->buf == NULL || s_frame->len < 4 ||
            s_frame->len > CAMERA_JPEG_MAX_BYTES || s_frame->buf[0] != 0xFF ||
            s_frame->buf[1] != 0xD8 || s_frame->buf[s_frame->len - 2] != 0xFF ||
            s_frame->buf[s_frame->len - 1] != 0xD9) {
            err = ESP_ERR_INVALID_RESPONSE;
            snapshot->stage = "jpeg_validation";
        } else {
            snapshot->width = s_frame->width;
            snapshot->height = s_frame->height;
            snapshot->length = s_frame->len;
            snapshot->fnv1a = fnv1a(s_frame->buf, s_frame->len);

            uint8_t *copy = heap_caps_malloc(s_frame->len,
                                              MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);
            if (copy == NULL) copy = malloc(s_frame->len);
            if (copy == NULL) {
                err = ESP_ERR_NO_MEM;
                snapshot->stage = "snapshot";
            } else {
                memcpy(copy, s_frame->buf, s_frame->len);
                if (camera_operation_cancelled()) {
                    heap_caps_free(copy);
                    err = ESP_ERR_INVALID_STATE;
                    snapshot->cancelled = true;
                    snapshot->stage = "cancelled";
                } else {
                    snapshot->jpeg = copy;
                    snapshot->stage = "complete";
                }
            }
        }
    }
    snapshot->capture_rc = err;
    snapshot->cancelled = snapshot->cancelled || camera_operation_cancelled();
    snapshot->cleanup_rc = camera_test_off();
    if (camera_operation_cancelled()) {
        snapshot->cancelled = true;
        if (snapshot->capture_rc == ESP_OK) {
            snapshot->capture_rc = ESP_ERR_INVALID_STATE;
            snapshot->stage = "cancelled";
        }
    }
    if (snapshot->cleanup_rc != ESP_OK && snapshot->capture_rc == ESP_OK) {
        snapshot->stage = "cleanup";
    }
    if (snapshot->capture_rc != ESP_OK || snapshot->cleanup_rc != ESP_OK) {
        if (snapshot->jpeg != NULL) {
            heap_caps_free(snapshot->jpeg);
            snapshot->jpeg = NULL;
        }
        snapshot->length = 0;
    }
    if (snapshot->capture_rc != ESP_OK) return snapshot->capture_rc;
    return snapshot->cleanup_rc;
}

esp_err_t camera_test_preview_capture_copy(camera_cancelled_fn_t cancelled,
                                           void *cancel_context,
                                           uint8_t **jpeg, size_t *length,
                                           uint16_t *width, uint16_t *height,
                                           uint32_t *fnv1a_out)
{
    if (cancelled == NULL || jpeg == NULL || length == NULL || width == NULL ||
        height == NULL || fnv1a_out == NULL) return ESP_ERR_INVALID_ARG;
    *jpeg = NULL;
    *length = 0;
    *width = 0;
    *height = 0;
    *fnv1a_out = 0;
    if (s_cancelled_fn != NULL) return ESP_ERR_INVALID_STATE;

    camera_preview_diag_begin_attempt(s_driver_ready);
    s_cancelled_fn = cancelled;
    s_cancel_context = cancel_context;
    esp_err_t err = camera_test_capture();
    if (err == ESP_OK && camera_operation_cancelled()) err = ESP_ERR_INVALID_STATE;
    if (err == ESP_OK && s_frame != NULL) {
        camera_preview_diag_set(CAMERA_DIAG_STAGE_COPY, ESP_OK);
        uint8_t *copy = heap_caps_malloc(s_frame->len,
                                          MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);
        if (copy == NULL) copy = malloc(s_frame->len);
        if (copy == NULL) {
            err = ESP_ERR_NO_MEM;
            camera_preview_diag_set(CAMERA_DIAG_STAGE_COPY, err);
        } else if (camera_operation_cancelled()) {
            heap_caps_free(copy);
            err = ESP_ERR_INVALID_STATE;
        } else {
            memcpy(copy, s_frame->buf, s_frame->len);
            *jpeg = copy;
            *length = s_frame->len;
            *width = s_frame->width;
            *height = s_frame->height;
            *fnv1a_out = fnv1a(copy, s_frame->len);
        }
    } else if (err == ESP_OK) {
        err = ESP_ERR_INVALID_STATE;
        camera_preview_diag_set(CAMERA_DIAG_STAGE_COPY, err);
    }
    if (s_frame != NULL) {
        const esp_err_t park_err = hold_current_frame();
        if (park_err != ESP_OK && err == ESP_OK) err = park_err;
    }
    s_cancelled_fn = NULL;
    s_cancel_context = NULL;
    if (err == ESP_OK) camera_preview_diag_set(CAMERA_DIAG_STAGE_READY, ESP_OK);
    if (err != ESP_OK && *jpeg != NULL) {
        heap_caps_free(*jpeg);
        *jpeg = NULL;
        *length = 0;
        *width = 0;
        *height = 0;
        *fnv1a_out = 0;
    }
    return err;
}

esp_err_t camera_test_dump(void)
{
    if (s_frame == NULL || !s_driver_ready) {
        printf("CAMERA_DUMP status=ERROR reason=no_valid_captured_frame\n");
        return ESP_ERR_INVALID_STATE;
    }
    const uint32_t checksum = fnv1a(s_frame->buf, s_frame->len);
    printf("CAMERA_BEGIN width=%u height=%u format=JPEG bytes=%u fnv1a=%08lx\n",
           (unsigned)s_frame->width, (unsigned)s_frame->height,
           (unsigned)s_frame->len, (unsigned long)checksum);

    for (size_t offset = 0; offset < s_frame->len; offset += CAMERA_DUMP_CHUNK_BYTES) {
        if (camera_operation_cancelled()) {
            printf("CAMERA_DUMP cancelled offset=%u\n", (unsigned)offset);
            release_frame();
            return ESP_ERR_INVALID_STATE;
        }
        const size_t remaining = s_frame->len - offset;
        const size_t chunk = remaining < CAMERA_DUMP_CHUNK_BYTES
                                 ? remaining : CAMERA_DUMP_CHUNK_BYTES;
        printf("CAMERA_DATA offset=%u ", (unsigned)offset);
        for (size_t i = 0; i < chunk; ++i) {
            printf("%02x", s_frame->buf[offset + i]);
        }
        putchar('\n');
    }
    if (camera_operation_cancelled()) {
        printf("CAMERA_DUMP cancelled before end\n");
        release_frame();
        return ESP_ERR_INVALID_STATE;
    }
    printf("CAMERA_END bytes=%u fnv1a=%08lx\n",
           (unsigned)s_frame->len, (unsigned long)checksum);
    printf("CAMERA_DUMP_API_OK image_contents_require_host_JPEG_validation_and_visual_review\n");
    return ESP_OK;
}

esp_err_t camera_test_off(void)
{
    if (s_deinit_failed) {
        s_last_error = ESP_ERR_INVALID_STATE;
        camera_preview_diag_set(CAMERA_DIAG_STAGE_CLEANUP, s_last_error);
        printf("CAMERA_OFF refused reason=driver_deinit_failed; reboot required before retry\n");
        return s_last_error;
    }
    (void)release_frame();
    const esp_err_t idle_release_err = release_idle_frame();
    if (idle_release_err != ESP_OK && !s_driver_ready) {
        s_last_error = idle_release_err;
        return idle_release_err;
    }
    if (s_driver_ready) {
        const bool was_ready = s_driver_ready;
        esp_err_t err = esp_camera_deinit();
        s_driver_ready = false;
        atomic_store_explicit(&s_warm_standby, false, memory_order_release);
        atomic_store_explicit(&s_capture_active, false, memory_order_release);
        if (err != ESP_OK && was_ready) {
            s_camera_poisoned = true;
            s_deinit_failed = true;
            s_last_error = err;
            camera_preview_diag_set(CAMERA_DIAG_STAGE_CLEANUP, err);
            printf("CAMERA_OFF deinit_error=%s\n", esp_err_to_name(err));
            return err;
        }
    }
    if (s_probe_device != NULL) {
        esp_err_t err = i2c_master_bus_rm_device(s_probe_device);
        if (err != ESP_OK) {
            s_camera_poisoned = true;
            s_last_error = err;
            camera_preview_diag_set(CAMERA_DIAG_STAGE_CLEANUP, err);
            printf("CAMERA_OFF probe_device_remove_error=%s\n", esp_err_to_name(err));
            return err;
        }
        s_probe_device = NULL;
    }
    if (s_sccb_bus != NULL) {
        esp_err_t err = i2c_del_master_bus(s_sccb_bus);
        if (err != ESP_OK) {
            s_last_error = err;
            s_camera_poisoned = true;
            camera_preview_diag_set(CAMERA_DIAG_STAGE_CLEANUP, err);
            printf("CAMERA_OFF bus_delete_error=%s\n", esp_err_to_name(err));
            return err;
        }
        s_sccb_bus = NULL;
    }
    s_camera_poisoned = false;
    s_idle_frame = NULL;
    atomic_store_explicit(&s_warm_standby, false, memory_order_release);
    atomic_store_explicit(&s_capture_active, false, memory_order_release);
    s_last_error = ESP_OK;
    printf("CAMERA_OFF complete (camera driver and owned I2C1 bus released)\n");
    return ESP_OK;
}

void camera_test_status(void)
{
    const char *state = s_driver_ready ? "READY" :
                        ((s_camera_poisoned || s_sccb_bus != NULL) ? "ERROR" : "NOT_INITIALIZED");
    printf("CAMERA_STATUS state=%s frame=%s idle_frame=%s warm_standby=%d capture_active=%d last_error=%s sccb_port=1 sccb_pins=%d/%d sccb_hz=%d xclk_gpio=-1 assumed_xclk_hz=%d size=%dx%d format=JPEG fb=PSRAM psram_dma=%s max_jpeg_bytes=%d\n",
           state, s_frame != NULL ? "HELD" : "NONE", s_idle_frame != NULL ? "HELD" : "NONE",
           s_warm_standby ? 1 : 0, s_capture_active ? 1 : 0, esp_err_to_name(s_last_error),
           CAMERA_PIN_SCCB_SDA, CAMERA_PIN_SCCB_SCL, CAMERA_SCCB_FREQUENCY_HZ, CAMERA_XCLK_ASSUMED_HZ,
           CAMERA_FRAME_WIDTH, CAMERA_FRAME_HEIGHT, CAMERA_PSRAM_DMA_TEXT, CAMERA_JPEG_MAX_BYTES);
}
