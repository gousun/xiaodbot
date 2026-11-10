#include "cloud_session.h"

#include <math.h>
#include <stdio.h>
#include <string.h>

#include "audio_test.h"
#include "cloud_action.h"
#include "cloud_asr.h"
#include "cloud_llm.h"
#include "cloud_tts.h"
#include "cloud_vision.h"
#include "device_config.h"
#include "device_control.h"
#include "display_test.h"
#include "eye_face.h"
#include "esp_heap_caps.h"
#include "esp_log.h"
#include "esp_timer.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "network_service.h"
#include "run_mode.h"
#include "wake_service.h"

static const char *TAG = "cloud_session";

#define SESSION_TASK_STACK 8192
#define SESSION_TASK_PRIORITY 5
#define SESSION_IDLE_POLL_MS 80
#define SESSION_COOLDOWN_MS 500
#define SESSION_TEXT_MAX 512

/* 采集缓冲 = ASR 上限 8s。唤醒词刚结束的那段音频已经在 wake_service 的环形
 * 缓冲里，先搬过来再继续录，否则“小迪小迪，今天天气怎么样”会丢掉前半句。 */
#define SESSION_PCM_CAPACITY (CLOUD_ASR_MAX_MS * 32)

/* 端点检测参数。用的是整流平均幅度而不是 Silero 概率——设备上跑不起第二个
 * 神经网络，而桌面近距离说话的信噪比足够让幅度阈值可靠工作。
 *
 * 阈值原本是写死的 400（按"约 -38dBFS"推算）。上板实测安静环境
 * mean_abs≈29、peak≈200，400 等于要求人声达到噪声的 14 倍：一句完整的话
 * 里只有零星的 288ms 能过线，差 32ms 没够 VAD_MIN_SPEECH_MS，整轮被当成
 * "没人说话"静默退出（串口表现为 turns=0 failures=0、capture 跑满 7.6 秒）。
 * 改成跟着噪声底走：阈值 = 噪声底 × 3，钳在 [90, 400]。
 * 下限 90 保证安静房间也能听见，上限 400 防止空调/风扇把阈值顶到听不见人声。 */
#define VAD_SPEECH_FLOOR 90
#define VAD_SPEECH_CEILING 400
#define VAD_NOISE_RATIO 3
#define VAD_MIN_SPEECH_MS 320  /* 短于这个不算一句完整的话 */
#define VAD_SILENCE_MS 800     /* 与 PC 端 vad_silence_ms 默认值一致 */
#define VAD_MAX_SPEECH_MS 6000
#define VAD_NO_SPEECH_MS 4000  /* 唤醒后这么久没开口就放弃 */

static TaskHandle_t s_task;
static volatile bool s_enabled;
static volatile bool s_busy;
static cloud_session_status_t s_status;
static uint64_t s_seen_wake;
/* `cloud turn` 的请求标志。串口任务只置位，真正的一轮在会话任务里跑，
 * 免得把整轮（录音 + TLS + 播放）压到命令解析的栈上。 */
static volatile bool s_turn_requested;

static uint8_t *s_pcm;
static uint8_t *s_held;
static size_t s_pcm_len;
static uint32_t s_speech_ms;
static uint32_t s_silence_ms;
static bool s_vad_done;
/* 噪声底与阈值跨回合保留：上一轮估出来的环境电平对下一轮仍然成立，
 * 这样唤醒后头几十毫秒就有个合理的阈值，不用每轮从零学起。 */
static uint32_t s_noise_abs = VAD_SPEECH_FLOOR / VAD_NOISE_RATIO;
static uint32_t s_threshold = VAD_SPEECH_FLOOR;
static uint32_t s_turn_peak;

static uint32_t speech_threshold(void)
{
    uint32_t threshold = s_noise_abs * VAD_NOISE_RATIO;
    if (threshold < VAD_SPEECH_FLOOR) threshold = VAD_SPEECH_FLOOR;
    if (threshold > VAD_SPEECH_CEILING) threshold = VAD_SPEECH_CEILING;
    return threshold;
}

static void set_state(const char *state)
{
    snprintf(s_status.state, sizeof(s_status.state), "%s", state);
    /* 独立模式没有 PC 下发表情，状态得自己映射到眼神：
     * 听的时候睁大眼、想的时候看得出在想。说话时的表情交给动作去选，
     * 这里不抢——否则“挥手”配的笑脸会被覆盖成一张呆脸。 */
    if (strcmp(state, "listening") == 0) {
        (void)display_test_select_expression(EYE_ATTENTIVE, 4000);
    } else if (strcmp(state, "thinking") == 0) {
        (void)display_test_select_expression(EYE_THINKING, 20000);
    }
}

static void set_error(const char *error)
{
    snprintf(s_status.last_error, sizeof(s_status.last_error), "%s", error);
}

static void clear_error(void)
{
    s_status.last_error[0] = '\0';
}

/* ---------------- 采集与端点检测 ---------------- */

static uint32_t block_level(const uint8_t *pcm, size_t bytes)
{
    const int16_t *samples = (const int16_t *)pcm;
    const size_t count = bytes / sizeof(int16_t);
    if (count == 0) return 0;
    uint64_t sum = 0;
    for (size_t index = 0; index < count; ++index) {
        const int32_t value = samples[index];
        sum += (uint64_t)(value < 0 ? -value : value);
    }
    return (uint32_t)(sum / count);
}

static esp_err_t capture_sink(const uint8_t *pcm, size_t bytes, void *context)
{
    (void)context;
    if (pcm == NULL || bytes == 0) return ESP_OK;
    const uint32_t block_ms = (uint32_t)(bytes / 32); /* 16k mono s16le = 32B/ms */
    const uint32_t level = block_level(pcm, bytes);
    if (level > s_turn_peak) s_turn_peak = level;

    if (s_pcm_len + bytes <= SESSION_PCM_CAPACITY) {
        memcpy(s_pcm + s_pcm_len, pcm, bytes);
        s_pcm_len += bytes;
    } else {
        s_vad_done = true; /* 缓冲满了就是这一轮的物理上限，正常收尾 */
        return ESP_OK;
    }

    if (level >= s_threshold) {
        s_speech_ms += block_ms;
        s_silence_ms = 0;
        if (s_speech_ms >= VAD_MAX_SPEECH_MS) s_vad_done = true;
        return ESP_OK;
    }

    /* 噪声底只在"不像说话"的块上跟进，步长 1/32。
     * 说话时也更新的话，阈值会追着人声往上爬，最后把人声本身判成噪声。 */
    s_noise_abs = s_noise_abs - s_noise_abs / 32 + level / 32;
    s_threshold = speech_threshold();

    /* 没听到过人声之前的静音不计入句尾：唤醒后通常会有一小段翻页/呼吸声。 */
    if (s_speech_ms == 0) {
        if (s_pcm_len / 32 >= VAD_NO_SPEECH_MS) s_vad_done = true;
        return ESP_OK;
    }
    s_silence_ms += block_ms;
    /* 句尾只要求停顿够长，不再额外要求"已经说够 320ms"。
     * 原来那个条件是死结：听到一点但不够一句时，既不算句尾（停顿够了也不收），
     * 也不算没人说话（speech_ms 不为 0），只能傻录满 8 秒——
     * 实测 last capture=7675ms 就是这么来的。够不够一句交给 run_turn 判。 */
    if (s_silence_ms >= VAD_SILENCE_MS) s_vad_done = true;
    return ESP_OK;
}

static bool capture_should_stop(void *context)
{
    (void)context;
    return s_vad_done;
}

static esp_err_t capture_utterance(uint32_t *pcm_bytes, uint32_t *speech_ms)
{
    if (pcm_bytes == NULL || speech_ms == NULL) return ESP_ERR_INVALID_ARG;
    *pcm_bytes = 0;
    *speech_ms = 0;
    s_pcm_len = 0;
    s_speech_ms = 0;
    s_silence_ms = 0;
    s_vad_done = false;
    s_turn_peak = 0;
    /* 用上一轮收敛出来的噪声底起步，避免每轮前几百毫秒用错阈值。 */
    s_threshold = speech_threshold();

    size_t held_bytes = 0;
    uint32_t elapsed_ms = 0;
    if (!wake_service_prepare_capture(s_held, WAKE_SERVICE_HELD_AUDIO_MAX_BYTES, &held_bytes,
                                      &elapsed_ms)) {
        ESP_LOGW(TAG, "CAPTURE_OWNER_BUSY");
        return ESP_ERR_INVALID_STATE;
    }
    if (held_bytes > SESSION_PCM_CAPACITY) held_bytes = SESSION_PCM_CAPACITY;
    if (held_bytes > 0) {
        memcpy(s_pcm, s_held, held_bytes);
        s_pcm_len = held_bytes;
        /* 唤醒词那一段也要过一遍能量判断，否则"小迪小迪"本身就被当成用户的话。
         * 但它最多只能凑到 VAD_MIN_SPEECH_MS - 1：只喊了一声唤醒词就停下的人，
         * 不该因为唤醒词够响就被当成"说了一句完整的话"送去 ASR——
         * 那样只会转出一句"小迪小迪"，然后让模型对着自己的名字硬答。 */
        const uint32_t held_level = block_level(s_held, held_bytes);
        if (held_level >= s_threshold) {
            const uint32_t held_ms = (uint32_t)(held_bytes / 32);
            s_speech_ms = held_ms < VAD_MIN_SPEECH_MS ? held_ms : VAD_MIN_SPEECH_MS - 1;
        }
    }

    const uint32_t remaining_ms = elapsed_ms < CLOUD_ASR_MAX_MS
                                      ? CLOUD_ASR_MAX_MS - elapsed_ms
                                      : 0;
    esp_err_t err = ESP_OK;
    if (remaining_ms > 0 && !s_vad_done) {
        network_service_capture_display_set(true);
        err = audio_test_capture_mono_stream_auto(remaining_ms, capture_sink, NULL,
                                                  capture_should_stop, NULL, NULL, NULL);
        network_service_capture_display_set(false);
    }
    wake_service_capture_complete();
    if (err != ESP_OK) {
        ESP_LOGE(TAG, "CAPTURE_FAILED rc=%s", esp_err_to_name(err));
        return err;
    }
    *pcm_bytes = (uint32_t)s_pcm_len;
    *speech_ms = s_speech_ms;
    return ESP_OK;
}

/* ---------------- 一轮对话 ---------------- */

static esp_err_t speak_reply(const char *text, size_t length)
{
    const bool locked = device_control_set_voice_playback_active(true);
    cloud_tts_result_t tts;
    const int64_t started = esp_timer_get_time();
    const esp_err_t err = cloud_tts_speak(text, length, &tts);
    s_status.last_tts_ms = (uint32_t)((esp_timer_get_time() - started) / 1000);
    if (locked) device_control_set_voice_playback_active(false);
    return err;
}

static esp_err_t answer_turn(const char *user_text)
{
    set_state("thinking");
    /* 每轮先拍一张再问。用户问“我手上这个是什么”“你看我穿这件行吗”这类问题，
     * 光靠文字根本答不上来；而且拍照只要几十毫秒，比一次云端往返便宜得多。
     * 抓不到就退化成纯文本——没有照片也不能不说话。 */
    cloud_vision_frame_t frame;
    const esp_err_t vision_err = cloud_vision_capture(&frame, CLOUD_VISION_TIMEOUT_MS);
    if (vision_err != ESP_OK) {
        ESP_LOGW(TAG, "TURN_NO_IMAGE rc=%s", esp_err_to_name(vision_err));
        s_status.last_image_bytes = 0;
    } else {
        s_status.last_image_bytes = (uint32_t)frame.length;
    }

    cloud_llm_result_t llm;
    const esp_err_t err = cloud_llm_ask_with_image(user_text, strlen(user_text), frame.jpeg,
                                                   frame.length, &llm);
    cloud_vision_release(&frame);
    s_status.last_llm_ms = llm.request_ms;
    if (err != ESP_OK) {
        set_error(err == ESP_ERR_NOT_FOUND ? "llm_empty" : "llm_failed");
        return err;
    }

    if (llm.has_action) {
        snprintf(s_status.last_action, sizeof(s_status.last_action), "%s", llm.action);
        /* 动作先起，朗读随后：机器人在说话的同一时间已经在动，看起来才像“边说边比划”。
         * 动作失败不影响说话——说不出口比不挥手难受得多。 */
        const esp_err_t action_err = cloud_action_execute(llm.action);
        if (action_err != ESP_OK && action_err != ESP_ERR_INVALID_STATE) {
            ESP_LOGW(TAG, "ACTION_SKIP name=%s rc=%s", llm.action, esp_err_to_name(action_err));
        }
    } else {
        s_status.last_action[0] = '\0';
    }

    set_state("speaking");
    s_status.last_reply_bytes = llm.reply_bytes;
    const esp_err_t speak_err = speak_reply(llm.reply, strlen(llm.reply));
    if (speak_err != ESP_OK) {
        set_error("tts_failed");
        return speak_err;
    }
    return ESP_OK;
}

static void run_turn(void)
{
    const int64_t turn_started = esp_timer_get_time();
    s_busy = true;
    clear_error();
    s_status.last_action[0] = '\0';
    s_status.last_speech_ms = 0;
    s_status.last_asr_ms = 0;
    s_status.last_llm_ms = 0;
    s_status.last_tts_ms = 0;

    /* 采集期间禁掉 PC 的手动控制：麦克风在录、电机在动，两边同时操作只会得到
     * 一段全是电机噪声的录音。 */
    const bool capture_locked = device_control_set_voice_capture_active(true);
    if (!capture_locked) {
        ESP_LOGW(TAG, "TURN_SKIP capture_busy");
        set_error("capture_busy");
        s_busy = false;
        return;
    }

    set_state("listening");
    uint32_t pcm_bytes = 0;
    uint32_t speech_ms = 0;
    const int64_t capture_started = esp_timer_get_time();
    esp_err_t err = capture_utterance(&pcm_bytes, &speech_ms);
    s_status.last_capture_ms = (uint32_t)((esp_timer_get_time() - capture_started) / 1000);
    s_status.last_speech_ms = speech_ms;
    s_status.last_peak_abs = s_turn_peak;
    s_status.last_threshold = s_threshold;
    device_control_set_voice_capture_active(false);

    if (err != ESP_OK) {
        set_error("capture_failed");
        s_status.failures++;
        /* 采集失败原本完全静默，现场看就是"唤醒了但没反应"。
         * 给一个表情至少能区分"它没听见"和"它死机了"。 */
        (void)display_test_select_expression(EYE_SAD, 1500);
        s_busy = false;
        return;
    }
    if (speech_ms < VAD_MIN_SPEECH_MS || pcm_bytes < 6400) {
        /* 只听到唤醒词、后面没说话：安静退回待机。这里刻意不播 TTS，
         * 一次“我在呢”要花一次云端往返，误触发的代价太高。
         * 但静默到连表情都不给，用户看到的就是"唤醒了然后卡住"，
         * 所以换个表情说明"这次没听清"。 */
        ESP_LOGW(TAG, "TURN_NO_SPEECH pcm_bytes=%u speech_ms=%u peak=%u noise=%u threshold=%u",
                 (unsigned)pcm_bytes, (unsigned)speech_ms, (unsigned)s_turn_peak,
                 (unsigned)s_noise_abs, (unsigned)s_threshold);
        (void)display_test_select_expression(EYE_CURIOUS, 1500);
        set_state("idle");
        s_busy = false;
        return;
    }

    set_state("thinking");
    char text[SESSION_TEXT_MAX];
    cloud_asr_result_t asr;
    const int64_t asr_started = esp_timer_get_time();
    err = cloud_asr_transcribe_pcm(s_pcm, pcm_bytes, text, sizeof(text), &asr);
    s_status.last_asr_ms = (uint32_t)((esp_timer_get_time() - asr_started) / 1000);
    if (err != ESP_OK) {
        set_error(err == ESP_ERR_NOT_FOUND ? "asr_empty" : "asr_failed");
        s_status.failures++;
        (void)display_test_select_expression(EYE_SAD, 1500);
        ESP_LOGW(TAG, "TURN_ASR_FAILED rc=%s pcm_bytes=%u peak=%u threshold=%u",
                 esp_err_to_name(err), (unsigned)pcm_bytes, (unsigned)s_turn_peak,
                 (unsigned)s_threshold);
        set_state("idle");
        s_busy = false;
        return;
    }
    ESP_LOGI(TAG, "TURN_TEXT text=%s pcm_bytes=%u speech=%ums peak=%u noise=%u threshold=%u",
             text, (unsigned)pcm_bytes, (unsigned)speech_ms, (unsigned)s_turn_peak,
             (unsigned)s_noise_abs, (unsigned)s_threshold);

    err = answer_turn(text);
    if (err != ESP_OK) {
        s_status.failures++;
    } else {
        s_status.turns++;
    }
    s_status.last_total_ms = (uint32_t)((esp_timer_get_time() - turn_started) / 1000);
    set_state("idle");
    s_busy = false;
    ESP_LOGI(TAG, "TURN_DONE ok=%d total_ms=%u capture=%u asr=%u llm=%u tts=%u",
             err == ESP_OK ? 1 : 0, (unsigned)s_status.last_total_ms,
             (unsigned)s_status.last_capture_ms, (unsigned)s_status.last_asr_ms,
             (unsigned)s_status.last_llm_ms, (unsigned)s_status.last_tts_ms);
}

static void session_task(void *argument)
{
    (void)argument;
    vTaskDelay(pdMS_TO_TICKS(500));
    s_seen_wake = wake_service_detection_count();
    uint32_t last_skip_log = 0;
    for (;;) {
        if (!s_enabled) {
            vTaskDelay(pdMS_TO_TICKS(200));
            continue;
        }
        if (s_busy) {
            vTaskDelay(pdMS_TO_TICKS(SESSION_IDLE_POLL_MS));
            continue;
        }
        if (!device_config_cloud_ready()) {
            /* 凭据没配齐时保持待机，但别每 80ms 刷一条日志。 */
            const uint32_t now = (uint32_t)(esp_timer_get_time() / 1000000);
            if (now - last_skip_log >= 30) {
                last_skip_log = now;
                ESP_LOGW(TAG, "CLOUD_NOT_READY");
            }
            vTaskDelay(pdMS_TO_TICKS(1000));
            continue;
        }
        const uint64_t count = wake_service_detection_count();
        const bool forced = s_turn_requested;
        if (count != s_seen_wake || forced) {
            if (forced) {
                /* 手动请求不算一次唤醒，但要让唤醒租约在窗口内有效，
                 * 否则 prepare_capture 之后的部分会认为"没有被叫到"。 */
                s_turn_requested = false;
                (void)wake_service_note_button_wake();
                ESP_LOGI(TAG, "TURN_FORCED");
            }
            s_seen_wake = count;
            run_turn();
            /* 一轮结束后把唤醒计数对齐到当下：朗读期间麦克风还开着，
             * 机器人很可能被自己的声音二次唤醒。那些计数没有意义，
             * 不对齐的话下一轮会对着空房间再录一次。 */
            s_seen_wake = wake_service_detection_count();
            vTaskDelay(pdMS_TO_TICKS(SESSION_COOLDOWN_MS));
            continue;
        }
        vTaskDelay(pdMS_TO_TICKS(SESSION_IDLE_POLL_MS));
    }
}

esp_err_t cloud_session_start(void)
{
    if (s_task != NULL) return ESP_OK;
    s_pcm = heap_caps_malloc(SESSION_PCM_CAPACITY, MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);
    s_held = heap_caps_malloc(WAKE_SERVICE_HELD_AUDIO_MAX_BYTES,
                              MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);
    if (s_pcm == NULL || s_held == NULL) {
        ESP_LOGE(TAG, "NO_BUFFER pcm=%p held=%p", s_pcm, s_held);
        if (s_pcm != NULL) heap_caps_free(s_pcm);
        if (s_held != NULL) heap_caps_free(s_held);
        s_pcm = NULL;
        s_held = NULL;
        return ESP_ERR_NO_MEM;
    }
    set_state("idle");
    if (xTaskCreate(session_task, "cloud_session", SESSION_TASK_STACK, NULL,
                    SESSION_TASK_PRIORITY, &s_task) != pdPASS) {
        ESP_LOGE(TAG, "TASK_FAILED");
        heap_caps_free(s_pcm);
        heap_caps_free(s_held);
        s_pcm = NULL;
        s_held = NULL;
        s_task = NULL;
        return ESP_ERR_NO_MEM;
    }
    s_status.running = true;
    ESP_LOGI(TAG, "STARTED pcm_capacity=%u", (unsigned)SESSION_PCM_CAPACITY);
    return ESP_OK;
}

void cloud_session_set_enabled(bool enabled)
{
    if (s_enabled == enabled) return;
    s_enabled = enabled;
    if (!enabled) {
        /* 退出独立模式时把上下文清掉：切回 PC 依赖模式后再切回来，
         * 不应该还记着上一次的对话。 */
        cloud_llm_reset_history();
        s_status.busy = false;
        set_state("idle");
    }
    s_status.enabled = enabled;
    ESP_LOGI(TAG, "ENABLED %d", enabled ? 1 : 0);
}

bool cloud_session_enabled(void)
{
    return s_enabled;
}

void cloud_session_get_status(cloud_session_status_t *out)
{
    if (out == NULL) return;
    *out = s_status;
    out->enabled = s_enabled;
    out->running = s_task != NULL;
    out->busy = s_busy;
    if (out->state[0] == '\0') snprintf(out->state, sizeof(out->state), "idle");
}

esp_err_t cloud_session_say(const char *text)
{
    if (text == NULL || text[0] == '\0') return ESP_ERR_INVALID_ARG;
    if (s_busy) return ESP_ERR_INVALID_STATE;
    s_busy = true;
    clear_error();
    const esp_err_t err = answer_turn(text);
    set_state("idle");
    s_busy = false;
    return err;
}

void cloud_session_request_turn(void)
{
    if (!s_enabled) {
        printf("TURN_REJECTED reason=session_disabled (先切 standalone)\n");
        return;
    }
    if (s_busy) {
        printf("TURN_REJECTED reason=busy\n");
        return;
    }
    s_turn_requested = true;
    printf("TURN_QUEUED\n");
}

void cloud_session_report(void)
{
    cloud_session_status_t status;
    cloud_session_get_status(&status);
    printf("CLOUD_SESSION enabled=%d running=%d busy=%d state=%s turns=%u failures=%u\n",
           status.enabled ? 1 : 0, status.running ? 1 : 0, status.busy ? 1 : 0, status.state,
           (unsigned)status.turns, (unsigned)status.failures);
    printf("CLOUD_SESSION last capture=%ums speech=%ums asr=%ums llm=%ums tts=%ums total=%ums\n",
           (unsigned)status.last_capture_ms, (unsigned)status.last_speech_ms,
           (unsigned)status.last_asr_ms, (unsigned)status.last_llm_ms,
           (unsigned)status.last_tts_ms, (unsigned)status.last_total_ms);
    /* 这三个数放在一起看就知道阈值选得对不对：peak 远高于 threshold 说明
     * 采集没问题；peak 贴着 threshold 说明人声就在阈值边上，该往下调下限；
     * 两个都远高于环境噪声却仍然 speech=0，那才是麦克风或增益的问题。 */
    printf("CLOUD_SESSION vad peak=%u threshold=%u noise=%u\n",
           (unsigned)status.last_peak_abs, (unsigned)status.last_threshold,
           (unsigned)s_noise_abs);
    printf("CLOUD_SESSION last action=%s reply_bytes=%u image_bytes=%u error=%s\n",
           status.last_action[0] != '\0' ? status.last_action : "-",
           (unsigned)status.last_reply_bytes, (unsigned)status.last_image_bytes,
           status.last_error[0] != '\0' ? status.last_error : "-");
}
