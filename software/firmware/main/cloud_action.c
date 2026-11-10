#include "cloud_action.h"

#include <stdio.h>
#include <string.h>

#include "display_test.h"
#include "eye_face.h"
#include "esp_log.h"

static const char *TAG = "cloud_action";

typedef struct {
    const char *joint;
    float value;
} cloud_joint_t;

typedef struct {
    uint32_t t_ms;
    const cloud_joint_t *joints;
    uint8_t joint_count;
    float linear;
    float turn;
} cloud_key_t;

typedef struct {
    const char *name;
    uint32_t duration_ms;
    const cloud_key_t *keys;
    uint8_t key_count;
} cloud_builtin_t;

/* 每一帧显式写出（不用可变参数宏）：关节表里带逗号，宏展开会被预处理器
 * 拆成多个实参，写出完整复合字面量反而更难写错。 */
#define JOINT_PAIR(n, v) { (n), (v) }

static const cloud_builtin_t BUILTINS[] = {
    {"standby", 400,
     (const cloud_key_t[]){
         {0, (const cloud_joint_t[]){JOINT_PAIR("left_arm_abduct", 30),
                                     JOINT_PAIR("right_arm_abduct", 30)}, 2, 0.0f, 0.0f},
     },
     1},
    {"nod", 700,
     (const cloud_key_t[]){
         {0, (const cloud_joint_t[]){JOINT_PAIR("head_lift", 90)}, 1, 0.0f, 0.0f},
         {250, (const cloud_joint_t[]){JOINT_PAIR("head_lift", 55)}, 1, 0.0f, 0.0f},
         {450, (const cloud_joint_t[]){JOINT_PAIR("head_lift", 95)}, 1, 0.0f, 0.0f},
         {700, (const cloud_joint_t[]){JOINT_PAIR("head_lift", 90)}, 1, 0.0f, 0.0f},
     },
     4},
    {"shake_head", 900,
     (const cloud_key_t[]){
         {0, (const cloud_joint_t[]){JOINT_PAIR("head_yaw", 90)}, 1, 0.0f, 0.0f},
         {200, (const cloud_joint_t[]){JOINT_PAIR("head_yaw", 120)}, 1, 0.0f, 0.0f},
         {400, (const cloud_joint_t[]){JOINT_PAIR("head_yaw", 60)}, 1, 0.0f, 0.0f},
         {600, (const cloud_joint_t[]){JOINT_PAIR("head_yaw", 120)}, 1, 0.0f, 0.0f},
         {900, (const cloud_joint_t[]){JOINT_PAIR("head_yaw", 90)}, 1, 0.0f, 0.0f},
     },
     5},
    {"head_left", 700,
     (const cloud_key_t[]){
         {0, (const cloud_joint_t[]){JOINT_PAIR("head_yaw", 90)}, 1, 0.0f, 0.0f},
         {350, (const cloud_joint_t[]){JOINT_PAIR("head_yaw", 120)}, 1, 0.0f, 0.0f},
         {700, (const cloud_joint_t[]){JOINT_PAIR("head_yaw", 90)}, 1, 0.0f, 0.0f},
     },
     3},
    {"head_right", 700,
     (const cloud_key_t[]){
         {0, (const cloud_joint_t[]){JOINT_PAIR("head_yaw", 90)}, 1, 0.0f, 0.0f},
         {350, (const cloud_joint_t[]){JOINT_PAIR("head_yaw", 60)}, 1, 0.0f, 0.0f},
         {700, (const cloud_joint_t[]){JOINT_PAIR("head_yaw", 90)}, 1, 0.0f, 0.0f},
     },
     3},
    {"look_left", 700,
     (const cloud_key_t[]){
         {0, (const cloud_joint_t[]){JOINT_PAIR("head_yaw", 90)}, 1, 0.0f, 0.0f},
         {350, (const cloud_joint_t[]){JOINT_PAIR("head_yaw", 120)}, 1, 0.0f, 0.0f},
         {700, (const cloud_joint_t[]){JOINT_PAIR("head_yaw", 90)}, 1, 0.0f, 0.0f},
     },
     3},
    {"look_right", 700,
     (const cloud_key_t[]){
         {0, (const cloud_joint_t[]){JOINT_PAIR("head_yaw", 90)}, 1, 0.0f, 0.0f},
         {350, (const cloud_joint_t[]){JOINT_PAIR("head_yaw", 60)}, 1, 0.0f, 0.0f},
         {700, (const cloud_joint_t[]){JOINT_PAIR("head_yaw", 90)}, 1, 0.0f, 0.0f},
     },
     3},
    {"head_up", 800,
     (const cloud_key_t[]){
         {0, (const cloud_joint_t[]){JOINT_PAIR("head_lift", 90)}, 1, 0.0f, 0.0f},
         {400, (const cloud_joint_t[]){JOINT_PAIR("head_lift", 145)}, 1, 0.0f, 0.0f},
         {800, (const cloud_joint_t[]){JOINT_PAIR("head_lift", 90)}, 1, 0.0f, 0.0f},
     },
     3},
    {"wave", 1800,
     (const cloud_key_t[]){
         {0, (const cloud_joint_t[]){JOINT_PAIR("right_arm_lift", 90),
                                     JOINT_PAIR("right_arm_abduct", 30),
                                     JOINT_PAIR("head_lift", 45)}, 3, 0.0f, 0.0f},
         {500, (const cloud_joint_t[]){JOINT_PAIR("right_arm_lift", 140),
                                       JOINT_PAIR("right_arm_abduct", 60),
                                       JOINT_PAIR("head_lift", 60)}, 3, 0.0f, 0.0f},
         {1100, (const cloud_joint_t[]){JOINT_PAIR("right_arm_lift", 130),
                                        JOINT_PAIR("right_arm_abduct", 40)}, 2, 0.0f, 0.0f},
         {1800, (const cloud_joint_t[]){JOINT_PAIR("right_arm_lift", 90),
                                        JOINT_PAIR("right_arm_abduct", 30),
                                        JOINT_PAIR("head_lift", 45)}, 3, 0.0f, 0.0f},
     },
     4},
    {"happy", 1400,
     (const cloud_key_t[]){
         {0, (const cloud_joint_t[]){JOINT_PAIR("left_arm_abduct", 30),
                                     JOINT_PAIR("right_arm_abduct", 30),
                                     JOINT_PAIR("head_lift", 90)}, 3, 0.0f, 0.0f},
         {400, (const cloud_joint_t[]){JOINT_PAIR("left_arm_abduct", 75),
                                       JOINT_PAIR("right_arm_abduct", 75),
                                       JOINT_PAIR("head_lift", 115)}, 3, 0.0f, 0.0f},
         {800, (const cloud_joint_t[]){JOINT_PAIR("left_arm_abduct", 40),
                                       JOINT_PAIR("right_arm_abduct", 40),
                                       JOINT_PAIR("head_lift", 95)}, 3, 0.0f, 0.0f},
         {1400, (const cloud_joint_t[]){JOINT_PAIR("left_arm_abduct", 30),
                                        JOINT_PAIR("right_arm_abduct", 30),
                                        JOINT_PAIR("head_lift", 90)}, 3, 0.0f, 0.0f},
     },
     4},
    {"sad", 1600,
     (const cloud_key_t[]){
         {0, (const cloud_joint_t[]){JOINT_PAIR("left_arm_abduct", 30),
                                     JOINT_PAIR("right_arm_abduct", 30),
                                     JOINT_PAIR("head_lift", 90)}, 3, 0.0f, 0.0f},
         {600, (const cloud_joint_t[]){JOINT_PAIR("left_arm_abduct", 12),
                                       JOINT_PAIR("right_arm_abduct", 12),
                                       JOINT_PAIR("head_lift", 55)}, 3, 0.0f, 0.0f},
         {1600, (const cloud_joint_t[]){JOINT_PAIR("left_arm_abduct", 12),
                                        JOINT_PAIR("right_arm_abduct", 12),
                                        JOINT_PAIR("head_lift", 55)}, 3, 0.0f, 0.0f},
     },
     3},
    /* 移动类：PC 端这三个动作是 loop=true 的巡航，设备侧只接受限时动作，
     * 所以这里退化成 1.2s 的单次位移，够表达“往前一点/转个身”。 */
    {"forward", 1200,
     (const cloud_key_t[]){
         {0, NULL, 0, 0.6f, 0.0f},
         {600, NULL, 0, 0.7f, 0.0f},
         {1200, NULL, 0, 0.6f, 0.0f},
     },
     3},
    {"backward", 1200,
     (const cloud_key_t[]){
         {0, NULL, 0, -0.6f, 0.0f},
         {1200, NULL, 0, -0.6f, 0.0f},
     },
     2},
    {"turn_left", 1200,
     (const cloud_key_t[]){
         {0, NULL, 0, 0.0f, 0.5f},
         {1200, NULL, 0, 0.0f, 0.5f},
     },
     2},
    {"turn_right", 1200,
     (const cloud_key_t[]){
         {0, NULL, 0, 0.0f, -0.5f},
         {1200, NULL, 0, 0.0f, -0.5f},
     },
     2},
    {"stop", 300,
     (const cloud_key_t[]){
         {0, NULL, 0, 0.0f, 0.0f},
     },
     1},
};

/* 与 network_service.c 的 joint_index() 必须同序：设备内部统一按这个下标存。 */
static const char *const JOINT_NAMES[DEVICE_JOINT_COUNT] = {
    "left_arm_lift", "left_arm_abduct", "right_arm_lift",
    "right_arm_abduct", "head_yaw", "head_lift",
};

static uint32_t s_executed;
static uint32_t s_rejected;
static uint32_t s_unknown;
static uint32_t s_turn_counter;
static char s_last_name[CLOUD_ACTION_NAME_MAX];

static int joint_index(const char *name)
{
    if (name == NULL) return -1;
    for (int index = 0; index < DEVICE_JOINT_COUNT; ++index) {
        if (strcmp(name, JOINT_NAMES[index]) == 0) return index;
    }
    return -1;
}

static const cloud_builtin_t *find_builtin(const char *name)
{
    if (name == NULL || name[0] == '\0') return NULL;
    for (size_t index = 0; index < sizeof(BUILTINS) / sizeof(BUILTINS[0]); ++index) {
        if (strcmp(BUILTINS[index].name, name) == 0) return &BUILTINS[index];
    }
    return NULL;
}

bool cloud_action_name_known(const char *name)
{
    return find_builtin(name) != NULL;
}

esp_err_t cloud_action_build(const char *name, const char *turn_id, uint32_t ttl_ms,
                             device_action_t *out)
{
    if (out == NULL || turn_id == NULL || turn_id[0] == '\0') return ESP_ERR_INVALID_ARG;
    const cloud_builtin_t *builtin = find_builtin(name);
    if (builtin == NULL) return ESP_ERR_NOT_FOUND;
    if (builtin->key_count == 0 || builtin->key_count > DEVICE_ACTION_MAX_FRAMES)
        return ESP_ERR_INVALID_SIZE;

    memset(out, 0, sizeof(*out));
    snprintf(out->turn_id, sizeof(out->turn_id), "%s", turn_id);
    out->duration_ms = builtin->duration_ms;
    out->ttl_ms = ttl_ms != 0 ? ttl_ms : builtin->duration_ms + 2000;
    if (out->ttl_ms > 30000) out->ttl_ms = 30000;
    out->frame_count = builtin->key_count;

    /* 未显式给出的关节沿用上一帧（起始为中立 90），与 PC 端 _state_at 的
     * 补全规则一致；这样 wave 的中间帧不必重复写 head_lift。 */
    float joints[DEVICE_JOINT_COUNT];
    for (unsigned index = 0; index < DEVICE_JOINT_COUNT; ++index) joints[index] = 90.0f;
    float linear = 0.0f;
    float turn = 0.0f;

    for (uint8_t frame = 0; frame < builtin->key_count; ++frame) {
        const cloud_key_t *key = &builtin->keys[frame];
        for (uint8_t joint = 0; joint < key->joint_count; ++joint) {
            const int id = joint_index(key->joints[joint].joint);
            if (id < 0) {
                ESP_LOGE(TAG, "BUILD_BAD_JOINT name=%s joint=%s", builtin->name,
                         key->joints[joint].joint);
                return ESP_ERR_INVALID_ARG;
            }
            joints[id] = key->joints[joint].value;
            out->joint_mask |= (uint8_t)(1U << id);
        }
        linear = key->linear;
        turn = key->turn;
        device_action_frame_t *target = &out->frames[frame];
        target->t_ms = key->t_ms;
        target->linear = linear;
        target->turn = turn;
        for (unsigned index = 0; index < DEVICE_JOINT_COUNT; ++index) {
            target->joints[index] = joints[index];
        }
    }
    /* 只动履带的动作（forward/turn_*）joint_mask 为 0：device_control 允许，
     * 但要求 joint_mask 不能带越界位，这里天然满足。 */
    if (out->frames[0].t_ms != 0) return ESP_ERR_INVALID_ARG;
    return ESP_OK;
}

/* 动作 → 眼神。PC 模式里表情由控制台下发，独立模式没人下发，
 * 所以动作本身要把表情带上：只有一个会点头的壳子、眼睛却一直发呆，
 * 看起来比不动还怪。 */
static int expression_for(const char *name)
{
    if (name == NULL) return EYE_NEUTRAL;
    if (strcmp(name, "wave") == 0 || strcmp(name, "happy") == 0) return EYE_HAPPY;
    if (strcmp(name, "sad") == 0) return EYE_SAD;
    if (strcmp(name, "head_up") == 0) return EYE_SURPRISED;
    if (strcmp(name, "stop") == 0) return EYE_SURPRISED;
    if (strcmp(name, "shake_head") == 0) return EYE_AMUSED;
    if (strncmp(name, "head_", 5) == 0 || strncmp(name, "look_", 5) == 0) return EYE_CURIOUS;
    if (strcmp(name, "nod") == 0) return EYE_ATTENTIVE;
    if (strcmp(name, "standby") == 0) return EYE_NEUTRAL;
    return EYE_ATTENTIVE;
}

esp_err_t cloud_action_execute(const char *name)
{
    device_action_t action;
    char turn_id[DEVICE_COMMAND_ID_MAX + 1];
    snprintf(turn_id, sizeof(turn_id), "cld-%lu", (unsigned long)(++s_turn_counter));
    const esp_err_t build = cloud_action_build(name, turn_id, 0, &action);
    if (build != ESP_OK) {
        s_unknown++;
        snprintf(s_last_name, sizeof(s_last_name), "%s", name != NULL ? name : "");
        /* 模型编了个表里没有的动作名时，原来只加一个计数器就走了：
         * 现场表现是"能说会道但一下都不动"，日志里一句都没有。 */
        ESP_LOGW(TAG, "ACTION_UNKNOWN name=%s", name != NULL ? name : "-");
        return build;
    }
    /* 表情早于动作一点点亮起来，观感上才像“想好了再做”。
     * 接口要求 duration ≥ 1000ms，短动作也要至少亮够一秒。 */
    const unsigned hold_ms = action.duration_ms > 1000 ? action.duration_ms + 400 : 1400;
    (void)display_test_select_expression((unsigned)expression_for(name), hold_ms);
    const esp_err_t err = device_control_submit_local_action(&action);
    if (err == ESP_OK) {
        s_executed++;
        snprintf(s_last_name, sizeof(s_last_name), "%s", name);
        ESP_LOGI(TAG, "ACTION_START name=%s duration_ms=%u", name, (unsigned)action.duration_ms);
    } else {
        s_rejected++;
        snprintf(s_last_name, sizeof(s_last_name), "%s", name);
        ESP_LOGW(TAG, "ACTION_REJECTED name=%s rc=%s", name, esp_err_to_name(err));
    }
    return err;
}

void cloud_action_report(void)
{
    printf("CLOUD_ACTION executed=%u rejected=%u unknown=%u last=%s\n", (unsigned)s_executed,
           (unsigned)s_rejected, (unsigned)s_unknown, s_last_name[0] != '\0' ? s_last_name : "-");
}
