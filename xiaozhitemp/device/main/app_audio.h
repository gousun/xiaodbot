#pragma once

#include <stdint.h>
#include <stddef.h>
#include "esp_err.h"

/* I2S 16 kHz / 16-bit / mono，引脚见 board_pins.h */
esp_err_t app_audio_init(void);

/* 读一帧麦克风（samples 个样本，阻塞），返回实际样本数 */
esp_err_t app_audio_record_read(int16_t *buf, size_t samples, size_t *out_read, int timeout_ms);

/* 阻塞写放音样本 */
esp_err_t app_audio_play(const int16_t *buf, size_t samples);

/* 清空放音缓冲并静音短时 */
esp_err_t app_audio_play_clear(void);

esp_err_t app_audio_mic_set_gain(int db); /* ES8311 PGA，0~42 */
esp_err_t app_audio_speaker_set_volume(int pct); /* 0~100 */
