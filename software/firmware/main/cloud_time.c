#include "cloud_time.h"

#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/time.h>
#include <time.h>

#include "esp_log.h"
#include "esp_sntp.h"
#include "freertos/FreeRTOS.h"
#include "freertos/semphr.h"

static const char *TAG = "cloud_time";

#define CLOUD_TIME_VALID_YEAR 2024

static SemaphoreHandle_t s_lock;
static bool s_started;

/* 周几用中文，直接写进人设提示，比 "Mon" 更自然。 */
static const char *const WEEKDAYS[] = {"周日", "周一", "周二", "周三", "周四", "周五", "周六"};

static void ensure_lock(void)
{
    if (s_lock == NULL) s_lock = xSemaphoreCreateMutex();
}

void cloud_time_start(void)
{
    ensure_lock();
    if (s_lock != NULL && xSemaphoreTake(s_lock, pdMS_TO_TICKS(2000)) != pdTRUE) return;
    /* 时区必须先设：localtime_r 依赖 TZ，SNTP 只给 UTC 秒数。 */
    setenv("TZ", "CST-8", 1);
    tzset();
    if (!s_started) {
        esp_sntp_setoperatingmode(ESP_SNTP_OPMODE_POLL);
        /* 两个国内源：第一个不通时 lwip 会轮询到第二个。
         * 需要 CONFIG_LWIP_SNTP_MAX_SERVERS >= 2。 */
        esp_sntp_setservername(0, "ntp.aliyun.com");
        esp_sntp_setservername(1, "cn.pool.ntp.org");
        esp_sntp_init();
        s_started = true;
        ESP_LOGI(TAG, "SNTP_START servers=ntp.aliyun.com,cn.pool.ntp.org");
    }
    if (s_lock != NULL) xSemaphoreGive(s_lock);
}

bool cloud_time_ready(void)
{
    const time_t now = time(NULL);
    if (now <= 0) return false;
    struct tm local;
    if (localtime_r(&now, &local) == NULL) return false;
    return (local.tm_year + 1900) >= CLOUD_TIME_VALID_YEAR;
}

bool cloud_time_format(char *out, size_t capacity)
{
    if (out == NULL || capacity == 0) return false;
    if (!cloud_time_ready()) {
        snprintf(out, capacity, "unknown");
        return false;
    }
    const time_t now = time(NULL);
    struct tm local;
    if (localtime_r(&now, &local) == NULL) {
        snprintf(out, capacity, "unknown");
        return false;
    }
    const int weekday = local.tm_wday >= 0 && local.tm_wday <= 6 ? local.tm_wday : 0;
    snprintf(out, capacity, "%04d-%02d-%02d %02d:%02d %s", local.tm_year + 1900,
             local.tm_mon + 1, local.tm_mday, local.tm_hour, local.tm_min, WEEKDAYS[weekday]);
    return true;
}

void cloud_time_report(void)
{
    char text[40];
    const bool ok = cloud_time_format(text, sizeof(text));
    int sync_status = 0;
    if (s_started) {
        sync_status = (int)esp_sntp_get_sync_status();
    }
    printf("CLOUD_TIME ready=%d started=%d sync_status=%d now=%s\n", ok ? 1 : 0,
           s_started ? 1 : 0, sync_status, text);
}
