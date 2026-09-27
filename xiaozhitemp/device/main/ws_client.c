#include "ws_client.h"

#include <string.h>
#include <stdlib.h>
#include <stdio.h>
#include <errno.h>

#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "freertos/semphr.h"
#include "esp_log.h"
#include "esp_random.h"
#include "lwip/sockets.h"
#include "lwip/netdb.h"

static const char *TAG = "ws";

#define OPCODE_CONT   0x0
#define OPCODE_TEXT   0x1
#define OPCODE_BIN    0x2
#define OPCODE_CLOSE  0x8
#define OPCODE_PING   0x9
#define OPCODE_PONG   0xA

static ws_client_cfg_t s_cfg;
static volatile bool s_run;
static volatile bool s_connected;
static int s_fd = -1;
static SemaphoreHandle_t s_send_lock;
static TaskHandle_t s_task;

static const char B64[] = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";

static void b64_encode(const uint8_t *in, size_t n, char *out)
{
    size_t i, j = 0;
    for (i = 0; i + 2 < n; i += 3) {
        out[j++] = B64[in[i] >> 2];
        out[j++] = B64[((in[i] & 0x3) << 4) | (in[i + 1] >> 4)];
        out[j++] = B64[((in[i + 1] & 0xF) << 2) | (in[i + 2] >> 6)];
        out[j++] = B64[in[i + 2] & 0x3F];
    }
    if (i < n) {
        out[j++] = B64[in[i] >> 2];
        if (i + 1 < n) {
            out[j++] = B64[((in[i] & 0x3) << 4) | (in[i + 1] >> 4)];
            out[j++] = B64[(in[i + 1] & 0xF) << 2];
        } else {
            out[j++] = B64[(in[i] & 0x3) << 4];
            out[j++] = '=';
        }
        out[j++] = '=';
    }
    out[j] = '\0';
}

static int sock_read_full(int fd, uint8_t *buf, size_t n)
{
    size_t got = 0;
    while (got < n) {
        int r = recv(fd, buf + got, n - got, 0);
        if (r < 0) {
            /* SO_RCVTIMEO 到期不是断开，只是这段时间没有数据 */
            if (errno == EAGAIN || errno == EWOULDBLOCK || errno == EINTR) {
                continue;
            }
            return -1;
        }
        if (r == 0) {
            return -1; /* 对端关闭 */
        }
        got += r;
    }
    return 0;
}

static int send_frame(int fd, uint8_t opcode, const void *payload, size_t len)
{
    uint8_t hdr[14];
    size_t hdr_len = 0;
    uint8_t mask[4];
    uint8_t *frame = NULL;

    hdr[hdr_len++] = 0x80 | (opcode & 0x0F);
    if (len < 126) {
        hdr[hdr_len++] = 0x80 | (uint8_t)len;
    } else if (len <= 0xFFFF) {
        hdr[hdr_len++] = 0x80 | 126;
        hdr[hdr_len++] = (uint8_t)(len >> 8);
        hdr[hdr_len++] = (uint8_t)(len & 0xFF);
    } else {
        hdr[hdr_len++] = 0x80 | 127;
        for (int i = 7; i >= 0; i--) {
            hdr[hdr_len++] = (uint8_t)((uint64_t)len >> (8 * i));
        }
    }

    for (int i = 0; i < 4; i++) {
        mask[i] = (uint8_t)(esp_random() & 0xFF);
        hdr[hdr_len++] = mask[i];
    }

    frame = malloc(hdr_len + len);
    if (!frame) return -1;
    memcpy(frame, hdr, hdr_len);
    const uint8_t *src = (const uint8_t *)payload;
    for (size_t i = 0; i < len; i++) {
        frame[hdr_len + i] = src[i] ^ mask[i & 3];
    }

    xSemaphoreTake(s_send_lock, portMAX_DELAY);
    int sent = 0;
    size_t total = hdr_len + len;
    while ((size_t)sent < total) {
        int r = send(fd, frame + sent, total - sent, 0);
        if (r <= 0) {
            sent = -1;
            break;
        }
        sent += r;
    }
    xSemaphoreGive(s_send_lock);
    free(frame);
    return sent < 0 ? -1 : 0;
}

static int ws_handshake(int fd, const char *host, uint16_t port, const char *path)
{
    uint8_t rnd[16];
    char key[32];
    char req[512];

    esp_fill_random(rnd, sizeof(rnd));
    b64_encode(rnd, sizeof(rnd), key);

    snprintf(req, sizeof(req),
             "GET %s HTTP/1.1\r\n"
             "Host: %s:%u\r\n"
             "Upgrade: websocket\r\n"
             "Connection: Upgrade\r\n"
             "Sec-WebSocket-Key: %s\r\n"
             "Sec-WebSocket-Version: 13\r\n"
             "\r\n",
             path ? path : "/", host, (unsigned)port, key);

    size_t reqlen = strlen(req);
    if (send(fd, req, reqlen, 0) < 0) return -1;

    char resp[1024];
    size_t got = 0;
    while (got < sizeof(resp) - 1) {
        int r = recv(fd, resp + got, sizeof(resp) - 1 - got, 0);
        if (r <= 0) return -1;
        got += r;
        resp[got] = '\0';
        if (strstr(resp, "\r\n\r\n")) break;
    }

    if (!strstr(resp, "101")) {
        ESP_LOGE(TAG, "handshake rejected: %.80s", resp);
        return -1;
    }
    return 0;
}

static void close_socket(void)
{
    if (s_fd >= 0) {
        shutdown(s_fd, SHUT_RDWR);
        close(s_fd);
        s_fd = -1;
    }
    if (s_connected) {
        s_connected = false;
        if (s_cfg.on_closed) {
            s_cfg.on_closed(s_cfg.arg);
        }
    }
}

static int recv_loop(int fd)
{
    while (s_run) {
        uint8_t hdr[2];
        if (sock_read_full(fd, hdr, 2) < 0) return -1;

        bool fin = (hdr[0] & 0x80) != 0;
        uint8_t opcode = hdr[0] & 0x0F;
        bool masked = (hdr[1] & 0x80) != 0;
        uint64_t len = hdr[1] & 0x7F;

        if (len == 126) {
            uint8_t ext[2];
            if (sock_read_full(fd, ext, 2) < 0) return -1;
            len = ((uint64_t)ext[0] << 8) | ext[1];
        } else if (len == 127) {
            uint8_t ext[8];
            if (sock_read_full(fd, ext, 8) < 0) return -1;
            len = 0;
            for (int i = 0; i < 8; i++) {
                len = (len << 8) | ext[i];
            }
        }
        if (len > 512 * 1024) {
            ESP_LOGE(TAG, "frame too large: %llu", (unsigned long long)len);
            return -1;
        }

        uint8_t mask[4] = {0};
        if (masked && sock_read_full(fd, mask, 4) < 0) return -1;

        uint8_t *payload = NULL;
        if (len > 0) {
            payload = malloc(len);
            if (!payload) return -1;
            if (sock_read_full(fd, payload, len) < 0) {
                free(payload);
                return -1;
            }
            if (masked) {
                for (uint64_t i = 0; i < len; i++) {
                    payload[i] ^= mask[i & 3];
                }
            }
        }

        switch (opcode) {
        case OPCODE_TEXT:
        case OPCODE_BIN:
        case OPCODE_CONT:
            if (s_cfg.on_msg) {
                s_cfg.on_msg(s_cfg.arg, payload, (size_t)len, opcode == OPCODE_TEXT);
            }
            break;
        case OPCODE_PING:
            send_frame(fd, OPCODE_PONG, payload, (size_t)len);
            break;
        case OPCODE_PONG:
            break;
        case OPCODE_CLOSE:
            free(payload);
            send_frame(fd, OPCODE_CLOSE, NULL, 0);
            return -1;
        default:
            break;
        }
        free(payload);
        (void)fin;
    }
    return 0;
}

static void ws_task(void *arg)
{
    int backoff = s_cfg.reconnect_min_ms > 0 ? s_cfg.reconnect_min_ms : 1000;
    int backoff_max = s_cfg.reconnect_max_ms > 0 ? s_cfg.reconnect_max_ms : 15000;

    while (s_run) {
        struct addrinfo hints = {0}, *res = NULL;
        hints.ai_family = AF_INET;
        hints.ai_socktype = SOCK_STREAM;
        char port_str[8];
        snprintf(port_str, sizeof(port_str), "%u", (unsigned)s_cfg.port);

        int err = getaddrinfo(s_cfg.host, port_str, &hints, &res);
        if (err != 0 || !res) {
            ESP_LOGW(TAG, "getaddrinfo %s failed (%d)", s_cfg.host, err);
            vTaskDelay(pdMS_TO_TICKS(backoff));
            if (backoff < backoff_max) backoff *= 2;
            if (backoff > backoff_max) backoff = backoff_max;
            continue;
        }

        int fd = socket(res->ai_family, res->ai_socktype, 0);
        if (fd < 0) {
            freeaddrinfo(res);
            vTaskDelay(pdMS_TO_TICKS(backoff));
            continue;
        }

        struct timeval tv = {.tv_sec = 5, .tv_usec = 0};
        setsockopt(fd, SOL_SOCKET, SO_RCVTIMEO, &tv, sizeof(tv));
        int one = 1;
        setsockopt(fd, IPPROTO_TCP, TCP_NODELAY, &one, sizeof(one));

        if (connect(fd, res->ai_addr, res->ai_addrlen) != 0) {
            ESP_LOGW(TAG, "connect %s:%s failed", s_cfg.host, port_str);
            close(fd);
            freeaddrinfo(res);
            vTaskDelay(pdMS_TO_TICKS(backoff));
            if (backoff < backoff_max) backoff *= 2;
            if (backoff > backoff_max) backoff = backoff_max;
            continue;
        }
        freeaddrinfo(res);

        if (ws_handshake(fd, s_cfg.host, s_cfg.port, s_cfg.path) != 0) {
            close(fd);
            vTaskDelay(pdMS_TO_TICKS(backoff));
            continue;
        }

        ESP_LOGI(TAG, "connected to ws://%s:%u%s", s_cfg.host, (unsigned)s_cfg.port,
                 s_cfg.path ? s_cfg.path : "/");
        s_fd = fd;
        s_connected = true;
        backoff = s_cfg.reconnect_min_ms > 0 ? s_cfg.reconnect_min_ms : 1000;

        if (s_cfg.on_open) {
            s_cfg.on_open(s_cfg.arg);
        }
        recv_loop(fd);
        close_socket();
        ESP_LOGW(TAG, "disconnected, reconnecting");
        vTaskDelay(pdMS_TO_TICKS(backoff));
    }
    s_task = NULL;
    vTaskDelete(NULL);
}

esp_err_t ws_client_start(const ws_client_cfg_t *cfg)
{
    if (!cfg || !cfg->host || cfg->port == 0 || !cfg->on_msg) {
        return ESP_ERR_INVALID_ARG;
    }
    if (!s_send_lock) {
        s_send_lock = xSemaphoreCreateMutex();
    }
    s_cfg = *cfg;
    s_run = true;
    BaseType_t ok = xTaskCreate(ws_task, "ws_client", 6144, NULL, 6, &s_task);
    return ok == pdPASS ? ESP_OK : ESP_ERR_NO_MEM;
}

void ws_client_stop(void)
{
    s_run = false;
    close_socket();
    int wait = 0;
    while (s_task && wait++ < 50) {
        vTaskDelay(pdMS_TO_TICKS(20));
    }
}

bool ws_client_connected(void)
{
    return s_connected;
}

esp_err_t ws_client_send_text(const char *text)
{
    if (!s_connected || s_fd < 0) return ESP_ERR_INVALID_STATE;
    return send_frame(s_fd, OPCODE_TEXT, text, strlen(text)) == 0 ? ESP_OK : ESP_FAIL;
}

esp_err_t ws_client_send_binary(const void *data, size_t len)
{
    if (!s_connected || s_fd < 0) return ESP_ERR_INVALID_STATE;
    return send_frame(s_fd, OPCODE_BIN, data, len) == 0 ? ESP_OK : ESP_FAIL;
}
