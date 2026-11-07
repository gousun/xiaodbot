#pragma once

#include <stdbool.h>
#include <stdint.h>

#include "driver/i2c_master.h"
#include "esp_err.h"

esp_err_t pwm_test_init(i2c_master_bus_handle_t bus);
esp_err_t pwm_test_led(void);
esp_err_t pwm_test_servo(unsigned channel);
esp_err_t pwm_test_servo_sweep(unsigned channel);
esp_err_t pwm_test_motor(unsigned motor);
esp_err_t pwm_test_hold(unsigned motor);
esp_err_t pwm_test_breathe_start(void);
bool pwm_test_breathe_is_active(void);
esp_err_t pwm_test_breathe_pause(void);
esp_err_t pwm_test_led_off(void);
esp_err_t pwm_test_control_lock(unsigned timeout_ms);
void pwm_test_control_unlock(void);
esp_err_t pwm_test_manual_apply(float motor_left, float motor_right,
                                const float joints[6], uint8_t joint_mask);
esp_err_t pwm_test_cleanup_motion(void);
esp_err_t pwm_test_stop(void);
esp_err_t pwm_test_status(void);
