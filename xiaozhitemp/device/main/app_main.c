#include "app_ui.h"
#include "app_audio.h"
#include "app_button.h"
#include "app_net.h"
#include "app_session.h"

#include "esp_log.h"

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

void app_main(void)
{
    ESP_LOGI(TAG, "xiaozhi device boot");

    app_ui_init();
    ESP_ERROR_CHECK(app_audio_init());
    ESP_ERROR_CHECK(app_session_init());
    ESP_ERROR_CHECK(app_button_init(on_btn_short, on_btn_long, NULL));
    ESP_ERROR_CHECK(app_net_init());
}
