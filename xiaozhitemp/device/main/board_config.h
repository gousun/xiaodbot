#pragma once

/* WiFi 固定写入（S2.1） */
#define WIFI_SSID           "Xiaomi_0C30_5G"
#define WIFI_PASSWORD       "12345678"

/* PC 桥接地址：烧录前改成 PC 的局域网 IP */
#define PC_HOST             "192.168.1.100"
#define PC_PORT             8765

#define DEVICE_ID           "s3-xiaozhi"

/* 音频契约（S2.3） */
#define AUDIO_SAMPLE_RATE   16000
#define AUDIO_CHANNELS      1
#define AUDIO_FRAME_SAMPLES 1024    /* 64ms/帧 */
#define LISTEN_TIMEOUT_MS   30000   /* LISTENING 超时自动 stop */

/* 按键（S2.5） */
#define BUTTON_LONG_MS      800
