#include <stdbool.h>
#include <stdatomic.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <ctype.h>
#include <errno.h>
#include <limits.h>

#include "driver/gpio.h"
#include "driver/i2c_master.h"
#include "esp_err.h"
#include "esp_heap_caps.h"
#include "esp_rom_sys.h"
#include "freertos/FreeRTOS.h"
#include "freertos/queue.h"
#include "freertos/semphr.h"
#include "freertos/task.h"
#include "audio_test.h"
#include "camera_test.h"
#include "device_control.h"
#include "diagnostic_service.h"
#include "display_test.h"
#include "hardware_config.h"
#include "net_config.h"
#include "device_config.h"
#include "run_mode.h"
#include "ble_provision.h"
#include "network_service.h"
#include "pwm_test.h"
#include "voice_service.h"
#include "wake_service.h"
#include "camera_preview.h"
#include "task_layout.h"

#define I2C_FREQUENCY_HZ   100000
#define I2C_TIMEOUT_MS     50
#define SCAN_FIRST_ADDRESS 0x08
#define SCAN_LAST_ADDRESS  0x77
#define COMMAND_MAX_LENGTH NETCFG_LINE_MAX
#define WORKER_STACK_BYTES 12288

static void heap_alloc_failed_diagnostic(size_t requested_size, uint32_t caps,
                                         const char *function_name)
{
    (void)function_name;
    esp_rom_printf("HEAP_ALLOC_FAILED size=%u caps=0x%08x\n",
                   (unsigned)requested_size, (unsigned)caps);
}

typedef enum {
    JOB_I2C,
    JOB_STATUS,
    JOB_TONE,
    JOB_SOUND,
    JOB_RECORD,
    JOB_LOOP,
    JOB_CODEC_PROBE,
    JOB_SELFLOOP,
    JOB_ADC_PROBE,
    JOB_ADC_RESET,
    JOB_PLAY,
    JOB_DUMP,
    JOB_LED,
    JOB_SERVO,
    JOB_SERVO_SWEEP,
    JOB_MOTOR,
    JOB_HOLD,
    JOB_BREATHE,
    JOB_STOP_MOTION,
    JOB_SCREEN,
    JOB_CAMERA,
    JOB_WIFI_CAMERA_PROBE,
    JOB_WIFI_CAMERA_CAPTURE,
    JOB_STOP,
} job_kind_t;

enum {
    SCREEN_ACTION_BOOT,
    SCREEN_ACTION_TEST,
    SCREEN_ACTION_INFO,
    SCREEN_ACTION_CLEAR,
    SCREEN_ACTION_STATUS,
    SCREEN_ACTION_WHITE,
    SCREEN_ACTION_COMPAT,
};

enum {
    CAMERA_ACTION_INFO,
    CAMERA_ACTION_PROBE,
    CAMERA_ACTION_CAPTURE,
    CAMERA_ACTION_DUMP,
    CAMERA_ACTION_OFF,
};

typedef struct {
    job_kind_t kind;
    unsigned argument;
    const char *name;
    bool diagnostics_lease;
    bool readonly_status_lease;
} diagnostic_job_t;

static _Atomic bool s_cancel_requested = false;
static _Atomic bool s_job_busy = false;
static _Atomic bool s_console_ready = false;
static QueueHandle_t s_job_queue;
static i2c_master_bus_handle_t s_i2c_bus;
static bool s_audio_init_attempted;
static bool s_audio_ready;
static bool s_pwm_init_attempted;
static bool s_pwm_ready;
static SemaphoreHandle_t s_camera_probe_request_mutex;
static SemaphoreHandle_t s_camera_probe_done;
static _Atomic bool s_camera_worker_active;
static diagnostic_camera_probe_result_t s_camera_probe_result;
static diagnostic_camera_capture_result_t s_camera_capture_result;

static void print_help(void);

bool diagnostics_cancelled(void)
{
    return atomic_load_explicit(&s_cancel_requested, memory_order_relaxed);
}

static void request_diagnostics_cancel(void)
{
    atomic_store_explicit(&s_cancel_requested, true, memory_order_release);
    voice_service_cancel();
}

typedef enum {
    PROBE_UNSEEN,
    PROBE_ACK,
    PROBE_NACK,
    PROBE_TIMEOUT,
    PROBE_ERROR,
} probe_state_t;

typedef struct {
    probe_state_t state;
    esp_err_t error;
} probe_result_t;

typedef struct {
    uint8_t reg;
    uint8_t value;
} register_read_t;

static probe_result_t s_probe_results[SCAN_LAST_ADDRESS - SCAN_FIRST_ADDRESS + 1];

static probe_result_t *probe_result_for(uint8_t address)
{
    return &s_probe_results[address - SCAN_FIRST_ADDRESS];
}

static const char *probe_state_name(probe_state_t state)
{
    switch (state) {
    case PROBE_ACK:     return "ACK";
    case PROBE_NACK:    return "MISSING";
    case PROBE_TIMEOUT: return "TIMEOUT";
    case PROBE_ERROR:   return "ERROR";
    case PROBE_UNSEEN:  return "UNSCANNED";
    default:            return "ERROR";
    }
}

static bool scan_bus(i2c_master_bus_handle_t bus)
{
    bool complete = true;

    for (uint8_t address = SCAN_FIRST_ADDRESS; address <= SCAN_LAST_ADDRESS; ++address) {
        if (diagnostics_cancelled()) {
            printf("SCAN_CANCELLED\n");
            complete = false;
            break;
        }
        probe_result_t *result = probe_result_for(address);
        esp_err_t err = i2c_master_probe(bus, address, I2C_TIMEOUT_MS);
        result->error = err;

        if (err == ESP_OK) {
            result->state = PROBE_ACK;
            printf("FOUND address=0x%02X\n", address);
        } else if (err == ESP_ERR_NOT_FOUND) {
            result->state = PROBE_NACK;
        } else if (err == ESP_ERR_TIMEOUT) {
            result->state = PROBE_TIMEOUT;
            printf("SCAN_ABORT address=0x%02X error=%s\n", address, esp_err_to_name(err));
            complete = false;
            break;
        } else {
            result->state = PROBE_ERROR;
            printf("SCAN_ABORT address=0x%02X error=%s\n", address, esp_err_to_name(err));
            complete = false;
            break;
        }
    }

    return complete;
}

static bool read_device_registers(i2c_master_bus_handle_t bus, uint8_t address,
                                  register_read_t *registers, size_t count)
{
    const i2c_device_config_t device_config = {
        .dev_addr_length = I2C_ADDR_BIT_LEN_7,
        .device_address = address,
        .scl_speed_hz = I2C_FREQUENCY_HZ,
    };
    i2c_master_dev_handle_t device = NULL;
    esp_err_t err = i2c_master_bus_add_device(bus, &device_config, &device);
    if (err != ESP_OK) {
        printf("REG_READ address=0x%02X add_device=%s\n", address, esp_err_to_name(err));
        return false;
    }

    bool ok = true;
    for (size_t i = 0; i < count; ++i) {
        if (diagnostics_cancelled()) {
            printf("REG_READ address=0x%02X cancelled\n", address);
            ok = false;
            break;
        }
        err = i2c_master_transmit_receive(device, &registers[i].reg, 1,
                                          &registers[i].value, 1, I2C_TIMEOUT_MS);
        if (err != ESP_OK) {
            printf("REG_READ address=0x%02X reg=0x%02X error=%s\n",
                   address, registers[i].reg, esp_err_to_name(err));
            ok = false;
            break;
        }
    }

    esp_err_t remove_err = i2c_master_bus_rm_device(device);
    if (remove_err != ESP_OK) {
        printf("REG_READ address=0x%02X remove_device=%s\n",
               address, esp_err_to_name(remove_err));
        ok = false;
    }
    return ok;
}

static bool inspect_pca9685(i2c_master_bus_handle_t bus, uint8_t address)
{
    register_read_t registers[] = {
        {.reg = 0x00}, /* MODE1 */
        {.reg = 0x01}, /* MODE2 */
        {.reg = 0xFE}, /* PRESCALE */
    };
    if (!read_device_registers(bus, address, registers,
                               sizeof(registers) / sizeof(registers[0]))) {
        printf("PCA_EXPECTED address=0x%02X register_read=ERROR\n", address);
        return false;
    }

    printf("PCA_EXPECTED address=0x%02X register_read=OK MODE1=0x%02X MODE2=0x%02X PRESCALE=0x%02X\n",
           address, registers[0].value, registers[1].value, registers[2].value);
    return true;
}

static bool inspect_es8311(i2c_master_bus_handle_t bus, uint8_t address)
{
    register_read_t registers[] = {
        {.reg = 0xFD}, /* CHIP ID1 */
        {.reg = 0xFE}, /* CHIP ID2 */
        {.reg = 0xFF}, /* VERSION */
    };
    if (!read_device_registers(bus, address, registers,
                               sizeof(registers) / sizeof(registers[0]))) {
        printf("ES8311_CANDIDATE address=0x%02X identity_read=ERROR\n", address);
        return false;
    }

    printf("ES8311_CANDIDATE address=0x%02X identity_read=OK rawID=0x%02X%02X version=0x%02X\n",
           address, registers[0].value, registers[1].value, registers[2].value);
    return true;
}

static bool report_expected_probe(uint8_t address, const char *name, bool scan_complete)
{
    const probe_result_t *result = probe_result_for(address);
    if (result->state == PROBE_UNSEEN && !scan_complete) {
        printf("%s address=0x%02X status=ERROR (scan aborted; address not reached)\n", name, address);
        return false;
    }
    if (result->state == PROBE_ACK) {
        printf("%s address=0x%02X status=ACK\n", name, address);
        return true;
    }
    if (result->state == PROBE_NACK) {
        printf("%s address=0x%02X status=MISSING\n", name, address);
        return false;
    }
    printf("%s address=0x%02X status=%s error=%s\n", name, address,
           probe_state_name(result->state), esp_err_to_name(result->error));
    return false;
}

static esp_err_t run_i2c_diagnostic(i2c_master_bus_handle_t bus)
{
    const int sda = gpio_get_level(I2C_SDA_GPIO);
    const int scl = gpio_get_level(I2C_SCL_GPIO);
    if (sda == 0 || scl == 0) {
        printf("BUS_LOW SDA(GPIO%d)=%d SCL(GPIO%d)=%d; scan skipped\n",
               I2C_SDA_GPIO, sda, I2C_SCL_GPIO, scl);
        return ESP_ERR_INVALID_STATE;
    }

    for (size_t i = 0; i < sizeof(s_probe_results) / sizeof(s_probe_results[0]); ++i) {
        s_probe_results[i].state = PROBE_UNSEEN;
        s_probe_results[i].error = ESP_OK;
    }

    printf("I2C_SCAN begin range=0x%02X..0x%02X\n", SCAN_FIRST_ADDRESS, SCAN_LAST_ADDRESS);
    const bool scan_complete = scan_bus(bus);

    const bool servo_ack = report_expected_probe(0x40, "SERVO_PCA9685_EXPECTED", scan_complete);
    const bool motor_ack = report_expected_probe(0x41, "MOTOR_PCA9685_EXPECTED", scan_complete);
    const bool es18_ack = report_expected_probe(0x18, "ES8311_ADDRESS_CANDIDATE", scan_complete);
    const bool es19_ack = report_expected_probe(0x19, "ES8311_ADDRESS_CANDIDATE", scan_complete);
    const probe_result_t *all_call = probe_result_for(0x70);
    if (all_call->state == PROBE_ACK) {
        printf("I2C_GROUP_ADDRESS address=0x70 ACK (PCA9685 ALLCALL; shared group, not a separate board)\n");
    }

    bool servo_read_ok = false;
    bool motor_read_ok = false;
    bool es_read_ok = false;
    bool es_read_error = false;
    if (scan_complete) {
        if (servo_ack) {
            servo_read_ok = inspect_pca9685(bus, 0x40);
        }
        if (motor_ack) {
            motor_read_ok = inspect_pca9685(bus, 0x41);
        }
        if (es18_ack) {
            const bool read_ok = inspect_es8311(bus, 0x18);
            es_read_ok |= read_ok;
            es_read_error |= !read_ok;
        }
        if (es19_ack) {
            const bool read_ok = inspect_es8311(bus, 0x19);
            es_read_ok |= read_ok;
            es_read_error |= !read_ok;
        }
    }

    if (!scan_complete) {
        printf("SUMMARY BUS_ERROR scan incomplete; no absence claims for unscanned addresses\n");
        return ESP_FAIL;
    } else if (servo_read_ok && motor_read_ok && es_read_ok && !es_read_error) {
        printf("SUMMARY I2C_COMMUNICATION_OK servo=REG_READ_OK motor=REG_READ_OK ES8311_candidate=IDENTITY_READ_OK; bus communication only\n");
        return ESP_OK;
    } else {
        const char *es_status = es_read_error
                                    ? (es_read_ok ? "READ_ERROR (another candidate read OK)" : "READ_ERROR")
                                    : (es_read_ok ? "IDENTITY_READ_OK"
                                                  : ((es18_ack || es19_ack) ? "ERROR" : "MISSING"));
        printf("SUMMARY I2C_COMMUNICATION_INCOMPLETE servo=%s motor=%s ES8311_candidate=%s\n",
               servo_read_ok ? "REG_READ_OK" : (servo_ack ? "ERROR" : "MISSING"),
               motor_read_ok ? "REG_READ_OK" : (motor_ack ? "ERROR" : "MISSING"),
               es_status);
        return ESP_ERR_NOT_FOUND;
    }
}

static esp_err_t initialize_bus_if_idle(void)
{
    if (s_i2c_bus != NULL) {
        return ESP_OK;
    }

    const int sda = gpio_get_level(I2C_SDA_GPIO);
    const int scl = gpio_get_level(I2C_SCL_GPIO);
    if (sda == 0 || scl == 0) {
        printf("BUS_LOW SDA(GPIO%d)=%d SCL(GPIO%d)=%d; I2C unavailable\n",
               I2C_SDA_GPIO, sda, I2C_SCL_GPIO, scl);
        return ESP_ERR_INVALID_STATE;
    }

    const i2c_master_bus_config_t bus_config = {
        .i2c_port = I2C_NUM_0,
        .sda_io_num = I2C_SDA_GPIO,
        .scl_io_num = I2C_SCL_GPIO,
        .clk_source = I2C_CLK_SRC_DEFAULT,
        .glitch_ignore_cnt = 7,
        .flags.enable_internal_pullup = false,
    };
    esp_err_t err = i2c_new_master_bus(&bus_config, &s_i2c_bus);
    if (err != ESP_OK) {
        printf("I2C_INIT error=%s\n", esp_err_to_name(err));
        return err;
    }

    s_pwm_init_attempted = true;
    err = pwm_test_init(s_i2c_bus);
    s_pwm_ready = (err == ESP_OK);
    printf("PWM_INIT %s\n", esp_err_to_name(err));

    s_audio_init_attempted = true;
    err = audio_test_init(s_i2c_bus);
    s_audio_ready = (err == ESP_OK);
    printf("AUDIO_INIT %s\n", esp_err_to_name(err));
    if (s_pwm_ready && PWM_LED_BREATHE_ON_BOOT) {
        err = pwm_test_breathe_start();
        printf("PWM_LED_BREATHE_BOOT %s\n", esp_err_to_name(err));
    }
    return ESP_OK;
}

static esp_err_t run_job(const diagnostic_job_t *job)
{
    switch (job->kind) {
    case JOB_I2C:
        if (s_i2c_bus == NULL) {
            esp_err_t err = initialize_bus_if_idle();
            if (err != ESP_OK) {
                return err;
            }
        }
        {
            const bool resume_breathe = s_pwm_ready && pwm_test_breathe_is_active();
            esp_err_t pause_err = ESP_OK;
            if (resume_breathe) {
                pause_err = pwm_test_breathe_pause();
                if (pause_err != ESP_OK) return pause_err;
            }
            esp_err_t diagnostic_err = run_i2c_diagnostic(s_i2c_bus);
            if (resume_breathe && !diagnostics_cancelled()) {
                esp_err_t resume_err = pwm_test_breathe_start();
                printf("PWM_BREATHE_RESUME %s\n", esp_err_to_name(resume_err));
                if (diagnostic_err == ESP_OK) diagnostic_err = resume_err;
            }
            return diagnostic_err;
        }
    case JOB_STATUS: {
        const bool manual_mode = device_control_is_manual_mode();
        printf("STATUS bus=%s pwm=%s audio=%s\n",
               s_i2c_bus != NULL ? "READY" : "UNAVAILABLE",
               s_pwm_ready ? "READY" : (s_pwm_init_attempted ? "ERROR" : "NOT_INITIALIZED"),
               s_audio_ready ? "READY" : (s_audio_init_attempted ? "ERROR" : "NOT_INITIALIZED"));
        esp_err_t status_err = ESP_OK;
        if (manual_mode) {
            printf("STATUS manual control active; peripheral register reads skipped\n");
        } else {
            if (s_pwm_ready) status_err = pwm_test_status();
            if (s_audio_ready) audio_test_status();
            camera_test_status();
        }
        display_test_status();
        network_service_status();
        return status_err;
    }
    case JOB_TONE:   return s_audio_ready ? audio_test_tone() : ESP_ERR_INVALID_STATE;
    case JOB_SOUND:  return s_audio_ready ? audio_test_sound() : ESP_ERR_INVALID_STATE;
    case JOB_RECORD: return s_audio_ready ? audio_test_record() : ESP_ERR_INVALID_STATE;
    case JOB_LOOP:   return s_audio_ready ? audio_test_loop() : ESP_ERR_INVALID_STATE;
    case JOB_CODEC_PROBE: return s_audio_ready ? audio_test_codecprobe() : ESP_ERR_INVALID_STATE;
    case JOB_SELFLOOP: return s_audio_ready ? audio_test_selfloop() : ESP_ERR_INVALID_STATE;
    case JOB_ADC_PROBE: return s_audio_ready ? audio_test_adcprobe() : ESP_ERR_INVALID_STATE;
    case JOB_ADC_RESET: return s_audio_ready ? audio_test_adcreset() : ESP_ERR_INVALID_STATE;
    case JOB_PLAY:   return s_audio_ready ? audio_test_play() : ESP_ERR_INVALID_STATE;
    case JOB_DUMP:   return s_audio_ready ? audio_test_dump() : ESP_ERR_INVALID_STATE;
    case JOB_LED:    return s_pwm_ready ? pwm_test_led() : ESP_ERR_INVALID_STATE;
    case JOB_SERVO:  return s_pwm_ready ? pwm_test_servo(job->argument) : ESP_ERR_INVALID_STATE;
    case JOB_SERVO_SWEEP: return s_pwm_ready ? pwm_test_servo_sweep(job->argument) : ESP_ERR_INVALID_STATE;
    case JOB_MOTOR:  return s_pwm_ready ? pwm_test_motor(job->argument) : ESP_ERR_INVALID_STATE;
    case JOB_HOLD:   return s_pwm_ready ? pwm_test_hold(job->argument) : ESP_ERR_INVALID_STATE;
    case JOB_BREATHE: return s_pwm_ready ? pwm_test_breathe_start() : ESP_ERR_INVALID_STATE;
    case JOB_STOP_MOTION: return ESP_OK;
    case JOB_SCREEN:
        switch (job->argument) {
        case SCREEN_ACTION_BOOT: return display_test_boot();
        case SCREEN_ACTION_TEST: return display_test_run();
        case SCREEN_ACTION_INFO: return display_test_info();
        case SCREEN_ACTION_CLEAR: return display_test_clear();
        case SCREEN_ACTION_WHITE: return display_test_white();
        case SCREEN_ACTION_COMPAT: return display_test_compat();
        case SCREEN_ACTION_STATUS: display_test_status(); return ESP_OK;
        default: return ESP_ERR_INVALID_ARG;
        }
    case JOB_CAMERA:
        switch (job->argument) {
        case CAMERA_ACTION_INFO: return camera_test_info();
        case CAMERA_ACTION_PROBE: return camera_test_probe();
        case CAMERA_ACTION_CAPTURE: return camera_test_capture();
        case CAMERA_ACTION_DUMP: return camera_test_dump();
        case CAMERA_ACTION_OFF: return camera_test_off();
        default: return ESP_ERR_INVALID_ARG;
        }
    case JOB_WIFI_CAMERA_PROBE:
        return camera_test_probe_profile((camera_probe_profile_t)job->argument,
                                         &s_camera_probe_result.report);
    case JOB_WIFI_CAMERA_CAPTURE:
        return camera_test_capture_snapshot(&s_camera_capture_result);
    case JOB_STOP:
        return ESP_OK;
    default:
        return ESP_ERR_INVALID_ARG;
    }
}

static void diagnostic_worker(void *argument)
{
    (void)argument;
    diagnostic_job_t job;
    while (xQueueReceive(s_job_queue, &job, portMAX_DELAY) == pdTRUE) {
        wake_service_suspend();
        const bool boot_screen_job = job.kind == JOB_SCREEN &&
                                     job.argument == SCREEN_ACTION_BOOT;
        if (!boot_screen_job) {
            printf("CMD_BEGIN cmd=%s\n", job.name);
        }
        const bool manual_status = job.kind == JOB_STATUS && device_control_is_manual_mode();
        esp_err_t rc = ESP_OK;
        const bool need_pwm_lock = s_pwm_ready && !manual_status;
        const bool need_display_lock = job.kind == JOB_SCREEN || job.kind == JOB_STATUS;
        bool pwm_locked = false;
        bool display_locked = false;
        const bool camera_job = job.kind == JOB_CAMERA ||
                                job.kind == JOB_WIFI_CAMERA_PROBE ||
                                job.kind == JOB_WIFI_CAMERA_CAPTURE ||
                                (job.kind == JOB_STATUS && !manual_status);
        bool camera_owner_locked = false;
        bool camera_warmup_hold = false;
        bool camera_release_confirmed = false;
        esp_err_t camera_cleanup_rc = ESP_ERR_INVALID_STATE;
        /* Camera init/capture may block while the prior preview frame drains.
         * Acquire camera ownership before PWM/display so this wait cannot stall
         * control or status work holding those shared resources. */
        if (camera_job) {
            rc = wake_service_camera_warmup_hold(true, 2500);
            camera_warmup_hold = true;
            if (rc == ESP_OK) {
                rc = camera_preview_stop_and_wait(5000);
                camera_release_confirmed = rc == ESP_OK;
                if (rc == ESP_OK) {
                    camera_owner_locked = camera_test_owner_take(2500);
                    if (!camera_owner_locked) rc = ESP_ERR_TIMEOUT;
                }
            }
        }
        if (need_pwm_lock) {
            if (rc == ESP_OK) {
                rc = pwm_test_control_lock(1000);
                pwm_locked = rc == ESP_OK;
            }
        }
        if (rc == ESP_OK && need_display_lock) {
            rc = display_test_lock(1000);
            display_locked = rc == ESP_OK;
        }
        if (rc == ESP_OK) rc = run_job(&job);
        if (camera_owner_locked) {
            camera_cleanup_rc = camera_test_off();
            camera_release_confirmed = camera_cleanup_rc == ESP_OK;
            if (rc == ESP_OK && camera_cleanup_rc != ESP_OK) rc = camera_cleanup_rc;
        }
        wake_service_capture_complete();
        if (display_locked) display_test_unlock();
        const bool cancelled = diagnostics_cancelled();
        esp_err_t stop_rc = ESP_OK;
        if (job.kind == JOB_SCREEN && job.argument == SCREEN_ACTION_BOOT && !cancelled) {
            printf("PWM_CLEANUP skipped reason=boot_screen_job\n");
        } else if ((job.kind == JOB_CAMERA || job.kind == JOB_WIFI_CAMERA_PROBE ||
                    job.kind == JOB_WIFI_CAMERA_CAPTURE) && !cancelled) {
            printf("PWM_CLEANUP skipped reason=camera_job\n");
        } else if (manual_status) {
            printf("PWM_CLEANUP skipped reason=manual_status_read_only\n");
        } else if (s_pwm_init_attempted && pwm_locked) {
            if (job.kind == JOB_STOP || cancelled || rc != ESP_OK) {
                stop_rc = pwm_test_stop();
            } else {
                stop_rc = pwm_test_cleanup_motion();
                if (stop_rc != ESP_OK) {
                    printf("PWM_CLEANUP motion_error=%s; forcing global stop\n", esp_err_to_name(stop_rc));
                    esp_err_t full_stop_rc = pwm_test_stop();
                    if (full_stop_rc != ESP_OK) {
                        printf("PWM_CLEANUP global_stop_error=%s\n", esp_err_to_name(full_stop_rc));
                    }
                }
            }
        } else {
            printf("PWM_CLEANUP skipped reason=pwm_not_initialized\n");
        }
        if (!boot_screen_job) {
            printf("CMD_DONE cmd=%s rc=%s stop_rc=%s cancelled=%d\n",
                   job.name, esp_err_to_name(rc), esp_err_to_name(stop_rc), cancelled ? 1 : 0);
        }
        if (pwm_locked) pwm_test_control_unlock();
        if (job.diagnostics_lease) device_control_set_diagnostics_active(false);
        if (job.readonly_status_lease) device_control_set_readonly_status_active(false);
        atomic_store_explicit(&s_job_busy, false, memory_order_release);
        if (job.kind == JOB_WIFI_CAMERA_CAPTURE) {
            if (s_camera_capture_result.stage == NULL ||
                strcmp(s_camera_capture_result.stage, "queued") == 0) {
                s_camera_capture_result.stage = "worker";
                s_camera_capture_result.capture_rc = rc;
                s_camera_capture_result.cleanup_rc = camera_cleanup_rc;
            }
            s_camera_capture_result.cancelled = cancelled || s_camera_capture_result.cancelled;
            if (s_camera_probe_done != NULL) {
                (void)xSemaphoreGive(s_camera_probe_done);
            }
            atomic_store_explicit(&s_camera_worker_active, false, memory_order_release);
        }
        if (job.kind == JOB_WIFI_CAMERA_PROBE) {
            s_camera_probe_result.rc = rc;
            s_camera_probe_result.cancelled = cancelled || s_camera_probe_result.report.cancelled;
            s_camera_probe_result.report.cancelled = s_camera_probe_result.cancelled;
            s_camera_probe_result.stop_attempted = s_pwm_init_attempted && cancelled;
            s_camera_probe_result.stop_rc = stop_rc;
            if (s_camera_probe_done != NULL) {
                (void)xSemaphoreGive(s_camera_probe_done);
            }
            atomic_store_explicit(&s_camera_worker_active, false, memory_order_release);
        }
        if (camera_release_confirmed) {
            if (camera_owner_locked) {
                camera_test_owner_give();
                camera_owner_locked = false;
            }
            if (camera_warmup_hold) {
                (void)wake_service_camera_warmup_hold(false, 0);
                camera_warmup_hold = false;
            }
        } else if (camera_job) {
            printf("CAMERA_DIAGNOSTIC cleanup_unconfirmed wake_hold=1 reboot_required=1\n");
        }
        if (boot_screen_job) {
            atomic_store_explicit(&s_console_ready, true, memory_order_release);
            print_help();
        }
    }
}

static bool parse_unsigned(const char *token, unsigned *value)
{
    if (token == NULL || token[0] == '\0' || token[0] == '-') {
        return false;
    }
    errno = 0;
    char *end = NULL;
    unsigned long parsed = strtoul(token, &end, 10);
    if (errno == ERANGE || end == token || *end != '\0' || parsed > UINT_MAX) {
        return false;
    }
    *value = (unsigned)parsed;
    return true;
}

static bool submit_job(const diagnostic_job_t *job, bool is_stop)
{
    if (!is_stop && device_control_ota_is_active()) {
        printf("CMD_REJECTED ota_maintenance\n");
        return false;
    }
    if (!is_stop && job->kind != JOB_STATUS && job->kind != JOB_STOP_MOTION &&
        device_control_is_manual_mode()) {
        printf("CMD_REJECTED manual_control_active; send stop or exit manual mode first\n");
        return false;
    }
    if (!is_stop && job->kind != JOB_STATUS && job->kind != JOB_STOP_MOTION &&
        device_control_motion_active()) {
        printf("CMD_REJECTED device_motion_active\n");
        return false;
    }
    bool expected = false;
    if (!is_stop) {
        if (atomic_load_explicit(&s_job_busy, memory_order_acquire)) {
            printf("CMD_REJECTED busy\n");
            return false;
        }
        atomic_store_explicit(&s_cancel_requested, false, memory_order_relaxed);
    } else {
        atomic_store_explicit(&s_cancel_requested, true, memory_order_relaxed);
        voice_service_cancel();
        device_control_local_stop(false);
        if (atomic_load_explicit(&s_job_busy, memory_order_acquire)) {
            printf("CMD_CANCEL_REQUESTED\n");
            return true;
        }
    }

    if (!atomic_compare_exchange_strong_explicit(&s_job_busy, &expected, true,
                                                  memory_order_acq_rel, memory_order_acquire)) {
        if (is_stop) {
            printf("CMD_CANCEL_REQUESTED\n");
            return true;
        }
        printf("CMD_REJECTED busy\n");
        return false;
    }

    const bool read_only_manual_status = job->kind == JOB_STATUS && device_control_is_manual_mode();
    const bool stop_job = job->kind == JOB_STOP || job->kind == JOB_STOP_MOTION;
    bool diagnostics_lease = false;
    bool readonly_status_lease = false;
    if (read_only_manual_status) {
        readonly_status_lease = device_control_set_readonly_status_active(true);
    } else if (!stop_job) {
        diagnostics_lease = device_control_set_diagnostics_active(true);
    }
    if (!stop_job && !diagnostics_lease && !readonly_status_lease) {
        atomic_store_explicit(&s_job_busy, false, memory_order_release);
        printf("CMD_REJECTED device_motion_active\n");
        return false;
    }

    diagnostic_job_t queued_job = *job;
    queued_job.diagnostics_lease = diagnostics_lease;
    queued_job.readonly_status_lease = readonly_status_lease;
    if (xQueueSend(s_job_queue, &queued_job, 0) != pdTRUE) {
        atomic_store_explicit(&s_job_busy, false, memory_order_release);
        if (diagnostics_lease) {
            device_control_set_diagnostics_active(false);
        }
        if (readonly_status_lease) device_control_set_readonly_status_active(false);
        printf("CMD_REJECTED queue_full\n");
        return false;
    }
    printf("CMD_ACCEPTED cmd=%s\n", job->name);
    return true;
}

esp_err_t diagnostic_service_init(void)
{
    esp_err_t camera_owner_err = camera_test_owner_init();
    if (camera_owner_err != ESP_OK) return camera_owner_err;
    if (s_camera_probe_request_mutex != NULL || s_camera_probe_done != NULL) {
        return ESP_ERR_INVALID_STATE;
    }
    s_camera_probe_request_mutex = xSemaphoreCreateMutex();
    s_camera_probe_done = xSemaphoreCreateBinary();
    if (s_camera_probe_request_mutex == NULL || s_camera_probe_done == NULL) {
        if (s_camera_probe_request_mutex != NULL) vSemaphoreDelete(s_camera_probe_request_mutex);
        if (s_camera_probe_done != NULL) vSemaphoreDelete(s_camera_probe_done);
        s_camera_probe_request_mutex = NULL;
        s_camera_probe_done = NULL;
        return ESP_ERR_NO_MEM;
    }
    atomic_store_explicit(&s_camera_worker_active, false, memory_order_release);
    return ESP_OK;
}

esp_err_t diagnostic_service_camera_probe_profile(camera_probe_profile_t profile,
                                                   diagnostic_camera_probe_result_t *result)
{
    if (result == NULL) return ESP_ERR_INVALID_ARG;
    if (profile < CAMERA_PROBE_PROFILE_BASIC || profile > CAMERA_PROBE_PROFILE_SIGNALS) {
        return ESP_ERR_INVALID_ARG;
    }
    if (s_job_queue == NULL || s_camera_probe_request_mutex == NULL ||
        s_camera_probe_done == NULL || !atomic_load_explicit(&s_console_ready, memory_order_acquire)) {
        return ESP_ERR_NOT_FOUND;
    }
    if (xSemaphoreTake(s_camera_probe_request_mutex, 0) != pdTRUE) return ESP_ERR_INVALID_STATE;
    if (atomic_load_explicit(&s_camera_worker_active, memory_order_acquire)) {
        xSemaphoreGive(s_camera_probe_request_mutex);
        return ESP_ERR_INVALID_STATE;
    }
    while (xSemaphoreTake(s_camera_probe_done, 0) == pdTRUE) {}
    if (s_camera_capture_result.jpeg != NULL) {
        heap_caps_free(s_camera_capture_result.jpeg);
        s_camera_capture_result.jpeg = NULL;
    }
    memset(&s_camera_capture_result, 0, sizeof(s_camera_capture_result));
    memset(&s_camera_probe_result, 0, sizeof(s_camera_probe_result));
    s_camera_probe_result.report.rc = ESP_ERR_INVALID_STATE;
    s_camera_probe_result.report.scan_rc = ESP_ERR_INVALID_STATE;
    s_camera_probe_result.report.cleanup_rc = ESP_ERR_INVALID_STATE;
    s_camera_probe_result.rc = ESP_ERR_INVALID_STATE;
    s_camera_probe_result.stop_rc = ESP_ERR_INVALID_STATE;

    diagnostic_job_t job = {
        .kind = JOB_WIFI_CAMERA_PROBE,
        .argument = (unsigned)profile,
        .name = profile == CAMERA_PROBE_PROFILE_BASIC ? "camera_probe_basic" :
                profile == CAMERA_PROBE_PROFILE_WAKE100 ? "camera_probe_wake100" :
                profile == CAMERA_PROBE_PROFILE_WAKE500 ? "camera_probe_wake500" :
                profile == CAMERA_PROBE_PROFILE_SOFT10 ? "camera_probe_soft10" :
                profile == CAMERA_PROBE_PROFILE_SOFT25 ? "camera_probe_soft25" :
                profile == CAMERA_PROBE_PROFILE_SOFT50 ? "camera_probe_soft50" :
                profile == CAMERA_PROBE_PROFILE_SWAP10 ? "camera_probe_swap10" :
                "camera_probe_signals",
    };
    atomic_store_explicit(&s_camera_worker_active, true, memory_order_release);
    if (!submit_job(&job, false)) {
        atomic_store_explicit(&s_camera_worker_active, false, memory_order_release);
        xSemaphoreGive(s_camera_probe_request_mutex);
        return ESP_ERR_INVALID_STATE;
    }
    if (xSemaphoreTake(s_camera_probe_done, pdMS_TO_TICKS(20000)) != pdTRUE) {
        xSemaphoreGive(s_camera_probe_request_mutex);
        return ESP_ERR_TIMEOUT;
    }
    *result = s_camera_probe_result;
    xSemaphoreGive(s_camera_probe_request_mutex);
    return ESP_OK;
}


esp_err_t diagnostic_service_camera_capture(diagnostic_camera_capture_result_t *result)
{
    if (result == NULL) return ESP_ERR_INVALID_ARG;
    memset(result, 0, sizeof(*result));
    if (s_job_queue == NULL || s_camera_probe_request_mutex == NULL ||
        s_camera_probe_done == NULL ||
        !atomic_load_explicit(&s_console_ready, memory_order_acquire)) {
        return ESP_ERR_NOT_FOUND;
    }
    if (xSemaphoreTake(s_camera_probe_request_mutex, 0) != pdTRUE) {
        return ESP_ERR_INVALID_STATE;
    }
    if (atomic_load_explicit(&s_camera_worker_active, memory_order_acquire)) {
        xSemaphoreGive(s_camera_probe_request_mutex);
        return ESP_ERR_INVALID_STATE;
    }
    while (xSemaphoreTake(s_camera_probe_done, 0) == pdTRUE) {}
    if (s_camera_capture_result.jpeg != NULL) {
        heap_caps_free(s_camera_capture_result.jpeg);
        s_camera_capture_result.jpeg = NULL;
    }
    memset(&s_camera_capture_result, 0, sizeof(s_camera_capture_result));
    s_camera_capture_result.capture_rc = ESP_ERR_INVALID_STATE;
    s_camera_capture_result.cleanup_rc = ESP_ERR_INVALID_STATE;
    s_camera_capture_result.stage = "queued";

    const diagnostic_job_t job = {
        .kind = JOB_WIFI_CAMERA_CAPTURE,
        .argument = 0,
        .name = "camera_capture_wifi",
    };
    atomic_store_explicit(&s_camera_worker_active, true, memory_order_release);
    if (!submit_job(&job, false)) {
        atomic_store_explicit(&s_camera_worker_active, false, memory_order_release);
        xSemaphoreGive(s_camera_probe_request_mutex);
        return ESP_ERR_INVALID_STATE;
    }
    if (xSemaphoreTake(s_camera_probe_done, pdMS_TO_TICKS(20000)) != pdTRUE) {
        xSemaphoreGive(s_camera_probe_request_mutex);
        return ESP_ERR_TIMEOUT;
    }
    *result = s_camera_capture_result;
    s_camera_capture_result.jpeg = NULL;
    xSemaphoreGive(s_camera_probe_request_mutex);
    return ESP_OK;
}

static void print_help(void)
{
    if (!atomic_load_explicit(&s_console_ready, memory_order_acquire)) {
        printf("BOOT_BUSY display_initialization_in_progress\n");
        return;
    }
    printf("COMMANDS: help | netcfg <base64-json> | net status | mode [pc|standalone] | cloud [status] | i2c | status | tone | sound | record | loop | codecprobe | selfloop | adcprobe | adcreset | play | dump | led | breathe | servo 0..5 | servo sweep 0..5 | motor 1..2 | hold 1|2|both | screen [test|info|clear|white|compat|status] | camera [probe|info|capture|dump|off] | stop [motion]\n");
}

static void handle_line(char *line)
{
    char *tokens[3] = {0};
    size_t token_count = 0;
    char *cursor = line;
    while (*cursor != '\0') {
        while (isspace((unsigned char)*cursor)) ++cursor;
        if (*cursor == '\0') break;
        if (token_count == 3) {
            printf("CMD_ERROR invalid syntax\n");
            return;
        }
        tokens[token_count++] = cursor;
        while (*cursor != '\0' && !isspace((unsigned char)*cursor)) ++cursor;
        if (*cursor != '\0') *cursor++ = '\0';
    }
    if (token_count == 0) return;
    if (token_count == 1 && strcmp(tokens[0], "help") == 0) {
        print_help();
        return;
    }
    if (token_count == 2 && strcmp(tokens[0], "ble") == 0 && strcmp(tokens[1], "start") == 0) {
        printf("BLE_PROVISION_OPEN %s\n",esp_err_to_name(ble_provision_open()));
        return;
    }
    if (token_count == 2 && strcmp(tokens[0], "ble") == 0 && strcmp(tokens[1], "stop") == 0) {
        printf("BLE_PROVISION_CLOSE %s\n",esp_err_to_name(ble_provision_close()));
        return;
    }
    if (token_count == 2 && strcmp(tokens[0], "netcfg") == 0) {
        esp_err_t err = ble_provision_close();
        if (err == ESP_OK) err = net_config_store_base64(tokens[1]);
        if (err == ESP_OK) {
            printf("NET_CONFIG_OK credentials_saved=1\n");
            network_service_request_reconfigure();
        } else {
            printf("NET_CONFIG_ERROR error=%s credentials_omitted=1\n", esp_err_to_name(err));
        }
        return;
    }
    if (token_count == 2 && strcmp(tokens[0], "net") == 0 && strcmp(tokens[1], "status") == 0) {
        network_service_status();
        return;
    }
    if (token_count == 1 && strcmp(tokens[0], "mode") == 0) {
        printf("RUN_MODE mode=%s\n", run_mode_name(run_mode_get()));
        return;
    }
    if (token_count == 2 && strcmp(tokens[0], "mode") == 0) {
        device_run_mode_t mode;
        if (!run_mode_parse(tokens[1], &mode)) {
            printf("RUN_MODE_ERROR invalid_mode expected=pc|standalone\n");
            return;
        }
        const esp_err_t mode_err = run_mode_set(mode, "serial");
        if (mode_err == ESP_OK) printf("RUN_MODE_SET mode=%s\n", run_mode_name(run_mode_get()));
        else printf("RUN_MODE_ERROR %s\n", esp_err_to_name(mode_err));
        return;
    }
    if (token_count == 1 && strcmp(tokens[0], "cloud") == 0) {
        device_config_report();
        return;
    }
    if (token_count == 2 && strcmp(tokens[0], "cloud") == 0 && strcmp(tokens[1], "status") == 0) {
        device_config_report();
        return;
    }

    diagnostic_job_t job = {0};
    if (token_count == 1 && strcmp(tokens[0], "i2c") == 0) {
        job = (diagnostic_job_t){JOB_I2C, 0, "i2c", false, false};
    } else if (token_count == 1 && strcmp(tokens[0], "status") == 0) {
        job = (diagnostic_job_t){JOB_STATUS, 0, "status", false, false};
    } else if (token_count == 1 && strcmp(tokens[0], "tone") == 0) {
        job = (diagnostic_job_t){JOB_TONE, 0, "tone", false, false};
    } else if (token_count == 1 && strcmp(tokens[0], "sound") == 0) {
        job = (diagnostic_job_t){JOB_SOUND, 0, "sound", false, false};
    } else if (token_count == 1 && strcmp(tokens[0], "record") == 0) {
        job = (diagnostic_job_t){JOB_RECORD, 0, "record", false, false};
    } else if (token_count == 1 && strcmp(tokens[0], "loop") == 0) {
        job = (diagnostic_job_t){JOB_LOOP, 0, "loop", false, false};
    } else if (token_count == 1 && strcmp(tokens[0], "codecprobe") == 0) {
        job = (diagnostic_job_t){JOB_CODEC_PROBE, 0, "codecprobe", false, false};
    } else if (token_count == 1 && strcmp(tokens[0], "selfloop") == 0) {
        job = (diagnostic_job_t){JOB_SELFLOOP, 0, "selfloop", false, false};
    } else if (token_count == 1 && strcmp(tokens[0], "adcprobe") == 0) {
        job = (diagnostic_job_t){JOB_ADC_PROBE, 0, "adcprobe", false, false};
    } else if (token_count == 1 && strcmp(tokens[0], "adcreset") == 0) {
        job = (diagnostic_job_t){JOB_ADC_RESET, 0, "adcreset", false, false};
    } else if (token_count == 1 && strcmp(tokens[0], "play") == 0) {
        job = (diagnostic_job_t){JOB_PLAY, 0, "play", false, false};
    } else if (token_count == 1 && strcmp(tokens[0], "dump") == 0) {
        job = (diagnostic_job_t){JOB_DUMP, 0, "dump", false, false};
    } else if (token_count == 1 && strcmp(tokens[0], "led") == 0) {
        job = (diagnostic_job_t){JOB_LED, 0, "led", false, false};
    } else if (token_count == 1 && strcmp(tokens[0], "breathe") == 0) {
        job = (diagnostic_job_t){JOB_BREATHE, 0, "breathe", false, false};
    } else if (token_count == 2 && strcmp(tokens[0], "stop") == 0 && strcmp(tokens[1], "motion") == 0) {
        job = (diagnostic_job_t){JOB_STOP_MOTION, 0, "stop", false, false};
        device_control_local_stop(false);
        (void)submit_job(&job, false);
        return;
    } else if ((token_count == 1 || token_count == 2) && strcmp(tokens[0], "screen") == 0) {
        unsigned action = SCREEN_ACTION_TEST;
        if (token_count == 2) {
            if (strcmp(tokens[1], "test") == 0) action = SCREEN_ACTION_TEST;
            else if (strcmp(tokens[1], "info") == 0) action = SCREEN_ACTION_INFO;
            else if (strcmp(tokens[1], "clear") == 0) action = SCREEN_ACTION_CLEAR;
            else if (strcmp(tokens[1], "white") == 0) action = SCREEN_ACTION_WHITE;
            else if (strcmp(tokens[1], "compat") == 0) action = SCREEN_ACTION_COMPAT;
            else if (strcmp(tokens[1], "status") == 0) action = SCREEN_ACTION_STATUS;
            else {
                printf("CMD_ERROR screen accepts test, info, clear, white, compat, or status\n");
                return;
            }
        }
        job = (diagnostic_job_t){JOB_SCREEN, action, "screen", false, false};
    } else if ((token_count == 1 || token_count == 2) && strcmp(tokens[0], "camera") == 0) {
        unsigned action = CAMERA_ACTION_CAPTURE;
        if (token_count == 2) {
            if (strcmp(tokens[1], "probe") == 0) action = CAMERA_ACTION_PROBE;
            else if (strcmp(tokens[1], "info") == 0) action = CAMERA_ACTION_INFO;
            else if (strcmp(tokens[1], "capture") == 0) action = CAMERA_ACTION_CAPTURE;
            else if (strcmp(tokens[1], "dump") == 0) action = CAMERA_ACTION_DUMP;
            else if (strcmp(tokens[1], "off") == 0) action = CAMERA_ACTION_OFF;
            else {
                printf("CMD_ERROR camera accepts probe, info, capture, dump, or off\n");
                return;
            }
        }
        job = (diagnostic_job_t){JOB_CAMERA, action, "camera", false, false};
    } else if (token_count == 1 && strcmp(tokens[0], "stop") == 0) {
        job = (diagnostic_job_t){JOB_STOP, 0, "stop", false, false};
        (void)submit_job(&job, true);
        return;
    } else if (token_count == 3 && strcmp(tokens[0], "servo") == 0 &&
               strcmp(tokens[1], "sweep") == 0) {
        unsigned channel;
        if (!parse_unsigned(tokens[2], &channel) || channel > 5) {
            printf("CMD_ERROR servo sweep channel must be 0..5\n");
            return;
        }
        job = (diagnostic_job_t){JOB_SERVO_SWEEP, channel, "servo", false, false};
    } else if (token_count == 2 && strcmp(tokens[0], "servo") == 0) {
        unsigned channel;
        if (!parse_unsigned(tokens[1], &channel) || channel > 5) {
            printf("CMD_ERROR servo channel must be 0..5\n");
            return;
        }
        job = (diagnostic_job_t){JOB_SERVO, channel, "servo", false, false};
    } else if (token_count == 2 && strcmp(tokens[0], "motor") == 0) {
        unsigned motor;
        if (!parse_unsigned(tokens[1], &motor) || motor < 1 || motor > 2) {
            printf("CMD_ERROR motor must be 1..2\n");
            return;
        }
        job = (diagnostic_job_t){JOB_MOTOR, motor, "motor", false, false};
    } else if (token_count == 2 && strcmp(tokens[0], "hold") == 0) {
        unsigned motor;
        if (strcmp(tokens[1], "both") == 0) {
            motor = 3;
        } else if (!parse_unsigned(tokens[1], &motor) || motor < 1 || motor > 2) {
            printf("CMD_ERROR hold must be 1, 2, or both\n");
            return;
        }
        job = (diagnostic_job_t){JOB_HOLD, motor, "hold", false, false};
    } else {
        printf("CMD_ERROR unknown command or invalid arguments\n");
        print_help();
        return;
    }
    (void)submit_job(&job, false);
}

void app_main(void)
{
    const esp_err_t heap_hook_err = heap_caps_register_failed_alloc_callback(
            heap_alloc_failed_diagnostic);
    if (heap_hook_err != ESP_OK) {
        esp_rom_printf("HEAP_ALLOC_DIAG_REGISTER error=%d\n", (int)heap_hook_err);
    }
    vTaskDelay(pdMS_TO_TICKS(1500));
    printf("Spheribot hardware bring-up ready\n");

    const gpio_config_t line_config = {
        .pin_bit_mask = (1ULL << I2C_SDA_GPIO) | (1ULL << I2C_SCL_GPIO),
        .mode = GPIO_MODE_INPUT,
        .pull_up_en = GPIO_PULLUP_DISABLE,
        .pull_down_en = GPIO_PULLDOWN_DISABLE,
        .intr_type = GPIO_INTR_DISABLE,
    };
    esp_err_t err = gpio_config(&line_config);
    if (err != ESP_OK) {
        printf("GPIO_CONFIG error=%s\n", esp_err_to_name(err));
    } else {
        (void)initialize_bus_if_idle();
    }

    s_job_queue = xQueueCreate(1, sizeof(diagnostic_job_t));
    if (s_job_queue == NULL || xTaskCreatePinnedToCore(diagnostic_worker, "diag_worker",
                                           WORKER_STACK_BYTES, NULL, 5, NULL,
                                           SPHERIBOT_CORE_NETWORK) != pdPASS) {
        printf("WORKER_INIT failed; commands unavailable\n");
        return;
    }
    const esp_err_t diagnostic_service_err = diagnostic_service_init();
    printf("DIAGNOSTIC_SERVICE_INIT %s\n", esp_err_to_name(diagnostic_service_err));
    err = net_config_init();
    printf("NET_NVS_INIT %s\n", esp_err_to_name(err));
    const esp_err_t devcfg_err = device_config_init();
    printf("DEVICE_CONFIG_INIT %s\n", esp_err_to_name(devcfg_err));
    const esp_err_t run_mode_err = run_mode_init();
    printf("RUN_MODE_INIT %s mode=%s\n", esp_err_to_name(run_mode_err),
           run_mode_name(run_mode_get()));
    esp_err_t display_lock_err = display_test_lock_init();
    printf("DISPLAY_LOCK_INIT %s\n", esp_err_to_name(display_lock_err));
    esp_err_t control_err = device_control_init(s_pwm_ready);
    printf("DEVICE_CONTROL_INIT %s\n", esp_err_to_name(control_err));
    device_control_set_cancel_handler(request_diagnostics_cancel);
    const esp_err_t voice_service_err = voice_service_start(s_audio_ready);
    printf("VOICE_SERVICE_INIT %s audio_ready=%d\n",
           esp_err_to_name(voice_service_err), s_audio_ready ? 1 : 0);
    const diagnostic_job_t boot_display_job = {
        JOB_SCREEN, SCREEN_ACTION_BOOT, "screenboot", false, false
    };
    if (!submit_job(&boot_display_job, false)) {
        printf("DISPLAY_BOOT queue_error; console remains available\n");
        atomic_store_explicit(&s_console_ready, true, memory_order_release);
        print_help();
    }
    const esp_err_t wake_err = wake_service_start();
    printf("WAKE_SERVICE_INIT %s\n", esp_err_to_name(wake_err));
    if (wake_err == ESP_OK) {
        const esp_err_t hold_err = wake_service_camera_warmup_hold(true, 2500);
        if (hold_err == ESP_OK) {
            const esp_err_t warm_err = camera_preview_prepare_standby(12000);
            if (warm_err == ESP_OK) {
                printf("CAMERA_WARM_STANDBY ready\n");
                (void)wake_service_camera_warmup_hold(false, 0);
            } else {
                printf("CAMERA_WARM_STANDBY failed error=%s; hard cleanup requested\n",
                       esp_err_to_name(warm_err));
                const esp_err_t cleanup_err = camera_preview_stop_and_wait(5000);
                if (cleanup_err == ESP_OK) {
                    printf("CAMERA_WARM_STANDBY fallback=deinitialized wake_release=1\n");
                    (void)wake_service_camera_warmup_hold(false, 0);
                } else {
                    printf("CAMERA_WARM_STANDBY cleanup_failed error=%s wake_hold=1\n",
                           esp_err_to_name(cleanup_err));
                }
            }
        } else {
            printf("CAMERA_WARM_STANDBY skipped wake_owner_not_quiescent error=%s wake_hold=1\n",
                   esp_err_to_name(hold_err));
        }
    }
    esp_err_t network_err = network_service_start();
    printf("NETWORK_SERVICE_INIT %s\n", esp_err_to_name(network_err));
    printf("BLE_PROVISION_MANAGER %s\n", esp_err_to_name(ble_provision_start()));

    char line[COMMAND_MAX_LENGTH + 1];
    size_t length = 0;
    bool overflow = false;
    while (true) {
        int ch = getchar();
        if (ch == EOF) {
            clearerr(stdin);
            vTaskDelay(pdMS_TO_TICKS(10));
            continue;
        }
        if (ch == '\r' || ch == '\n') {
            if (overflow) {
                printf("CMD_ERROR line too long (maximum %d bytes)\n", COMMAND_MAX_LENGTH);
            } else {
                line[length] = '\0';
                handle_line(line);
            }
            length = 0;
            overflow = false;
            continue;
        }
        if (overflow) continue;
        if (length < COMMAND_MAX_LENGTH) {
            line[length++] = (char)ch;
        } else {
            overflow = true;
        }
    }
}
