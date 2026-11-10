#include "cloud_llm.h"

#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include "cJSON.h"
#include "cloud_action.h"
#include "cloud_base64.h"
#include "cloud_http.h"
#include "cloud_json.h"
#include "cloud_prompt.h"
#include "cloud_time.h"
#include "cloud_vision.h"
#include "device_config.h"
#include "esp_heap_caps.h"
#include "esp_log.h"
#include "esp_timer.h"

static const char *TAG = "cloud_llm";

#define LLM_RESPONSE_MAX 8192
#define LLM_USER_MAX 512
#define LLM_HISTORY_USER 128
/* 存的是带上 JSON 外壳的历史助手消息：reply 本身限 60 字（UTF-8 约 180 字节），
 * 加 {"reply":"…","action":{"name":"…"}} 这层包装后 256 已经不够，放到 384。 */
#define LLM_HISTORY_REPLY 384

static char s_history_user[CLOUD_LLM_TURNS][LLM_HISTORY_USER];
static char s_history_reply[CLOUD_LLM_TURNS][LLM_HISTORY_REPLY];
static unsigned s_history_count;
static unsigned s_history_next;

static uint32_t s_calls;
static uint32_t s_failures;
static uint32_t s_last_ms;
static uint32_t s_last_body;

static void history_reset(void)
{
    memset(s_history_user, 0, sizeof(s_history_user));
    memset(s_history_reply, 0, sizeof(s_history_reply));
    s_history_count = 0;
    s_history_next = 0;
}

void cloud_llm_reset_history(void)
{
    history_reset();
    ESP_LOGI(TAG, "HISTORY_RESET");
}

/* 裁剪式拷贝，且只在完整 UTF-8 字符边界上截断。
 * 不能用 snprintf：src 的可用长度编译期未知，会触发 -Wformat-truncation，
 * 而真正想要的语义本来就是「按目标容量裁」。 */
static void copy_utf8(char *dst, size_t capacity, const char *src)
{
    if (dst == NULL || capacity == 0) return;
    dst[0] = '\0';
    if (src == NULL) return;
    size_t length = strlen(src);
    if (length > capacity - 1) {
        length = capacity - 1;
        while (length > 0 && ((unsigned char)src[length] & 0xC0) == 0x80) length--;
    }
    memcpy(dst, src, length);
    dst[length] = '\0';
}

static void history_push(const char *user, const char *reply, const char *action)
{
    memset(s_history_user[s_history_next], 0, LLM_HISTORY_USER);
    memset(s_history_reply[s_history_next], 0, LLM_HISTORY_REPLY);
    copy_utf8(s_history_user[s_history_next], LLM_HISTORY_USER, user);
    /* 存回"模型本该输出的那个 JSON"，不是解析后的纯文本。
     * 教训来自实测：助手消息是纯文本时，模型下一轮会照着自己的口吻继续聊，
     * 一次漂移就自我强化——连续两轮回复都不带 action，机器人只说话不动作。
     * 把它还原成 {\"reply\":...,\"action\":{...}} 的形态，历史里才有可模仿的示例。 */
    char composed[LLM_HISTORY_REPLY];
    cloud_json_writer_t writer;
    cloud_json_writer_init(&writer, composed, sizeof(composed));
    cloud_json_puts(&writer, "{\"reply\":");
    cloud_json_put_string(&writer, reply, strlen(reply));
    if (action != NULL && action[0] != '\0') {
        cloud_json_puts(&writer, ",\"action\":{\"name\":");
        cloud_json_put_string(&writer, action, strlen(action));
        cloud_json_puts(&writer, "}}");
    } else {
        cloud_json_puts(&writer, "}");
    }
    /* 拼装失败（回复过长）就退回纯文本：历史少一层包装，总比塞半截 JSON 强。 */
    copy_utf8(s_history_reply[s_history_next], LLM_HISTORY_REPLY,
              writer.overflow ? reply : composed);
    s_history_next = (s_history_next + 1) % CLOUD_LLM_TURNS;
    if (s_history_count < CLOUD_LLM_TURNS) s_history_count++;
}

/* 按最老到最新的顺序取第 index 条（0 = 最老）。 */
static unsigned history_index(unsigned index)
{
    if (s_history_count < CLOUD_LLM_TURNS) return index;
    return (s_history_next + index) % CLOUD_LLM_TURNS;
}

/* 把回复裁到最后一个完整 UTF-8 字符边界：TTS 拿到半个汉字会读成杂音。 */
static void utf8_clip(char *text, size_t capacity)
{
    size_t length = strlen(text);
    if (length + 1 <= capacity) return;
    length = capacity - 1;
    while (length > 0 && ((unsigned char)text[length] & 0xC0) == 0x80) length--;
    text[length] = '\0';
}

static const char *trim_leading(const char *text)
{
    while (*text == ' ' || *text == '\t' || *text == '\r' || *text == '\n') ++text;
    return text;
}

static void trim_trailing(char *text)
{
    size_t length = strlen(text);
    while (length > 0 && (text[length - 1] == ' ' || text[length - 1] == '\t' ||
                          text[length - 1] == '\r' || text[length - 1] == '\n')) {
        text[--length] = '\0';
    }
}

/* 模型偶尔还是会套 ```json 围栏。围栏去掉，但夹在中间的“好的，这是…”不认识——
 * 那种情况交给 cJSON_ParseWithLength 从第一个 '{' 之后的失败分支兜底。 */
static const char *strip_fence(const char *text, size_t *length)
{
    const char *start = trim_leading(text);
    if (strncmp(start, "```", 3) == 0) {
        const char *newline = strchr(start, '\n');
        if (newline == NULL) {
            *length = 0;
            return NULL;
        }
        start = newline + 1;
    }
    *length = strlen(start);
    for (size_t index = *length; index >= 3; --index) {
        if (memcmp(start + index - 3, "```", 3) == 0) {
            *length = index - 3;
            break;
        }
    }
    /* 尾围栏前面通常有一两个换行，截断后再让调用方 trim 一次。 */
    while (*length > 0 && (start[*length - 1] == '\n' || start[*length - 1] == '\r' ||
                           start[*length - 1] == ' ')) {
        --(*length);
    }
    return start;
}

/* 从 content 里拆出 reply 和 action。content 不是 JSON 时整体当作 reply：
 * 宁可少做一个动作，也不能因为格式没守住就一句话都不说。 */
static void parse_reply(const char *content, cloud_llm_result_t *out)
{
    size_t length = 0;
    const char *body = strip_fence(content, &length);
    if (body != NULL && length > 0) {
        cJSON *root = cJSON_ParseWithLength(body, length);
        if (root != NULL) {
            const cJSON *reply = cJSON_GetObjectItemCaseSensitive(root, "reply");
            const cJSON *action = cJSON_GetObjectItemCaseSensitive(root, "action");
            if (cJSON_IsString(reply) && reply->valuestring != NULL) {
                snprintf(out->reply, sizeof(out->reply), "%s", reply->valuestring);
                trim_trailing(out->reply);
            }
            const char *name = NULL;
            if (cJSON_IsObject(action)) {
                const cJSON *action_name = cJSON_GetObjectItemCaseSensitive(action, "name");
                if (cJSON_IsString(action_name) && action_name->valuestring != NULL) {
                    name = action_name->valuestring;
                }
            } else if (cJSON_IsString(action) && action->valuestring != NULL) {
                name = action->valuestring;
            }
            if (name != NULL && cloud_action_name_known(name)) {
                snprintf(out->action, sizeof(out->action), "%s", name);
                out->has_action = true;
            } else if (name != NULL) {
                ESP_LOGW(TAG, "ACTION_UNKNOWN name=%.*s", (int)CLOUD_LLM_ACTION_MAX - 1, name);
            }
            cJSON_Delete(root);
            if (out->reply[0] != '\0') return;
            /* 只给了 action 没给 reply：退回用原文，但不含 JSON 片段。 */
        }
    }
    /* 不是 JSON（模型没守住格式）：整段当回复用，按 length 截断，
     * 不能直接 snprintf("%s")——长度截过的缓冲区可能没有结尾 NUL。 */
    const int take = (int)(length < sizeof(out->reply) ? length : sizeof(out->reply) - 1);
    if (body != NULL && take > 0) {
        snprintf(out->reply, sizeof(out->reply), "%.*s", take, body);
    } else {
        snprintf(out->reply, sizeof(out->reply), "%s", content != NULL ? content : "");
    }
    trim_trailing(out->reply);
}

static void append_history(cloud_json_writer_t *writer)
{
    for (unsigned index = 0; index < s_history_count; ++index) {
        const unsigned slot = history_index(index);
        if (s_history_user[slot][0] == '\0') continue;
        cloud_json_puts(writer, ",{\"role\":\"user\",\"content\":");
        cloud_json_put_string(writer, s_history_user[slot], strlen(s_history_user[slot]));
        cloud_json_puts(writer, "},{\"role\":\"assistant\",\"content\":");
        cloud_json_put_string(writer, s_history_reply[slot], strlen(s_history_reply[slot]));
        cloud_json_puts(writer, "}");
    }
}

/* llm_url 是 base_url（不带 /chat/completions），但控制台里可能被填成完整地址。 */
static void build_endpoint(const char *base, char *out, size_t capacity)
{
    const size_t length = strlen(base);
    if (length > 16 && strstr(base, "/chat/completions") != NULL) {
        snprintf(out, capacity, "%s", base);
        return;
    }
    if (length > 0 && base[length - 1] == '/') {
        snprintf(out, capacity, "%schat/completions", base);
    } else {
        snprintf(out, capacity, "%s/chat/completions", base);
    }
}

/* 请求体分三段写出：head（到 base64 数据之前）+ 图片 base64 + tail。
 * 不拼成一块的原因很直接——一张 40KB 的照片转完 base64 是 53KB，
 * 再来一次 memcpy 就要多吃 53KB 的峰值内存，而内部 RAM 只有 512KB。 */
typedef struct {
    const char *head;
    size_t head_len;
    const char *tail;
    size_t tail_len;
    const uint8_t *image;
    size_t image_len;
    char *scratch;
    size_t scratch_capacity;
} llm_body_t;

static esp_err_t llm_body_emit(cloud_http_emit_fn_t emit, void *emit_context, void *context)
{
    llm_body_t *body = (llm_body_t *)context;
    if (emit == NULL || body == NULL) return ESP_ERR_INVALID_ARG;
    esp_err_t err = emit(emit_context, body->head, body->head_len);
    if (err != ESP_OK) return err;
    /* 每块 3072 字节（3 的整数倍）：只有最后一块可能带 '=' 填充，
     * 中间块带填充会让服务端解出的 JPEG 少字节、直接变灰图。 */
    const size_t step = 3072;
    for (size_t offset = 0; offset < body->image_len; offset += step) {
        size_t chunk = body->image_len - offset;
        if (chunk > step) chunk = step;
        const size_t encoded = cloud_base64_encode(body->image + offset, chunk, body->scratch,
                                                   body->scratch_capacity);
        if (encoded == 0) return ESP_ERR_INVALID_SIZE;
        err = emit(emit_context, body->scratch, encoded);
        if (err != ESP_OK) return err;
    }
    return emit(emit_context, body->tail, body->tail_len);
}

esp_err_t cloud_llm_ask_with_image(const char *user_text, size_t length, const uint8_t *jpeg,
                                   size_t jpeg_length, cloud_llm_result_t *out)
{
    if (out != NULL) memset(out, 0, sizeof(*out));
    if (user_text == NULL || length == 0) return ESP_ERR_INVALID_ARG;
    if (length > LLM_USER_MAX) length = LLM_USER_MAX;
    const bool has_image = jpeg != NULL && jpeg_length > 0;
    if (has_image && jpeg_length > CLOUD_VISION_MAX_BYTES) return ESP_ERR_INVALID_SIZE;

    device_config_t config;
    device_config_snapshot(&config);
    if (config.llm_url[0] == '\0' || config.llm_key[0] == '\0') {
        ESP_LOGW(TAG, "LLM_NOT_CONFIGURED");
        return ESP_ERR_INVALID_STATE;
    }
    if (!cloud_time_ready()) {
        ESP_LOGW(TAG, "LLM_NO_TIME");
        return ESP_ERR_INVALID_STATE;
    }
    if (cloud_http_busy()) return ESP_ERR_INVALID_STATE;

    char *prompt = cloud_heap_alloc(CLOUD_PROMPT_MAX);
    char *response = cloud_heap_alloc(LLM_RESPONSE_MAX);
    /* 正文按最坏情况（每个字节都转义成 \u00XX）预留，宁可多占几 KB PSRAM，
     * 也不要写到一半才发现装不下。 */
    size_t head_capacity = 512 +
                           (CLOUD_LLM_TURNS + 2) * (cloud_json_escaped_bound(LLM_HISTORY_USER) +
                                                    cloud_json_escaped_bound(LLM_HISTORY_REPLY)) +
                           1024;
    head_capacity += cloud_json_escaped_bound(CLOUD_PROMPT_MAX);
    head_capacity += cloud_json_escaped_bound(length);
    char *head = heap_caps_malloc(head_capacity, MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);
    char *scratch = has_image
                        ? heap_caps_malloc(4200, MALLOC_CAP_8BIT) /* 3072*4/3 + 余量 */
                        : NULL;
    if (prompt == NULL || response == NULL || head == NULL || (has_image && scratch == NULL)) {
        if (prompt != NULL) heap_caps_free(prompt);
        if (response != NULL) heap_caps_free(response);
        if (head != NULL) heap_caps_free(head);
        if (scratch != NULL) heap_caps_free(scratch);
        return ESP_ERR_NO_MEM;
    }
    size_t prompt_length = 0;
    esp_err_t err = cloud_prompt_build(prompt, CLOUD_PROMPT_MAX, &prompt_length);
    if (err != ESP_OK) {
        heap_caps_free(prompt);
        heap_caps_free(response);
        heap_caps_free(head);
        if (scratch != NULL) heap_caps_free(scratch);
        return err;
    }

    cloud_json_writer_t writer;
    cloud_json_writer_init(&writer, head, head_capacity);
    const char *model = config.llm_model[0] != '\0' ? config.llm_model : "mimo-v2-flash";
    cloud_json_puts(&writer, "{\"model\":");
    cloud_json_put_string(&writer, model, strlen(model));
    cloud_json_puts(&writer, ",\"messages\":[{\"role\":\"system\",\"content\":");
    cloud_json_put_string(&writer, prompt, prompt_length);
    cloud_json_puts(&writer, "}");
    append_history(&writer);
    cloud_json_puts(&writer, ",{\"role\":\"user\",\"content\":");
    if (has_image) {
        cloud_json_puts(&writer, "[{\"type\":\"text\",\"text\":");
        cloud_json_put_string(&writer, user_text, length);
        cloud_json_puts(&writer,
                        "},{\"type\":\"image_url\",\"image_url\":{\"url\":\"data:image/jpeg;base64,");
    } else {
        cloud_json_put_string(&writer, user_text, length);
    }
    heap_caps_free(prompt);
    if (writer.overflow) {
        ESP_LOGE(TAG, "LLM_BODY_OVERFLOW capacity=%u", (unsigned)head_capacity);
        heap_caps_free(head);
        heap_caps_free(response);
        if (scratch != NULL) heap_caps_free(scratch);
        return ESP_ERR_INVALID_SIZE;
    }

    /* 注意两条 tail 的开头不同：带图时 head 停在 base64 的逗号后面，
     * 需要先用一个引号把 data URL 字符串收尾；纯文本时 put_string 已经
     * 写过闭合引号了，再来一个就是 `"你好""}],...` 这种非法 JSON。 */
    static const char TAIL_IMAGE[] =
        "\"}}]}],\"temperature\":0.7,\"max_tokens\":512,\"stream\":false}";
    static const char TAIL_TEXT[] = "}],\"temperature\":0.7,\"max_tokens\":512,\"stream\":false}";

    llm_body_t body = {
        .head = head,
        .head_len = writer.length,
        .tail = has_image ? TAIL_IMAGE : TAIL_TEXT,
        .tail_len = has_image ? sizeof(TAIL_IMAGE) - 1 : sizeof(TAIL_TEXT) - 1,
        .image = has_image ? jpeg : NULL,
        .image_len = has_image ? jpeg_length : 0,
        .scratch = scratch,
        .scratch_capacity = has_image ? 4200 : 0,
    };
    const size_t body_length = body.head_len +
                               (has_image ? cloud_base64_encoded_length(jpeg_length) : 0) +
                               body.tail_len;

    char endpoint[192];
    build_endpoint(config.llm_url, endpoint, sizeof(endpoint));
    char authorization[128];
    snprintf(authorization, sizeof(authorization), "Bearer %s", config.llm_key);

    cloud_http_request_t request = {
        .url = endpoint,
        .auth_header = "Authorization",
        .auth_value = authorization,
        .body = NULL,
        .body_len = body_length,
        .timeout_ms = 30000,
    };
    cloud_http_result_t http = {0};
    s_calls++;
    const int64_t started = esp_timer_get_time();
    err = cloud_http_post_to_buffer(&request, body_length, llm_body_emit, &body, response,
                                     LLM_RESPONSE_MAX, &http);
    const uint32_t request_ms = (uint32_t)((esp_timer_get_time() - started) / 1000);
    s_last_ms = request_ms;
    s_last_body = (uint32_t)body_length;
    heap_caps_free(head);
    if (scratch != NULL) heap_caps_free(scratch);
    if (out != NULL) {
        out->status = http.status;
        out->request_ms = request_ms;
        out->prompt_bytes = (uint32_t)prompt_length;
        out->body_bytes = (uint32_t)body_length;
        out->image_bytes = has_image ? (uint32_t)jpeg_length : 0;
    }
    if (err != ESP_OK) {
        ESP_LOGE(TAG, "LLM_REQUEST_FAILED rc=%s status=%d elapsed_ms=%u", esp_err_to_name(err),
                 http.status, (unsigned)request_ms);
        s_failures++;
        heap_caps_free(response);
        return err;
    }

    cJSON *root = cJSON_Parse(response);
    heap_caps_free(response);
    if (root == NULL) {
        ESP_LOGW(TAG, "LLM_BAD_JSON status=%d", http.status);
        s_failures++;
        return ESP_ERR_INVALID_RESPONSE;
    }
    const cJSON *error = cJSON_GetObjectItemCaseSensitive(root, "error");
    if (error != NULL) {
        const cJSON *message = cJSON_GetObjectItemCaseSensitive(error, "message");
        ESP_LOGE(TAG, "LLM_SERVER_ERROR status=%d message=%.96s", http.status,
                 cJSON_IsString(message) ? message->valuestring : "-");
        cJSON_Delete(root);
        s_failures++;
        return ESP_ERR_INVALID_RESPONSE;
    }

    /* 直接借用 cJSON 里那份字符串（它的 valuestring 是可写的分配区），
     * 不再往栈上拷一份 8KB：独立模式的任务栈只有 6KB。 */
    const cJSON *choices = cJSON_GetObjectItemCaseSensitive(root, "choices");
    const cJSON *first = cJSON_IsArray(choices) ? cJSON_GetArrayItem(choices, 0) : NULL;
    const cJSON *message = first != NULL ? cJSON_GetObjectItemCaseSensitive(first, "message")
                                         : NULL;
    const cJSON *content = message != NULL
                               ? cJSON_GetObjectItemCaseSensitive(message, "content")
                               : NULL;
    if (!cJSON_IsString(content) || content->valuestring == NULL ||
        content->valuestring[0] == '\0') {
        ESP_LOGW(TAG, "LLM_EMPTY status=%d", http.status);
        cJSON_Delete(root);
        s_failures++;
        return ESP_ERR_NOT_FOUND;
    }
    trim_trailing(content->valuestring);
    parse_reply(content->valuestring, out);
    cJSON_Delete(root);

    utf8_clip(out->reply, sizeof(out->reply));
    out->reply_bytes = (uint32_t)strlen(out->reply);
    if (out->reply[0] == '\0') {
        s_failures++;
        return ESP_ERR_NOT_FOUND;
    }
    history_push(user_text, out->reply, out->has_action ? out->action : NULL);
    ESP_LOGI(TAG, "LLM_OK request_ms=%u reply_bytes=%u action=%s", (unsigned)request_ms,
             (unsigned)out->reply_bytes, out->has_action ? out->action : "-");
    return ESP_OK;
}

esp_err_t cloud_llm_ask(const char *user_text, size_t length, cloud_llm_result_t *out)
{
    return cloud_llm_ask_with_image(user_text, length, NULL, 0, out);
}

void cloud_llm_selftest(const char *text)
{
    if (text == NULL || text[0] == '\0') {
        printf("CLOUD_LLM ok=0 error=empty_input\n");
        return;
    }
    cloud_llm_result_t result;
    const esp_err_t err = cloud_llm_ask(text, strlen(text), &result);
    if (err == ESP_OK) {
        printf("CLOUD_LLM ok=1 ms=%u body=%u reply_bytes=%u action=%s\nreply=%s\n",
               (unsigned)result.request_ms, (unsigned)result.body_bytes,
               (unsigned)result.reply_bytes, result.has_action ? result.action : "-",
               result.reply);
        return;
    }
    printf("CLOUD_LLM ok=0 error=%s status=%d ms=%u\n", esp_err_to_name(err), result.status,
           (unsigned)result.request_ms);
}

void cloud_llm_report(void)
{
    printf("CLOUD_LLM calls=%u failures=%u last_ms=%u last_body=%u turns=%u\n", (unsigned)s_calls,
           (unsigned)s_failures, (unsigned)s_last_ms, (unsigned)s_last_body,
           s_history_count);
}
