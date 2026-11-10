#pragma once

#include <stddef.h>
#include <stdint.h>

/* 云端语音链路要用的两个方向的 base64。
 *
 * 为什么不用 mbedtls 的 base64：Ark TTS 的 PCM 分片是逐条独立编码的，
 * 分片边界不一定落在 3 字节整数倍上，mbedtls_base64_decode 遇到缺省填充
 * 会直接报错，而这里需要“能解就解”。编码侧也一样，我们按 3 字节整数倍
 * 切块，必须能算出精确长度，否则 HTTP Content-Length 会对不上。
 */

/* 输出容量不足时返回 0；否则返回写入的字符数（不含结尾 NUL）。 */
size_t cloud_base64_encode(const uint8_t *source, size_t length, char *out, size_t capacity);

/* 宽松解码：跳过空白与换行，遇到 '=' 视为结束，允许缺省填充。
 * 返回解码出的字节数；输入非法或容量不足返回 -1。 */
int cloud_base64_decode(const char *text, size_t length, uint8_t *out, size_t capacity);

/* 不真正编码，只算 cloud_base64_encode 会写多少个字符（不含结尾 NUL）。 */
size_t cloud_base64_encoded_length(size_t length);
