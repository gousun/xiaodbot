#include "pwm_test.h"

#include <stdbool.h>
#include <math.h>
#include <stddef.h>
#include <stdatomic.h>
#include <stdint.h>

#include "esp_log.h"
#include "esp_timer.h"
#include "device_control.h"
#include "freertos/FreeRTOS.h"
#include "freertos/semphr.h"
#include "freertos/task.h"
#include "hardware_config.h"
#include "task_layout.h"

#define PCA9685_MODE1       0x00
#define PCA9685_MODE2       0x01
#define PCA9685_LED0_ON_L   0x06
#define PCA9685_PRE_SCALE   0xFE

#define MODE1_RESTART 0x80
#define MODE1_AI      0x20
#define MODE1_SLEEP   0x10
#define MODE1_ALLCALL 0x01
#define MODE2_OUTDRV  0x04
#define LED_FULL_OFF  0x10
#define I2C_TIMEOUT_MS 50
#define OSCILLATOR_HZ 25000000.0
#define PWM_COUNTS 4096U
#define BREATHE_PERIOD_US 3000000LL
#define BREATHE_UPDATE_US 20000LL
#define BREATHE_MAX_DUTY 0.70f
#define BREATHE_MIN_DUTY 0.05f
#define BREATHE_STOP_TIMEOUT_MS 2000

static const char *TAG = "pwm_test";

typedef struct {
    uint8_t address;
    uint8_t prescale;
    i2c_master_dev_handle_t dev;
    bool present;
    bool initialized;
} pca_chip_t;

static pca_chip_t s_servo = {.address = PWM_SERVO_ADDR};
static pca_chip_t s_motor = {.address = PWM_MOTOR_ADDR};
static bool s_init_attempted;
static _Atomic bool s_breathe_active;
static _Atomic bool s_breathe_stop_requested;
static _Atomic int s_breathe_last_error = ESP_OK;
static SemaphoreHandle_t s_breathe_stop_signal;
static SemaphoreHandle_t s_breathe_stopped_signal;
static SemaphoreHandle_t s_control_mutex;
static float s_manual_motor_cache[2];
static float s_manual_joint_cache[6];
static uint8_t s_manual_joint_cache_mask;
static bool s_manual_cache_valid;
/* Accessed only by the serialized controller (boot init + diagnostic worker). */
static bool s_breathe_owned;

extern bool diagnostics_cancelled(void);

static esp_err_t breathe_stop_and_wait(const char *reason);
static esp_err_t motor_pair_off(unsigned first_channel);

static esp_err_t read_regs(pca_chip_t *chip, uint8_t reg, uint8_t *data, size_t len)
{
    if (!chip->dev || !data || len == 0) {
        return ESP_ERR_INVALID_STATE;
    }
    return i2c_master_transmit_receive(chip->dev, &reg, 1, data, len,
                                       I2C_TIMEOUT_MS);
}

static esp_err_t write_regs(pca_chip_t *chip, uint8_t reg,
                            const uint8_t *data, size_t len)
{
    if (!chip->dev || !data || len == 0 || len > 64) {
        return ESP_ERR_INVALID_STATE;
    }
    uint8_t packet[65];
    packet[0] = reg;
    for (size_t i = 0; i < len; ++i) {
        packet[i + 1] = data[i];
    }
    return i2c_master_transmit(chip->dev, packet, len + 1, I2C_TIMEOUT_MS);
}

static esp_err_t write_reg(pca_chip_t *chip, uint8_t reg, uint8_t value)
{
    return write_regs(chip, reg, &value, 1);
}

static uint8_t prescale_for_hz(unsigned hz)
{
    double raw = OSCILLATOR_HZ / ((double)PWM_COUNTS * hz) - 1.0;
    long rounded = (long)(raw + 0.5);
    if (rounded < 3) rounded = 3;
    if (rounded > 255) rounded = 255;
    return (uint8_t)rounded;
}

static void make_full_off_image(uint8_t image[64])
{
    for (unsigned ch = 0; ch < 16; ++ch) {
        image[ch * 4] = 0;
        image[ch * 4 + 1] = 0;
        image[ch * 4 + 2] = 0;
        image[ch * 4 + 3] = LED_FULL_OFF;
    }
}

static esp_err_t all_channels_off(pca_chip_t *chip)
{
    uint8_t image[64];
    make_full_off_image(image);
    return write_regs(chip, PCA9685_LED0_ON_L, image, sizeof(image));
}

static esp_err_t cleanup_all_off(const char *reason)
{
    if (!s_servo.present || !s_motor.present) {
        ESP_LOGW(TAG, "%s cleanup skipped: both PCA9685 chips were not confirmed present",
                 reason);
        return ESP_ERR_INVALID_STATE;
    }
    esp_err_t servo_err = all_channels_off(&s_servo);
    esp_err_t motor_err = all_channels_off(&s_motor);
    ESP_LOGI(TAG, "%s cleanup all-off servo=%s motor=%s",
             reason, esp_err_to_name(servo_err), esp_err_to_name(motor_err));
    if (servo_err != ESP_OK) return servo_err;
    return motor_err;
}

static esp_err_t verify_setup(pca_chip_t *chip, uint8_t expected_prescale)
{
    uint8_t mode[2] = {0};
    uint8_t prescale = 0;
    esp_err_t err = read_regs(chip, PCA9685_MODE1, mode, sizeof(mode));
    if (err != ESP_OK) return err;
    err = read_regs(chip, PCA9685_PRE_SCALE, &prescale, 1);
    if (err != ESP_OK) return err;
    ESP_LOGI(TAG, "addr=0x%02X MODE1=0x%02X MODE2=0x%02X PRE_SCALE=0x%02X expected=0x%02X",
             chip->address, mode[0], mode[1], prescale, expected_prescale);
    if ((mode[0] & (MODE1_SLEEP | MODE1_AI | MODE1_ALLCALL)) != MODE1_AI ||
        (mode[1] & MODE2_OUTDRV) != MODE2_OUTDRV ||
        prescale != expected_prescale) {
        return ESP_ERR_INVALID_RESPONSE;
    }

    uint8_t channels[64] = {0};
    uint8_t expected[64];
    make_full_off_image(expected);
    err = read_regs(chip, PCA9685_LED0_ON_L, channels, sizeof(channels));
    if (err != ESP_OK) return err;
    for (size_t i = 0; i < sizeof(channels); ++i) {
        if (channels[i] != expected[i]) {
            ESP_LOGE(TAG, "addr=0x%02X channel image mismatch at offset=%u got=0x%02X expected=0x%02X",
                     chip->address, (unsigned)i, channels[i], expected[i]);
            return ESP_ERR_INVALID_RESPONSE;
        }
    }
    return ESP_OK;
}

static esp_err_t init_chip(pca_chip_t *chip, unsigned hz)
{
    const uint8_t prescale = prescale_for_hz(hz);
    uint8_t mode1 = 0;
    esp_err_t err = read_regs(chip, PCA9685_MODE1, &mode1, 1);
    if (err != ESP_OK) return err;
    mode1 = (uint8_t)((mode1 | MODE1_SLEEP | MODE1_AI) & ~(MODE1_RESTART | MODE1_ALLCALL));
    err = write_reg(chip, PCA9685_MODE1, mode1);
    if (err != ESP_OK) return err;
    err = write_reg(chip, PCA9685_MODE2, MODE2_OUTDRV);
    if (err != ESP_OK) return err;
    err = all_channels_off(chip);
    if (err != ESP_OK) return err;
    err = write_reg(chip, PCA9685_PRE_SCALE, prescale);
    if (err != ESP_OK) return err;

    const uint8_t wake_mode = (uint8_t)((mode1 | MODE1_AI) & ~MODE1_SLEEP);
    err = write_reg(chip, PCA9685_MODE1, wake_mode);
    if (err != ESP_OK) return err;
    vTaskDelay(pdMS_TO_TICKS(10));
    err = write_reg(chip, PCA9685_MODE1, (uint8_t)(wake_mode | MODE1_RESTART));
    if (err != ESP_OK) return err;
    err = verify_setup(chip, prescale);
    if (err == ESP_OK) {
        chip->prescale = prescale;
        chip->initialized = true;
    }
    return err;
}

static esp_err_t add_devices(i2c_master_bus_handle_t bus)
{
    const i2c_device_config_t cfg_servo = {
        .dev_addr_length = I2C_ADDR_BIT_LEN_7,
        .device_address = PWM_SERVO_ADDR,
        .scl_speed_hz = 100000,
    };
    const i2c_device_config_t cfg_motor = {
        .dev_addr_length = I2C_ADDR_BIT_LEN_7,
        .device_address = PWM_MOTOR_ADDR,
        .scl_speed_hz = 100000,
    };
    esp_err_t err = i2c_master_bus_add_device(bus, &cfg_servo, &s_servo.dev);
    if (err != ESP_OK) return err;
    err = i2c_master_bus_add_device(bus, &cfg_motor, &s_motor.dev);
    return err;
}

esp_err_t pwm_test_init(i2c_master_bus_handle_t bus)
{
    if (!bus || s_init_attempted) return ESP_ERR_INVALID_STATE;
    s_init_attempted = true;
    s_control_mutex = xSemaphoreCreateMutex();
    if (s_control_mutex == NULL) return ESP_ERR_NO_MEM;
    esp_err_t err = add_devices(bus);
    if (err != ESP_OK) {
        ESP_LOGE(TAG, "failed to register PCA9685 device handles: %s", esp_err_to_name(err));
        return err;
    }

    /* Probe both chips before writing either one. */
    uint8_t mode = 0;
    esp_err_t servo_probe = read_regs(&s_servo, PCA9685_MODE1, &mode, 1);
    s_servo.present = servo_probe == ESP_OK;
    esp_err_t motor_probe = read_regs(&s_motor, PCA9685_MODE1, &mode, 1);
    s_motor.present = motor_probe == ESP_OK;
    if (!s_servo.present || !s_motor.present) {
        ESP_LOGE(TAG, "PCA9685 probe failed; servo=0x%02X:%s motor=0x%02X:%s; no configuration writes made",
                 s_servo.address, esp_err_to_name(servo_probe),
                 s_motor.address, esp_err_to_name(motor_probe));
        return !s_servo.present ? servo_probe : motor_probe;
    }

    err = init_chip(&s_servo, 50);
    if (err == ESP_OK) err = init_chip(&s_motor, 1000);
    if (err != ESP_OK) {
        ESP_LOGE(TAG, "PCA9685 initialization failed: %s; attempting output-off and sleep",
                 esp_err_to_name(err));
        (void)cleanup_all_off("init failure");
        (void)write_reg(&s_servo, PCA9685_MODE1, MODE1_SLEEP | MODE1_AI);
        (void)write_reg(&s_motor, PCA9685_MODE1, MODE1_SLEEP | MODE1_AI);
        s_servo.initialized = false;
        s_motor.initialized = false;
        return err;
    }
    ESP_LOGI(TAG, "PCA9685 ready; servo=0x%02X 50Hz motor=0x%02X 1000Hz; outputs full-off",
             s_servo.address, s_motor.address);
    ESP_LOGW(TAG, "no hardware OE interlock is wired; an I2C failure cannot guarantee hardware power-off");
    return ESP_OK;
}

static esp_err_t set_channel_counts_impl(pca_chip_t *chip, unsigned channel,
                                         unsigned on_count, unsigned off_count,
                                         bool full_off, bool log_readback,
                                         unsigned *readback_off_count)
{
    if (channel >= 16 || on_count >= PWM_COUNTS || off_count >= PWM_COUNTS) {
        return ESP_ERR_INVALID_ARG;
    }
    uint8_t values[4] = {
        (uint8_t)(on_count & 0xFF),
        (uint8_t)((on_count >> 8) & 0x0F),
        (uint8_t)(off_count & 0xFF),
        (uint8_t)(((off_count >> 8) & 0x0F) | (full_off ? LED_FULL_OFF : 0)),
    };
    uint8_t reg = (uint8_t)(PCA9685_LED0_ON_L + 4 * channel);
    esp_err_t err = write_regs(chip, reg, values, sizeof(values));
    if (err != ESP_OK) return err;
    uint8_t actual[4] = {0};
    err = read_regs(chip, reg, actual, sizeof(actual));
    if (err != ESP_OK) return err;
    const bool matches = actual[0] == values[0] && actual[1] == values[1] &&
                         actual[2] == values[2] && actual[3] == values[3];
    if (readback_off_count != NULL) {
        *readback_off_count = actual[2] | ((actual[3] & 0x0F) << 8);
    }
    if (log_readback) {
        ESP_LOGI(TAG, "addr=0x%02X ch=%u ON=%u OFF=%u full-off=%s readback=%s",
                 chip->address, channel,
                 (unsigned)(actual[0] | ((actual[1] & 0x0F) << 8)),
                 (unsigned)(actual[2] | ((actual[3] & 0x0F) << 8)),
                 (actual[3] & LED_FULL_OFF) ? "yes" : "no",
                 matches ? "match" : "MISMATCH");
    }
    return matches ? ESP_OK : ESP_ERR_INVALID_RESPONSE;
}

static esp_err_t set_channel_counts(pca_chip_t *chip, unsigned channel,
                                    unsigned on_count, unsigned off_count,
                                    bool full_off)
{
    if (!full_off && diagnostics_cancelled()) return ESP_ERR_INVALID_STATE;
    return set_channel_counts_impl(chip, channel, on_count, off_count, full_off, true, NULL);
}

static esp_err_t channel_off(pca_chip_t *chip, unsigned channel)
{
    return set_channel_counts(chip, channel, 0, 0, true);
}

static esp_err_t set_channel_full_on(pca_chip_t *chip, unsigned channel)
{
    if (channel >= 16) return ESP_ERR_INVALID_ARG;
    if (diagnostics_cancelled()) return ESP_ERR_INVALID_STATE;
    const uint8_t values[4] = {0, 0x10, 0, 0};
    const uint8_t reg = (uint8_t)(PCA9685_LED0_ON_L + 4 * channel);
    esp_err_t err = write_regs(chip, reg, values, sizeof(values));
    if (err != ESP_OK) return err;
    uint8_t actual[4] = {0};
    err = read_regs(chip, reg, actual, sizeof(actual));
    if (err != ESP_OK) return err;
    const bool matches = actual[0] == values[0] && actual[1] == values[1] &&
                         actual[2] == values[2] && actual[3] == values[3];
    ESP_LOGI(TAG, "addr=0x%02X ch=%u ON_FULL=%s OFF_FULL=%s full-off=%s readback=%s",
             chip->address, channel,
             (actual[1] & 0x10) ? "yes" : "no",
             (actual[3] & 0x10) ? "yes" : "no",
             (actual[3] & LED_FULL_OFF) ? "yes" : "no",
             matches ? "match" : "MISMATCH");
    return matches ? ESP_OK : ESP_ERR_INVALID_RESPONSE;
}

static esp_err_t set_duty(pca_chip_t *chip, unsigned channel, unsigned percent)
{
    unsigned off_count = (percent * PWM_COUNTS + 50) / 100;
    if (off_count >= PWM_COUNTS) off_count = PWM_COUNTS - 1;
    return set_channel_counts(chip, channel, 0, off_count, false);
}

static esp_err_t set_channel_counts_quiet(pca_chip_t *chip, unsigned channel,
                                          unsigned on_count, unsigned off_count,
                                          bool full_off, unsigned *readback_off_count)
{
    if (!full_off && diagnostics_cancelled()) return ESP_ERR_INVALID_STATE;
    return set_channel_counts_impl(chip, channel, on_count, off_count,
                                   full_off, false, readback_off_count);
}

static esp_err_t wait_cancellable(unsigned duration_ms)
{
    unsigned elapsed = 0;
    while (elapsed < duration_ms) {
        if (diagnostics_cancelled()) return ESP_ERR_INVALID_STATE;
        unsigned slice = duration_ms - elapsed;
        if (slice > 20) slice = 20;
        vTaskDelay(pdMS_TO_TICKS(slice));
        elapsed += slice;
    }
    return diagnostics_cancelled() ? ESP_ERR_INVALID_STATE : ESP_OK;
}

static esp_err_t fail_and_cleanup(const char *operation, esp_err_t err)
{
    ESP_LOGE(TAG, "%s aborted: %s", operation, esp_err_to_name(err));
    esp_err_t breathe_stop_err = breathe_stop_and_wait(operation);
    if (breathe_stop_err != ESP_OK) {
        ESP_LOGE(TAG, "%s could not join LED breathe task: %s; outputs not concurrently rewritten",
                 operation, esp_err_to_name(breathe_stop_err));
        return err != ESP_OK ? err : breathe_stop_err;
    }
    esp_err_t cleanup_err = cleanup_all_off(operation);
    ESP_LOGI(TAG, "%s final cleanup=%s; physical waveform is not verified",
             operation, esp_err_to_name(cleanup_err));
    return err;
}

esp_err_t pwm_test_led(void)
{
    esp_err_t breathe_err = breathe_stop_and_wait("LED pattern");
    if (breathe_err != ESP_OK) return fail_and_cleanup("LED", breathe_err);
    if (!s_servo.initialized || diagnostics_cancelled())
        return fail_and_cleanup("LED", ESP_ERR_INVALID_STATE);
    const unsigned levels[] = {0, 15, 40, 70, 0};
    esp_err_t err = ESP_OK;
    for (size_t i = 0; i < sizeof(levels) / sizeof(levels[0]); ++i) {
        err = levels[i] ? set_duty(&s_servo, PWM_LED_CHANNEL, levels[i])
                        : channel_off(&s_servo, PWM_LED_CHANNEL);
        if (err != ESP_OK) return fail_and_cleanup("LED", err);
        err = wait_cancellable(500);
        if (err != ESP_OK) return fail_and_cleanup("LED", err);
    }
    ESP_LOGI(TAG, "LED register sequence finished; channel %u full-off; physical brightness/waveform not verified",
             PWM_LED_CHANNEL);
    return ESP_OK;
}

esp_err_t pwm_test_servo(unsigned channel)
{
    if (channel > 5) return ESP_ERR_INVALID_ARG;
    if (!s_servo.initialized || diagnostics_cancelled())
        return fail_and_cleanup("servo", ESP_ERR_INVALID_STATE);
    const unsigned pulse_us[] = {1500, 1450, 1550, 1500};
    esp_err_t err = ESP_OK;
    for (size_t i = 0; i < sizeof(pulse_us) / sizeof(pulse_us[0]); ++i) {
        unsigned counts = (pulse_us[i] * PWM_COUNTS + 10000) / 20000;
        err = set_channel_counts(&s_servo, channel, 0, counts, false);
        if (err != ESP_OK) return fail_and_cleanup("servo", err);
        err = wait_cancellable(250);
        if (err != ESP_OK) return fail_and_cleanup("servo", err);
    }
    err = channel_off(&s_servo, channel);
    if (err != ESP_OK) return fail_and_cleanup("servo", err);
    ESP_LOGI(TAG, "servo ch=%u register sequence finished and full-off; physical motion not verified", channel);
    return ESP_OK;
}

static unsigned servo_pulse_us_for_angle(unsigned angle)
{
    return 1000U + (angle * 1000U + 90U) / 180U;
}

static unsigned servo_readback_pulse_us(unsigned count)
{
    return (unsigned)((count * (s_servo.prescale + 1U) * 1000000.0 /
                       OSCILLATOR_HZ) + 0.5);
}

static esp_err_t servo_sweep_point(unsigned channel, unsigned angle, const char *phase)
{
    const unsigned target_us = servo_pulse_us_for_angle(angle);
    const unsigned counts = (target_us * PWM_COUNTS + 10000U) / 20000U;
    unsigned actual_counts = 0;
    esp_err_t err = set_channel_counts_quiet(&s_servo, channel, 0, counts, false,
                                             &actual_counts);
    if (err != ESP_OK) return err;

    if (angle % 30U == 0U || angle == 90U) {
        ESP_LOGI(TAG, "SERVO_SWEEP_POINT channel=%u phase=%s angle_deg=%u target_pulse_us=%u readback_count=%u estimated_pulse_us=%u readback=match",
                 channel, phase, angle, target_us, actual_counts,
                 servo_readback_pulse_us(actual_counts));
    }
    return ESP_OK;
}

esp_err_t pwm_test_servo_sweep(unsigned channel)
{
    if (channel > 5) return ESP_ERR_INVALID_ARG;
    if (!s_servo.initialized || !s_motor.initialized || diagnostics_cancelled()) {
        return fail_and_cleanup("servo sweep", ESP_ERR_INVALID_STATE);
    }

    esp_err_t err = all_channels_off(&s_motor);
    if (err != ESP_OK) return fail_and_cleanup("servo sweep motor-off", err);
    for (unsigned other = 0; other <= 5; ++other) {
        if (other == channel) continue;
        err = channel_off(&s_servo, other);
        if (err != ESP_OK) return fail_and_cleanup("servo sweep other-channel-off", err);
    }

    ESP_LOGI(TAG, "SERVO_SWEEP_BEGIN channel=%u map=1.0ms:0deg,1.5ms:90deg,2.0ms:180deg step=1deg interval_ms=20; endpoints are nominal, not calibrated",
             channel);
    err = servo_sweep_point(channel, 90, "center_start");
    if (err != ESP_OK) return fail_and_cleanup("servo sweep", err);
    err = wait_cancellable(500);
    if (err != ESP_OK) return fail_and_cleanup("servo sweep", err);

    for (int angle = 89; angle >= 0; --angle) {
        err = servo_sweep_point(channel, (unsigned)angle, "to_zero");
        if (err != ESP_OK) return fail_and_cleanup("servo sweep", err);
        err = wait_cancellable(20);
        if (err != ESP_OK) return fail_and_cleanup("servo sweep", err);
    }
    err = wait_cancellable(250);
    if (err != ESP_OK) return fail_and_cleanup("servo sweep", err);

    for (unsigned angle = 1; angle <= 180; ++angle) {
        err = servo_sweep_point(channel, angle, "to_180");
        if (err != ESP_OK) return fail_and_cleanup("servo sweep", err);
        err = wait_cancellable(20);
        if (err != ESP_OK) return fail_and_cleanup("servo sweep", err);
    }
    err = wait_cancellable(250);
    if (err != ESP_OK) return fail_and_cleanup("servo sweep", err);

    for (int angle = 179; angle >= 90; --angle) {
        err = servo_sweep_point(channel, (unsigned)angle, "return_to_center");
        if (err != ESP_OK) return fail_and_cleanup("servo sweep", err);
        err = wait_cancellable(20);
        if (err != ESP_OK) return fail_and_cleanup("servo sweep", err);
    }
    ESP_LOGI(TAG, "SERVO_SWEEP_CENTER channel=%u angle_deg=90 target_pulse_us=1500 hold_ms=1000",
             channel);
    err = wait_cancellable(1000);
    if (err != ESP_OK) return fail_and_cleanup("servo sweep", err);
    if (diagnostics_cancelled()) return fail_and_cleanup("servo sweep", ESP_ERR_INVALID_STATE);
    err = channel_off(&s_servo, channel);
    if (err != ESP_OK) return fail_and_cleanup("servo sweep", err);
    ESP_LOGI(TAG, "SERVO_SWEEP_END channel=%u returned_to=90 output=FULL_OFF; no position torque retained; physical travel not verified",
             channel);
    return ESP_OK;
}

static esp_err_t motor_pair_off(unsigned first_channel)
{
    esp_err_t err = channel_off(&s_motor, first_channel);
    if (err != ESP_OK) return err;
    return channel_off(&s_motor, first_channel + 1);
}

esp_err_t pwm_test_motor(unsigned motor)
{
    if (motor != 1 && motor != 2) return ESP_ERR_INVALID_ARG;
    if (!s_motor.initialized || diagnostics_cancelled())
        return fail_and_cleanup("motor", ESP_ERR_INVALID_STATE);
    const unsigned first = motor == 1 ? 0 : 2;
    esp_err_t err = motor_pair_off(first);
    if (err != ESP_OK) return fail_and_cleanup("motor", err);
    err = wait_cancellable(20);
    if (err != ESP_OK) return fail_and_cleanup("motor", err);

    err = set_duty(&s_motor, first, 25);
    if (err != ESP_OK) return fail_and_cleanup("motor", err);
    err = channel_off(&s_motor, first + 1);
    if (err != ESP_OK) return fail_and_cleanup("motor", err);
    err = wait_cancellable(200);
    if (err != ESP_OK) return fail_and_cleanup("motor", err);
    err = motor_pair_off(first);
    if (err != ESP_OK) return fail_and_cleanup("motor", err);
    err = wait_cancellable(200);
    if (err != ESP_OK) return fail_and_cleanup("motor", err);

    err = set_duty(&s_motor, first + 1, 25);
    if (err != ESP_OK) return fail_and_cleanup("motor", err);
    err = channel_off(&s_motor, first);
    if (err != ESP_OK) return fail_and_cleanup("motor", err);
    err = wait_cancellable(200);
    if (err != ESP_OK) return fail_and_cleanup("motor", err);
    err = motor_pair_off(first);
    if (err != ESP_OK) return fail_and_cleanup("motor", err);
    ESP_LOGI(TAG, "motor=%u register sequence finished; channels %u/%u full-off; direction is bridge input state, physical rotation not verified",
             motor, first, first + 1);
    return ESP_OK;
}

esp_err_t pwm_test_hold(unsigned motor)
{
    if (motor < 1 || motor > 3) return ESP_ERR_INVALID_ARG;
    esp_err_t breathe_err = breathe_stop_and_wait("hold");
    if (breathe_err != ESP_OK) return fail_and_cleanup("hold", breathe_err);
    if (!s_servo.initialized || !s_motor.initialized || diagnostics_cancelled())
        return fail_and_cleanup("hold", ESP_ERR_INVALID_STATE);

    esp_err_t err = cleanup_all_off("hold start");
    if (err != ESP_OK) return fail_and_cleanup("hold", err);
    err = set_channel_full_on(&s_servo, PWM_LED_CHANNEL);
    if (err != ESP_OK) return fail_and_cleanup("hold", err);

    if (motor == 1 || motor == 3) {
        err = set_channel_full_on(&s_motor, 0);
        if (err != ESP_OK) return fail_and_cleanup("hold", err);
        err = channel_off(&s_motor, 1);
        if (err != ESP_OK) return fail_and_cleanup("hold", err);
    }
    if (motor == 2 || motor == 3) {
        err = set_channel_full_on(&s_motor, 2);
        if (err != ESP_OK) return fail_and_cleanup("hold", err);
        err = channel_off(&s_motor, 3);
        if (err != ESP_OK) return fail_and_cleanup("hold", err);
    }
    if (diagnostics_cancelled()) return fail_and_cleanup("hold", ESP_ERR_INVALID_STATE);

    const int64_t deadline_us = esp_timer_get_time() + 120000000LL;
    ESP_LOGI(TAG, "HOLD_ACTIVE motors=%u led=full-on timeout_ms=120000", motor);
    for (;;) {
        if (diagnostics_cancelled()) {
            const unsigned elapsed_ms = (unsigned)((esp_timer_get_time() - (deadline_us - 120000000LL)) / 1000);
            ESP_LOGW(TAG, "HOLD_CANCELLED motors=%u elapsed_ms=%u", motor, elapsed_ms);
            esp_err_t cleanup_err = cleanup_all_off("hold cancelled");
            ESP_LOGI(TAG, "HOLD_END reason=cancelled cleanup=%s",
                     esp_err_to_name(cleanup_err));
            return cleanup_err == ESP_OK ? ESP_ERR_INVALID_STATE : cleanup_err;
        }
        const int64_t remaining_us = deadline_us - esp_timer_get_time();
        if (remaining_us <= 0) break;
        uint32_t delay_ms = (uint32_t)((remaining_us + 999) / 1000);
        if (delay_ms > 20) delay_ms = 20;
        vTaskDelay(pdMS_TO_TICKS(delay_ms));
    }
    err = cleanup_all_off("hold timeout");
    ESP_LOGI(TAG, "HOLD_END reason=timeout cleanup=%s", esp_err_to_name(err));
    return err;
}

esp_err_t pwm_test_stop(void)
{
    esp_err_t stop_err = breathe_stop_and_wait("global stop");
    if (stop_err != ESP_OK) return stop_err;
    return cleanup_all_off("stop");
}

static esp_err_t write_channels_off(pca_chip_t *chip, unsigned first, unsigned count)
{
    if (first + count > 16 || count == 0) return ESP_ERR_INVALID_ARG;
    uint8_t image[64];
    for (unsigned i = 0; i < count; ++i) {
        image[i * 4] = 0;
        image[i * 4 + 1] = 0;
        image[i * 4 + 2] = 0;
        image[i * 4 + 3] = LED_FULL_OFF;
    }
    return write_regs(chip, (uint8_t)(PCA9685_LED0_ON_L + first * 4), image, count * 4);
}

esp_err_t pwm_test_cleanup_motion(void)
{
    s_manual_cache_valid = false;
    s_manual_joint_cache_mask = 0;
    if (!atomic_load_explicit(&s_breathe_active, memory_order_acquire)) {
        return cleanup_all_off("motion cleanup");
    }
    if (!s_servo.present || !s_motor.present) return ESP_ERR_INVALID_STATE;

    esp_err_t err = write_channels_off(&s_servo, 0, 6);
    if (err == ESP_OK) err = write_channels_off(&s_servo, 7, 9);
    esp_err_t motor_err = all_channels_off(&s_motor);
    ESP_LOGI(TAG, "motion cleanup preserving LED breathe servo_other=%s motor=%s",
             esp_err_to_name(err), esp_err_to_name(motor_err));
    if (err != ESP_OK) return err;
    return motor_err;
}

esp_err_t pwm_test_control_lock(unsigned timeout_ms)
{
    if (s_control_mutex == NULL) return ESP_ERR_INVALID_STATE;
    return xSemaphoreTake(s_control_mutex, pdMS_TO_TICKS(timeout_ms)) == pdTRUE
               ? ESP_OK : ESP_ERR_TIMEOUT;
}

void pwm_test_control_unlock(void)
{
    if (s_control_mutex != NULL) (void)xSemaphoreGive(s_control_mutex);
}

static unsigned manual_servo_count(float angle)
{
    if (angle < 0.0f) angle = 0.0f;
    if (angle > 180.0f) angle = 180.0f;
    const float pulse_us = (float)PWM_MANUAL_SERVO_MIN_US +
                           angle * (float)(PWM_MANUAL_SERVO_MAX_US - PWM_MANUAL_SERVO_MIN_US) / 180.0f;
    return (unsigned)(pulse_us * (float)PWM_COUNTS / 20000.0f + 0.5f);
}

static esp_err_t manual_motor_write(unsigned logical_motor, float speed)
{
    if (logical_motor > 1) return ESP_ERR_INVALID_ARG;
    if (speed > 1.0f) speed = 1.0f;
    if (speed < -1.0f) speed = -1.0f;
    if (fabsf(speed) < 0.001f) speed = 0.0f;

    unsigned physical_motor = logical_motor;
#if PWM_MOTOR_SWAP
    physical_motor = 1U - logical_motor;
#endif
#if PWM_MOTOR_LEFT_INVERT
    if (logical_motor == 0) speed = -speed;
#endif
#if PWM_MOTOR_RIGHT_INVERT
    if (logical_motor == 1) speed = -speed;
#endif
    const unsigned first = physical_motor * 2;
    unsigned active_channel = first;
    if (speed < 0.0f) active_channel = first + 1;
    const unsigned inactive_channel = active_channel == first ? first + 1 : first;
    const float duty_fraction = fabsf(speed) * (float)PWM_MANUAL_MAX_DUTY_PERCENT / 100.0f;

    esp_err_t err;
    if (duty_fraction < 0.001f) {
        return motor_pair_off(first);
    }
    unsigned off_count = (unsigned)(duty_fraction * (float)PWM_COUNTS + 0.5f);
    if (off_count >= PWM_COUNTS) off_count = PWM_COUNTS - 1;
    err = set_channel_counts_impl(&s_motor, inactive_channel, 0, 0, true, false, NULL);
    if (err != ESP_OK) return err;
    return set_channel_counts_impl(&s_motor, active_channel, 0, off_count,
                                   false, false, NULL);
}

esp_err_t pwm_test_manual_apply(float motor_left, float motor_right,
                                const float joints[6], uint8_t joint_mask)
{
    if (!s_servo.initialized || !s_motor.initialized || joints == NULL ||
        (joint_mask & 0xC0) != 0) return ESP_ERR_INVALID_STATE;
    if (!s_manual_cache_valid) {
        s_manual_motor_cache[0] = 0.0f;
        s_manual_motor_cache[1] = 0.0f;
        s_manual_joint_cache_mask = 0;
        s_manual_cache_valid = true;
    }

    const float motor_values[2] = {motor_left, motor_right};
    for (unsigned i = 0; i < 2; ++i) {
        if (!isfinite(motor_values[i])) return ESP_ERR_INVALID_ARG;
        float bounded = motor_values[i];
        if (bounded > 1.0f) bounded = 1.0f;
        if (bounded < -1.0f) bounded = -1.0f;
        if (fabsf(bounded) < 0.001f) bounded = 0.0f;
        const float cached = s_manual_motor_cache[i];
        const bool old_nonzero = fabsf(cached) >= 0.001f;
        const bool new_nonzero = fabsf(bounded) >= 0.001f;
        const bool crosses_zero = old_nonzero != new_nonzero;
        const bool reverses_direction = old_nonzero && new_nonzero &&
                                        ((cached < 0.0f) != (bounded < 0.0f));
        if (crosses_zero || reverses_direction || fabsf(bounded - cached) >= 0.005f) {
            esp_err_t err = manual_motor_write(i, bounded);
            if (err != ESP_OK) return err;
            s_manual_motor_cache[i] = bounded;
        }
    }

    for (unsigned channel = 0; channel < 6; ++channel) {
        const uint8_t bit = (uint8_t)(1U << channel);
        if ((joint_mask & bit) == 0) continue;
        if (!isfinite(joints[channel]) || joints[channel] < 0.0f || joints[channel] > 180.0f) {
            return ESP_ERR_INVALID_ARG;
        }
        if ((s_manual_joint_cache_mask & bit) != 0 &&
            fabsf(joints[channel] - s_manual_joint_cache[channel]) < 0.5f) continue;
        const unsigned count = manual_servo_count(joints[channel]);
        esp_err_t err = set_channel_counts_impl(&s_servo, channel, 0, count,
                                                false, false, NULL);
        if (err != ESP_OK) return err;
        s_manual_joint_cache[channel] = joints[channel];
        s_manual_joint_cache_mask |= bit;
    }
    return ESP_OK;
}

static esp_err_t breathe_stop_and_wait(const char *reason)
{
    if (!s_breathe_owned) return ESP_OK;
    if (s_breathe_stop_signal == NULL || s_breathe_stopped_signal == NULL) {
        return ESP_ERR_INVALID_STATE;
    }

    if (atomic_load_explicit(&s_breathe_active, memory_order_acquire)) {
        ESP_LOGI(TAG, "BREATHE_STOP_REQUEST reason=%s", reason);
        atomic_store_explicit(&s_breathe_stop_requested, true, memory_order_release);
        (void)xSemaphoreGive(s_breathe_stop_signal);
    }
    if (xSemaphoreTake(s_breathe_stopped_signal,
                       pdMS_TO_TICKS(BREATHE_STOP_TIMEOUT_MS)) != pdTRUE) {
        ESP_LOGE(TAG, "BREATHE_STOP_TIMEOUT timeout_ms=%d", BREATHE_STOP_TIMEOUT_MS);
        return ESP_ERR_TIMEOUT;
    }
    s_breathe_owned = false;
    return ESP_OK;
}

bool pwm_test_breathe_is_active(void)
{
    return atomic_load_explicit(&s_breathe_active, memory_order_acquire);
}

esp_err_t pwm_test_breathe_pause(void)
{
    return breathe_stop_and_wait("I2C diagnostic pause");
}

esp_err_t pwm_test_led_off(void)
{
    esp_err_t err = breathe_stop_and_wait("manual LED off");
    if (err != ESP_OK) return err;
    if (!s_servo.initialized) return ESP_ERR_INVALID_STATE;
    return channel_off(&s_servo, PWM_LED_CHANNEL);
}

static void breathe_task(void *argument)
{
    (void)argument;
    const int64_t start_us = esp_timer_get_time();
    int64_t next_update_us = start_us;
    unsigned logged_cycle = UINT32_MAX;
    esp_err_t operation_err = ESP_OK;
    ESP_LOGI(TAG, "BREATHE_ACTIVE period_ms=3000 min_percent=5 max_percent=70 update_ms=20 mode=continuous");

    while (!atomic_load_explicit(&s_breathe_stop_requested, memory_order_acquire)) {
        const int64_t now_us = esp_timer_get_time();
        const int64_t elapsed_us = now_us - start_us;
        const unsigned cycle = (unsigned)(elapsed_us / BREATHE_PERIOD_US);
        const float phase = (float)(elapsed_us % BREATHE_PERIOD_US) *
                            6.28318530718f / (float)BREATHE_PERIOD_US;
        const float envelope = 0.5f * (1.0f - cosf(phase));
        const float duty = BREATHE_MIN_DUTY +
                           (BREATHE_MAX_DUTY - BREATHE_MIN_DUTY) * envelope * envelope;
        const unsigned counts = (unsigned)(duty * (float)(PWM_COUNTS - 1) + 0.5f);

        operation_err = set_channel_counts_impl(&s_servo, PWM_LED_CHANNEL, 0, counts,
                                                false, false, NULL);
        if (operation_err != ESP_OK) break;
        if (cycle != logged_cycle) {
            ESP_LOGI(TAG, "BREATHE_CYCLE cycle=%u channel=%u readback=match",
                     cycle + 1, PWM_LED_CHANNEL);
            logged_cycle = cycle;
        }

        next_update_us += BREATHE_UPDATE_US;
        const int64_t after_io_us = esp_timer_get_time();
        if (next_update_us <= after_io_us) next_update_us = after_io_us + BREATHE_UPDATE_US;
        const int64_t wait_us = next_update_us - after_io_us;
        TickType_t wait_ticks = pdMS_TO_TICKS((wait_us + 999) / 1000);
        if (wait_ticks == 0) wait_ticks = 1;
        if (xSemaphoreTake(s_breathe_stop_signal, wait_ticks) == pdTRUE) break;
    }

    const bool requested_stop = atomic_load_explicit(&s_breathe_stop_requested, memory_order_acquire);
    esp_err_t cleanup_err = ESP_OK;
    if (operation_err != ESP_OK) {
        cleanup_err = channel_off(&s_servo, PWM_LED_CHANNEL);
        device_control_notify_pwm_error(operation_err);
    }
    if (operation_err == ESP_OK && cleanup_err != ESP_OK) operation_err = cleanup_err;
    atomic_store_explicit(&s_breathe_last_error, operation_err, memory_order_release);
    atomic_store_explicit(&s_breathe_active, false, memory_order_release);
    ESP_LOGI(TAG, "BREATHE_END reason=%s cleanup=%s error=%s",
             requested_stop ? "requested" : "I2C_ERROR",
             esp_err_to_name(cleanup_err), esp_err_to_name(operation_err));
    (void)xSemaphoreGive(s_breathe_stopped_signal);
    vTaskDelete(NULL);
}

esp_err_t pwm_test_breathe_start(void)
{
    if (!s_servo.initialized) return ESP_ERR_INVALID_STATE;
    if (atomic_load_explicit(&s_breathe_active, memory_order_acquire)) {
        ESP_LOGI(TAG, "BREATHE_ALREADY_ACTIVE");
        return ESP_OK;
    }
    if (s_breathe_owned) {
        esp_err_t join_err = breathe_stop_and_wait("restart completed task");
        if (join_err != ESP_OK) return join_err;
    }

    if (s_breathe_stop_signal == NULL) s_breathe_stop_signal = xSemaphoreCreateBinary();
    if (s_breathe_stopped_signal == NULL) s_breathe_stopped_signal = xSemaphoreCreateBinary();
    if (s_breathe_stop_signal == NULL || s_breathe_stopped_signal == NULL) return ESP_ERR_NO_MEM;
    (void)xSemaphoreTake(s_breathe_stop_signal, 0);
    (void)xSemaphoreTake(s_breathe_stopped_signal, 0);
    atomic_store_explicit(&s_breathe_stop_requested, false, memory_order_release);
    atomic_store_explicit(&s_breathe_last_error, ESP_OK, memory_order_release);
    atomic_store_explicit(&s_breathe_active, true, memory_order_release);

    if (xTaskCreatePinnedToCore(breathe_task, "led_breathe", 4096, NULL, 4, NULL,
                                SPHERIBOT_CORE_NETWORK) != pdPASS) {
        atomic_store_explicit(&s_breathe_active, false, memory_order_release);
        atomic_store_explicit(&s_breathe_last_error, ESP_ERR_NO_MEM, memory_order_release);
        return ESP_ERR_NO_MEM;
    }
    s_breathe_owned = true;
    return ESP_OK;
}

static esp_err_t report_chip_status(pca_chip_t *chip, unsigned channel_count)
{
    if (!chip->dev || !chip->present) {
        ESP_LOGI(TAG, "addr=0x%02X available=no initialized=%s; no register reads",
                 chip->address, chip->initialized ? "yes" : "no");
        return ESP_ERR_INVALID_STATE;
    }
    uint8_t prescale = 0;
    esp_err_t err = read_regs(chip, PCA9685_PRE_SCALE, &prescale, 1);
    if (err != ESP_OK) return err;
    ESP_LOGI(TAG, "addr=0x%02X available=%s initialized=%s PRE_SCALE=0x%02X channels=%u",
             chip->address, chip->present ? "yes" : "no",
             chip->initialized ? "yes" : "no", prescale, channel_count);
    for (unsigned ch = 0; ch < channel_count; ++ch) {
        uint8_t v[4] = {0};
        err = read_regs(chip, (uint8_t)(PCA9685_LED0_ON_L + 4 * ch), v, sizeof(v));
        if (err != ESP_OK) return err;
        ESP_LOGI(TAG, "addr=0x%02X ch=%u ON=%u OFF=%u state=%s",
                 chip->address, ch,
                 (unsigned)(v[0] | ((v[1] & 0x0F) << 8)),
                 (unsigned)(v[2] | ((v[3] & 0x0F) << 8)),
                 (v[3] & LED_FULL_OFF) ? "full-off" :
                 ((v[1] & 0x10) ? "full-on" : "enabled"));
    }
    return ESP_OK;
}

esp_err_t pwm_test_status(void)
{
    esp_err_t servo_err = report_chip_status(&s_servo, 7);
    esp_err_t motor_err = report_chip_status(&s_motor, 4);
    ESP_LOGI(TAG, "status readback servo=%s motor=%s; registers do not verify physical PWM",
             esp_err_to_name(servo_err), esp_err_to_name(motor_err));
    ESP_LOGI(TAG, "breathe active=%s last_error=%s",
             pwm_test_breathe_is_active() ? "yes" : "no",
             esp_err_to_name((esp_err_t)atomic_load_explicit(&s_breathe_last_error, memory_order_acquire)));
    return servo_err != ESP_OK ? servo_err : motor_err;
}
