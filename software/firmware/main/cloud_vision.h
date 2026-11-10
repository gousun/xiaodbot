#pragma once

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

#include "esp_err.h"

/* 独立模式每轮对话附带的“一眼”。
 *
 * 为什么不是连续视频：一条 320x240 JPEG 约 15~40KB，base64 后翻 1.33 倍，
 * 每轮多传 20~55KB 已经是桌面 Wi-Fi 能接受的极限；连续帧会让 TLS 连接
 * 一直占着内部 RAM，把音频 DMA 挤掉。
 *
 * 上限 48KB 是算出来的：48K * 4/3 = 64K base64，加上人设和历史，
 * 单次请求体稳定落在 100KB 以内，PSRAM 与 MiMo 的请求体上限都还有余量。
 */

#define CLOUD_VISION_MAX_BYTES (48 * 1024)
#define CLOUD_VISION_TIMEOUT_MS 3000

typedef struct {
    uint8_t *jpeg;
    size_t length;
    uint16_t width;
    uint16_t height;
    uint32_t capture_ms;
} cloud_vision_frame_t;

/* 抓一帧到 frame->jpeg（PSRAM，调用方负责 release）。
 * 失败语义：
 *   ESP_ERR_TIMEOUT      摄像头被别的功能占着（预览/OTA/另一轮对话）
 *   ESP_ERR_INVALID_SIZE 帧太大，超过 CLOUD_VISION_MAX_BYTES
 *   ESP_ERR_INVALID_STATE 摄像头没初始化或已 poisoned
 * 失败不是致命错误：调用方应当退化成纯文本回合继续对话。 */
esp_err_t cloud_vision_capture(cloud_vision_frame_t *frame, uint32_t timeout_ms);

/* 释放并清零。空指针安全。 */
void cloud_vision_release(cloud_vision_frame_t *frame);

void cloud_vision_report(void);
