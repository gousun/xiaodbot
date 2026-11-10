#include "audio_test.h"

#include <math.h>
#include <inttypes.h>
#include <stdbool.h>
#include <stdatomic.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include "driver/i2s_std.h"
#include "driver/gpio.h"
#include "esp_codec_dev.h"
#include "esp_codec_dev_defaults.h"
#include "esp_heap_caps.h"
#include "esp_psram.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "hardware_config.h"
#include "task_layout.h"

#define AUDIO_I2S_PORT          I2S_NUM_0
#define AUDIO_MCLK_MULTIPLE     256
#define AUDIO_CODEC_ADDR_8BIT   0x30
#define AUDIO_CODEC_VOLUME_DEFAULT 50
#define AUDIO_MIC_GAIN_DB       25.0f
#define AUDIO_IO_TIMEOUT_MS    100u
#define AUDIO_IO_CHUNK_BYTES    1024u
#define AUDIO_DRAIN_BYTES       4096u
#define AUDIO_LOOP_TX_STACK     3072u
#define AUDIO_LOOP_WAIT_MS      100u

#define AUDIO_FRAME_BYTES       (2u * sizeof(int16_t))
#define AUDIO_RECORD_FRAMES     ((size_t)AUDIO_SAMPLE_RATE * AUDIO_RECORD_SECONDS)
#define AUDIO_RECORD_BYTES      (AUDIO_RECORD_FRAMES * AUDIO_FRAME_BYTES)

typedef struct {
    double dc;
    double rms;
    int peak;
    size_t clipping;
    size_t zero;
} channel_stats_t;

typedef enum {
    AUDIO_STATE_UNINITIALIZED,
    AUDIO_STATE_READY,
    AUDIO_STATE_FAILED,
} audio_state_t;

static audio_state_t s_state;
static esp_err_t s_init_error = ESP_ERR_INVALID_STATE;
static bool s_operation_active;
static bool s_record_valid;
static const char *s_capture_source = "none";
static uint8_t *s_pcm;
static size_t s_pcm_bytes;
static const char *s_pcm_memory = "not_allocated";
static channel_stats_t s_stats[2];

static i2s_chan_handle_t s_tx;
static i2s_chan_handle_t s_rx;
static bool s_tx_enabled;
static bool s_rx_enabled;
static bool s_codec_open;
static esp_codec_dev_handle_t s_codec_dev;
static const audio_codec_if_t *s_codec_if;
static const audio_codec_data_if_t *s_data_if;
static const audio_codec_ctrl_if_t *s_ctrl_if;
static const audio_codec_gpio_if_t *s_gpio_if;
static _Atomic int s_desired_output_volume = AUDIO_CODEC_VOLUME_DEFAULT;
static int s_applied_output_volume = -1;

static void calculate_stats(const int16_t *pcm, size_t frames, channel_stats_t out[2]);
static void print_stats(void);
static esp_err_t write_trailing_silence(void);

static esp_err_t apply_output_volume(void)
{
    // Codec writes are serialized through the audio operation owner; HTTP only updates the atomic target.
    const int desired = atomic_load_explicit(&s_desired_output_volume, memory_order_acquire);
    if (desired == s_applied_output_volume) return ESP_OK;
    if (s_codec_dev == NULL) return ESP_FAIL;
    if (desired == 0) {
        if (esp_codec_dev_set_out_mute(s_codec_dev, true) != ESP_CODEC_DEV_OK) return ESP_FAIL;
        if (esp_codec_dev_set_out_vol(s_codec_dev, 0) != ESP_CODEC_DEV_OK) return ESP_FAIL;
    } else {
        if (esp_codec_dev_set_out_vol(s_codec_dev, desired) != ESP_CODEC_DEV_OK) return ESP_FAIL;
        if (esp_codec_dev_set_out_mute(s_codec_dev, false) != ESP_CODEC_DEV_OK) return ESP_FAIL;
    }
    s_applied_output_volume = desired;
    return ESP_OK;
}

esp_err_t audio_test_set_output_volume(int volume)
{
    if (volume < 0 || volume > 100) return ESP_ERR_INVALID_ARG;
    atomic_store_explicit(&s_desired_output_volume, volume, memory_order_release);
    return ESP_OK;
}

int audio_test_get_output_volume(void)
{
    return atomic_load_explicit(&s_desired_output_volume, memory_order_acquire);
}

static uint8_t *allocate_recording_buffer(const char *operation_name)
{
    const bool psram_ready = esp_psram_is_initialized();
    uint8_t *recording = NULL;
    if (psram_ready) {
        recording = heap_caps_malloc(AUDIO_RECORD_BYTES,
                                     MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);
        if (recording) {
            s_pcm_memory = "psram";
            printf("AUDIO_MEMORY status=READY operation=%s buffer=psram bytes=%u psram_size=%u\n",
                   operation_name, (unsigned)AUDIO_RECORD_BYTES,
                   (unsigned)esp_psram_get_size());
            return recording;
        }
    }

    recording = heap_caps_malloc(AUDIO_RECORD_BYTES,
                                 MALLOC_CAP_INTERNAL | MALLOC_CAP_8BIT);
    if (recording) {
        s_pcm_memory = "internal_fallback";
        printf("AUDIO_MEMORY status=READY operation=%s buffer=internal_fallback bytes=%u psram=%s\n",
               operation_name, (unsigned)AUDIO_RECORD_BYTES,
               psram_ready ? "available_allocation_failed" : "unavailable");
        return recording;
    }

    s_pcm_memory = "unavailable";
    printf("AUDIO_MEMORY status=ERROR operation=%s reason=no_record_buffer bytes=%u psram=%s free_internal=%u free_psram=%u\n",
           operation_name, (unsigned)AUDIO_RECORD_BYTES,
           psram_ready ? "available" : "unavailable",
           (unsigned)heap_caps_get_free_size(MALLOC_CAP_INTERNAL | MALLOC_CAP_8BIT),
           (unsigned)heap_caps_get_free_size(MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT));
    return NULL;
}

static void release_resources(void)
{
    if (s_codec_open && s_codec_dev) {
        (void)esp_codec_dev_close(s_codec_dev);
        s_codec_open = false;
    }
    if (s_codec_dev) {
        esp_codec_dev_delete(s_codec_dev);
        s_codec_dev = NULL;
    }
    if (s_codec_if) {
        audio_codec_delete_codec_if(s_codec_if);
        s_codec_if = NULL;
    }
    if (s_data_if) {
        audio_codec_delete_data_if(s_data_if);
        s_data_if = NULL;
    }
    if (s_ctrl_if) {
        audio_codec_delete_ctrl_if(s_ctrl_if);
        s_ctrl_if = NULL;
    }
    if (s_gpio_if) {
        audio_codec_delete_gpio_if(s_gpio_if);
        s_gpio_if = NULL;
    }
    if (s_rx) {
        if (s_rx_enabled) {
            (void)i2s_channel_disable(s_rx);
            s_rx_enabled = false;
        }
        (void)i2s_del_channel(s_rx);
        s_rx = NULL;
    }
    if (s_tx) {
        if (s_tx_enabled) {
            (void)i2s_channel_disable(s_tx);
            s_tx_enabled = false;
        }
        (void)i2s_del_channel(s_tx);
        s_tx = NULL;
    }
}

static esp_err_t init_i2s(void)
{
    i2s_chan_config_t chan_cfg = I2S_CHANNEL_DEFAULT_CONFIG(AUDIO_I2S_PORT,
                                                             I2S_ROLE_MASTER);
    chan_cfg.auto_clear = true;
    esp_err_t err = i2s_new_channel(&chan_cfg, &s_tx, &s_rx);
    if (err != ESP_OK) {
        return err;
    }

    i2s_std_config_t std_cfg = {
        .clk_cfg = I2S_STD_CLK_DEFAULT_CONFIG(AUDIO_SAMPLE_RATE),
        .slot_cfg = I2S_STD_PHILIPS_SLOT_DEFAULT_CONFIG(I2S_DATA_BIT_WIDTH_16BIT,
                                                        I2S_SLOT_MODE_STEREO),
        .gpio_cfg = {
            .mclk = AUDIO_MCLK_GPIO,
            .bclk = AUDIO_BCLK_GPIO,
            .ws = AUDIO_WS_GPIO,
            .dout = AUDIO_DOUT_GPIO,
            .din = AUDIO_DIN_GPIO,
            .invert_flags = {
                .mclk_inv = false,
                .bclk_inv = false,
                .ws_inv = false,
            },
        },
    };
    std_cfg.clk_cfg.mclk_multiple = AUDIO_MCLK_MULTIPLE;

    err = i2s_channel_init_std_mode(s_tx, &std_cfg);
    if (err != ESP_OK) {
        return err;
    }
    err = i2s_channel_init_std_mode(s_rx, &std_cfg);
    if (err != ESP_OK) {
        return err;
    }
    err = i2s_channel_enable(s_tx);
    if (err != ESP_OK) {
        return err;
    }
    s_tx_enabled = true;
    err = i2s_channel_enable(s_rx);
    if (err != ESP_OK) {
        return err;
    }
    s_rx_enabled = true;
    return ESP_OK;
}

static esp_err_t init_codec(i2c_master_bus_handle_t bus)
{
    audio_codec_i2c_cfg_t i2c_cfg = {
        .port = I2C_NUM_0,
        .addr = AUDIO_CODEC_ADDR_8BIT,
        .bus_handle = bus,
    };
    s_ctrl_if = audio_codec_new_i2c_ctrl(&i2c_cfg);
    if (!s_ctrl_if) {
        return ESP_ERR_NO_MEM;
    }

    audio_codec_i2s_cfg_t i2s_cfg = {
        .port = AUDIO_I2S_PORT,
        .rx_handle = s_rx,
        .tx_handle = s_tx,
    };
    s_data_if = audio_codec_new_i2s_data(&i2s_cfg);
    if (!s_data_if) {
        return ESP_ERR_NO_MEM;
    }
    s_gpio_if = audio_codec_new_gpio();
    if (!s_gpio_if) {
        return ESP_ERR_NO_MEM;
    }

    es8311_codec_cfg_t codec_cfg = {
        .ctrl_if = s_ctrl_if,
        .gpio_if = s_gpio_if,
        .codec_mode = ESP_CODEC_DEV_WORK_MODE_BOTH,
        .master_mode = false,
        .use_mclk = true,
        .no_dac_ref = false,
        .pa_pin = -1,
        .pa_reverted = false,
        .hw_gain = {
            .pa_voltage = 5.0,
            .codec_dac_voltage = 3.3,
        },
        .mclk_div = AUDIO_MCLK_MULTIPLE,
    };
    s_codec_if = es8311_codec_new(&codec_cfg);
    if (!s_codec_if) {
        return ESP_ERR_NO_MEM;
    }

    esp_codec_dev_cfg_t dev_cfg = {
        .dev_type = ESP_CODEC_DEV_TYPE_IN_OUT,
        .codec_if = s_codec_if,
        .data_if = s_data_if,
    };
    s_codec_dev = esp_codec_dev_new(&dev_cfg);
    if (!s_codec_dev) {
        return ESP_ERR_NO_MEM;
    }

    esp_codec_dev_sample_info_t sample_cfg = {
        .bits_per_sample = I2S_DATA_BIT_WIDTH_16BIT,
        .channel = 2,
        .channel_mask = 0x03,
        .sample_rate = AUDIO_SAMPLE_RATE,
        .mclk_multiple = AUDIO_MCLK_MULTIPLE,
    };
    if (esp_codec_dev_open(s_codec_dev, &sample_cfg) != ESP_CODEC_DEV_OK) {
        return ESP_FAIL;
    }
    s_codec_open = true;
    s_applied_output_volume = -1;
    if (apply_output_volume() != ESP_OK) return ESP_FAIL;
    if (esp_codec_dev_set_in_gain(s_codec_dev, AUDIO_MIC_GAIN_DB) != ESP_CODEC_DEV_OK) {
        return ESP_FAIL;
    }
    return ESP_OK;
}

esp_err_t audio_test_init(i2c_master_bus_handle_t bus)
{
    if (!bus) {
        return ESP_ERR_INVALID_ARG;
    }
    if (s_state == AUDIO_STATE_READY) {
        return ESP_OK;
    }
    if (s_state == AUDIO_STATE_FAILED) {
        return s_init_error;
    }

    esp_err_t err = init_i2s();
    if (err == ESP_OK) {
        err = init_codec(bus);
    }
    if (err != ESP_OK) {
        printf("AUDIO_INIT status=ERROR error=%s\n", esp_err_to_name(err));
        release_resources();
        s_init_error = err;
        s_state = AUDIO_STATE_FAILED;
        return err;
    }

    s_init_error = ESP_OK;
    s_state = AUDIO_STATE_READY;
    printf("AUDIO_INIT status=READY rate=%d channels=2 bits=16 mclk=%d pa_pin=-1\n",
           AUDIO_SAMPLE_RATE, AUDIO_SAMPLE_RATE * AUDIO_MCLK_MULTIPLE);
    return ESP_OK;
}

static bool begin_operation(const char *name)
{
    if (s_state != AUDIO_STATE_READY) {
        printf("AUDIO_%s status=ERROR reason=unavailable\n", name);
        return false;
    }
    if (s_operation_active) {
        printf("AUDIO_%s status=ERROR reason=busy\n", name);
        return false;
    }
    s_operation_active = true;
    return true;
}

static bool is_cancelled(void)
{
    return diagnostics_cancelled();
}

static esp_err_t write_all(const void *data, size_t length, bool check_cancel)
{
    const uint8_t *bytes = data;
    size_t offset = 0;
    while (offset < length) {
        if (check_cancel && is_cancelled()) {
            return ESP_ERR_INVALID_STATE;
        }
        const esp_err_t volume_err = apply_output_volume();
        if (volume_err != ESP_OK) return volume_err;
        size_t request = length - offset;
        if (request > AUDIO_IO_CHUNK_BYTES) {
            request = AUDIO_IO_CHUNK_BYTES;
        }
        size_t written = 0;
        esp_err_t err = i2s_channel_write(s_tx, bytes + offset, request, &written,
                                          AUDIO_IO_TIMEOUT_MS);
        if (err != ESP_OK) {
            return err;
        }
        if (written == 0 || written > request) {
            return ESP_FAIL;
        }
        offset += written;
    }
    return ESP_OK;
}

static bool operation_cancelled(audio_test_cancel_fn_t cancelled, void *context)
{
    return cancelled != NULL && cancelled(context);
}

esp_err_t audio_test_capture_mono(uint8_t *pcm, size_t pcm_bytes,
                                  audio_test_cancel_fn_t cancelled,
                                  void *cancel_context)
{
    if (pcm == NULL || pcm_bytes == 0 || (pcm_bytes % sizeof(int16_t)) != 0) {
        return ESP_ERR_INVALID_ARG;
    }
    if (s_state != AUDIO_STATE_READY || s_rx == NULL) return ESP_ERR_INVALID_STATE;
    if (s_operation_active) return ESP_ERR_INVALID_STATE;
    s_operation_active = true;

    int16_t interleaved[AUDIO_IO_CHUNK_BYTES / sizeof(int16_t)];
    size_t output_frames = 0;
    const size_t total_frames = pcm_bytes / sizeof(int16_t);
    int selected_channel = -1;
    esp_err_t err = ESP_OK;
    if (s_rx_enabled) {
        err = i2s_channel_disable(s_rx);
        if (err == ESP_OK) s_rx_enabled = false;
    }
    if (err == ESP_OK) {
        err = i2s_channel_enable(s_rx);
        if (err == ESP_OK) s_rx_enabled = true;
    }
    while (output_frames < total_frames) {
        if (err != ESP_OK) break;
        if (operation_cancelled(cancelled, cancel_context)) {
            err = ESP_ERR_INVALID_STATE;
            break;
        }
        size_t frames = total_frames - output_frames;
        if (frames > (sizeof(interleaved) / sizeof(interleaved[0]) / 2)) {
            frames = sizeof(interleaved) / sizeof(interleaved[0]) / 2;
        }
        const size_t requested_bytes = frames * AUDIO_FRAME_BYTES;
        size_t received_bytes = 0;
        err = i2s_channel_read(s_rx, interleaved, requested_bytes, &received_bytes,
                               AUDIO_IO_TIMEOUT_MS);
        if (err != ESP_OK) break;
        if (received_bytes == 0 || received_bytes > requested_bytes ||
            (received_bytes % AUDIO_FRAME_BYTES) != 0) {
            err = ESP_FAIL;
            break;
        }
        const size_t received_frames = received_bytes / AUDIO_FRAME_BYTES;
        if (selected_channel < 0) {
            uint64_t energy[2] = {0, 0};
            for (size_t i = 0; i < received_frames; ++i) {
                const int32_t left = interleaved[i * 2];
                const int32_t right = interleaved[i * 2 + 1];
                energy[0] += (uint64_t)(left * left);
                energy[1] += (uint64_t)(right * right);
            }
            /* RX may restart with a silent block. Do not lock the input slot
             * from a zero-energy tie; a later block can reveal the active
             * ADC slot. Until then, preserve silence in the mono output. */
            if (energy[0] != 0 || energy[1] != 0) {
                selected_channel = energy[1] > energy[0] ? 1 : 0;
            }
        }
        int16_t *mono = (int16_t *)pcm;
        for (size_t i = 0; i < received_frames; ++i) {
            mono[output_frames + i] = selected_channel >= 0
                                          ? interleaved[i * 2 + (size_t)selected_channel]
                                          : 0;
        }
        output_frames += received_frames;
    }
    if (err == ESP_OK && operation_cancelled(cancelled, cancel_context)) {
        err = ESP_ERR_INVALID_STATE;
    }
    s_operation_active = false;
    return err;
}

esp_err_t audio_test_capture_mono_stream(uint32_t duration_ms,
                                         audio_test_pcm_sink_fn_t sink,
                                         void *sink_context,
                                         audio_test_cancel_fn_t cancelled,
                                         void *cancel_context)
{
    return audio_test_capture_mono_stream_auto(duration_ms, sink, sink_context,
                                                NULL, NULL, cancelled,
                                                cancel_context);
}

esp_err_t audio_test_capture_mono_stream_auto(uint32_t duration_ms,
                                              audio_test_pcm_sink_fn_t sink,
                                              void *sink_context,
                                              audio_test_stop_fn_t stop,
                                              void *stop_context,
                                              audio_test_cancel_fn_t cancelled,
                                              void *cancel_context)
{
    if (duration_ms == 0 || duration_ms > 20000U || sink == NULL) {
        return ESP_ERR_INVALID_ARG;
    }
    if (s_state != AUDIO_STATE_READY || s_rx == NULL) return ESP_ERR_INVALID_STATE;
    if (s_operation_active) return ESP_ERR_INVALID_STATE;
    s_operation_active = true;

    int16_t interleaved[AUDIO_IO_CHUNK_BYTES / sizeof(int16_t)];
    int16_t mono[AUDIO_IO_CHUNK_BYTES / AUDIO_FRAME_BYTES];
    const size_t total_frames = ((size_t)AUDIO_SAMPLE_RATE * duration_ms) / 1000U;
    size_t output_frames = 0;
    int selected_channel = -1;
    esp_err_t err = ESP_OK;
    if (s_rx_enabled) {
        err = i2s_channel_disable(s_rx);
        if (err == ESP_OK) s_rx_enabled = false;
    }
    if (err == ESP_OK) {
        err = i2s_channel_enable(s_rx);
        if (err == ESP_OK) s_rx_enabled = true;
    }
    while (err == ESP_OK && output_frames < total_frames) {
        if (operation_cancelled(cancelled, cancel_context)) {
            err = ESP_ERR_INVALID_STATE;
            break;
        }
        if (stop != NULL && stop(stop_context)) break;
        size_t frames = total_frames - output_frames;
        if (frames > (sizeof(interleaved) / sizeof(interleaved[0]) / 2U)) {
            frames = sizeof(interleaved) / sizeof(interleaved[0]) / 2U;
        }
        const size_t requested_bytes = frames * AUDIO_FRAME_BYTES;
        size_t received_bytes = 0;
        err = i2s_channel_read(s_rx, interleaved, requested_bytes, &received_bytes,
                               AUDIO_IO_TIMEOUT_MS);
        if (err != ESP_OK) break;
        if (received_bytes == 0 || received_bytes > requested_bytes ||
            (received_bytes % AUDIO_FRAME_BYTES) != 0) {
            err = ESP_FAIL;
            break;
        }
        const size_t received_frames = received_bytes / AUDIO_FRAME_BYTES;
        if (selected_channel < 0) {
            uint64_t energy[2] = {0, 0};
            for (size_t i = 0; i < received_frames; ++i) {
                const int32_t left = interleaved[i * 2];
                const int32_t right = interleaved[i * 2 + 1];
                energy[0] += (uint64_t)(left * left);
                energy[1] += (uint64_t)(right * right);
            }
            if (energy[0] != 0 || energy[1] != 0) {
                selected_channel = energy[1] > energy[0] ? 1 : 0;
            }
        }
        for (size_t i = 0; i < received_frames; ++i) {
            mono[i] = selected_channel >= 0
                          ? interleaved[i * 2 + (size_t)selected_channel]
                          : 0;
        }
        err = sink((const uint8_t *)mono, received_frames * sizeof(mono[0]),
                   sink_context);
        output_frames += received_frames;
    }
    if (err == ESP_OK && operation_cancelled(cancelled, cancel_context)) {
        err = ESP_ERR_INVALID_STATE;
    }
    s_operation_active = false;
    return err;
}

esp_err_t audio_test_play_mono(const uint8_t *pcm, size_t pcm_bytes,
                               audio_test_cancel_fn_t cancelled,
                               void *cancel_context)
{
    if (pcm == NULL || pcm_bytes == 0 || (pcm_bytes % sizeof(int16_t)) != 0) {
        return ESP_ERR_INVALID_ARG;
    }
    if (s_state != AUDIO_STATE_READY || s_tx == NULL) return ESP_ERR_INVALID_STATE;
    if (s_operation_active) return ESP_ERR_INVALID_STATE;
    s_operation_active = true;

    const int16_t *mono = (const int16_t *)pcm;
    const size_t total_frames = pcm_bytes / sizeof(int16_t);
    const size_t frames_per_chunk = AUDIO_IO_CHUNK_BYTES / AUDIO_FRAME_BYTES;
    int16_t interleaved[AUDIO_IO_CHUNK_BYTES / sizeof(int16_t)];
    size_t first_frame = 0;
    esp_err_t err = ESP_OK;
    while (first_frame < total_frames) {
        if (operation_cancelled(cancelled, cancel_context)) {
            err = ESP_ERR_INVALID_STATE;
            break;
        }
        size_t frames = total_frames - first_frame;
        if (frames > frames_per_chunk) frames = frames_per_chunk;
        for (size_t i = 0; i < frames; ++i) {
            interleaved[i * 2] = mono[first_frame + i];
            interleaved[i * 2 + 1] = mono[first_frame + i];
        }
        size_t written = 0;
        const esp_err_t volume_err = apply_output_volume();
        if (volume_err != ESP_OK) {
            err = volume_err;
            break;
        }
        err = i2s_channel_write(s_tx, interleaved, frames * AUDIO_FRAME_BYTES,
                                &written, AUDIO_IO_TIMEOUT_MS);
        if (err != ESP_OK) break;
        if (written == 0 || written > frames * AUDIO_FRAME_BYTES ||
            (written % AUDIO_FRAME_BYTES) != 0) {
            err = ESP_FAIL;
            break;
        }
        first_frame += written / AUDIO_FRAME_BYTES;
    }
    if (err == ESP_OK && operation_cancelled(cancelled, cancel_context)) {
        err = ESP_ERR_INVALID_STATE;
    }
    const esp_err_t silence_err = write_trailing_silence();
    if (err == ESP_OK && silence_err != ESP_OK) err = silence_err;
    if (err == ESP_OK && operation_cancelled(cancelled, cancel_context)) {
        err = ESP_ERR_INVALID_STATE;
    }
    s_operation_active = false;
    return err;
}

esp_err_t audio_test_play_stream_begin(void)
{
    if (s_state != AUDIO_STATE_READY || s_tx == NULL || !s_tx_enabled) {
        return ESP_ERR_INVALID_STATE;
    }
    if (s_operation_active) return ESP_ERR_INVALID_STATE;
    const esp_err_t volume_err = apply_output_volume();
    if (volume_err != ESP_OK) return volume_err;
    s_operation_active = true;
    return ESP_OK;
}

esp_err_t audio_test_play_stream_write(const uint8_t *pcm, size_t pcm_bytes,
                                       audio_test_cancel_fn_t cancelled,
                                       void *cancel_context)
{
    if (pcm == NULL || pcm_bytes == 0 || (pcm_bytes % sizeof(int16_t)) != 0) {
        return ESP_ERR_INVALID_ARG;
    }
    if (!s_operation_active || s_state != AUDIO_STATE_READY || s_tx == NULL) {
        return ESP_ERR_INVALID_STATE;
    }
    const int16_t *mono = (const int16_t *)pcm;
    const size_t total_frames = pcm_bytes / sizeof(int16_t);
    const size_t frames_per_chunk = AUDIO_IO_CHUNK_BYTES / AUDIO_FRAME_BYTES;
    int16_t interleaved[AUDIO_IO_CHUNK_BYTES / sizeof(int16_t)];
    size_t first_frame = 0;
    while (first_frame < total_frames) {
        if (operation_cancelled(cancelled, cancel_context)) return ESP_ERR_INVALID_STATE;
        size_t frames = total_frames - first_frame;
        if (frames > frames_per_chunk) frames = frames_per_chunk;
        for (size_t i = 0; i < frames; ++i) {
            interleaved[i * 2] = mono[first_frame + i];
            interleaved[i * 2 + 1] = mono[first_frame + i];
        }
        size_t written = 0;
        const esp_err_t volume_err = apply_output_volume();
        if (volume_err != ESP_OK) return volume_err;
        const size_t requested_bytes = frames * AUDIO_FRAME_BYTES;
        const esp_err_t err = i2s_channel_write(s_tx, interleaved, requested_bytes,
                                                &written, AUDIO_IO_TIMEOUT_MS);
        if (err != ESP_OK) return err;
        if (written == 0 || written > requested_bytes ||
            (written % AUDIO_FRAME_BYTES) != 0) return ESP_FAIL;
        first_frame += written / AUDIO_FRAME_BYTES;
    }
    return operation_cancelled(cancelled, cancel_context) ? ESP_ERR_INVALID_STATE : ESP_OK;
}

esp_err_t audio_test_play_stream_end(void)
{
    if (!s_operation_active) return ESP_ERR_INVALID_STATE;
    const esp_err_t err = write_trailing_silence();
    s_operation_active = false;
    return err;
}

static esp_err_t write_trailing_silence(void)
{
    static const uint8_t silence[AUDIO_DRAIN_BYTES];
    return write_all(silence, sizeof(silence), false);
}

esp_err_t audio_test_tone(void)
{
    if (!begin_operation("TONE")) {
        return s_state == AUDIO_STATE_READY ? ESP_ERR_INVALID_STATE : s_init_error;
    }
    esp_err_t err = ESP_OK;
    if (is_cancelled()) {
        err = ESP_ERR_INVALID_STATE;
    }

    int16_t chunk[AUDIO_IO_CHUNK_BYTES / sizeof(int16_t)];
    const size_t frames_per_chunk = sizeof(chunk) / AUDIO_FRAME_BYTES;
    const size_t total_frames = AUDIO_SAMPLE_RATE;
    for (size_t first_frame = 0; err == ESP_OK && first_frame < total_frames;
         first_frame += frames_per_chunk) {
        if (is_cancelled()) {
            err = ESP_ERR_INVALID_STATE;
            break;
        }
        size_t frames = total_frames - first_frame;
        if (frames > frames_per_chunk) {
            frames = frames_per_chunk;
        }
        for (size_t i = 0; i < frames; ++i) {
            float phase = (float)(first_frame + i) * 6.28318530718f * 1000.0f /
                          (float)AUDIO_SAMPLE_RATE;
            int16_t sample = (int16_t)lroundf(sinf(phase) * 4096.0f);
            chunk[i * 2] = sample;
            chunk[i * 2 + 1] = sample;
        }
        err = write_all(chunk, frames * AUDIO_FRAME_BYTES, true);
    }

    if (err == ESP_OK && is_cancelled()) {
        err = ESP_ERR_INVALID_STATE;
    }
    esp_err_t quiet_err = write_trailing_silence();
    if (err == ESP_OK && quiet_err != ESP_OK) {
        err = quiet_err;
    }
    if (err == ESP_OK && is_cancelled()) {
        err = ESP_ERR_INVALID_STATE;
    }
    s_operation_active = false;
    if (err == ESP_OK) {
        printf("AUDIO_TONE status=OK hz=1000 duration_ms=1000 amplitude=4096\n");
    } else {
        printf("AUDIO_TONE status=ERROR error=%s\n", esp_err_to_name(err));
    }
    return err;
}

esp_err_t audio_test_sound(void)
{
    if (!begin_operation("SOUND")) {
        return s_state == AUDIO_STATE_READY ? ESP_ERR_INVALID_STATE : s_init_error;
    }

    static const unsigned melody_hz[] = {440, 554, 659, 880};
    const size_t note_frames = AUDIO_SAMPLE_RATE / 2;
    const size_t total_frames = AUDIO_SAMPLE_RATE * 12;
    const size_t fade_frames = AUDIO_SAMPLE_RATE / 100; /* 10 ms at each note edge */
    int16_t chunk[AUDIO_IO_CHUNK_BYTES / sizeof(int16_t)];
    const size_t frames_per_chunk = sizeof(chunk) / AUDIO_FRAME_BYTES;
    esp_err_t err = ESP_OK;

    if (is_cancelled()) {
        err = ESP_ERR_INVALID_STATE;
    }

    for (size_t first_frame = 0; err == ESP_OK && first_frame < total_frames;
         first_frame += frames_per_chunk) {
        if (is_cancelled()) {
            err = ESP_ERR_INVALID_STATE;
            break;
        }
        size_t frames = total_frames - first_frame;
        if (frames > frames_per_chunk) frames = frames_per_chunk;
        for (size_t i = 0; i < frames; ++i) {
            const size_t frame = first_frame + i;
            const size_t note_index = (frame / note_frames) %
                                      (sizeof(melody_hz) / sizeof(melody_hz[0]));
            const size_t note_frame = frame % note_frames;
            float envelope = 1.0f;
            if (note_frame < fade_frames) {
                envelope = (float)note_frame / (float)fade_frames;
            }
            const size_t remaining = note_frames - note_frame - 1;
            if (remaining < fade_frames) {
                const float fade_out = (float)remaining / (float)fade_frames;
                if (fade_out < envelope) envelope = fade_out;
            }
            const float phase = (float)note_frame * 6.28318530718f *
                                (float)melody_hz[note_index] / (float)AUDIO_SAMPLE_RATE;
            const int16_t sample = (int16_t)lroundf(sinf(phase) * 8192.0f * envelope);
            chunk[i * 2] = sample;
            chunk[i * 2 + 1] = sample;
        }
        err = write_all(chunk, frames * AUDIO_FRAME_BYTES, true);
    }

    if (err == ESP_OK && is_cancelled()) err = ESP_ERR_INVALID_STATE;
    const esp_err_t quiet_err = write_trailing_silence();
    if (err == ESP_OK && quiet_err != ESP_OK) err = quiet_err;

    const esp_err_t volume_restore_err = apply_output_volume();
    printf("AUDIO_SOUND volume_apply=%s target=%d\n",
           esp_err_to_name(volume_restore_err), audio_test_get_output_volume());
    if (volume_restore_err != ESP_OK) {
        err = ESP_FAIL;
    } else if (err == ESP_OK && is_cancelled()) {
        err = ESP_ERR_INVALID_STATE;
    }

    s_operation_active = false;
    if (err == ESP_OK) {
        printf("AUDIO_SOUND status=OK duration_ms=12000 notes_hz=440,554,659,880 volume=%d amplitude=8192\n",
               audio_test_get_output_volume());
    } else {
        printf("AUDIO_SOUND status=ERROR error=%s\n", esp_err_to_name(err));
    }
    return err;
}

static esp_err_t reset_rx_for_record(void)
{
    if (is_cancelled()) {
        return ESP_ERR_INVALID_STATE;
    }
    esp_err_t err = i2s_channel_disable(s_rx);
    if (err != ESP_OK) {
        return err;
    }
    s_rx_enabled = false;
    err = i2s_channel_enable(s_rx);
    if (err == ESP_OK) {
        s_rx_enabled = true;
    }
    return err;
}

static esp_err_t read_exact_record(uint8_t *data, size_t length)
{
    size_t offset = 0;
    while (offset < length) {
        if (is_cancelled()) {
            return ESP_ERR_INVALID_STATE;
        }
        size_t request = length - offset;
        if (request > AUDIO_IO_CHUNK_BYTES) {
            request = AUDIO_IO_CHUNK_BYTES;
        }
        size_t received = 0;
        esp_err_t err = i2s_channel_read(s_rx, data + offset, request, &received,
                                         AUDIO_IO_TIMEOUT_MS);
        if (err != ESP_OK) {
            return err;
        }
        if (received == 0 || received > request) {
            return ESP_FAIL;
        }
        offset += received;
    }
    return ESP_OK;
}

static esp_err_t set_i2s_data_gpio(int din_gpio, bool enable_tx, bool enable_rx)
{
    if (!s_tx || !s_rx) {
        return ESP_ERR_INVALID_STATE;
    }

    esp_err_t err;
    if (s_rx_enabled) {
        err = i2s_channel_disable(s_rx);
        if (err != ESP_OK) {
            return err;
        }
        s_rx_enabled = false;
    }
    if (s_tx_enabled) {
        err = i2s_channel_disable(s_tx);
        if (err != ESP_OK) {
            return err;
        }
        s_tx_enabled = false;
    }

    i2s_std_gpio_config_t gpio_cfg = {
        .mclk = AUDIO_MCLK_GPIO,
        .bclk = AUDIO_BCLK_GPIO,
        .ws = AUDIO_WS_GPIO,
        .dout = AUDIO_DOUT_GPIO,
        .din = din_gpio,
        .invert_flags = {
            .mclk_inv = false,
            .bclk_inv = false,
            .ws_inv = false,
        },
    };
    err = i2s_channel_reconfig_std_gpio(s_tx, &gpio_cfg);
    if (err != ESP_OK) {
        return err;
    }
    gpio_cfg.dout = AUDIO_DOUT_GPIO;
    gpio_cfg.din = din_gpio;
    err = i2s_channel_reconfig_std_gpio(s_rx, &gpio_cfg);
    if (err != ESP_OK) {
        return err;
    }

    if (enable_tx) {
        err = i2s_channel_enable(s_tx);
        if (err != ESP_OK) {
            return err;
        }
        s_tx_enabled = true;
    }
    if (enable_rx) {
        err = i2s_channel_enable(s_rx);
        if (err != ESP_OK) {
            return err;
        }
        s_rx_enabled = true;
    }
    return ESP_OK;
}

typedef struct {
    TaskHandle_t notify_task;
    _Atomic bool stop;
    _Atomic bool finished;
    bool monitor_din;
    bool have_previous_din_level;
    int previous_din_level;
    size_t din_samples;
    size_t din_low;
    size_t din_high;
    size_t din_changes;
    size_t din_read_errors;
    esp_err_t tx_result;
} loop_tx_context_t;

static void loop_tx_task(void *arg)
{
    loop_tx_context_t *ctx = arg;
    TaskHandle_t notify_task = ctx->notify_task;
    int16_t chunk[AUDIO_IO_CHUNK_BYTES / sizeof(int16_t)];
    const size_t frames_per_chunk = sizeof(chunk) / AUDIO_FRAME_BYTES;
    const size_t total_frames = AUDIO_RECORD_FRAMES;
    esp_err_t err = ESP_OK;

    for (size_t first_frame = 0; first_frame < total_frames;
         first_frame += frames_per_chunk) {
        if (atomic_load_explicit(&ctx->stop, memory_order_acquire) || is_cancelled()) {
            err = ESP_ERR_INVALID_STATE;
            break;
        }
        size_t frames = total_frames - first_frame;
        if (frames > frames_per_chunk) {
            frames = frames_per_chunk;
        }
        for (size_t i = 0; i < frames; ++i) {
            size_t frame = first_frame + i;
            int16_t sample = 0;
            if (frame < AUDIO_SAMPLE_RATE) {
                float phase = (float)frame * 6.28318530718f * 1000.0f /
                              (float)AUDIO_SAMPLE_RATE;
                sample = (int16_t)lroundf(sinf(phase) * 4096.0f);
            }
            chunk[i * 2] = sample;
            chunk[i * 2 + 1] = sample;
        }
        err = write_all(chunk, frames * AUDIO_FRAME_BYTES, true);
        if (err != ESP_OK) {
            break;
        }
        if (ctx->monitor_din && first_frame < AUDIO_SAMPLE_RATE) {
            for (unsigned sample = 0; sample < 128; ++sample) {
                const int level = gpio_get_level(AUDIO_DIN_GPIO);
                if (level < 0) {
                    ++ctx->din_read_errors;
                    continue;
                }
                ++ctx->din_samples;
                if (level == 0) {
                    ++ctx->din_low;
                } else {
                    ++ctx->din_high;
                }
                if (ctx->have_previous_din_level && level != ctx->previous_din_level) {
                    ++ctx->din_changes;
                }
                ctx->previous_din_level = level;
                ctx->have_previous_din_level = true;
            }
        }
    }

    esp_err_t quiet_err = write_trailing_silence();
    if (err == ESP_OK && quiet_err != ESP_OK) {
        err = quiet_err;
    }
    ctx->tx_result = err;
    atomic_store_explicit(&ctx->finished, true, memory_order_release);
    xTaskNotifyGive(notify_task);
    vTaskDelete(NULL);
}

static esp_err_t capture_tone_loop(const char *operation_name,
                                   const char *capture_source,
                                   bool monitor_din)
{
    s_record_valid = false;
    s_pcm_bytes = 0;
    s_capture_source = "none";

    uint8_t *recording = s_pcm;
    if (!recording) {
        recording = allocate_recording_buffer(operation_name);
        if (recording) {
            s_pcm = recording;
        }
    }
    if (!recording) {
        return ESP_ERR_NO_MEM;
    }

    esp_err_t err = reset_rx_for_record();
    loop_tx_context_t tx_ctx = {
        .notify_task = xTaskGetCurrentTaskHandle(),
        .monitor_din = monitor_din,
        .tx_result = ESP_FAIL,
    };
    atomic_init(&tx_ctx.stop, false);
    atomic_init(&tx_ctx.finished, false);
    TaskHandle_t tx_task = NULL;
    if (err == ESP_OK && is_cancelled()) {
        err = ESP_ERR_INVALID_STATE;
    }
    if (err == ESP_OK &&
        xTaskCreatePinnedToCore(loop_tx_task, "audio_loop_tx", AUDIO_LOOP_TX_STACK,
                    &tx_ctx, tskIDLE_PRIORITY + 2, &tx_task,
                    SPHERIBOT_CORE_CONTROL) != pdPASS) {
        err = ESP_ERR_NO_MEM;
    }

    if (err == ESP_OK) {
        err = read_exact_record(recording, AUDIO_RECORD_BYTES);
    }
    if (err != ESP_OK && tx_task) {
        atomic_store_explicit(&tx_ctx.stop, true, memory_order_release);
    }
    if (tx_task) {
        TickType_t wait_ticks = pdMS_TO_TICKS(AUDIO_LOOP_WAIT_MS);
        while (!atomic_load_explicit(&tx_ctx.finished, memory_order_acquire)) {
            if (is_cancelled()) {
                atomic_store_explicit(&tx_ctx.stop, true, memory_order_release);
            }
            (void)ulTaskNotifyTake(pdTRUE, wait_ticks);
        }
        if (err == ESP_OK && tx_ctx.tx_result != ESP_OK) {
            err = tx_ctx.tx_result;
        }
    }
    if (monitor_din) {
        if (tx_task && atomic_load_explicit(&tx_ctx.finished, memory_order_acquire)) {
            printf("AUDIO_CODEC_PROBE_DIN samples=%u low=%u high=%u changes=%u read_errors=%u interpretation=sampled_levels_only not_frequency_measurement=1\n",
                   (unsigned)tx_ctx.din_samples, (unsigned)tx_ctx.din_low,
                   (unsigned)tx_ctx.din_high, (unsigned)tx_ctx.din_changes,
                   (unsigned)tx_ctx.din_read_errors);
        } else {
            printf("AUDIO_CODEC_PROBE_DIN samples=0 status=not_started interpretation=sampled_levels_only not_frequency_measurement=1\n");
        }
    }
    if (err == ESP_OK && is_cancelled()) {
        err = ESP_ERR_INVALID_STATE;
    }

    if (err == ESP_OK) {
        calculate_stats((const int16_t *)recording, AUDIO_RECORD_FRAMES, s_stats);
        s_pcm = recording;
        s_pcm_bytes = AUDIO_RECORD_BYTES;
        s_record_valid = true;
        s_capture_source = capture_source;
        printf("%s status=OK capture=%s bytes=%u frames=%u not_microphone_validation=1\n",
               operation_name, capture_source, (unsigned)s_pcm_bytes,
               (unsigned)AUDIO_RECORD_FRAMES);
        print_stats();
    } else {
        printf("%s status=ERROR error=%s capture=incomplete source=%s\n",
               operation_name, esp_err_to_name(err), capture_source);
    }
    return err;
}

esp_err_t audio_test_loop(void)
{
    if (!begin_operation("LOOP")) {
        return s_state == AUDIO_STATE_READY ? ESP_ERR_INVALID_STATE : s_init_error;
    }
    esp_err_t err = capture_tone_loop("AUDIO_LOOP", "codec-reference", false);
    s_operation_active = false;
    return err;
}

esp_err_t audio_test_codecprobe(void)
{
    if (!begin_operation("CODECPROBE")) {
        return s_state == AUDIO_STATE_READY ? ESP_ERR_INVALID_STATE : s_init_error;
    }

    s_record_valid = false;
    s_pcm_bytes = 0;
    s_capture_source = "none";
    esp_err_t gpio_dump_err = gpio_dump_io_configuration(stdout, 1ULL << AUDIO_DIN_GPIO);
    printf("AUDIO_CODEC_PROBE_DIN_CONFIG gpio=GPIO%d dump_rc=%s read_only=1\n",
           AUDIO_DIN_GPIO, esp_err_to_name(gpio_dump_err));
    esp_err_t operation_err = ESP_OK;
    int saved_value = 0;
    int probe_value = 0;
    int rc = ESP_CODEC_DEV_WRONG_STATE;
    bool saved_valid = false;
    bool restore_failed = false;

    if (!s_codec_if || !s_codec_if->get_reg || !s_codec_if->set_reg) {
        operation_err = ESP_ERR_INVALID_STATE;
        printf("AUDIO_CODEC_PROBE status=ERROR reason=codec_register_api_unavailable\n");
        goto finish;
    }

    rc = s_codec_if->get_reg(s_codec_if, 0x44, &saved_value);
    if (rc != ESP_CODEC_DEV_OK) {
        operation_err = ESP_FAIL;
        printf("AUDIO_CODEC_PROBE status=ERROR stage=save reg=0x44 rc=%d\n", rc);
        goto finish;
    }
    saved_valid = true;
    probe_value = (saved_value & ~0x70) | 0x60; /* DACL + DACR digital feedback */
    printf("AUDIO_CODEC_PROBE saved=0x%02X probe=0x%02X reg=0x44\n",
           (unsigned)(saved_value & 0xFF), (unsigned)(probe_value & 0xFF));

    if (is_cancelled()) {
        operation_err = ESP_ERR_INVALID_STATE;
    } else {
        rc = s_codec_if->set_reg(s_codec_if, 0x44, probe_value);
        printf("AUDIO_CODEC_PROBE write_probe rc=%d\n", rc);
        if (rc != ESP_CODEC_DEV_OK) {
            operation_err = ESP_FAIL;
        } else {
            int actual_value = 0;
            rc = s_codec_if->get_reg(s_codec_if, 0x44, &actual_value);
            printf("AUDIO_CODEC_PROBE probe_readback=0x%02X rc=%d match=%d\n",
                   (unsigned)(actual_value & 0xFF), rc,
                   rc == ESP_CODEC_DEV_OK && actual_value == probe_value ? 1 : 0);
            if (rc != ESP_CODEC_DEV_OK || actual_value != probe_value) {
                operation_err = ESP_FAIL;
            } else if (is_cancelled()) {
                operation_err = ESP_ERR_INVALID_STATE;
            } else {
                operation_err = capture_tone_loop("AUDIO_CODEC_PROBE",
                                                  "codec-digital-feedback", true);
            }
        }
    }

    if (saved_valid) {
        const int restore_rc = s_codec_if->set_reg(s_codec_if, 0x44, saved_value);
        int restored_value = 0;
        const int verify_rc = s_codec_if->get_reg(s_codec_if, 0x44, &restored_value);
        const bool restored = restore_rc == ESP_CODEC_DEV_OK &&
                              verify_rc == ESP_CODEC_DEV_OK &&
                              restored_value == saved_value;
        printf("AUDIO_CODEC_PROBE restore_saved=0x%02X rc=%d readback=0x%02X verify_rc=%d match=%d\n",
               (unsigned)(saved_value & 0xFF), restore_rc,
               (unsigned)(restored_value & 0xFF),
               verify_rc, restored ? 1 : 0);
        if (!restored) {
            restore_failed = true;
            s_record_valid = false;
            s_pcm_bytes = 0;
            s_capture_source = "unavailable";
            s_state = AUDIO_STATE_FAILED;
            s_init_error = ESP_FAIL;
            operation_err = ESP_FAIL;
            printf("AUDIO_CODEC_PROBE status=ERROR reason=register_restore_failed audio_state=FAILED recording=unavailable\n");
        }
    }

finish:
    if (!restore_failed && is_cancelled()) {
        s_record_valid = false;
        s_pcm_bytes = 0;
        s_capture_source = "none";
        operation_err = ESP_ERR_INVALID_STATE;
    }
    s_operation_active = false;
    if (operation_err == ESP_OK) {
        printf("AUDIO_CODEC_PROBE status=OK source=codec-digital-feedback not_microphone_validation=1\n");
    } else {
        printf("AUDIO_CODEC_PROBE status=ERROR error=%s\n", esp_err_to_name(operation_err));
    }
    return operation_err;
}

esp_err_t audio_test_selfloop(void)
{
    if (!begin_operation("SELFLOOP")) {
        return s_state == AUDIO_STATE_READY ? ESP_ERR_INVALID_STATE : s_init_error;
    }
    s_record_valid = false;
    s_pcm_bytes = 0;
    s_capture_source = "none";

    const bool restore_tx_enabled = s_tx_enabled;
    const bool restore_rx_enabled = s_rx_enabled;
    esp_err_t route_err = set_i2s_data_gpio(AUDIO_DOUT_GPIO,
                                            restore_tx_enabled,
                                            restore_rx_enabled);
    esp_err_t capture_err = ESP_OK;
    if (route_err == ESP_OK) {
        capture_err = capture_tone_loop("AUDIO_SELFLOOP", "esp-internal", false);
    } else {
        printf("AUDIO_SELFLOOP status=ERROR stage=route_to_gpio%d error=%s\n",
               AUDIO_DOUT_GPIO,
               esp_err_to_name(route_err));
    }

    esp_err_t restore_err = set_i2s_data_gpio(AUDIO_DIN_GPIO,
                                              restore_tx_enabled,
                                              restore_rx_enabled);
    if (restore_err != ESP_OK) {
        s_record_valid = false;
        s_pcm_bytes = 0;
        s_capture_source = "unavailable";
        s_state = AUDIO_STATE_FAILED;
        s_init_error = restore_err;
        printf("AUDIO_SELFLOOP status=ERROR reason=restore_din44_failed error=%s unavailable=1\n",
               esp_err_to_name(restore_err));
        s_operation_active = false;
        return restore_err;
    }

    esp_err_t result = route_err != ESP_OK ? route_err : capture_err;
    if (result != ESP_OK) {
        s_record_valid = false;
        s_pcm_bytes = 0;
        s_capture_source = "none";
    }
    printf("AUDIO_SELFLOOP_ROUTE status=restored din=%d tx_enabled=%d rx_enabled=%d\n",
           AUDIO_DIN_GPIO, s_tx_enabled, s_rx_enabled);
    s_operation_active = false;
    return result;
}

static void calculate_stats(const int16_t *pcm, size_t frames, channel_stats_t out[2])
{
    int64_t sums[2] = {0, 0};
    double sum_squares[2] = {0.0, 0.0};
    int peaks[2] = {0, 0};
    size_t clipping[2] = {0, 0};
    size_t zero[2] = {0, 0};

    for (size_t i = 0; i < frames; ++i) {
        for (size_t ch = 0; ch < 2; ++ch) {
            int value = pcm[i * 2 + ch];
            int magnitude = value < 0 ? -value : value;
            sums[ch] += value;
            sum_squares[ch] += (double)value * (double)value;
            if (magnitude > peaks[ch]) {
                peaks[ch] = magnitude;
            }
            if (magnitude >= 32760) {
                ++clipping[ch];
            }
            if (value == 0) {
                ++zero[ch];
            }
        }
    }

    for (size_t ch = 0; ch < 2; ++ch) {
        double dc = (double)sums[ch] / (double)frames;
        double variance = sum_squares[ch] / (double)frames - dc * dc;
        if (variance < 0.0) {
            variance = 0.0;
        }
        out[ch].dc = dc;
        out[ch].rms = sqrt(variance);
        out[ch].peak = peaks[ch];
        out[ch].clipping = clipping[ch];
        out[ch].zero = zero[ch];
    }
}

static void print_stats(void)
{
    for (size_t ch = 0; ch < 2; ++ch) {
        printf("AUDIO_STATS channel=%u dc=%.2f rms=%.2f peak=%d clipping=%u zero=%u\n",
               (unsigned)(ch + 1), s_stats[ch].dc, s_stats[ch].rms,
               s_stats[ch].peak, (unsigned)s_stats[ch].clipping,
               (unsigned)s_stats[ch].zero);
    }
}

static void invalidate_recording(void)
{
    s_record_valid = false;
    s_pcm_bytes = 0;
    s_capture_source = "none";
}

static esp_err_t countdown_before_record(const char *operation_name)
{
    for (unsigned remaining = 3; remaining > 0; --remaining) {
        if (is_cancelled()) return ESP_ERR_INVALID_STATE;
        printf("%s COUNTDOWN remaining=%u speak_now=1\n", operation_name, remaining);
        for (unsigned elapsed = 0; elapsed < 1000; elapsed += 20) {
            if (is_cancelled()) return ESP_ERR_INVALID_STATE;
            vTaskDelay(pdMS_TO_TICKS(20));
        }
    }
    return is_cancelled() ? ESP_ERR_INVALID_STATE : ESP_OK;
}

static esp_err_t capture_raw_record(const char *operation_name,
                                    const char *capture_source,
                                    bool countdown)
{
    invalidate_recording();
    uint8_t *recording = s_pcm;
    if (!recording) {
        recording = allocate_recording_buffer(operation_name);
        if (recording) {
            s_pcm = recording;
        }
    }
    if (!recording) {
        return ESP_ERR_NO_MEM;
    }

    esp_err_t err = countdown ? countdown_before_record(operation_name) : ESP_OK;
    if (err == ESP_OK) err = reset_rx_for_record();
    if (err == ESP_OK) {
        err = read_exact_record(recording, AUDIO_RECORD_BYTES);
    }
    if (err == ESP_OK) {
        if (is_cancelled()) {
            err = ESP_ERR_INVALID_STATE;
        }
    }
    if (err == ESP_OK) {
        calculate_stats((const int16_t *)recording, AUDIO_RECORD_FRAMES, s_stats);
        s_pcm = recording;
        s_pcm_bytes = AUDIO_RECORD_BYTES;
        s_record_valid = true;
        s_capture_source = capture_source;
        printf("%s status=OK bytes=%u frames=%u capture=complete source=%s\n",
               operation_name,
               (unsigned)s_pcm_bytes, (unsigned)AUDIO_RECORD_FRAMES,
               s_capture_source);
        print_stats();
    } else {
        printf("%s status=ERROR error=%s\n", operation_name, esp_err_to_name(err));
    }
    return err;
}

static void mark_codec_restore_failed(const char *operation_name, uint8_t reg)
{
    invalidate_recording();
    s_capture_source = "unavailable";
    s_state = AUDIO_STATE_FAILED;
    s_init_error = ESP_FAIL;
    printf("%s status=ERROR reason=register_restore_failed reg=0x%02X audio_state=FAILED recording=unavailable\n",
           operation_name, reg);
}

esp_err_t audio_test_record(void)
{
    if (!begin_operation("RECORD")) {
        return s_state == AUDIO_STATE_READY ? ESP_ERR_INVALID_STATE : s_init_error;
    }
    esp_err_t err = capture_raw_record("AUDIO_RECORD", "es8311-sdout", false);
    s_operation_active = false;
    return err;
}

esp_err_t audio_test_adcprobe(void)
{
    if (!begin_operation("ADCPROBE")) {
        return s_state == AUDIO_STATE_READY ? ESP_ERR_INVALID_STATE : s_init_error;
    }

    invalidate_recording();
    const uint8_t reg = 0x44;
    int saved_value = 0;
    esp_err_t operation_err = ESP_OK;
    bool saved_valid = false;
    bool restore_failed = false;

    if (!s_codec_if || !s_codec_if->get_reg || !s_codec_if->set_reg) {
        operation_err = ESP_ERR_INVALID_STATE;
        printf("AUDIO_ADC_PROBE status=ERROR reason=codec_register_api_unavailable\n");
        goto finish;
    }

    int rc = s_codec_if->get_reg(s_codec_if, reg, &saved_value);
    if (rc != ESP_CODEC_DEV_OK) {
        operation_err = ESP_FAIL;
        printf("AUDIO_ADC_PROBE status=ERROR stage=save reg=0x%02X rc=%d\n", reg, rc);
        goto finish;
    }
    saved_valid = true;
    const int adc_adc_value = saved_value & ~0x70; /* ADCDAT_SEL=0: ADC + ADC */
    printf("AUDIO_ADC_PROBE saved=0x%02X probe=0x%02X reg=0x44 route=ADC+ADC\n",
           (unsigned)(saved_value & 0xFF), (unsigned)(adc_adc_value & 0xFF));

    if (is_cancelled()) {
        operation_err = ESP_ERR_INVALID_STATE;
    } else {
        rc = s_codec_if->set_reg(s_codec_if, reg, adc_adc_value);
        printf("AUDIO_ADC_PROBE write_probe rc=%d\n", rc);
        if (rc != ESP_CODEC_DEV_OK) {
            operation_err = ESP_FAIL;
        } else {
            int actual_value = 0;
            rc = s_codec_if->get_reg(s_codec_if, reg, &actual_value);
            printf("AUDIO_ADC_PROBE probe_readback=0x%02X rc=%d match=%d\n",
                   (unsigned)(actual_value & 0xFF), rc,
                   rc == ESP_CODEC_DEV_OK && actual_value == adc_adc_value ? 1 : 0);
            if (rc != ESP_CODEC_DEV_OK || actual_value != adc_adc_value) {
                operation_err = ESP_FAIL;
            } else {
                operation_err = capture_raw_record("AUDIO_ADC_PROBE",
                                                   "es8311-adc-adc", true);
            }
        }
    }

    if (saved_valid) {
        const int restore_rc = s_codec_if->set_reg(s_codec_if, reg, saved_value);
        int restored_value = 0;
        const int verify_rc = s_codec_if->get_reg(s_codec_if, reg, &restored_value);
        const bool restored = restore_rc == ESP_CODEC_DEV_OK &&
                              verify_rc == ESP_CODEC_DEV_OK &&
                              restored_value == saved_value;
        printf("AUDIO_ADC_PROBE restore_saved=0x%02X rc=%d readback=0x%02X verify_rc=%d match=%d\n",
               (unsigned)(saved_value & 0xFF), restore_rc,
               (unsigned)(restored_value & 0xFF), verify_rc, restored ? 1 : 0);
        if (!restored) {
            restore_failed = true;
            mark_codec_restore_failed("AUDIO_ADC_PROBE", reg);
            operation_err = ESP_FAIL;
        }
    }

finish:
    if (!restore_failed && is_cancelled()) {
        invalidate_recording();
        operation_err = ESP_ERR_INVALID_STATE;
    }
    s_operation_active = false;
    printf("AUDIO_ADC_PROBE status=%s error=%s recording=%s\n",
           operation_err == ESP_OK ? "OK" : "ERROR",
           operation_err == ESP_OK ? "ESP_OK" : esp_err_to_name(operation_err),
           s_record_valid ? "complete" : "none");
    return operation_err;
}

esp_err_t audio_test_adcreset(void)
{
    if (!begin_operation("ADCRESET")) {
        return s_state == AUDIO_STATE_READY ? ESP_ERR_INVALID_STATE : s_init_error;
    }

    invalidate_recording();
    const uint8_t reset_reg = 0x00;
    const uint8_t route_reg = 0x44;
    int saved_reset = 0;
    int saved_route = 0;
    esp_err_t operation_err = ESP_OK;
    bool reset_saved = false;
    bool route_saved = false;
    bool restore_failed = false;
    bool reset_restore_failed = false;
    bool route_restore_failed = false;

    if (!s_codec_if || !s_codec_if->get_reg || !s_codec_if->set_reg) {
        operation_err = ESP_ERR_INVALID_STATE;
        printf("AUDIO_ADC_RESET status=ERROR reason=codec_register_api_unavailable\n");
        goto finish;
    }

    int rc = s_codec_if->get_reg(s_codec_if, route_reg, &saved_route);
    if (rc != ESP_CODEC_DEV_OK) {
        operation_err = ESP_FAIL;
        printf("AUDIO_ADC_RESET status=ERROR stage=save reg=0x44 rc=%d\n", rc);
        goto finish;
    }
    route_saved = true;
    rc = s_codec_if->get_reg(s_codec_if, reset_reg, &saved_reset);
    if (rc != ESP_CODEC_DEV_OK) {
        operation_err = ESP_FAIL;
        printf("AUDIO_ADC_RESET status=ERROR stage=save reg=0x00 rc=%d\n", rc);
        goto restore;
    }
    reset_saved = true;

    if (saved_reset & 0x02) {
        operation_err = ESP_ERR_INVALID_STATE;
        printf("AUDIO_ADC_RESET status=ERROR reason=reset_bit_already_set saved=0x%02X; pulse_skipped=1\n",
               (unsigned)(saved_reset & 0xFF));
        goto restore;
    }

    printf("AUDIO_ADC_RESET saved00=0x%02X saved44=0x%02X adc_adc=0x%02X reset00=0x%02X\n",
           (unsigned)(saved_reset & 0xFF), (unsigned)(saved_route & 0xFF),
           (unsigned)((saved_route & ~0x70) & 0xFF),
           (unsigned)((saved_reset | 0x02) & 0xFF));
    if (is_cancelled()) {
        operation_err = ESP_ERR_INVALID_STATE;
        goto restore;
    }

    const int adc_adc_value = saved_route & ~0x70; /* ADCDAT_SEL=0: ADC + ADC */
    rc = s_codec_if->set_reg(s_codec_if, route_reg, adc_adc_value);
    int actual_route = 0;
    const int route_read_rc = s_codec_if->get_reg(s_codec_if, route_reg, &actual_route);
    const bool route_set = rc == ESP_CODEC_DEV_OK && route_read_rc == ESP_CODEC_DEV_OK &&
                           actual_route == adc_adc_value;
    printf("AUDIO_ADC_RESET route_write=0x%02X rc=%d readback=0x%02X verify_rc=%d match=%d\n",
           (unsigned)(adc_adc_value & 0xFF), rc, (unsigned)(actual_route & 0xFF),
           route_read_rc, route_set ? 1 : 0);
    if (!route_set) {
        operation_err = ESP_FAIL;
        goto restore;
    }
    if (is_cancelled()) {
        operation_err = ESP_ERR_INVALID_STATE;
        goto restore;
    }

    {
        const int asserted_value = saved_reset | 0x02;
        rc = s_codec_if->set_reg(s_codec_if, reset_reg, asserted_value);
        int actual_reset = 0;
        const int reset_read_rc = s_codec_if->get_reg(s_codec_if, reset_reg, &actual_reset);
        const bool asserted = rc == ESP_CODEC_DEV_OK && reset_read_rc == ESP_CODEC_DEV_OK &&
                              actual_reset == asserted_value;
        printf("AUDIO_ADC_RESET assert=0x%02X rc=%d readback=0x%02X verify_rc=%d match=%d\n",
               (unsigned)(asserted_value & 0xFF), rc, (unsigned)(actual_reset & 0xFF),
               reset_read_rc, asserted ? 1 : 0);
        if (!asserted) {
            operation_err = ESP_FAIL;
            goto restore;
        }
        vTaskDelay(pdMS_TO_TICKS(10));
        if (is_cancelled()) {
            operation_err = ESP_ERR_INVALID_STATE;
            goto restore;
        }
    }

    /* Release only ADC digital reset; preserve the rest of the saved 0x00 value. */
    {
        const int release_rc = s_codec_if->set_reg(s_codec_if, reset_reg, saved_reset);
        int released_value = 0;
        const int release_read_rc = s_codec_if->get_reg(s_codec_if, reset_reg, &released_value);
        const bool released = release_rc == ESP_CODEC_DEV_OK &&
                              release_read_rc == ESP_CODEC_DEV_OK &&
                              released_value == saved_reset;
        printf("AUDIO_ADC_RESET release=0x%02X rc=%d readback=0x%02X verify_rc=%d match=%d\n",
               (unsigned)(saved_reset & 0xFF), release_rc,
               (unsigned)(released_value & 0xFF), release_read_rc, released ? 1 : 0);
        if (!released) {
            operation_err = ESP_FAIL;
            goto restore;
        }
    }

    if (operation_err == ESP_OK && !is_cancelled()) {
        operation_err = capture_raw_record("AUDIO_ADC_RESET",
                                           "es8311-adc-digital-reset", true);
    }

restore:
    if (reset_saved) {
        const int restore_rc = s_codec_if->set_reg(s_codec_if, reset_reg, saved_reset);
        int restored_value = 0;
        const int verify_rc = s_codec_if->get_reg(s_codec_if, reset_reg, &restored_value);
        const bool restored = restore_rc == ESP_CODEC_DEV_OK &&
                              verify_rc == ESP_CODEC_DEV_OK && restored_value == saved_reset;
        printf("AUDIO_ADC_RESET restore00=0x%02X rc=%d readback=0x%02X verify_rc=%d match=%d\n",
               (unsigned)(saved_reset & 0xFF), restore_rc,
               (unsigned)(restored_value & 0xFF), verify_rc, restored ? 1 : 0);
        if (!restored) {
            restore_failed = true;
            reset_restore_failed = true;
        }
    }
    if (route_saved) {
        const int restore_rc = s_codec_if->set_reg(s_codec_if, route_reg, saved_route);
        int restored_value = 0;
        const int verify_rc = s_codec_if->get_reg(s_codec_if, route_reg, &restored_value);
        const bool restored = restore_rc == ESP_CODEC_DEV_OK &&
                              verify_rc == ESP_CODEC_DEV_OK && restored_value == saved_route;
        printf("AUDIO_ADC_RESET restore44=0x%02X rc=%d readback=0x%02X verify_rc=%d match=%d\n",
               (unsigned)(saved_route & 0xFF), restore_rc,
               (unsigned)(restored_value & 0xFF), verify_rc, restored ? 1 : 0);
        if (!restored) {
            restore_failed = true;
            route_restore_failed = true;
        }
    }
    if (restore_failed) {
        if (reset_restore_failed) {
            mark_codec_restore_failed("AUDIO_ADC_RESET", reset_reg);
        }
        if (route_restore_failed) {
            mark_codec_restore_failed("AUDIO_ADC_RESET", route_reg);
        }
        operation_err = ESP_FAIL;
    }

finish:
    if (!restore_failed && is_cancelled()) {
        invalidate_recording();
        operation_err = ESP_ERR_INVALID_STATE;
    }
    s_operation_active = false;
    printf("AUDIO_ADC_RESET status=%s error=%s recording=%s\n",
           operation_err == ESP_OK ? "OK" : "ERROR",
           operation_err == ESP_OK ? "ESP_OK" : esp_err_to_name(operation_err),
           s_record_valid ? "complete" : "none");
    return operation_err;
}

esp_err_t audio_test_play(void)
{
    if (!begin_operation("PLAY")) {
        return s_state == AUDIO_STATE_READY ? ESP_ERR_INVALID_STATE : s_init_error;
    }
    if (!s_record_valid || !s_pcm || s_pcm_bytes != AUDIO_RECORD_BYTES) {
        s_operation_active = false;
        printf("AUDIO_PLAY status=ERROR reason=no_complete_recording\n");
        return ESP_ERR_INVALID_STATE;
    }

    esp_err_t err = ESP_OK;
    if (is_cancelled()) {
        err = ESP_ERR_INVALID_STATE;
    } else {
        err = write_all(s_pcm, s_pcm_bytes, true);
    }
    if (err == ESP_OK && is_cancelled()) {
        err = ESP_ERR_INVALID_STATE;
    }
    esp_err_t quiet_err = write_trailing_silence();
    if (err == ESP_OK && quiet_err != ESP_OK) {
        err = quiet_err;
    }
    if (err == ESP_OK && is_cancelled()) {
        err = ESP_ERR_INVALID_STATE;
    }
    s_operation_active = false;
    if (err == ESP_OK) {
        printf("AUDIO_PLAY status=OK bytes=%u volume=%d\n",
               (unsigned)s_pcm_bytes, audio_test_get_output_volume());
    } else {
        printf("AUDIO_PLAY status=ERROR error=%s\n", esp_err_to_name(err));
    }
    return err;
}

static uint32_t fnv1a(const uint8_t *data, size_t length)
{
    uint32_t hash = 2166136261u;
    for (size_t i = 0; i < length; ++i) {
        hash ^= data[i];
        hash *= 16777619u;
    }
    return hash;
}

static bool write_line(const char *line, size_t length)
{
    char output[320];
    if (length + 1 > sizeof(output)) {
        return false;
    }
    memcpy(output, line, length);
    output[length] = '\n';
    return fwrite(output, 1, length + 1, stdout) == length + 1;
}

esp_err_t audio_test_dump(void)
{
    if (!begin_operation("DUMP")) {
        return s_state == AUDIO_STATE_READY ? ESP_ERR_INVALID_STATE : s_init_error;
    }
    if (!s_record_valid || !s_pcm || s_pcm_bytes != AUDIO_RECORD_BYTES) {
        s_operation_active = false;
        printf("AUDIO_DUMP status=ERROR reason=no_complete_recording\n");
        return ESP_ERR_INVALID_STATE;
    }

    uint32_t hash = fnv1a(s_pcm, s_pcm_bytes);
    char line[320];
    int count = snprintf(line, sizeof(line),
                         "AUDIO_BEGIN rate=%d channels=2 bits=16 bytes=%u fnv1a=%08" PRIx32,
                         AUDIO_SAMPLE_RATE, (unsigned)s_pcm_bytes, hash);
    esp_err_t err = count > 0 && (size_t)count < sizeof(line) &&
                    write_line(line, (size_t)count) ? ESP_OK : ESP_FAIL;

    for (size_t offset = 0; err == ESP_OK && offset < s_pcm_bytes; ) {
        if (is_cancelled()) {
            err = ESP_ERR_INVALID_STATE;
            break;
        }
        size_t bytes = s_pcm_bytes - offset;
        if (bytes > 128) {
            bytes = 128;
        }
        count = snprintf(line, sizeof(line), "AUDIO_DATA offset=%u ", (unsigned)offset);
        if (count < 0 || (size_t)count + bytes * 2 >= sizeof(line)) {
            err = ESP_FAIL;
            break;
        }
        size_t pos = (size_t)count;
        for (size_t i = 0; i < bytes; ++i) {
            static const char hex[] = "0123456789ABCDEF";
            uint8_t value = s_pcm[offset + i];
            line[pos++] = hex[value >> 4];
            line[pos++] = hex[value & 0x0f];
        }
        if (!write_line(line, pos)) {
            err = ESP_FAIL;
            break;
        }
        offset += bytes;
    }

    if (err == ESP_OK && !is_cancelled()) {
        count = snprintf(line, sizeof(line), "AUDIO_END bytes=%u fnv1a=%08" PRIx32,
                         (unsigned)s_pcm_bytes, hash);
        if (count < 0 || (size_t)count >= sizeof(line) ||
            !write_line(line, (size_t)count)) {
            err = ESP_FAIL;
        }
    } else if (err == ESP_OK) {
        err = ESP_ERR_INVALID_STATE;
    }

    s_operation_active = false;
    if (err != ESP_OK) {
        printf("AUDIO_DUMP status=ERROR error=%s\n", esp_err_to_name(err));
    }
    return err;
}

void audio_test_status(void)
{
    static const uint8_t registers[] = {
        0x00, 0x01, 0x02, 0x03, 0x04, 0x05, 0x06, 0x07, 0x08, 0x09, 0x0A,
        0x0B, 0x0C, 0x0D, 0x0E, 0x0F, 0x10, 0x11, 0x12, 0x13, 0x14, 0x15,
        0x16, 0x17, 0x18, 0x19, 0x1A, 0x1B, 0x1C,
        0x31, 0x32, 0x37, 0x44, 0xFD, 0xFE, 0xFF,
    };
    const char *state = s_state == AUDIO_STATE_READY ? "ready" :
                        s_state == AUDIO_STATE_FAILED ? "unavailable" : "not_initialized";
    printf("AUDIO_STATUS state=%s recording=%s bytes=%u capture_source=%s buffer=%s psram=%s psram_size=%u busy=%s\n",
           state, s_record_valid ? "complete" : "none", (unsigned)s_pcm_bytes,
           s_capture_source, s_pcm_memory,
           esp_psram_is_initialized() ? "ready" : "unavailable",
           esp_psram_is_initialized() ? (unsigned)esp_psram_get_size() : 0u,
           s_operation_active ? "yes" : "no");
    if (s_state == AUDIO_STATE_FAILED) {
        printf("AUDIO_STATUS init_error=%s\n", esp_err_to_name(s_init_error));
    }
    if (s_record_valid) {
        print_stats();
    }

    unsigned failures = 0;
    for (size_t i = 0; i < sizeof(registers) / sizeof(registers[0]); ++i) {
        uint8_t value = 0;
        int rc = ESP_ERR_INVALID_STATE;
        if (s_ctrl_if && s_ctrl_if->read_reg) {
            rc = s_ctrl_if->read_reg(s_ctrl_if, registers[i], 1, &value, 1);
        }
        printf("AUDIO_REG reg=0x%02X value=0x%02X rc=%d\n",
               registers[i], value, rc);
        if (rc != ESP_CODEC_DEV_OK) {
            ++failures;
        }
    }
    printf("AUDIO_REG_STATUS status=%s count=%u failures=%u\n",
           failures == 0 ? "OK" : "ERROR",
           (unsigned)(sizeof(registers) / sizeof(registers[0])), failures);
}

void audio_test_report(void)
{
    const char *state = s_state == AUDIO_STATE_READY ? "ready" :
                        s_state == AUDIO_STATE_FAILED ? "failed" : "uninit";
    printf("AUDIO_IO state=%s rx=%d tx=%d rx_on=%d tx_on=%d op_active=%d\n", state,
           s_rx != NULL, s_tx != NULL, s_rx_enabled, s_tx_enabled, s_operation_active);
}
