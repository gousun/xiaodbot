#include "cloud_prompt.h"

#include <stdio.h>
#include <string.h>

#include "cloud_json.h"
#include "cloud_time.h"
#include "device_config.h"
#include "esp_heap_caps.h"
#include "esp_log.h"

static const char *TAG = "cloud_prompt";

/* 没有推送过人设时的兜底。写短，只保住“谁、什么形态、什么语气”三件事。 */
static const char DEFAULT_PERSONA[] =
    "你是小 D，一只履带式桌面机器人：圆屏上只有一双眼睛，双臂能外展上抬，头部能俯仰和左右转头。"
    "性格活泼、好奇、亲近人，说话口语化，会主动追问，不懂就说不懂。";

/* 动作表必须和设备端真正能执行的内置动作严格对应（cloud_action.c 里的表）。
 * 名字写错的代价是模型回一个执行不了的动作，所以这里加一句“只能选”。 */
static const char CAPABILITY[] =
    "\n\n你现在独立运行：没有电脑在背后，你的回复会被直接朗读成语音，"
    "听到的就是全部内容，看不到画面也没人替你补充。"
    "每一轮对话都会附上一张你此刻看到的照片（你的摄像头拍的），"
    "如果这轮没有照片，就当看不见，不要假装看见了什么。\n"
    "能用到的动作只有下面这些，名字只能从这里选，不要自己编：\n"
    "nod（点头，默认应答）、shake_head（摇头/否定）、head_left（头转左）、"
    "head_right（头转右）、head_up（抬头）、look_left（向左看）、look_right（向右看）、"
    "wave（挥手打招呼）、happy（开心，双臂张开）、sad（低落，低头）、"
    "forward（往前走一点）、backward（往后退一点）、turn_left（左转）、turn_right（右转）、"
    "stop（立刻停下）、standby（回到站姿）。";

static const char CONTRACT[] =
    "\n\n输出要求（必须遵守）：\n"
    "1. 每一轮都必须输出一个 JSON 对象，即使只是随口应一句也一样；"
    "不要代码块、不要多余的解释文字、不要直接说白话。\n"
    "2. 格式：{\"reply\":\"你要说的话\",\"action\":{\"name\":\"动作名\"}}\n"
    "3. reply 是口语，1~2 句，不超过 60 字；不要 Markdown、列表、表情、括号里的旁白，"
    "也不要念出 JSON 或字段名。\n"
    "4. 除极少数完全不用动的场合外都带上 action；动作要和语气一致，"
    "普通应答用 nod，否定或抱歉用 shake_head/sad，被叫到或打招呼用 wave，"
    "被要求往前/后退/转身时才用对应的移动动作。\n"
    "5. 用户让你停下、别动、急停时，action 用 stop，reply 要短。";

static bool append(cloud_json_writer_t *writer, const char *text, size_t length)
{
    return cloud_json_put(writer, text, length);
}

esp_err_t cloud_prompt_build(char *out, size_t capacity, size_t *length)
{
    if (out == NULL || capacity < 128) return ESP_ERR_INVALID_ARG;
    if (length != NULL) *length = 0;

    char persona[CLOUD_PROMPT_PERSONA_MAX + 1];
    size_t persona_length = device_config_persona_read(persona, sizeof(persona));

    cloud_json_writer_t writer;
    cloud_json_writer_init(&writer, out, capacity);
    if (persona_length > 0) {
        append(&writer, persona, persona_length);
    } else {
        append(&writer, DEFAULT_PERSONA, sizeof(DEFAULT_PERSONA) - 1);
    }
    /* 时间每轮现取：设备没有 RTC 电池，时间完全依赖本次 SNTP，
     * 写进缓存反而会在跨天后给出错误答案。 */
    char clock[40];
    if (cloud_time_format(clock, sizeof(clock))) {
        char line[64];
        const int written = snprintf(line, sizeof(line), "\n\n现在是（北京时间）%s。", clock);
        if (written > 0 && (size_t)written < sizeof(line)) append(&writer, line, (size_t)written);
    }
    append(&writer, CAPABILITY, sizeof(CAPABILITY) - 1);
    append(&writer, CONTRACT, sizeof(CONTRACT) - 1);
    if (writer.overflow) {
        /* 人设太长把契约挤掉了：宁可丢掉人设，也不能丢掉输出格式。
         * 从头只放兜底人设 + 能力 + 契约，这条路径一定能装下。 */
        ESP_LOGW(TAG, "PROMPT_PERSONA_TOO_LONG bytes=%u", (unsigned)persona_length);
        cloud_json_writer_init(&writer, out, capacity);
        append(&writer, DEFAULT_PERSONA, sizeof(DEFAULT_PERSONA) - 1);
        append(&writer, CAPABILITY, sizeof(CAPABILITY) - 1);
        append(&writer, CONTRACT, sizeof(CONTRACT) - 1);
    }
    if (writer.overflow) {
        ESP_LOGE(TAG, "PROMPT_OVERFLOW capacity=%u", (unsigned)capacity);
        return ESP_ERR_INVALID_SIZE;
    }
    if (length != NULL) *length = writer.length;
    ESP_LOGI(TAG, "PROMPT_OK bytes=%u persona=%u", (unsigned)writer.length,
             (unsigned)persona_length);
    return ESP_OK;
}

void cloud_prompt_report(void)
{
    char *buffer = NULL;
    buffer = (char *)heap_caps_malloc(CLOUD_PROMPT_MAX, MALLOC_CAP_8BIT);
    if (buffer == NULL) {
        printf("CLOUD_PROMPT ok=0 error=no_mem\n");
        return;
    }
    size_t length = 0;
    const esp_err_t err = cloud_prompt_build(buffer, CLOUD_PROMPT_MAX, &length);
    if (err == ESP_OK) {
        printf("CLOUD_PROMPT ok=1 bytes=%u persona_bytes=%u\n%s\n---\n", (unsigned)length,
               (unsigned)device_config_persona_bytes(), buffer);
    } else {
        printf("CLOUD_PROMPT ok=0 error=%s\n", esp_err_to_name(err));
    }
    heap_caps_free(buffer);
}
