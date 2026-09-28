#include "app_ui.h"
#include "app_audio.h"
#include "app_button.h"
#include "app_net.h"
#include "app_session.h"

#include "esp_log.h"
#include "esp_system.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"

static const char *TAG = "main";

static void on_btn_short(void *arg)
{
    (void)arg;
    app_session_button_short();
}

static void on_btn_long(void *arg)
{
    (void)arg;
    app_session_button_long();
}

/* 各阶段失败只记日志不 abort：外设缺失/接线反不应导致开机复位循环 */
void app_main(void)
{
    /* 复位原因：1=上电 2=外部引脚 3=软件 4=panic 5/6/7=看门狗 9=欠压 */
    ESP_LOGI(TAG, "reset reason: %d", (int)esp_reset_reason());
    ESP_LOGI(TAG, "stage: boot");

    app_ui_init();
    ESP_LOGI(TAG, "stage: ui ok");

    esp_err_t err = app_audio_init();
    if (err != ESP_OK) {
        ESP_LOGE(TAG, "audio init failed: %s (检查 ES8311 接线/I2S)", esp_err_to_name(err));
    } else {
        ESP_LOGI(TAG, "stage: audio ok");
    }

    err = app_session_init();
    if (err != ESP_OK) {
        ESP_LOGE(TAG, "session init failed: %s", esp_err_to_name(err));
    } else {
        ESP_LOGI(TAG, "stage: session ok");
    }

    err = app_button_init(on_btn_short, on_btn_long, NULL);
    if (err != ESP_OK) {
        ESP_LOGE(TAG, "button init failed: %s", esp_err_to_name(err));
    } else {
        ESP_LOGI(TAG, "stage: button ok");
    }

    err = app_net_init();
    if (err != ESP_OK) {
        ESP_LOGE(TAG, "net init failed: %s", esp_err_to_name(err));
    } else {
        ESP_LOGI(TAG, "stage: net ok");
    }

    ESP_LOGI(TAG, "stage: init done, entering loop");
}
