#include "device_control.h"
#include "display_test.h"
#include "eye_face.h"

#include <math.h>
#include <stdatomic.h>
#include <stdio.h>
#include <string.h>

#include "esp_err.h"
#include "esp_log.h"
#include "esp_timer.h"
#include "freertos/FreeRTOS.h"
#include "freertos/semphr.h"
#include "freertos/task.h"
#include "hardware_config.h"
#include "pwm_test.h"
#include "run_mode.h"
#include "task_layout.h"

static const char *TAG = "device_control";

#define CONTROL_TASK_STACK 6144
#define CONTROL_TASK_PRIORITY 6
#define CONTROL_ARM_NEUTRAL 0.02f
#define CONTROL_JOINT_STEP_DEG 3.0f
#define HEAD_LIFT_INDEX 5U
#define HEAD_LIFT_MASK ((uint8_t)(1U << HEAD_LIFT_INDEX))

#if PWM_MOTOR_START_BOOST_MS > 200
#error "PWM_MOTOR_START_BOOST_MS must be <= 200 ms"
#endif

static SemaphoreHandle_t s_state_mutex;
static TaskHandle_t s_control_task;
static device_control_status_t s_state;
static float s_head_hold_angle = 90.0f;
static char s_session_id[DEVICE_SESSION_ID_MAX + 1];
static bool s_pwm_ready;
static bool s_mode_confirmed;
static _Atomic bool s_diagnostics_active;
static _Atomic bool s_voice_capture_active;
static _Atomic bool s_voice_playback_active;
static _Atomic bool s_readonly_status_active;
static _Atomic bool s_ota_maintenance;
static _Atomic bool s_led_request_breathe;
static _Atomic bool s_led_request_off;
static _Atomic bool s_stop_pending;
static uint32_t s_watchdog_ms = 300;
static int64_t s_last_frame_us;
static _Atomic bool s_outputs_active;
static _Atomic bool s_stop_retry_pending;
static _Atomic bool s_global_stop_pending;
static int64_t s_next_stop_retry_us;
static _Atomic int s_async_pwm_error = ESP_OK;
static _Atomic uint32_t s_motion_generation;
static float s_current_joints[DEVICE_JOINT_COUNT];
static uint8_t s_current_joint_mask;
static void (*s_cancel_handler)(void);
static device_action_t s_action;
static char s_last_turn_id[DEVICE_COMMAND_ID_MAX + 1];
static bool s_action_active;
static int64_t s_action_started_us;
static int64_t s_action_expires_us;
static char s_action_command_id[DEVICE_COMMAND_ID_MAX + 1];
static uint32_t s_action_seq;
static uint32_t s_action_epoch;
static bool s_action_report_pending;
static char s_action_report_status[16];
static esp_err_t s_action_report_error;
static device_action_reporter_t s_action_reporter;

typedef struct {
    int8_t direction;
    bool boosting;
    bool reversal_waiting;
    int64_t boost_started_us;
    int64_t boost_until_us;
    float latest_target;
} motor_start_state_t;

static void motor_start_state_reset(motor_start_state_t *state, unsigned motor,
                                    int64_t now, const char *reason)
{
    if (state->boosting) {
        const int64_t elapsed_ms = (now - state->boost_started_us) / 1000;
        printf("MOTOR_BOOST_END motor=%s reason=%s target=%.3f output=0.000 duration_ms=%lld\n",
               motor == 0 ? "left" : "right", reason,
               (double)state->latest_target, (long long)elapsed_ms);
    }
    memset(state, 0, sizeof(*state));
}

static float motor_start_state_update(motor_start_state_t *state, unsigned motor,
                                      float target, int64_t now)
{
    if (target > 1.0f) target = 1.0f;
    if (target < -1.0f) target = -1.0f;
    if (fabsf(target) < 0.001f) {
        motor_start_state_reset(state, motor, now, "target_zero");
        return 0.0f;
    }

    const int8_t target_direction = target > 0.0f ? 1 : -1;
    state->latest_target = target;
    if (state->direction != 0 && target_direction != state->direction) {
        motor_start_state_reset(state, motor, now, "direction_change");
        state->reversal_waiting = true;
        return 0.0f;
    }

    if (state->reversal_waiting) {
        // The previous control period wrote zero before this direction may start.
        state->reversal_waiting = false;
    }
    if (state->direction == 0) {
        state->direction = target_direction;
        state->boosting = true;
        state->boost_started_us = now;
        state->boost_until_us = now + (int64_t)PWM_MOTOR_START_BOOST_MS * 1000;
        state->latest_target = target;
        printf("MOTOR_BOOST_START motor=%s target=%.3f output=%.3f duration_ms=%u\n",
               motor == 0 ? "left" : "right", (double)target,
               target_direction > 0 ? 1.0 : -1.0,
               (unsigned)PWM_MOTOR_START_BOOST_MS);
    }
    if (state->boosting) {
        state->latest_target = target;
        if (now < state->boost_until_us) {
            return (float)target_direction;
        }
        const int64_t elapsed_ms = (now - state->boost_started_us) / 1000;
        printf("MOTOR_BOOST_END motor=%s reason=elapsed target=%.3f output=%.3f duration_ms=%lld\n",
               motor == 0 ? "left" : "right", (double)target,
               (double)target, (long long)elapsed_ms);
        state->boosting = false;
    }
    return target;
}

static float apply_motor_minimum_output(float target)
{
    if (target > 0.0f) {
        return PWM_MOTOR_MIN_OUTPUT + (1.0f - PWM_MOTOR_MIN_OUTPUT) * target;
    }
    if (target < 0.0f) {
        return -PWM_MOTOR_MIN_OUTPUT + (1.0f - PWM_MOTOR_MIN_OUTPUT) * target;
    }
    return 0.0f;
}

static void action_report_schedule_locked(const char *status, esp_err_t error)
{
    if (!s_action_active && !s_action_report_pending) return;
    if (s_action_report_pending && strcmp(s_action_report_status, "error") == 0 &&
        strcmp(status, "error") != 0) return;
    s_action_active = false;
    s_action_report_pending = true;
    snprintf(s_action_report_status, sizeof(s_action_report_status), "%s", status);
    s_action_report_error = error;
    s_state.action_active = false;
    snprintf(s_state.action_status, sizeof(s_state.action_status), "%s", status);
    if (error == ESP_OK) {
        s_state.action_error[0] = '\0';
    } else {
        snprintf(s_state.action_error, sizeof(s_state.action_error), "%s", esp_err_to_name(error));
    }
}

static void action_report_flush(void)
{
    if (s_state_mutex == NULL || xSemaphoreTake(s_state_mutex, pdMS_TO_TICKS(20)) != pdTRUE) return;
    bool pending = s_action_report_pending;
    char command_id[DEVICE_COMMAND_ID_MAX + 1] = {0};
    char status[16] = {0};
    uint32_t seq = s_action_seq;
    uint32_t epoch = s_action_epoch;
    esp_err_t error = s_action_report_error;
    if (pending) {
        memcpy(command_id, s_action_command_id, sizeof(command_id));
        memcpy(status, s_action_report_status, sizeof(status));
        s_action_report_pending = false;
    }
    xSemaphoreGive(s_state_mutex);
    if (pending && s_action_reporter != NULL) {
        s_action_reporter(command_id, seq, epoch, status, error);
    }
}

static bool mark_motion_stopped(void)
{
    if (s_state_mutex == NULL || xSemaphoreTake(s_state_mutex, pdMS_TO_TICKS(20)) != pdTRUE) return false;
    s_state.linear = 0.0f;
    s_state.turn = 0.0f;
    s_state.joint_mask = 0;
    s_state.head_hold_active = false;
    atomic_store_explicit(&s_stop_retry_pending, false, memory_order_release);
    atomic_store_explicit(&s_global_stop_pending, false, memory_order_release);
    atomic_store_explicit(&s_stop_pending, false, memory_order_release);
    xSemaphoreGive(s_state_mutex);
    return true;
}

static void set_last_error(const char *prefix, esp_err_t err)
{
    if (xSemaphoreTake(s_state_mutex, pdMS_TO_TICKS(20)) != pdTRUE) return;
    snprintf(s_state.last_error, sizeof(s_state.last_error), "%s:%s",
             prefix, esp_err_to_name(err));
    xSemaphoreGive(s_state_mutex);
}

static bool finite_control(float value)
{
    return isfinite(value) && value >= -1.0f && value <= 1.0f;
}

static bool motion_stop_pending(void)
{
    return atomic_load_explicit(&s_stop_pending, memory_order_acquire) ||
           atomic_load_explicit(&s_stop_retry_pending, memory_order_acquire) ||
           atomic_load_explicit(&s_global_stop_pending, memory_order_acquire);
}

static void locked_state_stop(bool estop, const char *error)
{
    display_test_reset_expression();
    const bool output_may_be_active = s_state.armed || s_action_active || s_outputs_active ||
        atomic_load_explicit(&s_stop_retry_pending, memory_order_acquire) ||
        atomic_load_explicit(&s_global_stop_pending, memory_order_acquire);
    action_report_schedule_locked("cancelled", ESP_OK);
    s_state.armed = false;
    s_state.estop = estop;
    s_state.linear = 0.0f;
    s_state.turn = 0.0f;
    s_state.joint_mask = 0;
    s_state.head_hold_active = false;
    s_action_active = false;
    if (output_may_be_active) atomic_store_explicit(&s_stop_pending, true, memory_order_release);
    atomic_fetch_add_explicit(&s_motion_generation, 1, memory_order_acq_rel);
    if (error != NULL) {
        snprintf(s_state.last_error, sizeof(s_state.last_error), "%s", error);
    }
}

static float approach(float current, float target)
{
    if (current < target) {
        float next = current + CONTROL_JOINT_STEP_DEG;
        return next > target ? target : next;
    }
    if (current > target) {
        float next = current - CONTROL_JOINT_STEP_DEG;
        return next < target ? target : next;
    }
    return current;
}

/* Caller holds s_state_mutex. Unmentioned joints never receive a new target. */
static void action_set_joint_targets_locked(uint8_t mask, const float *targets)
{
    s_state.joint_mask = mask;
    s_state.target_valid_mask |= mask;
    for (unsigned i = 0; i < DEVICE_JOINT_COUNT; ++i) {
        if ((mask & (1U << i)) != 0) s_state.joints[i] = targets[i];
    }
}

static void action_sample(const device_action_t *action, uint32_t elapsed_ms,
                          float *linear, float *turn, float joints[DEVICE_JOINT_COUNT])
{
    if (action->frame_count == 1 || elapsed_ms <= action->frames[0].t_ms) {
        *linear = action->frames[0].linear;
        *turn = action->frames[0].turn;
        memcpy(joints, action->frames[0].joints, sizeof(action->frames[0].joints));
        return;
    }
    if (elapsed_ms >= action->frames[action->frame_count - 1].t_ms) {
        const device_action_frame_t *last = &action->frames[action->frame_count - 1];
        *linear = last->linear;
        *turn = last->turn;
        memcpy(joints, last->joints, sizeof(last->joints));
        return;
    }
    unsigned next = 1;
    while (next < action->frame_count && action->frames[next].t_ms < elapsed_ms) ++next;
    const device_action_frame_t *left = &action->frames[next - 1];
    const device_action_frame_t *right = &action->frames[next];
    const uint32_t span = right->t_ms - left->t_ms;
    const float fraction = span == 0 ? 1.0f :
        (float)(elapsed_ms - left->t_ms) / (float)span;
    *linear = left->linear + (right->linear - left->linear) * fraction;
    *turn = left->turn + (right->turn - left->turn) * fraction;
    for (unsigned i = 0; i < DEVICE_JOINT_COUNT; ++i) {
        joints[i] = left->joints[i] + (right->joints[i] - left->joints[i]) * fraction;
    }
}

static void control_task(void *argument)
{
    (void)argument;
    bool diag_stop_done = false;
    bool diag_hold_applied = false;
    motor_start_state_t motor_start[2] = {0};
    uint32_t motor_generation = atomic_load_explicit(&s_motion_generation, memory_order_acquire);
    for (;;) {
        vTaskDelay(pdMS_TO_TICKS(DEVICE_CONTROL_PERIOD_MS));
        const int64_t now = esp_timer_get_time();
        const int async_error = atomic_exchange_explicit(&s_async_pwm_error, ESP_OK,
                                                         memory_order_acq_rel);
        if (async_error != ESP_OK) {
            if (xSemaphoreTake(s_state_mutex, pdMS_TO_TICKS(20)) == pdTRUE) {
                action_report_schedule_locked("error", (esp_err_t)async_error);
                locked_state_stop(false, "pwm_breathe_error");
                xSemaphoreGive(s_state_mutex);
            }
            s_global_stop_pending = true;
            s_stop_retry_pending = true;
            s_next_stop_retry_us = 0;
        }
        bool manual = false;
        bool armed = false;
        bool estop = false;
        bool action_active = false;
        bool action_finished = false;
        bool head_hold = false;
        float head_hold_angle = 90.0f;
        bool diag_active = atomic_load_explicit(&s_diagnostics_active, memory_order_acquire);
        float linear = 0.0f;
        float turn = 0.0f;
        float target_joints[DEVICE_JOINT_COUNT] = {0};
        uint8_t target_mask = 0;
        bool timed_out = false;
        device_action_t action_snapshot = {0};
        int64_t action_started = 0;
        uint32_t generation = atomic_load_explicit(&s_motion_generation, memory_order_acquire);
        if (generation != motor_generation) {
            for (unsigned motor = 0; motor < 2; ++motor) {
                motor_start_state_reset(&motor_start[motor], motor, now, "generation_change");
            }
            motor_generation = generation;
        }

        if (xSemaphoreTake(s_state_mutex, pdMS_TO_TICKS(50)) == pdTRUE) {
            if (s_state.armed && s_last_frame_us > 0 &&
                now - s_last_frame_us > (int64_t)s_watchdog_ms * 1000) {
                locked_state_stop(false, "manual_watchdog");
                s_last_frame_us = 0;
                timed_out = true;
            }
            manual = s_state.manual_mode;
            armed = s_state.armed;
            estop = s_state.estop;
            linear = s_state.linear;
            turn = s_state.turn;
            target_mask = s_state.joint_mask;
            memcpy(target_joints, s_state.joints, sizeof(target_joints));
            action_active = s_action_active;
            head_hold = s_state.head_hold_active && !manual && !estop;
            head_hold_angle = s_head_hold_angle;
            if (action_active) {
                action_snapshot = s_action;
                action_started = s_action_started_us;
                if (now >= s_action_expires_us) {
                    action_report_schedule_locked("error", ESP_ERR_TIMEOUT);
                    s_action_active = false;
                    locked_state_stop(false, "action_ttl_expired");
                    action_active = false;
                    timed_out = true;
                    generation = atomic_load_explicit(&s_motion_generation, memory_order_acquire);
                }
            }
            xSemaphoreGive(s_state_mutex);
        } else {
            diag_active = true;
        }

        if (!s_pwm_ready) {
            for (unsigned motor = 0; motor < 2; ++motor) {
                motor_start_state_reset(&motor_start[motor], motor, now, "pwm_unavailable");
            }
            continue;
        }

        if (action_active && !manual) {
            const uint32_t elapsed = (uint32_t)((now - action_started) / 1000);
            action_sample(&action_snapshot, elapsed, &linear, &turn, target_joints);
            target_mask = action_snapshot.joint_mask;
            action_finished = elapsed >= action_snapshot.duration_ms;
            if (xSemaphoreTake(s_state_mutex, pdMS_TO_TICKS(20)) == pdTRUE) {
                if (s_action_active && strcmp(s_action.turn_id, action_snapshot.turn_id) == 0) {
                    s_state.linear = linear;
                    s_state.turn = turn;
                    action_set_joint_targets_locked(target_mask, target_joints);
                }
                xSemaphoreGive(s_state_mutex);
            }
        }
        if (head_hold) {
            if (!action_active) {
                linear = 0.0f;
                turn = 0.0f;
                target_mask = HEAD_LIFT_MASK;
            } else {
                target_mask |= HEAD_LIFT_MASK;
            }
            target_joints[HEAD_LIFT_INDEX] = head_hold_angle;
        }
        const bool stop_pending = atomic_load_explicit(&s_stop_pending, memory_order_acquire);
        const bool may_drive = !diag_active && !stop_pending &&
                               !atomic_load_explicit(&s_ota_maintenance, memory_order_acquire) &&
                               ((manual && armed && !estop) || (action_active && !manual) || head_hold);
        if (diag_active) {
            for (unsigned motor = 0; motor < 2; ++motor) {
                motor_start_state_reset(&motor_start[motor], motor, now, "diagnostics");
            }
            if (!diag_stop_done || diag_hold_applied != head_hold || stop_pending) {
                if (pwm_test_control_lock(100) == ESP_OK) {
                    esp_err_t stop_err = pwm_test_cleanup_motion();
                    if (stop_err == ESP_OK && head_hold && !stop_pending &&
                        !atomic_load_explicit(&s_ota_maintenance, memory_order_acquire) &&
                        generation == atomic_load_explicit(&s_motion_generation, memory_order_acquire)) {
                        float held[DEVICE_JOINT_COUNT] = {0};
                        held[HEAD_LIFT_INDEX] = head_hold_angle;
                        stop_err = pwm_test_manual_apply(0.0f, 0.0f, held, HEAD_LIFT_MASK);
                    }
                    pwm_test_control_unlock();
                    if (stop_err != ESP_OK) {
                        set_last_error("diag_stop", stop_err);
                    }
                    s_outputs_active = head_hold && !stop_pending && stop_err == ESP_OK;
                    diag_hold_applied = head_hold;
                    diag_stop_done = true;
                    if (stop_err == ESP_OK) action_report_flush();
                }
            }
            continue;
        }
        diag_stop_done = false;

        if (atomic_exchange_explicit(&s_led_request_off, false, memory_order_acq_rel)) {
            if (pwm_test_control_lock(100) == ESP_OK) {
                esp_err_t led_err = pwm_test_led_off();
                pwm_test_control_unlock();
                if (led_err != ESP_OK) {
                    set_last_error("led_off", led_err);
                }
            }
        }
        if (atomic_exchange_explicit(&s_led_request_breathe, false, memory_order_acq_rel)) {
            if (pwm_test_control_lock(100) == ESP_OK) {
                esp_err_t led_err = pwm_test_breathe_start();
                pwm_test_control_unlock();
                if (led_err != ESP_OK) {
                    set_last_error("led_breathe", led_err);
                }
            }
        }

        if (!may_drive) {
            for (unsigned motor = 0; motor < 2; ++motor) {
                motor_start_state_reset(&motor_start[motor], motor, now, "inactive");
            }
            if (s_outputs_active || timed_out || s_stop_retry_pending || stop_pending) {
                if (s_stop_retry_pending && now < s_next_stop_retry_us) continue;
                if (pwm_test_control_lock(100) == ESP_OK) {
                    esp_err_t stop_err = s_global_stop_pending
                                             ? pwm_test_stop()
                                             : pwm_test_cleanup_motion();
                    pwm_test_control_unlock();
                    if (stop_err != ESP_OK) {
                        set_last_error("stop", stop_err);
                        if (xSemaphoreTake(s_state_mutex, pdMS_TO_TICKS(20)) == pdTRUE) {
                            action_report_schedule_locked("error", stop_err);
                            xSemaphoreGive(s_state_mutex);
                        }
                        s_stop_retry_pending = true;
                        s_outputs_active = true;
                        s_next_stop_retry_us = now + 250000;
                    } else {
                        s_outputs_active = false;
                        if (!mark_motion_stopped()) {
                            s_stop_retry_pending = true;
                            atomic_store_explicit(&s_stop_pending, true, memory_order_release);
                        }
                        action_report_flush();
                    }
                } else {
                    s_stop_retry_pending = true;
                    s_outputs_active = true;
                    s_next_stop_retry_us = now + 250000;
                }
            } else {
                action_report_flush();
            }
            continue;
        }

        float stepped[DEVICE_JOINT_COUNT] = {0};
        uint8_t stepped_mask = 0;
        for (unsigned i = 0; i < DEVICE_JOINT_COUNT; ++i) {
            const uint8_t bit = (uint8_t)(1U << i);
            if ((target_mask & bit) == 0) continue;
            if ((s_current_joint_mask & bit) == 0) {
                s_current_joints[i] = 90.0f;
                s_current_joint_mask |= bit;
            }
            s_current_joints[i] = approach(s_current_joints[i], target_joints[i]);
            stepped[i] = s_current_joints[i];
            stepped_mask |= bit;
        }
        float left = linear - turn;
        float right = linear + turn;
        if (left > 1.0f) left = 1.0f;
        if (left < -1.0f) left = -1.0f;
        if (right > 1.0f) right = 1.0f;
        if (right < -1.0f) right = -1.0f;
        left = apply_motor_minimum_output(left);
        right = apply_motor_minimum_output(right);
        if (pwm_test_control_lock(100) != ESP_OK) continue;
        if (generation != atomic_load_explicit(&s_motion_generation, memory_order_acquire)) {
            const int64_t cancel_now = esp_timer_get_time();
            for (unsigned motor = 0; motor < 2; ++motor) {
                motor_start_state_reset(&motor_start[motor], motor, cancel_now,
                                        "generation_changed_before_write");
            }
            motor_generation = atomic_load_explicit(&s_motion_generation, memory_order_acquire);
            pwm_test_control_unlock();
            continue;
        }
        const int64_t output_now = esp_timer_get_time();
        if (manual && armed && !estop) {
            left = motor_start_state_update(&motor_start[0], 0, left, output_now);
            right = motor_start_state_update(&motor_start[1], 1, right, output_now);
        } else {
            for (unsigned motor = 0; motor < 2; ++motor) {
                motor_start_state_reset(&motor_start[motor], motor, output_now, "non_manual_action");
            }
        }
        esp_err_t apply_err = pwm_test_manual_apply(left, right, stepped, stepped_mask);
        pwm_test_control_unlock();
        if (apply_err != ESP_OK) {
            for (unsigned motor = 0; motor < 2; ++motor) {
                motor_start_state_reset(&motor_start[motor], motor,
                                        esp_timer_get_time(), "pwm_error");
            }
            if (xSemaphoreTake(s_state_mutex, pdMS_TO_TICKS(20)) == pdTRUE) {
                action_report_schedule_locked("error", apply_err);
                locked_state_stop(false, "i2c_pwm_error");
                xSemaphoreGive(s_state_mutex);
            }
            if (pwm_test_control_lock(100) == ESP_OK) {
                esp_err_t stop_err = pwm_test_stop();
                pwm_test_control_unlock();
                    if (stop_err != ESP_OK) {
                        set_last_error("i2c_global_stop", stop_err);
                        if (xSemaphoreTake(s_state_mutex, pdMS_TO_TICKS(20)) == pdTRUE) {
                            action_report_schedule_locked("error", stop_err);
                            xSemaphoreGive(s_state_mutex);
                        }
                    s_stop_retry_pending = true;
                    s_global_stop_pending = true;
                    s_outputs_active = true;
                    s_next_stop_retry_us = now + 250000;
                } else {
                    s_outputs_active = false;
                    if (!mark_motion_stopped()) {
                        s_stop_retry_pending = true;
                        atomic_store_explicit(&s_stop_pending, true, memory_order_release);
                    }
                    action_report_flush();
                }
            } else {
                s_stop_retry_pending = true;
                s_global_stop_pending = true;
                s_outputs_active = true;
                s_next_stop_retry_us = now + 250000;
            }
        } else {
            s_outputs_active = true;
            if (action_finished && xSemaphoreTake(s_state_mutex, pdMS_TO_TICKS(20)) == pdTRUE) {
                if (s_action_active && strcmp(s_action.turn_id, action_snapshot.turn_id) == 0) {
                    if (action_snapshot.hold_head) {
                        s_state.head_hold_active = true;
                        s_head_hold_angle = action_snapshot.frames[action_snapshot.frame_count - 1U].joints[HEAD_LIFT_INDEX];
                    }
                    action_report_schedule_locked("done", ESP_OK);
                }
                xSemaphoreGive(s_state_mutex);
                /* Holding keeps may_drive true: do not wait for an idle/stop
                 * branch to flush the terminal report and admit the next action. */
                action_report_flush();
            }
        }
    }
}

esp_err_t device_control_init(bool pwm_ready)
{
    if (s_control_task != NULL) return ESP_ERR_INVALID_STATE;
    s_state_mutex = xSemaphoreCreateMutex();
    if (s_state_mutex == NULL) return ESP_ERR_NO_MEM;
    s_pwm_ready = pwm_ready;
    memset(&s_state, 0, sizeof(s_state));
    s_state.last_error[0] = '\0';
    for (unsigned i = 0; i < DEVICE_JOINT_COUNT; ++i) s_current_joints[i] = 90.0f;
    atomic_store(&s_diagnostics_active, false);
    atomic_store(&s_voice_playback_active, false);
    atomic_store(&s_readonly_status_active, false);
    atomic_store(&s_ota_maintenance, false);
    atomic_store(&s_stop_pending, false);
    atomic_store(&s_stop_retry_pending, false);
    atomic_store(&s_global_stop_pending, false);
    if (xTaskCreatePinnedToCore(control_task, "device_control", CONTROL_TASK_STACK, NULL,
                    CONTROL_TASK_PRIORITY, &s_control_task,
                    SPHERIBOT_CORE_CONTROL) != pdPASS) {
        vSemaphoreDelete(s_state_mutex);
        s_state_mutex = NULL;
        return ESP_ERR_NO_MEM;
    }
    return ESP_OK;
}

void device_control_on_ws_connected(void)
{
    if (s_state_mutex == NULL || xSemaphoreTake(s_state_mutex, pdMS_TO_TICKS(50)) != pdTRUE) return;
    s_state.connected = true;
    s_state.session_ready = false;
    s_session_id[0] = '\0';
    locked_state_stop(false, NULL);
    s_last_frame_us = 0;
    xSemaphoreGive(s_state_mutex);
}

void device_control_on_ws_disconnected(void)
{
    if (s_state_mutex == NULL || xSemaphoreTake(s_state_mutex, pdMS_TO_TICKS(50)) != pdTRUE) return;
    s_state.connected = false;
    s_state.session_ready = false;
    s_session_id[0] = '\0';
    /* 独立模式下 WS 断线是常态——本来就没有 PC。这里再去 locked_state_stop()
     * 会做三件坏事：把正在播放的云端动作当场掐掉（s_action_active 清零）、
     * 在输出仍活跃时挂起 s_stop_pending（之后所有动作都 INVALID_STATE）、
     * 以及每次重连失败都 reset 一次表情（实测每 3 秒一次，脸一直在闪）。
     * 独立模式的动作所有权归云端会话，PC 侧的安全由心跳看门狗兜底，
     * 所以这里只清链路状态，不碰输出。 */
    if (run_mode_get() != DEVICE_RUN_MODE_STANDALONE) {
        locked_state_stop(false, "ws_disconnected");
    }
    s_last_frame_us = 0;
    xSemaphoreGive(s_state_mutex);
}

void device_control_local_stop(bool estop)
{
    if (s_state_mutex == NULL || xSemaphoreTake(s_state_mutex, pdMS_TO_TICKS(50)) != pdTRUE) return;
    locked_state_stop(estop, estop ? "local_estop" : NULL);
    s_last_frame_us = 0;
    xSemaphoreGive(s_state_mutex);
}

esp_err_t device_control_on_ready(const char *session_id, uint32_t epoch, uint32_t watchdog_ms)
{
    if (session_id == NULL || session_id[0] == '\0' || strlen(session_id) > DEVICE_SESSION_ID_MAX ||
        watchdog_ms == 0) return ESP_ERR_INVALID_ARG;
    if (s_state_mutex == NULL || xSemaphoreTake(s_state_mutex, pdMS_TO_TICKS(50)) != pdTRUE) {
        return ESP_ERR_TIMEOUT;
    }
    snprintf(s_session_id, sizeof(s_session_id), "%s", session_id);
    s_state.connected = true;
    s_state.session_ready = true;
    s_state.epoch = epoch;
    s_state.last_seq = 0;
    s_last_turn_id[0] = '\0';
    s_state.action_turn_id[0] = '\0';
    s_state.action_status[0] = '\0';
    s_state.action_error[0] = '\0';
    s_watchdog_ms = watchdog_ms < DEVICE_WATCHDOG_MAX_MS ? watchdog_ms : DEVICE_WATCHDOG_MAX_MS;
    s_state.manual_mode = false;
    s_mode_confirmed = false;
    s_state.last_error[0] = '\0';
    locked_state_stop(false, NULL);
    s_last_frame_us = 0;
    xSemaphoreGive(s_state_mutex);
    return ESP_OK;
}

/* 动作的入场检查与提交。PC 命令和独立模式共用这一段：
 * session/seq 闸门留在 device_control_submit() 里（那是链路层的契约），
 * 这里只回答“这个动作合不合法、现在能不能动”。调用方必须已持有 s_state_mutex。 */
static esp_err_t action_begin_locked(const device_action_t *action, uint32_t seq,
                                     const char *command_id, uint32_t epoch)
{
    if (action == NULL || command_id == NULL) return ESP_ERR_INVALID_ARG;
    /* s_mode_confirmed 只有 PC 下发 DEVICE_OP_MODE 时才会置真，而那条命令本身
     * 要求 session_ready——独立模式没有 PC，这个标志就永远是 false，云端拟出的
     * 动作会被整批拒掉。现场表现是"听懂也答了、就是不动"，且日志只有一行
     * ACTION_REJECTED rc=ESP_ERR_INVALID_STATE。独立模式没有别人能确认模式，
     * 运行模式本身就是那个确认，这里直接豁免。
     * 其余安全闸门（手动模式、急停、PWM 未就绪、动作占用、turn_id 去重）一个都不放宽。 */
    const bool mode_confirmed =
        s_mode_confirmed || run_mode_get() == DEVICE_RUN_MODE_STANDALONE;
    if (!mode_confirmed || s_state.manual_mode || !s_pwm_ready || s_action_active ||
        s_action_report_pending ||
        atomic_load_explicit(&s_stop_pending, memory_order_acquire) ||
        s_stop_retry_pending || s_global_stop_pending ||
        action->turn_id[0] == '\0' || action->frame_count == 0 ||
        action->frame_count > DEVICE_ACTION_MAX_FRAMES ||
        action->duration_ms == 0 || action->duration_ms > 10000 ||
        (action->joint_mask & (uint8_t)~((1U << DEVICE_JOINT_COUNT) - 1U)) != 0 ||
        action->ttl_ms == 0 || action->ttl_ms > 30000 ||
        strcmp(action->turn_id, s_last_turn_id) == 0) {
        return ESP_ERR_INVALID_STATE;
    }
    bool valid = !action->hold_head || action->joint_mask == HEAD_LIFT_MASK;
    uint32_t previous_t = 0;
    for (unsigned frame = 0; frame < action->frame_count; ++frame) {
        const device_action_frame_t *key = &action->frames[frame];
        if (action->hold_head && (fabsf(key->linear) > 0.001f || fabsf(key->turn) > 0.001f ||
            key->joints[HEAD_LIFT_INDEX] < 60.0f || key->joints[HEAD_LIFT_INDEX] > 120.0f)) {
            valid = false;
            break;
        }
        if (key->t_ms > action->duration_ms || (frame > 0 && key->t_ms <= previous_t) ||
            !finite_control(key->linear) || !finite_control(key->turn)) {
            valid = false;
            break;
        }
        previous_t = key->t_ms;
        for (unsigned joint = 0; joint < DEVICE_JOINT_COUNT; ++joint) {
            if (!isfinite(key->joints[joint]) || key->joints[joint] < 0.0f ||
                key->joints[joint] > 180.0f) valid = false;
        }
        if (!valid) break;
    }
    if (!valid) return ESP_ERR_INVALID_ARG;

    s_state.last_seq = seq;
    s_action = *action;
    if ((action->joint_mask & HEAD_LIFT_MASK) != 0) s_state.head_hold_active = false;
    s_action_started_us = esp_timer_get_time();
    s_action_expires_us = s_action_started_us + (int64_t)action->ttl_ms * 1000;
    s_action_active = true;
    memcpy(s_action_command_id, command_id, sizeof(s_action_command_id));
    s_action_command_id[sizeof(s_action_command_id) - 1] = '\0';
    s_action_seq = seq;
    s_action_epoch = epoch;
    s_state.action_active = true;
    snprintf(s_state.action_turn_id, sizeof(s_state.action_turn_id), "%s", action->turn_id);
    snprintf(s_state.action_status, sizeof(s_state.action_status), "running");
    s_state.action_error[0] = '\0';
    s_state.last_error[0] = '\0';
    action_set_joint_targets_locked(action->joint_mask, action->frames[0].joints);
    s_state.linear = action->frames[0].linear;
    s_state.turn = action->frames[0].turn;
    snprintf(s_last_turn_id, sizeof(s_last_turn_id), "%s", action->turn_id);
    atomic_fetch_add_explicit(&s_motion_generation, 1, memory_order_acq_rel);
    return ESP_OK;
}

esp_err_t device_control_submit_local_action(device_action_t *action)
{
    if (action == NULL) return ESP_ERR_INVALID_ARG;
    if (s_state_mutex == NULL || xSemaphoreTake(s_state_mutex, pdMS_TO_TICKS(50)) != pdTRUE) {
        return ESP_ERR_TIMEOUT;
    }
    /* 独立模式没有 PC 的 session 握手，seq 由本地单调推进；
     * 但手动模式、急停、诊断、OTA、动作占用这些安全闸门一个都不放宽。 */
    const esp_err_t err = action_begin_locked(action, s_state.last_seq + 1, action->turn_id,
                                              s_state.epoch);
    xSemaphoreGive(s_state_mutex);
    return err;
}

esp_err_t device_control_submit(const device_command_t *command)
{
    if (command == NULL || command->command_id[0] == '\0') return ESP_ERR_INVALID_ARG;
    if (s_state_mutex == NULL || xSemaphoreTake(s_state_mutex, pdMS_TO_TICKS(50)) != pdTRUE) {
        return ESP_ERR_TIMEOUT;
    }
    esp_err_t err = ESP_OK;
    /* 运行模式与云端凭据都要写 NVS，几十毫秒级；不能持 s_state_mutex 去做，
     * 否则运动/心跳等高频路径都会被这段 flash 写挡住。先记账，出锁再落盘。 */
    int pending_run_mode = -1;
    bool pending_cloud_config = false;
    if (!s_state.session_ready || strcmp(command->session_id, s_session_id) != 0) {
        err = ESP_ERR_INVALID_STATE;
    } else if (command->seq <= s_state.last_seq) {
        err = ESP_ERR_INVALID_STATE;
    } else if (command->op != DEVICE_OP_STOP &&
               atomic_load_explicit(&s_ota_maintenance, memory_order_acquire)) {
        err = ESP_ERR_INVALID_STATE;
    } else if (command->op != DEVICE_OP_STOP && command->op != DEVICE_OP_EYES &&
               atomic_load_explicit(&s_diagnostics_active, memory_order_acquire)) {
        /* This command was rejected before execution and can be retried after
         * the diagnostic owner releases the device. */
        err = ESP_ERR_NOT_FINISHED;
    } else if (command->op != DEVICE_OP_STOP && command->op != DEVICE_OP_EYES &&
               atomic_load_explicit(&s_readonly_status_active, memory_order_acquire)) {
        err = ESP_ERR_NOT_FINISHED;
    } else if (command->op != DEVICE_OP_STOP && command->op != DEVICE_OP_EYES &&
               atomic_load_explicit(&s_voice_playback_active, memory_order_acquire)) {
        /* Playback shares only validated AI motion; manual/mode changes wait. */
        err = ESP_ERR_NOT_FINISHED;
    } else if (run_mode_get() == DEVICE_RUN_MODE_STANDALONE &&
               (command->op == DEVICE_OP_MANUAL || command->op == DEVICE_OP_ACTION)) {
        /* 独立模式下装置的动作所有权归云端会话。PC 此时只能观察：
         * 放开手控和 action，两边会在同一个关节上互相覆盖，
         * 表现出来的就是“抽风”——现场最难解释的故障形态。
         * stop 永远放行，急停不能被模式拦住。 */
        err = ESP_ERR_NOT_SUPPORTED;
    } else if (command->op == DEVICE_OP_MODE) {
        if (command->epoch < s_state.epoch) {
            err = ESP_ERR_INVALID_STATE;
        } else {
            s_state.epoch = command->epoch;
            s_state.last_seq = command->seq;
            s_state.manual_mode = command->mode_manual;
            s_mode_confirmed = true;
            s_state.last_error[0] = '\0';
            locked_state_stop(false, NULL);
            s_last_frame_us = 0;
        }
    } else if (command->op == DEVICE_OP_RUN_MODE) {
        if (command->epoch < s_state.epoch) {
            err = ESP_ERR_INVALID_STATE;
        } else {
            /* 切模式必须让设备先停下来：进入独立模式后 PC 不再下发命令，
             * 残留的 arming/动作没人收尾。 */
            s_state.epoch = command->epoch;
            s_state.last_seq = command->seq;
            s_state.last_error[0] = '\0';
            locked_state_stop(false, NULL);
            s_last_frame_us = 0;
            pending_run_mode = command->run_mode;
            /* 控制台在切独立模式时若发现凭据不一致，会随命令一并带下来；
             * 这里与模式一起记账，保证“落盘凭据”和“切模式”前后脚完成。 */
            if (command->cloud_present) pending_cloud_config = true;
        }
    } else if (command->op == DEVICE_OP_CLOUD_CONFIG) {
        if (command->epoch < s_state.epoch) {
            err = ESP_ERR_INVALID_STATE;
        } else {
            /* 只更新凭据，不动运动状态：设置页保存后单独同步也走这条路。 */
            s_state.last_seq = command->seq;
            s_state.last_error[0] = '\0';
            pending_cloud_config = true;
        }
    } else if (command->op != DEVICE_OP_STOP && command->epoch != s_state.epoch) {
        err = ESP_ERR_INVALID_STATE;
    } else if (command->op == DEVICE_OP_STOP) {
        if (command->epoch > s_state.epoch) s_state.epoch = command->epoch;
        s_state.last_seq = command->seq;
        locked_state_stop(false, NULL);
        s_last_frame_us = 0;
        if ((atomic_load_explicit(&s_diagnostics_active, memory_order_acquire) ||
             atomic_load_explicit(&s_voice_playback_active, memory_order_acquire)) &&
            s_cancel_handler != NULL) s_cancel_handler();
    } else if (command->op == DEVICE_OP_EYES) {
        if (s_state.manual_mode || command->eye_expression >= EYE_EXPRESSION_COUNT ||
            command->eye_duration_ms < 1000 || command->eye_duration_ms > 60000)
            err = ESP_ERR_INVALID_STATE;
        else {
            err = display_test_select_expression(command->eye_expression, command->eye_duration_ms);
            if (err == ESP_OK) s_state.last_seq = command->seq;
        }
    } else if (command->op == DEVICE_OP_MANUAL) {
        if (!s_state.manual_mode || !finite_control(command->linear) ||
            !finite_control(command->turn) || command->ttl_ms == 0) {
            err = ESP_ERR_INVALID_ARG;
        } else {
            for (unsigned i = 0; i < DEVICE_JOINT_COUNT; ++i) {
                if ((command->joint_mask & (1U << i)) != 0 &&
                    (!isfinite(command->joints[i]) || command->joints[i] < 0.0f ||
                     command->joints[i] > 180.0f)) {
                    err = ESP_ERR_INVALID_ARG;
                    break;
                }
            }
            if (err != ESP_OK) {
                xSemaphoreGive(s_state_mutex);
                return err;
            }
            if (!command->estop && command->arm &&
                (fabsf(command->linear) > CONTROL_ARM_NEUTRAL ||
                 fabsf(command->turn) > CONTROL_ARM_NEUTRAL || !s_pwm_ready ||
                 motion_stop_pending() ||
                 atomic_load_explicit(&s_outputs_active, memory_order_acquire))) {
                err = ESP_ERR_INVALID_STATE;
                xSemaphoreGive(s_state_mutex);
                return err;
            }
            s_state.last_seq = command->seq;
            if (command->estop) {
                locked_state_stop(true, "estop");
                s_last_frame_us = 0;
            } else {
                s_state.linear = command->linear;
                s_state.turn = command->turn;
                s_state.joint_mask |= command->joint_mask;
                s_state.target_valid_mask |= command->joint_mask;
                for (unsigned i = 0; i < DEVICE_JOINT_COUNT; ++i) {
                    if ((command->joint_mask & (1U << i)) != 0) {
                        s_state.joints[i] = command->joints[i];
                    }
                }
                if (command->arm) {
                    s_state.armed = true;
                    s_state.estop = false;
                    s_state.last_error[0] = '\0';
                }
                if (!s_state.armed) {
                    s_state.linear = 0.0f;
                    s_state.turn = 0.0f;
                    s_state.joint_mask = 0;
                }
                if (s_state.armed) {
                    s_last_frame_us = esp_timer_get_time();
                    s_watchdog_ms = command->ttl_ms < DEVICE_WATCHDOG_MAX_MS
                                        ? command->ttl_ms : DEVICE_WATCHDOG_MAX_MS;
                    if (command->led_breathe) atomic_store(&s_led_request_breathe, true);
                    if (command->led_off) atomic_store(&s_led_request_off, true);
                }
            }
        }
    } else if (command->op == DEVICE_OP_ACTION) {
        err = action_begin_locked(&command->action, command->seq, command->command_id,
                                  command->epoch);
    } else {
        err = ESP_ERR_INVALID_ARG;
    }
    xSemaphoreGive(s_state_mutex);
    if (err == ESP_OK && pending_cloud_config) {
        device_config_t cloud = command->cloud;
        /* 与模式一起下发时，把目标模式一并写进同一份 blob，省掉一次
         * “先写旧模式、再写新模式”的中间态。 */
        if (pending_run_mode >= 0) cloud.run_mode = (uint8_t)pending_run_mode;
        const esp_err_t cloud_err = device_config_save(&cloud);
        if (cloud_err != ESP_OK) {
            /* 凭据没落盘就绝不能切到独立模式：那会让设备带着旧 key 去连云端，
             * 表现为“能唤醒、没反应”，排查成本远高于直接报错。 */
            ESP_LOGW(TAG, "cloud config apply failed: %s", esp_err_to_name(cloud_err));
            err = cloud_err;
        }
    }
    if (err == ESP_OK && pending_run_mode >= 0) {
        const esp_err_t mode_err = run_mode_set((device_run_mode_t)pending_run_mode, "ws_command");
        if (mode_err != ESP_OK) {
            /* 已经推进了 seq/epoch，PC 看到 ack 里的错误后会用新的 seq 重试；
             * 不回滚 seq，避免重放同一条命令。 */
            ESP_LOGW(TAG, "run mode apply failed: %s", esp_err_to_name(mode_err));
            err = mode_err;
        }
    }
    return err;
}

/* PCM playback owns audio, not PWM. Capture and bench diagnostics keep
 * their existing exclusive lease. Admission and manual/OTA transitions share
 * s_state_mutex; only the worker that acquired this lease releases it. */
bool device_control_set_voice_playback_active(bool active)
{
    if (!active) {
        atomic_store_explicit(&s_voice_playback_active, false, memory_order_release);
        return true;
    }
    if (s_state_mutex == NULL || xSemaphoreTake(s_state_mutex, pdMS_TO_TICKS(20)) != pdTRUE) return false;
    const bool allowed = !atomic_load_explicit(&s_ota_maintenance, memory_order_acquire) &&
        !atomic_load_explicit(&s_diagnostics_active, memory_order_acquire) &&
        !atomic_load_explicit(&s_voice_playback_active, memory_order_acquire) &&
        !atomic_load_explicit(&s_readonly_status_active, memory_order_acquire) &&
        !s_state.armed && !s_state.manual_mode && !motion_stop_pending();
    if (allowed) atomic_store_explicit(&s_voice_playback_active, true, memory_order_release);
    xSemaphoreGive(s_state_mutex);
    return allowed;
}

bool device_control_set_diagnostics_active(bool active)
{
    if (active) {
        if (atomic_load_explicit(&s_ota_maintenance, memory_order_acquire)) return false;
        if (s_state_mutex == NULL || xSemaphoreTake(s_state_mutex, pdMS_TO_TICKS(20)) != pdTRUE) return false;
        if (atomic_load_explicit(&s_ota_maintenance, memory_order_acquire) ||
            atomic_load_explicit(&s_diagnostics_active, memory_order_acquire) ||
        atomic_load_explicit(&s_voice_playback_active, memory_order_acquire) ||
            atomic_load_explicit(&s_readonly_status_active, memory_order_acquire) ||
            s_action_active || s_state.armed || s_state.manual_mode ||
            atomic_load_explicit(&s_stop_pending, memory_order_acquire) ||
            atomic_load_explicit(&s_stop_retry_pending, memory_order_acquire) ||
            atomic_load_explicit(&s_global_stop_pending, memory_order_acquire)) {
            xSemaphoreGive(s_state_mutex);
            return false;
        }
        atomic_store_explicit(&s_diagnostics_active, true, memory_order_release);
        xSemaphoreGive(s_state_mutex);
        return true;
    }
    atomic_store_explicit(&s_diagnostics_active, active, memory_order_release);
    return true;
}

/* Capture keeps the existing diagnostic fence for motors and OTA.
 * Only camera admission distinguishes capture from a real diagnostic owner. */
bool device_control_set_voice_capture_active(bool active)
{
    if (active) {
        if (!device_control_set_diagnostics_active(true)) return false;
        atomic_store_explicit(&s_voice_capture_active, true, memory_order_release);
        return true;
    }
    atomic_store_explicit(&s_voice_capture_active, false, memory_order_release);
    return device_control_set_diagnostics_active(false);
}

bool device_control_camera_exclusive_active(void)
{
    return (atomic_load_explicit(&s_diagnostics_active, memory_order_acquire) &&
            !atomic_load_explicit(&s_voice_capture_active, memory_order_acquire)) ||
           atomic_load_explicit(&s_readonly_status_active, memory_order_acquire) ||
           atomic_load_explicit(&s_ota_maintenance, memory_order_acquire);
}

bool device_control_set_readonly_status_active(bool active)
{
    if (!active) {
        atomic_store_explicit(&s_readonly_status_active, false, memory_order_release);
        return true;
    }
    if (atomic_load_explicit(&s_ota_maintenance, memory_order_acquire) ||
        s_state_mutex == NULL || xSemaphoreTake(s_state_mutex, pdMS_TO_TICKS(20)) != pdTRUE) {
        return false;
    }
    if (atomic_load_explicit(&s_ota_maintenance, memory_order_acquire) ||
        atomic_load_explicit(&s_diagnostics_active, memory_order_acquire) ||
        atomic_load_explicit(&s_voice_playback_active, memory_order_acquire) ||
        atomic_load_explicit(&s_readonly_status_active, memory_order_acquire)) {
        xSemaphoreGive(s_state_mutex);
        return false;
    }
    atomic_store_explicit(&s_readonly_status_active, true, memory_order_release);
    xSemaphoreGive(s_state_mutex);
    return true;
}

void device_control_ota_set_maintenance(bool active)
{
    if (active) atomic_store_explicit(&s_ota_maintenance, true, memory_order_release);
    device_control_local_stop(false);
    if (!active) atomic_store_explicit(&s_ota_maintenance, false, memory_order_release);
}

bool device_control_ota_is_active(void)
{
    return atomic_load_explicit(&s_ota_maintenance, memory_order_acquire);
}

esp_err_t device_control_ota_begin(uint32_t timeout_ms)
{
    device_control_ota_set_maintenance(true);
    if (s_state_mutex == NULL) return ESP_ERR_INVALID_STATE;
    if (s_cancel_handler != NULL) s_cancel_handler();
    const int64_t deadline = esp_timer_get_time() + (int64_t)timeout_ms * 1000;
    while (atomic_load_explicit(&s_voice_playback_active, memory_order_acquire) ||
           atomic_load_explicit(&s_diagnostics_active, memory_order_acquire) ||
           atomic_load_explicit(&s_readonly_status_active, memory_order_acquire)) {
        /* The diagnostic worker owns the PWM lock until it has cancelled and cleaned up. */
        if (esp_timer_get_time() >= deadline) return ESP_ERR_TIMEOUT;
        vTaskDelay(pdMS_TO_TICKS(20));
    }
    if (!s_pwm_ready) {
        if (atomic_load_explicit(&s_outputs_active, memory_order_acquire) ||
            atomic_load_explicit(&s_stop_retry_pending, memory_order_acquire) ||
            atomic_load_explicit(&s_global_stop_pending, memory_order_acquire)) {
            return ESP_ERR_INVALID_STATE;
        }
        atomic_store_explicit(&s_stop_pending, false, memory_order_release);
        return ESP_OK;
    }
    esp_err_t err = pwm_test_control_lock(500);
    if (err != ESP_OK) return err;
    err = pwm_test_cleanup_motion();
    pwm_test_control_unlock();
    if (err != ESP_OK) {
        device_control_notify_pwm_error(err);
        return err;
    }
    s_outputs_active = false;
    atomic_store_explicit(&s_stop_pending, false, memory_order_release);
    atomic_store_explicit(&s_stop_retry_pending, false, memory_order_release);
    atomic_store_explicit(&s_global_stop_pending, false, memory_order_release);
    return ESP_OK;
}

bool device_control_is_manual_mode(void)
{
    if (s_state_mutex == NULL || xSemaphoreTake(s_state_mutex, pdMS_TO_TICKS(20)) != pdTRUE) return true;
    const bool manual = s_state.manual_mode;
    xSemaphoreGive(s_state_mutex);
    return manual;
}

bool device_control_motion_active(void)
{
    if (s_state_mutex == NULL || xSemaphoreTake(s_state_mutex, pdMS_TO_TICKS(20)) != pdTRUE) return true;
    const bool active = s_state.armed || s_action_active || s_action_report_pending ||
                        atomic_load_explicit(&s_stop_pending, memory_order_acquire) ||
                        atomic_load_explicit(&s_stop_retry_pending, memory_order_acquire) ||
                        atomic_load_explicit(&s_global_stop_pending, memory_order_acquire);
    xSemaphoreGive(s_state_mutex);
    return active;
}

bool device_control_actions_blocked(void)
{
    return atomic_load_explicit(&s_diagnostics_active, memory_order_acquire) ||
           atomic_load_explicit(&s_readonly_status_active, memory_order_acquire) ||
           atomic_load_explicit(&s_ota_maintenance, memory_order_acquire);
}

bool device_control_diagnostics_is_active(void)
{
    /* Keep camera / RTC admission and wake gates conservative during audio. */
    return device_control_actions_blocked() ||
           atomic_load_explicit(&s_voice_playback_active, memory_order_acquire);
}

void device_control_get_status(device_control_status_t *status)
{
    if (status == NULL) return;
    memset(status, 0, sizeof(*status));
    if (s_state_mutex == NULL || xSemaphoreTake(s_state_mutex, pdMS_TO_TICKS(20)) != pdTRUE) {
        snprintf(status->last_error, sizeof(status->last_error), "state_busy");
        return;
    }
    *status = s_state;
    status->watchdog_ms = s_watchdog_ms;
    status->stop_pending = motion_stop_pending();
    status->manual_ready = status->session_ready && status->manual_mode &&
        s_mode_confirmed && !status->armed && !status->estop && s_pwm_ready &&
        !status->stop_pending &&
        !atomic_load_explicit(&s_outputs_active, memory_order_acquire) &&
        !atomic_load_explicit(&s_voice_playback_active, memory_order_acquire) &&
        !atomic_load_explicit(&s_diagnostics_active, memory_order_acquire) &&
        !atomic_load_explicit(&s_readonly_status_active, memory_order_acquire) &&
        !atomic_load_explicit(&s_ota_maintenance, memory_order_acquire);
    xSemaphoreGive(s_state_mutex);
}

void device_control_set_cancel_handler(void (*handler)(void))
{
    s_cancel_handler = handler;
}

void device_control_notify_pwm_error(esp_err_t error)
{
    if (error == ESP_OK) return;
    atomic_store_explicit(&s_async_pwm_error, error, memory_order_release);
    if (s_control_task != NULL) xTaskNotifyGive(s_control_task);
}

void device_control_set_action_reporter(device_action_reporter_t reporter)
{
    s_action_reporter = reporter;
}
