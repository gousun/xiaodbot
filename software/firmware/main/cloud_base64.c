#include "cloud_base64.h"

#include <stdbool.h>
#include <string.h>

static const char BASE64_ALPHABET[] =
    "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";

/* 查表初值 0xFF 表示“非法字符”，0xFE 表示 '='（终止）。 */
static uint8_t s_reverse[128];
static bool s_reverse_ready;

static void build_reverse(void)
{
    if (s_reverse_ready) return;
    memset(s_reverse, 0xFF, sizeof(s_reverse));
    for (uint8_t index = 0; index < 64; ++index) {
        s_reverse[(uint8_t)BASE64_ALPHABET[index]] = index;
    }
    s_reverse[(uint8_t)'-'] = 62; /* URL 安全变体，云端偶有混用 */
    s_reverse[(uint8_t)'_'] = 63;
    s_reverse[(uint8_t)'='] = 0xFE;
    s_reverse_ready = true;
}

size_t cloud_base64_encoded_length(size_t length)
{
    const size_t full = length / 3;
    /* 余 1 字节要 2 个有效字符 + 2 个 '='，余 2 字节要 3 个有效字符 + 1 个 '='，
     * 两种情况都正好 4 个字符。写成 rest+1 会少算 2 字节，导致 Content-Length 对不上。 */
    return full * 4 + (length % 3 == 0 ? 0 : 4);
}

size_t cloud_base64_encode(const uint8_t *source, size_t length, char *out, size_t capacity)
{
    if (out == NULL) return 0;
    if (source == NULL && length > 0) return 0;
    const size_t needed = cloud_base64_encoded_length(length);
    if (capacity < needed + 1) return 0;

    size_t offset = 0;
    size_t index = 0;
    while (index + 3 <= length) {
        const uint32_t triple = ((uint32_t)source[index] << 16) |
                                ((uint32_t)source[index + 1] << 8) |
                                (uint32_t)source[index + 2];
        out[offset++] = BASE64_ALPHABET[(triple >> 18) & 0x3F];
        out[offset++] = BASE64_ALPHABET[(triple >> 12) & 0x3F];
        out[offset++] = BASE64_ALPHABET[(triple >> 6) & 0x3F];
        out[offset++] = BASE64_ALPHABET[triple & 0x3F];
        index += 3;
    }
    const size_t rest = length - index;
    if (rest == 1) {
        const uint32_t triple = (uint32_t)source[index] << 16;
        out[offset++] = BASE64_ALPHABET[(triple >> 18) & 0x3F];
        out[offset++] = BASE64_ALPHABET[(triple >> 12) & 0x3F];
        out[offset++] = '=';
        out[offset++] = '=';
    } else if (rest == 2) {
        const uint32_t triple = ((uint32_t)source[index] << 16) |
                                ((uint32_t)source[index + 1] << 8);
        out[offset++] = BASE64_ALPHABET[(triple >> 18) & 0x3F];
        out[offset++] = BASE64_ALPHABET[(triple >> 12) & 0x3F];
        out[offset++] = BASE64_ALPHABET[(triple >> 6) & 0x3F];
        out[offset++] = '=';
    }
    out[offset] = '\0';
    return offset;
}

int cloud_base64_decode(const char *text, size_t length, uint8_t *out, size_t capacity)
{
    if (text == NULL || out == NULL) return -1;
    build_reverse();

    size_t produced = 0;
    uint32_t accumulator = 0;
    uint8_t bits = 0;
    for (size_t index = 0; index < length; ++index) {
        const uint8_t character = (uint8_t)text[index];
        if (character == '\0') break; /* 调用方多给了长度时不要把 NUL 当非法字符 */
        if (character == '\r' || character == '\n' || character == ' ' || character == '\t') continue;
        if (character >= 128) return -1;
        const uint8_t value = s_reverse[character];
        if (value == 0xFE) break; /* '=' 之后的填充位一律忽略 */
        if (value == 0xFF) return -1;
        accumulator = (accumulator << 6) | value;
        bits += 6;
        if (bits >= 8) {
            bits -= 8;
            if (produced >= capacity) return -1;
            out[produced++] = (uint8_t)((accumulator >> bits) & 0xFF);
        }
    }
    return (int)produced;
}
