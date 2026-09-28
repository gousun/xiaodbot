#include "board_pins.h"
#include "board_config.h"
#include "app_audio.h"

#include <string.h>
#include "esp_log.h"
#include "esp_check.h"
#include "driver/i2c.h"
#include "driver/gpio.h"
#include "driver/i2s_std.h"
#include "es8311.h"

static const char *TAG = "audio";

#define ES8311_I2C_PORT     I2C_NUM_1
#define ES8311_I2C_ADDR     ES8311_ADDRESS_0
#define ES8311_MCLK_HZ      (AUDIO_SAMPLE_RATE * 256)  /* 4.096 MHz */

static i2s_chan_handle_t s_tx;
static i2s_chan_handle_t s_rx;
static es8311_handle_t s_codec;

static esp_err_t codec_i2c_init(void)
{
    i2c_config_t conf = {
        .mode = I2C_MODE_MASTER,
        .sda_io_num = PIN_ES8311_SDA,
        .scl_io_num = PIN_ES8311_SCL,
        .sda_pullup_en = GPIO_PULLUP_ENABLE,
        .scl_pullup_en = GPIO_PULLUP_ENABLE,
        .master.clk_speed = 100000,
        .clk_flags = 0,
    };
    ESP_RETURN_ON_ERROR(i2c_param_config(ES8311_I2C_PORT, &conf), TAG, "i2c_param_config");
    return i2c_driver_install(ES8311_I2C_PORT, conf.mode, 0, 0, 0);
}

static esp_err_t i2s_init_duplex(void)
{
    i2s_chan_config_t chan_cfg = I2S_CHANNEL_DEFAULT_CONFIG(I2S_NUM_0, I2S_ROLE_MASTER);
    chan_cfg.auto_clear = true;
    ESP_RETURN_ON_ERROR(i2s_new_channel(&chan_cfg, &s_tx, &s_rx), TAG, "i2s_new_channel");

    i2s_std_config_t base_cfg = {
        .clk_cfg = I2S_STD_CLK_DEFAULT_CONFIG(AUDIO_SAMPLE_RATE),
        .slot_cfg = I2S_STD_PHILIPS_SLOT_DEFAULT_CONFIG(I2S_DATA_BIT_WIDTH_16BIT, I2S_SLOT_MODE_MONO),
        .gpio_cfg = {
            .mclk = PIN_I2S_MCLK,
            .bclk = PIN_I2S_BCLK,
            .ws = PIN_I2S_WS,
            .dout = PIN_I2S_D0,
            .din = PIN_I2S_D1,
        },
    };

    /* TX: 双槽发送同一份单声道数据，codec 任意声道都能放 */
    i2s_std_config_t cfg_tx = base_cfg;
    cfg_tx.slot_cfg.slot_mask = I2S_STD_SLOT_BOTH;

    /* RX: 只收左槽。ES8311 两个槽输出相同数据，SLOT_BOTH 会把每个样本
       收两遍（实测 ratio=2.0、相邻样本 100% 相等），语速拉长一倍导致
       ASR 严重失真。 */
    i2s_std_config_t cfg_rx = base_cfg;
    cfg_rx.slot_cfg.slot_mask = I2S_STD_SLOT_LEFT;

    ESP_RETURN_ON_ERROR(i2s_channel_init_std_mode(s_tx, &cfg_tx), TAG, "tx init");
    ESP_RETURN_ON_ERROR(i2s_channel_init_std_mode(s_rx, &cfg_rx), TAG, "rx init");
    ESP_RETURN_ON_ERROR(i2s_channel_enable(s_tx), TAG, "tx enable");
    ESP_RETURN_ON_ERROR(i2s_channel_enable(s_rx), TAG, "rx enable");
    return ESP_OK;
}

/* 扫描指定 I2C 口上应答的 7 位地址，仅在 codec 初始化失败时调用。
   部分总线状态下 i2c_master_cmd_begin 可能不返回，调用方用独立任务 + 超时兜底。 */
static void i2c_scan(i2c_port_t port, const char *name)
{
    ESP_LOGW(TAG, "i2c scan %s: begin", name);
    int found = 0;
    for (int addr = 0x08; addr < 0x78; addr++) {
        i2c_cmd_handle_t cmd = i2c_cmd_link_create();
        i2c_master_start(cmd);
        i2c_master_write_byte(cmd, (uint8_t)(addr << 1) | I2C_MASTER_WRITE, true);
        i2c_master_stop(cmd);
        esp_err_t e = i2c_master_cmd_begin(port, cmd, pdMS_TO_TICKS(20));
        i2c_cmd_link_delete(cmd);
        if (e == ESP_OK) {
            ESP_LOGW(TAG, "i2c scan %s: device at 0x%02X", name, addr);
            found++;
        } else if (addr == 0x08) {
            ESP_LOGW(TAG, "i2c scan %s: first cmd err=%d", name, e);
        }
    }
    ESP_LOGW(TAG, "i2c scan %s: done, %d device(s)", name, found);
}

typedef struct {
    i2c_port_t port;
    const char *name;
    volatile bool done;
} scan_task_ctx_t;

static void i2c_scan_task(void *arg)
{
    scan_task_ctx_t *ctx = (scan_task_ctx_t *)arg;
    i2c_scan(ctx->port, ctx->name);
    ctx->done = true;
    vTaskDelete(NULL);
}

/* 跑两个总线的扫描；单个总线卡死最多等 4s 就放弃，保证开机继续 */
static void i2c_scan_both(void)
{
    static const struct { i2c_port_t port; const char *name; } buses[] = {
        { ES8311_I2C_PORT, "ES8311(17/16)" },
        { I2C_NUM_0, "OLED(10/9)" },
    };
    for (size_t i = 0; i < sizeof(buses) / sizeof(buses[0]); i++) {
        scan_task_ctx_t ctx = { .port = buses[i].port, .name = buses[i].name, .done = false };
        if (xTaskCreate(i2c_scan_task, "i2cscan", 4096, &ctx, 5, NULL) != pdPASS) {
            ESP_LOGW(TAG, "i2c scan %s: task create failed", ctx.name);
            continue;
        }
        for (int wait = 0; wait < 40 && !ctx.done; wait++) {
            vTaskDelay(pdMS_TO_TICKS(100));
        }
        if (!ctx.done) {
            ESP_LOGW(TAG, "i2c scan %s: HUNG (abandoning this bus)", ctx.name);
            /* 卡死任务残留，但它不再持有执行权；后续不复用该口做传输 */
        }
    }
}

/* 扫描失败后采样引脚电平：200/200=被拉高(有上拉/空闲)，0=被拉低(短地或器件拉住)，
   中间值=悬空(缺上拉)。给硬件排查用。 */
static void i2c_pin_diag(void)
{
    gpio_config_t in = {
        .pin_bit_mask = (1ULL << PIN_ES8311_SDA) | (1ULL << PIN_ES8311_SCL),
        .mode = GPIO_MODE_INPUT,
        .pull_up_en = GPIO_PULLUP_DISABLE,
        .pull_down_en = GPIO_PULLDOWN_DISABLE,
        .intr_type = GPIO_INTR_DISABLE,
    };
    gpio_config(&in);

    int sda_hi = 0, scl_hi = 0;
    for (int i = 0; i < 200; i++) {
        if (gpio_get_level(PIN_ES8311_SDA)) sda_hi++;
        if (gpio_get_level(PIN_ES8311_SCL)) scl_hi++;
        for (volatile int d = 0; d < 200; d++) { }
    }
    ESP_LOGW(TAG, "pin diag: SDA(GPIO%d) high %d/200, SCL(GPIO%d) high %d/200",
             PIN_ES8311_SDA, sda_hi, PIN_ES8311_SCL, scl_hi);
    if (sda_hi >= 199 && scl_hi >= 199) {
        ESP_LOGW(TAG, "pin diag: 两线均空闲高电平 -> 上拉正常，但无设备应答（检查接线/地址/供电）");
    } else if (sda_hi == 0 || scl_hi == 0) {
        ESP_LOGW(TAG, "pin diag: 有引脚被拉低 -> 检查是否接错到 GND 或器件未上电");
    } else {
        ESP_LOGW(TAG, "pin diag: 电平抖动 -> 总线悬空，缺上拉电阻或线未接好");
    }
}

esp_err_t app_audio_init(void)
{
    ESP_RETURN_ON_ERROR(codec_i2c_init(), TAG, "codec i2c");

    s_codec = es8311_create(ES8311_I2C_PORT, ES8311_I2C_ADDR);
    ESP_RETURN_ON_FALSE(s_codec != NULL, ESP_ERR_NO_MEM, TAG, "es8311_create");

    es8311_clock_config_t clk = {
        .mclk_inverted = false,
        .sclk_inverted = false,
        .mclk_from_mclk_pin = true,
        .mclk_frequency = ES8311_MCLK_HZ,
        .sample_frequency = AUDIO_SAMPLE_RATE,
    };
    esp_err_t init_err = es8311_init(s_codec, &clk, ES8311_RESOLUTION_16, ES8311_RESOLUTION_16);
    if (init_err != ESP_OK) {
        /* 诊断：总线上到底有谁应答（OLED 口 I2C_NUM_0 的驱动已由 UI 装好） */
        i2c_scan_both();
        i2c_pin_diag();
        ESP_RETURN_ON_ERROR(init_err, TAG, "es8311_init");
    }
    es8311_microphone_config(s_codec, false);
    es8311_microphone_gain_set(s_codec, ES8311_MIC_GAIN_24DB);
    es8311_voice_volume_set(s_codec, 80, NULL);
    es8311_voice_mute(s_codec, false);

    ESP_RETURN_ON_ERROR(i2s_init_duplex(), TAG, "i2s");
    ESP_LOGI(TAG, "audio up: %dHz mclk=%dHz", AUDIO_SAMPLE_RATE, ES8311_MCLK_HZ);
    return ESP_OK;
}

esp_err_t app_audio_record_read(int16_t *buf, size_t samples, size_t *out_read, int timeout_ms)
{
    size_t bytes = 0;
    esp_err_t err = i2s_channel_read(s_rx, buf, samples * sizeof(int16_t), &bytes,
                                     pdMS_TO_TICKS(timeout_ms > 0 ? timeout_ms : 1000));
    if (out_read) {
        *out_read = bytes / sizeof(int16_t);
    }
    return err;
}

esp_err_t app_audio_play(const int16_t *buf, size_t samples)
{
    size_t bytes = 0;
    return i2s_channel_write(s_tx, buf, samples * sizeof(int16_t), &bytes, pdMS_TO_TICKS(1000));
}

esp_err_t app_audio_play_clear(void)
{
    if (s_tx) {
        i2s_channel_disable(s_tx);
        i2s_channel_enable(s_tx); /* auto_clear 清空残留 */
    }
    return ESP_OK;
}

esp_err_t app_audio_mic_set_gain(int db)
{
    es8311_mic_gain_t g = ES8311_MIC_GAIN_0DB + (db / 6);
    if (g > ES8311_MIC_GAIN_MAX) g = ES8311_MIC_GAIN_MAX;
    return es8311_microphone_gain_set(s_codec, g);
}

esp_err_t app_audio_speaker_set_volume(int pct)
{
    return es8311_voice_volume_set(s_codec, pct, NULL);
}
