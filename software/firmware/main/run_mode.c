#include "run_mode.h"

#include <ctype.h>
#include <string.h>

#include "esp_log.h"
#include "freertos/FreeRTOS.h"
#include "freertos/semphr.h"

#include "device_config.h"

static const char *TAG = "run_mode";

static device_run_mode_t s_mode = DEVICE_RUN_MODE_PC;
static SemaphoreHandle_t s_lock;
static void (*s_listener)(device_run_mode_t from, device_run_mode_t to);

static bool equals_ignore_case(const char *left, const char *right)
{
    if (left == NULL || right == NULL) return false;
    while (*left != '\0' && *right != '\0') {
        if (tolower((unsigned char)*left) != tolower((unsigned char)*right)) return false;
        ++left;
        ++right;
    }
    return *left == '\0' && *right == '\0';
}

bool run_mode_parse(const char *text, device_run_mode_t *mode)
{
    if (text == NULL || mode == NULL) return false;
    if (equals_ignore_case(text, "standalone") || equals_ignore_case(text, "independent")) {
        *mode = DEVICE_RUN_MODE_STANDALONE;
        return true;
    }
    if (equals_ignore_case(text, "pc") || equals_ignore_case(text, "ai") ||
        equals_ignore_case(text, "dependent")) {
        *mode = DEVICE_RUN_MODE_PC;
        return true;
    }
    return false;
}

const char *run_mode_name(device_run_mode_t mode)
{
    return mode == DEVICE_RUN_MODE_STANDALONE ? "standalone" : "pc";
}

esp_err_t run_mode_init(void)
{
    if (s_lock == NULL) {
        s_lock = xSemaphoreCreateMutex();
        if (s_lock == NULL) return ESP_ERR_NO_MEM;
    }
    const device_config_t *config = device_config_get();
    const uint8_t stored = config != NULL ? config->run_mode : (uint8_t)DEVICE_RUN_MODE_PC;
    if (xSemaphoreTake(s_lock, portMAX_DELAY) == pdTRUE) {
        s_mode = stored == (uint8_t)DEVICE_RUN_MODE_STANDALONE
                     ? DEVICE_RUN_MODE_STANDALONE : DEVICE_RUN_MODE_PC;
        xSemaphoreGive(s_lock);
    }
    ESP_LOGI(TAG, "RUN_MODE_INIT mode=%s", run_mode_name(s_mode));
    return ESP_OK;
}

device_run_mode_t run_mode_get(void)
{
    if (s_lock == NULL) return s_mode;
    device_run_mode_t mode = s_mode;
    if (xSemaphoreTake(s_lock, portMAX_DELAY) == pdTRUE) {
        mode = s_mode;
        xSemaphoreGive(s_lock);
    }
    return mode;
}

esp_err_t run_mode_set(device_run_mode_t mode, const char *source)
{
    if (mode != DEVICE_RUN_MODE_PC && mode != DEVICE_RUN_MODE_STANDALONE) {
        return ESP_ERR_INVALID_ARG;
    }
    if (s_lock == NULL) {
        s_lock = xSemaphoreCreateMutex();
        if (s_lock == NULL) return ESP_ERR_NO_MEM;
    }
    /* 不在持锁期间做 NVS 写入：run_mode_get() 在音频与唤醒路径上被频繁调用，
     * 不能为了几十毫秒的 flash 写让它等待。 */
    const device_run_mode_t previous = run_mode_get();
    if (previous == mode) return ESP_OK;
    const esp_err_t err = device_config_update_run_mode(mode);
    if (err != ESP_OK) {
        ESP_LOGW(TAG, "RUN_MODE_SET rejected mode=%s error=%s", run_mode_name(mode),
                 esp_err_to_name(err));
        return err;
    }
    void (*listener)(device_run_mode_t, device_run_mode_t) = NULL;
    if (xSemaphoreTake(s_lock, portMAX_DELAY) == pdTRUE) {
        s_mode = mode;
        listener = s_listener;
        xSemaphoreGive(s_lock);
    }
    ESP_LOGI(TAG, "RUN_MODE_SET from=%s to=%s source=%s", run_mode_name(previous),
             run_mode_name(mode), source != NULL ? source : "unknown");
    if (listener != NULL) listener(previous, mode);
    return ESP_OK;
}

void run_mode_set_listener(void (*listener)(device_run_mode_t from, device_run_mode_t to))
{
    if (s_lock == NULL) {
        s_lock = xSemaphoreCreateMutex();
        if (s_lock == NULL) return;
    }
    if (xSemaphoreTake(s_lock, portMAX_DELAY) != pdTRUE) return;
    s_listener = listener;
    xSemaphoreGive(s_lock);
}
