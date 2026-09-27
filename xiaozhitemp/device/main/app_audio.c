#include "board_pins.h"
#include "board_config.h"
#include "app_audio.h"

#include <string.h>
#include "esp_log.h"
#include "esp_check.h"
#include "driver/i2c.h"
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

    i2s_std_config_t std_cfg = {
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
    std_cfg.slot_cfg.slot_mask = I2S_STD_SLOT_BOTH; /* 单声道双槽重复，兼容 ES8311 从模式 */

    ESP_RETURN_ON_ERROR(i2s_channel_init_std_mode(s_tx, &std_cfg), TAG, "tx init");
    ESP_RETURN_ON_ERROR(i2s_channel_init_std_mode(s_rx, &std_cfg), TAG, "rx init");
    ESP_RETURN_ON_ERROR(i2s_channel_enable(s_tx), TAG, "tx enable");
    ESP_RETURN_ON_ERROR(i2s_channel_enable(s_rx), TAG, "rx enable");
    return ESP_OK;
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
    ESP_RETURN_ON_ERROR(es8311_init(s_codec, &clk, ES8311_RESOLUTION_16, ES8311_RESOLUTION_16), TAG, "es8311_init");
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
