#pragma once

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

#include "esp_err.h"

/* 独立模式的会话循环。
 *
 * 和 PC 依赖模式的分工完全不同：
 *   PC 模式：设备只负责录音/放音/执行动作，谁来听、谁来回话由 PC 决定；
 *   独立模式：唤醒词是唯一的入口，设备自己走完 录音→转写→对话→动作+朗读，
 *             一圈下来只依赖一次 Wi-Fi 连接。
 *
 * 状态机：idle → listening → thinking → speaking → idle。
 * 任何一步失败都退回 idle 并留一条 last_error，绝不半路卡死——
 * 卡死意味着下一次唤醒也没反应，现场演示最难解释的就是这个。
 */

#define CLOUD_SESSION_ERROR_MAX 40

typedef struct {
    bool enabled;      /* 由 run_mode 决定：只有独立模式才跑 */
    bool running;      /* 任务已创建 */
    bool busy;         /* 正在一轮对话里 */
    char state[16];    /* idle/listening/thinking/speaking */
    uint32_t turns;    /* 完成轮数 */
    uint32_t failures;
    uint32_t last_capture_ms;
    uint32_t last_speech_ms; /* 判为有人说话的有效语音时长 */
    /* 本轮采集到的整流平均幅度峰值与当时的判定阈值。
     * 固定阈值踩过一次坑（环境噪声 mean_abs≈29，阈值 400 等于要求人声
     * 达到噪声的 14 倍，实测只有 288ms 过线，整轮被判没人说话），
     * 把这两个数报出来才能在下一次现场只凭 `cloud session` 判断阈值是否合适。 */
    uint32_t last_peak_abs;
    uint32_t last_threshold;
    uint32_t last_asr_ms;
    uint32_t last_llm_ms;
    uint32_t last_tts_ms;
    uint32_t last_total_ms;
    uint32_t last_reply_bytes;
    uint32_t last_image_bytes; /* 本轮随问题上传的 JPEG 字节数，0 表示退化成纯文本 */
    char last_action[24];
    char last_error[CLOUD_SESSION_ERROR_MAX];
} cloud_session_status_t;

esp_err_t cloud_session_start(void);
/* 跟随运行模式开关。关掉时不会打断正在进行的回合，只是不再接新唤醒。 */
void cloud_session_set_enabled(bool enabled);
bool cloud_session_enabled(void);
void cloud_session_get_status(cloud_session_status_t *out);

/* 串口用：`cloud say <文本>` 跳过录音直接跑一轮，方便不接麦克风时调云端链路。
 * 阻塞到这一轮结束（或在任务里异步执行后立即返回）。 */
esp_err_t cloud_session_say(const char *text);

/* 串口用：`cloud turn` 请求一整轮「录音 → ASR → LLM → 动作 → TTS」。
 *
 * 和 `cloud say` 的区别是它真的走录音和端点检测，只是不需要唤醒词。
 * 这样"唤醒之后"的整段编排可以单独验，出问题时能确定问题在唤醒词识别
 * 还是在编排，不用每次叫人对着板子喊。 */
void cloud_session_request_turn(void);

void cloud_session_report(void);
