#include "cloud_vision.h"

#include <stdio.h>
#include <string.h>

#include "camera_test.h"
#include "esp_heap_caps.h"
#include "esp_log.h"
#include "esp_timer.h"

static const char *TAG = "cloud_vision";

static uint32_t s_captures;
static uint32_t s_failures;
static uint32_t s_last_bytes;
static uint32_t s_last_ms;

/* 抓拍是同步调用，中途没有“用户取消”这种语义：一轮对话只有几百毫秒，
 * 打断它反而会留下半张图。这里恒返回 false，只是把接口填满。 */
static bool never_cancel(void *context)
{
    (void)context;
    return false;
}

esp_err_t cloud_vision_capture(cloud_vision_frame_t *frame, uint32_t timeout_ms)
{
    if (frame == NULL) return ESP_ERR_INVALID_ARG;
    memset(frame, 0, sizeof(*frame));
    if (timeout_ms == 0) timeout_ms = CLOUD_VISION_TIMEOUT_MS;

    /* 摄像头是独占资源：预览、OTA 抓图、RTC 推流都在抢同一个 SCCB 总线。
     * 拿不到就当这轮没有照片，绝不能阻塞对话。 */
    if (!camera_test_owner_take(timeout_ms)) {
        ESP_LOGW(TAG, "VISION_BUSY");
        s_failures++;
        return ESP_ERR_TIMEOUT;
    }

    const int64_t started = esp_timer_get_time();
    uint8_t *jpeg = NULL;
    size_t length = 0;
    uint16_t width = 0;
    uint16_t height = 0;
    uint32_t fnv1a = 0;
    const esp_err_t err = camera_test_preview_capture_copy(never_cancel, NULL, &jpeg, &length,
                                                           &width, &height, &fnv1a);
    camera_test_owner_give();
    const uint32_t elapsed = (uint32_t)((esp_timer_get_time() - started) / 1000);

    if (err != ESP_OK || jpeg == NULL || length == 0) {
        if (jpeg != NULL) heap_caps_free(jpeg);
        ESP_LOGW(TAG, "VISION_CAPTURE_FAILED rc=%s elapsed_ms=%u", esp_err_to_name(err),
                 (unsigned)elapsed);
        s_failures++;
        return err == ESP_OK ? ESP_ERR_NOT_FOUND : err;
    }
    if (length > CLOUD_VISION_MAX_BYTES) {
        /* 不缩图：JPEG 重编码要整帧解压，S3 上要 100ms+ 且要两块全帧缓冲，
         * 代价比“这轮不带照片”高得多。 */
        ESP_LOGW(TAG, "VISION_TOO_LARGE bytes=%u limit=%u", (unsigned)length,
                 (unsigned)CLOUD_VISION_MAX_BYTES);
        heap_caps_free(jpeg);
        s_failures++;
        return ESP_ERR_INVALID_SIZE;
    }

    frame->jpeg = jpeg;
    frame->length = length;
    frame->width = width;
    frame->height = height;
    frame->capture_ms = elapsed;
    s_captures++;
    s_last_bytes = (uint32_t)length;
    s_last_ms = elapsed;
    ESP_LOGI(TAG, "VISION_OK bytes=%u %ux%u elapsed_ms=%u fnv=%08lx", (unsigned)length,
             (unsigned)width, (unsigned)height, (unsigned)elapsed, (unsigned long)fnv1a);
    return ESP_OK;
}

void cloud_vision_release(cloud_vision_frame_t *frame)
{
    if (frame == NULL) return;
    if (frame->jpeg != NULL) heap_caps_free(frame->jpeg);
    memset(frame, 0, sizeof(*frame));
}

void cloud_vision_report(void)
{
    printf("CLOUD_VISION captures=%u failures=%u last_bytes=%u last_ms=%u limit=%u\n",
           (unsigned)s_captures, (unsigned)s_failures, (unsigned)s_last_bytes,
           (unsigned)s_last_ms, (unsigned)CLOUD_VISION_MAX_BYTES);
}
