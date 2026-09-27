#include "board_config.h"
#include "app_session.h"
#include "app_ui.h"
#include "app_audio.h"
#include "ws_client.h"

#include <string.h>
#include <stdio.h>
#include <stdlib.h>

#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "freertos/queue.h"
#include "freertos/semphr.h"
#include "esp_log.h"
#include "esp_timer.h"
#include "cJSON.h"

static void stop_listening(const char *reason);

static const char *TAG = "session";

#define PLAY_CHUNK_SAMPLES 2048
#define PLAY_QUEUE_LEN     16

typedef struct {
    int16_t samples[PLAY_CHUNK_SAMPLES];
    size_t n;
} play_chunk_t;

static volatile app_state_t s_state = APP_STATE_BOOT;
static SemaphoreHandle_t s_state_lock;
static QueueHandle_t s_play_q;
static volatile bool s_wifi_up;
static char s_ip[16] = "0.0.0.0";
static char s_user_text[17];
static char s_reply_text[17];

static const char *state_name(app_state_t st)
{
    switch (st) {
    case APP_STATE_BOOT:     return "BOOT";
    case APP_STATE_WIFI:     return "WIFI...";
    case APP_STATE_WS:       return "WS...";
    case APP_STATE_IDLE:     return "IDLE";
    case APP_STATE_LISTENING: return "LISTEN";
    case APP_STATE_THINKING: return "THINK";
    case APP_STATE_SPEAKING: return "SPEAK";
    default:                 return "?";
    }
}

static void ui_net_line(void)
{
    char buf[32];
    snprintf(buf, sizeof(buf), "%s %s", s_wifi_up ? (ws_client_connected() ? "WS" : "NC") : "WF", s_ip);
    app_ui_set_net(buf);
}

static void set_state(app_state_t st)
{
    xSemaphoreTake(s_state_lock, portMAX_DELAY);
    s_state = st;
    xSemaphoreGive(s_state_lock);
    ESP_LOGI(TAG, "state -> %s", state_name(st));
    app_ui_set_status(state_name(st));
    ui_net_line();
}

static void play_q_clear(void)
{
    play_chunk_t *chunk;
    while (xQueueReceive(s_play_q, &chunk, 0) == pdTRUE) {
        free(chunk);
    }
}

/* 音频任务：LISTENING 采音上行；SPEAKING 播放下行 */
static void audio_task(void *arg)
{
    int16_t mic[AUDIO_FRAME_SAMPLES];
    int64_t listen_t0 = 0;

    while (1) {
        app_state_t st = s_state;

        if (st == APP_STATE_LISTENING) {
            int64_t now = esp_timer_get_time() / 1000;
            if (listen_t0 == 0 || now < listen_t0) {
                listen_t0 = now;
            }
            if (now - listen_t0 >= LISTEN_TIMEOUT_MS) {
                listen_t0 = 0;
                stop_listening("timeout");
                continue;
            }
            size_t got = 0;
            if (app_audio_record_read(mic, AUDIO_FRAME_SAMPLES, &got, 200) == ESP_OK && got > 0) {
                if (s_state == APP_STATE_LISTENING) {
                    ws_client_send_binary(mic, got * sizeof(int16_t));
                }
            }
            continue;
        }

        listen_t0 = 0;

        if (st == APP_STATE_SPEAKING) {
            play_chunk_t *chunk = NULL;
            if (xQueueReceive(s_play_q, &chunk, pdMS_TO_TICKS(500)) == pdTRUE) {
                if (s_state == APP_STATE_SPEAKING && chunk) {
                    app_audio_play(chunk->samples, chunk->n);
                }
                free(chunk);
            } else if (s_state == APP_STATE_SPEAKING && uxQueueMessagesWaiting(s_play_q) == 0) {
                /* PC 可能尚未发完；等 tts.end 再切状态，空等不切 */
            }
            continue;
        }

        vTaskDelay(pdMS_TO_TICKS(20));
    }
}

static void send_json(cJSON *obj)
{
    char *s = cJSON_PrintUnformatted(obj);
    cJSON_Delete(obj);
    if (s) {
        ws_client_send_text(s);
        free(s);
    }
}

static void enter_listening(void)
{
    play_q_clear();
    app_audio_play_clear();
    set_state(APP_STATE_LISTENING);
    cJSON *o = cJSON_CreateObject();
    cJSON_AddStringToObject(o, "type", "listen.start");
    send_json(o);
}

static void stop_listening(const char *reason)
{
    set_state(APP_STATE_THINKING);
    cJSON *o = cJSON_CreateObject();
    cJSON_AddStringToObject(o, "type", "listen.stop");
    cJSON_AddStringToObject(o, "reason", reason);
    send_json(o);
}

void app_session_button_short(void)
{
    switch (s_state) {
    case APP_STATE_IDLE:
        enter_listening();
        break;
    case APP_STATE_LISTENING:
        stop_listening("button");
        break;
    case APP_STATE_SPEAKING:
        play_q_clear();
        app_audio_play_clear();
        enter_listening();
        break;
    case APP_STATE_THINKING:
        /* 回复生成中短按：忽略 */
        break;
    default:
        break;
    }
}

void app_session_button_long(void)
{
    play_q_clear();
    app_audio_play_clear();
    if (s_state == APP_STATE_LISTENING || s_state == APP_STATE_THINKING || s_state == APP_STATE_SPEAKING) {
        set_state(APP_STATE_IDLE);
    }
}

static void handle_text_msg(const char *json)
{
    cJSON *root = cJSON_Parse(json);
    if (!root) {
        ESP_LOGW(TAG, "bad json: %.64s", json);
        return;
    }

    const cJSON *type = cJSON_GetObjectItem(root, "type");
    const char *t = cJSON_IsString(type) ? type->valuestring : "";

    if (strcmp(t, "ready") == 0) {
        set_state(APP_STATE_IDLE);
    } else if (strcmp(t, "stt") == 0) {
        /* 只接受本轮 THINKING/SPEAKING 的回包；LISTENING 中忽略上一轮残留 */
        if (s_state != APP_STATE_THINKING && s_state != APP_STATE_SPEAKING) {
            cJSON_Delete(root);
            return;
        }
        const cJSON *text = cJSON_GetObjectItem(root, "text");
        if (cJSON_IsString(text)) {
            strlcpy(s_user_text, text->valuestring, sizeof(s_user_text));
            app_ui_set_user_text(s_user_text);
        }
    } else if (strcmp(t, "llm.delta") == 0 || strcmp(t, "llm.done") == 0) {
        if (s_state != APP_STATE_THINKING && s_state != APP_STATE_SPEAKING) {
            cJSON_Delete(root);
            return;
        }
        const cJSON *text = cJSON_GetObjectItem(root, "text");
        if (cJSON_IsString(text)) {
            strlcpy(s_reply_text, text->valuestring, sizeof(s_reply_text));
            app_ui_set_reply_text(s_reply_text);
        }
    } else if (strcmp(t, "tts.start") == 0) {
        /* 仅本轮 THINKING 可进入 SPEAKING；打断/取消后的残留一律忽略 */
        if (s_state != APP_STATE_THINKING) {
            cJSON_Delete(root);
            return;
        }
        play_q_clear();
        set_state(APP_STATE_SPEAKING);
    } else if (strcmp(t, "tts.end") == 0) {
        if (s_state != APP_STATE_SPEAKING) {
            cJSON_Delete(root);
            return;
        }
        set_state(APP_STATE_IDLE);
    } else if (strcmp(t, "error") == 0) {
        if (s_state != APP_STATE_THINKING && s_state != APP_STATE_SPEAKING) {
            cJSON_Delete(root);
            return;
        }
        const cJSON *msg = cJSON_GetObjectItem(root, "message");
        char err[17];
        snprintf(err, sizeof(err), "E:%.12s", cJSON_IsString(msg) ? msg->valuestring : "err");
        app_ui_set_reply_text(err);
        play_q_clear();
        app_audio_play_clear();
        set_state(APP_STATE_IDLE);
    }

    cJSON_Delete(root);
}

void app_session_on_ws_msg(void *arg, const uint8_t *data, size_t len, bool is_text)
{
    (void)arg;
    if (is_text) {
        char *tmp = malloc(len + 1);
        if (!tmp) return;
        memcpy(tmp, data, len);
        tmp[len] = '\0';
        handle_text_msg(tmp);
        free(tmp);
        return;
    }

    /* 二进制：TTS PCM */
    if (s_state != APP_STATE_SPEAKING && s_state != APP_STATE_THINKING) {
        return;
    }
    if (len == 0 || len > PLAY_CHUNK_SAMPLES * sizeof(int16_t)) {
        return;
    }
    play_chunk_t *chunk = malloc(sizeof(play_chunk_t));
    if (!chunk) return;
    chunk->n = len / sizeof(int16_t);
    memcpy(chunk->samples, data, chunk->n * sizeof(int16_t));
    if (s_state == APP_STATE_THINKING) {
        set_state(APP_STATE_SPEAKING); /* 首个 TTS 块即开播 */
    }
    if (xQueueSend(s_play_q, &chunk, pdMS_TO_TICKS(100)) != pdTRUE) {
        free(chunk);
    }
}

void app_session_on_ws_open(void *arg)
{
    (void)arg;
    set_state(APP_STATE_WS);
    cJSON *o = cJSON_CreateObject();
    cJSON_AddStringToObject(o, "type", "hello");
    cJSON_AddNumberToObject(o, "proto", 1);
    cJSON_AddStringToObject(o, "device_id", DEVICE_ID);
    cJSON_AddNumberToObject(o, "sample_rate", AUDIO_SAMPLE_RATE);
    cJSON_AddNumberToObject(o, "channels", AUDIO_CHANNELS);
    cJSON_AddStringToObject(o, "format", "pcm_s16le");
    send_json(o);
    ui_net_line();
}

void app_session_on_ws_closed(void *arg)
{
    (void)arg;
    play_q_clear();
    if (s_state == APP_STATE_LISTENING || s_state == APP_STATE_THINKING || s_state == APP_STATE_SPEAKING) {
        set_state(APP_STATE_WS);
    }
    ui_net_line();
}

void app_session_set_wifi_up(bool up)
{
    s_wifi_up = up;
    if (!up) {
        set_state(APP_STATE_WIFI);
    }
    ui_net_line();
}

void app_session_set_ip(const char *ip)
{
    strlcpy(s_ip, ip, sizeof(s_ip));
    ui_net_line();
}

esp_err_t app_session_init(void)
{
    s_state_lock = xSemaphoreCreateMutex();
    s_play_q = xQueueCreate(PLAY_QUEUE_LEN, sizeof(play_chunk_t *));
    if (!s_state_lock || !s_play_q) {
        return ESP_ERR_NO_MEM;
    }
    BaseType_t ok = xTaskCreate(audio_task, "audio", 6144, NULL, 7, NULL);
    return ok == pdPASS ? ESP_OK : ESP_ERR_NO_MEM;
}

app_state_t app_session_state(void)
{
    return s_state;
}
