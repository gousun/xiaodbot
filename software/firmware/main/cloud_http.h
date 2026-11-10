#pragma once

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

#include "esp_err.h"

/* 设备直连云端用的 HTTP(S) 通道。
 *
 * 三条硬约束决定了这里的形状：
 * 1) 板子上只有 512KB 内部 SRAM，TLS 握手必须独占，所以整个模块是串行的，
 *    第二个调用会拿不到锁直接失败，而不是排队把内存拖死。
 * 2) 请求体能到几百 KB（ASR 的 PCM base64），不能先在内存里拼好再发，
 *    因此正文由调用方回调逐块写出，长度必须由调用方事先算准。
 * 3) 响应既有一次性 JSON（ASR/LLM），也有逐行 JSON 流（TTS），
 *    所以读取侧统一成回调，行切分单独提供一个封装。
 */

#define CLOUD_HTTP_DEFAULT_TIMEOUT_MS 20000
/* TLS 握手期间内部 RAM 的下限。
 * 上板实测：唤醒模型常驻 + 摄像头使能后内部只剩 ~26KB，原先按 PC 侧经验
 * 定的 40KB 会让云端请求永远发不出去。mbedTLS 的大块走 PSRAM 后 16KB 够用；
 * 低于这个值连客户端结构体和记录缓冲都凑不齐，直接失败比半路 NO_MEM 好查。 */
#define CLOUD_HTTP_MIN_INTERNAL_FREE 16384
#define CLOUD_HTTP_MAX_BODY (512 * 1024)
#define CLOUD_HTTP_MAX_RESPONSE (32 * 1024)

/* 优先放 PSRAM、失败退回内部 RAM；释放统一用 heap_caps_free。
 * 内部 SRAM 这块板子只有 512KB，唤醒模型和摄像头常驻后只剩二十几 KB，
 * 云端那几块一次性缓冲不该和 TLS 握手抢这点空间。 */
void *cloud_heap_alloc(size_t bytes);

typedef struct {
    const char *url;
    const char *auth_header;  /* 例如 "Authorization" 或 "X-Api-Key"；NULL 表示不带鉴权 */
    const char *auth_value;   /* 原样写入，调用方自己拼 "Bearer " 前缀 */
    const char *extra_header; /* 可选，Ark 的 X-Api-Resource-Id 走这里 */
    const char *extra_value;
    const char *content_type; /* NULL 时用 application/json */
    const char *body;         /* cloud_http_post_buffered 使用的整体正文 */
    size_t body_len;
    uint32_t timeout_ms; /* 0 表示用默认值 */
} cloud_http_request_t;

typedef struct {
    int status;          /* HTTP 状态码；连接没建立时为 0 */
    size_t bytes;        /* 已读取的响应字节数 */
    bool truncated;      /* 缓冲模式下的截断标志 */
    bool stopped_early;  /* 读取被 stop 谓词或行回调提前终止 */
    uint32_t elapsed_ms;
} cloud_http_result_t;

typedef esp_err_t (*cloud_http_emit_fn_t)(void *context, const char *data, size_t length);
typedef esp_err_t (*cloud_http_body_fn_t)(cloud_http_emit_fn_t emit, void *emit_context,
                                          void *context);
typedef esp_err_t (*cloud_http_chunk_fn_t)(const char *data, size_t length, void *context);
typedef esp_err_t (*cloud_http_line_fn_t)(const char *line, size_t length, void *context);
typedef bool (*cloud_http_stop_fn_t)(void *context);

/* 幂等。必须在网络栈起来之后调用（拿不到锁时会懒创建）。 */
esp_err_t cloud_http_init(void);

/* 是否已有请求在跑；仅用于诊断与互斥提示，不参与正确性。 */
bool cloud_http_busy(void);

/* 请求进行中调用，会让读循环在下一块数据处干净退出（stopped_early=true，不算失败）。
 * 用于 TTS 收到终止帧、以及后续回合被取消的场景。 */
void cloud_http_abort(void);

/* 通用 POST。
 * write_body 为 NULL 时使用 request->body；
 * on_chunk 为 NULL 时丢弃正文（只关心状态码的调用方）。
 * out 可为 NULL。 */
esp_err_t cloud_http_post(const cloud_http_request_t *request, size_t body_length,
                          cloud_http_body_fn_t write_body, void *write_context,
                          cloud_http_chunk_fn_t on_chunk, void *chunk_context,
                          cloud_http_result_t *out);

/* 把响应整体读进 response（NUL 结尾）。容量不够时置 truncated 并返回 ESP_ERR_INVALID_SIZE。
 * 正文取 request->body（只有这一块连续内存时才用这个）。 */
esp_err_t cloud_http_post_buffered(const cloud_http_request_t *request, char *response,
                                   size_t capacity, cloud_http_result_t *out);

/* 同 buffered，但正文由 write_body 逐块产出——ASR 的 base64 PCM 必须走这条，
 * 几十万字节的编码结果不能先落内存。body_length 必须与 write_body 实际写出字节数一致。 */
esp_err_t cloud_http_post_to_buffer(const cloud_http_request_t *request, size_t body_length,
                                    cloud_http_body_fn_t write_body, void *write_context,
                                    char *response, size_t capacity, cloud_http_result_t *out);

/* 按行回调。自动剥掉行尾 \r，空行不回调。
 * stop 非 NULL 时每读一块都会询问是否提前结束（TTS 收到终止帧即用）。 */
esp_err_t cloud_http_post_lines(const cloud_http_request_t *request, cloud_http_line_fn_t on_line,
                                cloud_http_stop_fn_t stop, void *context,
                                cloud_http_result_t *out);

/* 串口 `cloud net`：请求数、失败数、内部 RAM 水位。不含任何凭据。 */
void cloud_http_report(void);
