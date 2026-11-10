#pragma once

#include <stdbool.h>
#include <stdint.h>

#include "esp_err.h"

#include "device_config.h"

#define DEVICE_SESSION_ID_MAX 63
#define DEVICE_COMMAND_ID_MAX 63
#define DEVICE_JOINT_COUNT 6
#define DEVICE_ACTION_MAX_FRAMES 32

typedef struct {
    uint32_t t_ms;
    float joints[DEVICE_JOINT_COUNT];
    float linear;
    float turn;
} device_action_frame_t;

typedef struct {
    char turn_id[DEVICE_COMMAND_ID_MAX + 1];
    uint32_t duration_ms;
    uint32_t ttl_ms;
    uint8_t frame_count;
    uint8_t joint_mask; /* Union of explicitly commanded joints; others hold. */
    bool hold_head; /* Explicit head-only static pose after normal completion. */
    device_action_frame_t frames[DEVICE_ACTION_MAX_FRAMES];
} device_action_t;

typedef void (*device_action_reporter_t)(const char *command_id, uint32_t seq,
                                         uint32_t epoch, const char *status,
                                         esp_err_t error);

typedef enum {
    DEVICE_OP_MODE,
    DEVICE_OP_MANUAL,
    DEVICE_OP_STOP,
    DEVICE_OP_ACTION,
    DEVICE_OP_EYES,
    /* 运行模式切换：不碰运动状态机，但同样需要 session/seq/epoch 闸门，
     * 所以走同一条提交路径，复用同一套 ack。 */
    DEVICE_OP_RUN_MODE,
    /* 云端凭据：可单独下发（设置页保存后同步），也可随 run_mode 一起带下来，
     * 让“切到独立模式”和“设备拿到正确凭据”成为一次原子动作。 */
    DEVICE_OP_CLOUD_CONFIG,
} device_op_t;

typedef struct {
    device_op_t op;
    char session_id[DEVICE_SESSION_ID_MAX + 1];
    char command_id[DEVICE_COMMAND_ID_MAX + 1];
    uint32_t seq;
    uint32_t epoch;
    uint32_t ttl_ms;
    bool mode_manual;
    bool arm;
    bool estop;
    bool led_breathe;
    bool led_off;
    float linear;
    float turn;
    uint8_t joint_mask;
    float joints[DEVICE_JOINT_COUNT];
    device_action_t action;
    uint8_t eye_expression;
    uint32_t eye_duration_ms;
    uint8_t run_mode; /* device_run_mode_t，仅 DEVICE_OP_RUN_MODE 有效 */
    /* cloud 只在 cloud_present 为真时有效：DEVICE_OP_CLOUD_CONFIG 必带，
     * DEVICE_OP_RUN_MODE 视“与设备现有配置是否一致”决定带不带。 */
    bool cloud_present;
    device_config_t cloud;
} device_command_t;

typedef struct {
    bool connected;
    bool session_ready;
    bool manual_mode;
    bool armed;
    bool estop;
    bool stop_pending;
    bool manual_ready;
    float linear;
    float turn;
    float joints[DEVICE_JOINT_COUNT];
    uint8_t joint_mask;
    uint8_t target_valid_mask;
    uint32_t epoch;
    uint32_t last_seq;
    uint32_t watchdog_ms;
    char last_error[48];
    bool action_active;
    bool head_hold_active;
    char action_turn_id[DEVICE_COMMAND_ID_MAX + 1];
    char action_status[16];
    char action_error[32];
} device_control_status_t;

esp_err_t device_control_init(bool pwm_ready);
esp_err_t device_control_on_ready(const char *session_id, uint32_t epoch, uint32_t watchdog_ms);
void device_control_on_ws_connected(void);
void device_control_on_ws_disconnected(void);
void device_control_local_stop(bool estop);
esp_err_t device_control_submit(const device_command_t *command);
/* 独立模式下由设备自己发起的动作：没有 PC 的 session/seq 握手，
 * seq 本地单调推进，其余安全闸门与 PC 路径完全一致。
 * action->turn_id 必须每次唯一（复用会被当成重复动作拒掉）。 */
esp_err_t device_control_submit_local_action(device_action_t *action);
bool device_control_set_diagnostics_active(bool active);
bool device_control_set_voice_capture_active(bool active);
bool device_control_camera_exclusive_active(void);
bool device_control_set_voice_playback_active(bool active);
bool device_control_actions_blocked(void);
bool device_control_set_readonly_status_active(bool active);
esp_err_t device_control_ota_begin(uint32_t timeout_ms);
void device_control_ota_set_maintenance(bool active);
bool device_control_ota_is_active(void);
bool device_control_is_manual_mode(void);
bool device_control_motion_active(void);
bool device_control_diagnostics_is_active(void);
void device_control_get_status(device_control_status_t *status);
void device_control_set_cancel_handler(void (*handler)(void));
void device_control_notify_pwm_error(esp_err_t error);
void device_control_set_action_reporter(device_action_reporter_t reporter);
