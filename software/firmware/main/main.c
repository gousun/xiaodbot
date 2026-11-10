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
#include "cloud_asr.h"
#include "cloud_action.h"
#include "cloud_http.h"
#include "cloud_llm.h"
#include "cloud_prompt.h"
#include "cloud_session.h"
#include "cloud_time.h"
#include "cloud_tts.h"
#include "cloud_vision.h"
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
static bool s_breathe_started;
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

/* 音频与 PWM 都挂在同一条 I2C 上，而摄像头会先把这条总线建好。
 * 这里原来在 s_i2c_bus != NULL 时整段 return，等于"总线被别人建了就不初始化音频"：
 * 独立模式下表现为 cloud asr 直接 ESP_ERR_INVALID_STATE（audio_test 停在 uninit），
 * 串口 status 里也只有 PWM_CLEANUP skipped reason=pwm_not_initialized。 */
static void ensure_audio_pwm_ready(void)
{
    if (s_i2c_bus == NULL) return;
    if (!s_pwm_init_attempted) {
        s_pwm_init_attempted = true;
        const esp_err_t err = pwm_test_init(s_i2c_bus);
        s_pwm_ready = (err == ESP_OK);
        printf("PWM_INIT %s\n", esp_err_to_name(err));
    }
    if (!s_audio_init_attempted) {
        s_audio_init_attempted = true;
        const esp_err_t err = audio_test_init(s_i2c_bus);
        s_audio_ready = (err == ESP_OK);
        printf("AUDIO_INIT %s\n", esp_err_to_name(err));
    }
    if (s_pwm_ready && PWM_LED_BREATHE_ON_BOOT && !s_breathe_started) {
        s_breathe_started = true; /* 只试一次，重复调用不再打日志 */
        const esp_err_t breath = pwm_test_breathe_start();
        printf("PWM_LED_BREATHE_BOOT %s\n", esp_err_to_name(breath));
    }
}

static esp_err_t initialize_bus_if_idle(void)
{
    if (s_i2c_bus != NULL) {
        ensure_audio_pwm_ready();
        return ESP_OK;
    }

    int sda = gpio_get_level(I2C_SDA_GPIO);
    int scl = gpio_get_level(I2C_SCL_GPIO);
    /* SDA 为低不一定是总线短路：ES8311 上电未完成时也会把数据线拉低，
     * 而这里一旦放弃，音频和 PWM 就整套不初始化（表现为 cloud asr 报
     * ESP_ERR_INVALID_STATE、串口 status 里 pwm_not_initialized）。
     * 先重试几百毫秒，仍低就照样建总线，让 I2C 控制器自己去拉起来。 */
    for (int attempt = 0; attempt < 5 && (sda == 0 || scl == 0); ++attempt) {
        printf("BUS_LOW SDA(GPIO%d)=%d SCL(GPIO%d)=%d; retry %d\n",
               I2C_SDA_GPIO, sda, I2C_SCL_GPIO, scl, attempt + 1);
        vTaskDelay(pdMS_TO_TICKS(100));
        sda = gpio_get_level(I2C_SDA_GPIO);
        scl = gpio_get_level(I2C_SCL_GPIO);
    }
    if (sda == 0 || scl == 0) {
        printf("BUS_LOW persistent SDA=%d SCL=%d; trying bus anyway\n", sda, scl);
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

    ensure_audio_pwm_ready();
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
    printf("COMMANDS: help | netcfg <base64-json> | net status | mode [pc|standalone] | cloud [status|time|net|session|prompt|action] | cloud tts <text> | cloud asr <ms> | cloud llm <text> | cloud say <text> | cloud turn | cloud shot | i2c | status | tone | sound | record | loop | codecprobe | selfloop | adcprobe | adcreset | play | dump | led | breathe | servo 0..5 | servo sweep 0..5 | motor 1..2 | hold 1|2|both | screen [test|info|clear|white|compat|status] | camera [probe|info|capture|dump|off] | stop [motion]\n");
}

/* 云端自检放在独立任务里跑：TLS 握手要几 KB 栈，而且一次 TTS 会占用
 * 数秒串口。放在 app_main 上会把控制台卡死，也容易踩到 6KB 主任务栈。 */
typedef struct {
    uint8_t kind; /* 0 = asr，1 = tts，2 = 一轮完整对话（跳过录音），3 = 单次 LLM */
    uint32_t duration_ms;
    char text[CLOUD_TTS_MAX_TEXT + 1];
} cloud_selftest_job_t;

static const char *cloud_selftest_kind_name(uint8_t kind)
{
    switch (kind) {
    case 0: return "asr";
    case 1: return "tts";
    case 2: return "say";
    case 3: return "llm";
    default: return "unknown";
    }
}

static void cloud_selftest_task(void *argument)
{
    cloud_selftest_job_t *job = (cloud_selftest_job_t *)argument;
    switch (job->kind) {
    case 0:
        cloud_asr_selftest(job->duration_ms);
        break;
    case 1:
        cloud_tts_selftest(job->text);
        break;
    case 2: {
        const esp_err_t err = cloud_session_say(job->text);
        if (err != ESP_OK) printf("CLOUD_SAY ok=0 error=%s\n", esp_err_to_name(err));
        break;
    }
    default:
        cloud_llm_selftest(job->text);
        break;
    }
    free(job);
    vTaskDelete(NULL);
}

static void cloud_selftest_start(uint8_t kind, uint32_t duration_ms, const char *text)
{
    if (cloud_http_busy()) {
        printf("CLOUD_SELFTEST rejected=cloud_busy\n");
        return;
    }
    cloud_selftest_job_t *job = calloc(1, sizeof(*job));
    if (job == NULL) {
        printf("CLOUD_SELFTEST error=no_memory\n");
        return;
    }
    job->kind = kind;
    job->duration_ms = duration_ms;
    if (text != NULL) {
        size_t length = strlen(text);
        if (length > CLOUD_TTS_MAX_TEXT) length = CLOUD_TTS_MAX_TEXT;
        memcpy(job->text, text, length);
        job->text[length] = '\0';
    }
    /* 8192：TLS 握手 + cJSON + snprintf 的历史峰值约 6KB，留 25% 余量。 */
    if (xTaskCreate(cloud_selftest_task, "cloud_selftest", 8192, job, 4, NULL) != pdPASS) {
        free(job);
        printf("CLOUD_SELFTEST error=task_failed\n");
        return;
    }
    printf("CLOUD_SELFTEST started kind=%s\n", cloud_selftest_kind_name(kind));
}

/* run_mode 监听器：决定独立模式的会话循环要不要跑。
 * 回调可能来自 WS 任务或串口任务，这里只翻一个原子标志，不做任何阻塞动作。 */
/* 预览流会长期持有摄像头 owner（warm standby 期间一直握着），
 * 独立模式每轮要自己抓一帧上传云端，不先停掉就是 VISION_BUSY。
 * 模式回调跑在 WS 任务里，不能在这儿等，交给一次性任务。 */
static void stop_preview_task(void *argument)
{
    (void)argument;
    const esp_err_t err = camera_preview_stop_and_wait(3000);
    if (err != ESP_OK) printf("PREVIEW_STOP rc=%s\n", esp_err_to_name(err));
    vTaskDelete(NULL);
}

static void on_run_mode_changed(device_run_mode_t from, device_run_mode_t to)
{
    (void)from;
    cloud_session_set_enabled(to == DEVICE_RUN_MODE_STANDALONE);
    if (to == DEVICE_RUN_MODE_STANDALONE) {
        xTaskCreate(stop_preview_task, "preview_stop", 4096, NULL, 5, NULL);
    }
    printf("RUN_MODE_APPLIED mode=%s standalone_session=%d\n", run_mode_name(to),
           to == DEVICE_RUN_MODE_STANDALONE ? 1 : 0);
}

static void handle_line(char *line)
{
    /* `cloud tts <任意文本>` 允许带空格，所以在分词之前单独拦一次：
     * 通用分词只保留 3 个 token，且会把空格切断。 */
    if (strncmp(line, "cloud tts ", 10) == 0) {
        const char *text = line + 10;
        while (*text == ' ') ++text;
        cloud_selftest_start(1, 0, text);
        return;
    }
    /* `cloud say <文本>`：跳过录音，直接走 云端对话 + 动作 + 朗读。
     * 排线、麦克风不在场时也能验证整条独立模式链路。 */
    if (strncmp(line, "cloud say ", 10) == 0) {
        const char *text = line + 10;
        while (*text == ' ') ++text;
        cloud_selftest_start(2, 0, text);
        return;
    }
    if (strncmp(line, "cloud llm ", 10) == 0) {
        const char *text = line + 10;
        while (*text == ' ') ++text;
        cloud_selftest_start(3, 0, text);
        return;
    }
    if (strcmp(line, "cloud prompt") == 0) {
        cloud_prompt_report();
        return;
    }
    if (strcmp(line, "cloud action") == 0) {
        cloud_action_report();
        return;
    }
    if (strcmp(line, "cloud session") == 0) {
        cloud_session_report();
        return;
    }
    /* `cloud turn`：真跑一轮录音 → ASR → LLM → 动作 → TTS，但不需要唤醒词。
     * 用来把"唤醒之后"的编排和"唤醒词识别"分开验。 */
    if (strcmp(line, "cloud turn") == 0) {
        cloud_session_request_turn();
        return;
    }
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
    if (token_count == 2 && strcmp(tokens[0], "cloud") == 0 && strcmp(tokens[1], "time") == 0) {
        cloud_time_report();
        return;
    }
    if (token_count == 2 && strcmp(tokens[0], "cloud") == 0 && strcmp(tokens[1], "net") == 0) {
        cloud_http_report();
        cloud_asr_report();
        cloud_tts_report();
        cloud_llm_report();
        cloud_vision_report();
        return;
    }
    /* `mem`：内部 SRAM 和 PSRAM 的实时水位。独立模式所有云端失败最后都会
     * 归到"内部 SRAM 不够"，没有这一行就只能靠猜。 */
    if (token_count == 1 && strcmp(tokens[0], "mem") == 0) {
        const uint32_t internal_free = heap_caps_get_free_size(MALLOC_CAP_INTERNAL | MALLOC_CAP_8BIT);
        const uint32_t internal_min =
            heap_caps_get_minimum_free_size(MALLOC_CAP_INTERNAL | MALLOC_CAP_8BIT);
        const uint32_t internal_largest =
            heap_caps_get_largest_free_block(MALLOC_CAP_INTERNAL | MALLOC_CAP_8BIT);
        const uint32_t psram_free = heap_caps_get_free_size(MALLOC_CAP_SPIRAM);
        const uint32_t psram_largest = heap_caps_get_largest_free_block(MALLOC_CAP_SPIRAM);
        printf("MEM internal_free=%u internal_min=%u internal_largest=%u psram_free=%u psram_largest=%u\n",
               (unsigned)internal_free, (unsigned)internal_min, (unsigned)internal_largest,
               (unsigned)psram_free, (unsigned)psram_largest);
        return;
    }
    /* `cloud shot`：只抓一张图，不上传。独立模式最常坏的两处是摄像头和 TLS，
     * 分开测才能一眼看出是哪一头的问题。 */
    if (token_count == 2 && strcmp(tokens[0], "cloud") == 0 && strcmp(tokens[1], "shot") == 0) {
        cloud_vision_frame_t frame;
        const esp_err_t vision_err = cloud_vision_capture(&frame, CLOUD_VISION_TIMEOUT_MS);
        if (vision_err == ESP_OK) {
            printf("CLOUD_SHOT ok=1 bytes=%u %ux%u ms=%u\n", (unsigned)frame.length,
                   (unsigned)frame.width, (unsigned)frame.height, (unsigned)frame.capture_ms);
        } else {
            printf("CLOUD_SHOT ok=0 error=%s\n", esp_err_to_name(vision_err));
        }
        cloud_vision_release(&frame);
        return;
    }
    if (token_count == 2 && strcmp(tokens[0], "cloud") == 0 && strcmp(tokens[1], "session") == 0) {
        cloud_session_report();
        return;
    }
    if (token_count == 3 && strcmp(tokens[0], "cloud") == 0 && strcmp(tokens[1], "asr") == 0) {
        char *end = NULL;
        const unsigned long duration = strtoul(tokens[2], &end, 10);
        if (end == tokens[2] || *end != '\0' || duration == 0 || duration > CLOUD_ASR_MAX_MS) {
            printf("CLOUD_ASR error=invalid_duration expected=1000..%d\n", CLOUD_ASR_MAX_MS);
            return;
        }
        cloud_selftest_start(0, (uint32_t)duration, NULL);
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
    /* 独立模式的会话循环：任务常驻，是否干活由 run_mode 决定。
     * 先建任务再挂监听器，避免切换回调早于任务创建。 */
    const esp_err_t session_err = cloud_session_start();
    printf("CLOUD_SESSION_INIT %s\n", esp_err_to_name(session_err));
    run_mode_set_listener(on_run_mode_changed);
    on_run_mode_changed(DEVICE_RUN_MODE_PC, run_mode_get());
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
