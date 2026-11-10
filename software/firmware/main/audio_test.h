#pragma once

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

#include "driver/i2c_master.h"
#include "esp_err.h"

typedef bool (*audio_test_cancel_fn_t)(void *context);
typedef esp_err_t (*audio_test_pcm_sink_fn_t)(const uint8_t *pcm, size_t pcm_bytes,
                                              void *context);
typedef bool (*audio_test_stop_fn_t)(void *context);

esp_err_t audio_test_init(i2c_master_bus_handle_t bus);
esp_err_t audio_test_set_output_volume(int volume);
int audio_test_get_output_volume(void);
esp_err_t audio_test_capture_mono(uint8_t *pcm, size_t pcm_bytes,
                                  audio_test_cancel_fn_t cancelled,
                                  void *cancel_context);
esp_err_t audio_test_play_mono(const uint8_t *pcm, size_t pcm_bytes,
                               audio_test_cancel_fn_t cancelled,
                               void *cancel_context);
esp_err_t audio_test_capture_mono_stream(uint32_t duration_ms,
                                         audio_test_pcm_sink_fn_t sink,
                                         void *sink_context,
                                         audio_test_cancel_fn_t cancelled,
                                         void *cancel_context);
esp_err_t audio_test_capture_mono_stream_auto(uint32_t duration_ms,
                                              audio_test_pcm_sink_fn_t sink,
                                              void *sink_context,
                                              audio_test_stop_fn_t stop,
                                              void *stop_context,
                                              audio_test_cancel_fn_t cancelled,
                                              void *cancel_context);
esp_err_t audio_test_play_stream_begin(void);
esp_err_t audio_test_play_stream_write(const uint8_t *pcm, size_t pcm_bytes,
                                       audio_test_cancel_fn_t cancelled,
                                       void *cancel_context);
esp_err_t audio_test_play_stream_end(void);
esp_err_t audio_test_tone(void);
esp_err_t audio_test_sound(void);
esp_err_t audio_test_record(void);
esp_err_t audio_test_loop(void);
esp_err_t audio_test_codecprobe(void);
esp_err_t audio_test_selfloop(void);
esp_err_t audio_test_adcprobe(void);
esp_err_t audio_test_adcreset(void);
esp_err_t audio_test_play(void);
esp_err_t audio_test_dump(void);
void audio_test_status(void);
/* 一行音频状态：I2S 通道是否就绪、有没有别的操作占着。
 * 云端 ASR/TTS 失败最后都会落到这几种状态上，没有这一行只能靠猜。 */
void audio_test_report(void);
