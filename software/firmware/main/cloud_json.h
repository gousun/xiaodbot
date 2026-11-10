#pragma once

#include <stdbool.h>
#include <stddef.h>
#include <stdio.h>
#include <string.h>

/* 生成 JSON 字符串内容（不含两侧引号）。
 *
 * 只做三件事：引号/反斜杠转义、把 \n\r\t 折成空格、其余控制字符写成 \u00XX。
 * 不做 UTF-8 校验也不做 NFC 归一化——上游文本要么来自 NVS 里的人设，
 * 要么来自 ASR 返回值，两者都已经是合法 UTF-8，校验只会白白多一次拷贝。
 *
 * 返回写入字节数；容量不足返回 0（调用方按“要么全成要么失败”处理，
 * 截断的 JSON 比失败更糟：服务端会当成正常请求去解析半句话）。
 */
static inline size_t cloud_json_escape(const char *text, size_t length, char *out,
                                       size_t capacity)
{
    if (out == NULL || capacity == 0) return 0;
    size_t offset = 0;
    for (size_t index = 0; index < length; ++index) {
        const unsigned char character = (unsigned char)text[index];
        const char *piece = NULL;
        char control[8];
        if (character == '"') {
            piece = "\\\"";
        } else if (character == '\\') {
            piece = "\\\\";
        } else if (character == '\n' || character == '\r' || character == '\t') {
            piece = " ";
        } else if (character < 0x20) {
            snprintf(control, sizeof(control), "\\u%04x", character);
            piece = control;
        }
        if (piece == NULL) {
            if (offset + 1 >= capacity) return 0;
            out[offset++] = (char)character;
            continue;
        }
        const size_t piece_len = strlen(piece);
        if (offset + piece_len >= capacity) return 0;
        memcpy(out + offset, piece, piece_len);
        offset += piece_len;
    }
    out[offset] = '\0';
    return offset;
}

/* 顺序拼接用的有界写入器。刻意不返回部分写入：
 * 任何一次溢出都把 overflow 钉住，调用方最后统一判一次。 */
typedef struct {
    char *buf;
    size_t capacity;
    size_t length;
    bool overflow;
} cloud_json_writer_t;

static inline void cloud_json_writer_init(cloud_json_writer_t *writer, char *buf, size_t capacity)
{
    writer->buf = buf;
    writer->capacity = capacity;
    writer->length = 0;
    writer->overflow = false;
    if (buf != NULL && capacity > 0) buf[0] = '\0';
}

static inline bool cloud_json_put(cloud_json_writer_t *writer, const char *text, size_t length)
{
    if (writer->overflow || text == NULL) return !writer->overflow;
    if (writer->length + length + 1 > writer->capacity) {
        writer->overflow = true;
        return false;
    }
    memcpy(writer->buf + writer->length, text, length);
    writer->length += length;
    writer->buf[writer->length] = '\0';
    return true;
}

static inline bool cloud_json_puts(cloud_json_writer_t *writer, const char *text)
{
    return cloud_json_put(writer, text, text != NULL ? strlen(text) : 0);
}

/* 带引号的 JSON 字符串值。 */
static inline bool cloud_json_put_string(cloud_json_writer_t *writer, const char *text,
                                         size_t length)
{
    if (writer->overflow) return false;
    if (writer->length + 2 > writer->capacity) {
        writer->overflow = true;
        return false;
    }
    writer->buf[writer->length++] = '"';
    const size_t written = cloud_json_escape(text, length, writer->buf + writer->length,
                                             writer->capacity - writer->length - 1);
    if (written == 0 && length != 0) {
        writer->overflow = true;
        return false;
    }
    writer->length += written;
    if (writer->length + 2 > writer->capacity) {
        writer->overflow = true;
        return false;
    }
    writer->buf[writer->length++] = '"';
    writer->buf[writer->length] = '\0';
    return true;
}

/* 转义后长度上界：每个字节最坏展开成 \u00XX 六个字符。 */
static inline size_t cloud_json_escaped_bound(size_t length)
{
    return length * 6 + 1;
}
