#include "board_pins.h"
#include "board_config.h"
#include "app_button.h"

#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "driver/gpio.h"
#include "esp_timer.h"

#define POLL_MS     10
#define DEBOUNCE_MS 25

static app_button_cb_t s_on_short;
static app_button_cb_t s_on_long;
static void *s_arg;

static bool raw_pressed(void)
{
    int level = gpio_get_level((gpio_num_t)PIN_BUTTON);
#if BUTTON_ACTIVE_LOW
    return level == 0;
#else
    return level == 1;
#endif
}

static void button_task(void *arg)
{
    bool stable = false;
    bool last_raw = false;
    int64_t raw_t0 = 0;
    int64_t press_t0 = 0;
    bool long_fired = false;

    while (1) {
        bool raw = raw_pressed();
        int64_t now = esp_timer_get_time() / 1000;

        if (raw != last_raw) {
            last_raw = raw;
            raw_t0 = now;
        } else if (raw != stable && (now - raw_t0) >= DEBOUNCE_MS) {
            stable = raw;
            if (stable) {
                press_t0 = now;
                long_fired = false;
            } else if (!long_fired && s_on_short) {
                s_on_short(s_arg);
            }
        }

        if (stable && !long_fired && (now - press_t0) >= BUTTON_LONG_MS) {
            long_fired = true;
            if (s_on_long) {
                s_on_long(s_arg);
            }
        }

        vTaskDelay(pdMS_TO_TICKS(POLL_MS));
    }
}

esp_err_t app_button_init(app_button_cb_t on_short, app_button_cb_t on_long, void *arg)
{
    s_on_short = on_short;
    s_on_long = on_long;
    s_arg = arg;

    gpio_config_t cfg = {
        .pin_bit_mask = 1ULL << PIN_BUTTON,
        .mode = GPIO_MODE_INPUT,
        .pull_up_en = GPIO_PULLUP_ENABLE,
        .pull_down_en = GPIO_PULLDOWN_DISABLE,
        .intr_type = GPIO_INTR_DISABLE,
    };
    gpio_config(&cfg);

    /* 回调链(cJSON+OLED+WS)实测在 2KB 栈溢出，给足 6144 */
    BaseType_t ok = xTaskCreate(button_task, "button", 6144, NULL, 8, NULL);
    return ok == pdPASS ? ESP_OK : ESP_ERR_NO_MEM;
}
