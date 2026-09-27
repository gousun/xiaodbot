#pragma once

/* WiFi 固定写入（S2.1）；ESP32-S3 仅支持 2.4GHz，不能用 _5G 后缀的 SSID */
#define WIFI_SSID           "Xiaomi_0C30"
#define WIFI_PASSWORD       "12345678"

/* PC 桥接地址：烧录前确认改成 PC 当前的局域网 IP（UI/桥接启动时会打印） */
#define PC_HOST             "192.168.31.199"
#define PC_PORT             8765

#define DEVICE_ID           "s3-xiaozhi"

/* 音频契约（S2.3） */
#define AUDIO_SAMPLE_RATE   16000
#define AUDIO_CHANNELS      1
#define AUDIO_FRAME_SAMPLES 1024    /* 64ms/帧 */
#define LISTEN_TIMEOUT_MS   30000   /* LISTENING 超时自动 stop */

/* 按键（S2.5） */
#define BUTTON_LONG_MS      800
