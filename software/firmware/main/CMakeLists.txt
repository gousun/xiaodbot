idf_component_register(SRCS "main.c" "audio_test.c" "voice_service.c" "wake_service.c" "pwm_test.c" "display_test.c" "eye_face.c" "camera_test.c" "camera_preview.c" "camera_signal_probe.c" "rtc_camera_service.c" "rtc_peer_allocator.c"
                             "net_config.c" "device_config.c" "run_mode.c" "ble_provision.c" "ble_iot.c" "network_service.c" "device_control.c" "ota_service.c"
                             "cloud_http.c" "cloud_base64.c" "cloud_time.c" "cloud_asr.c" "cloud_tts.c"
                             "cloud_prompt.c" "cloud_action.c" "cloud_llm.c" "cloud_session.c"
                             "cloud_vision.c"
                       INCLUDE_DIRS "."
                       REQUIRES esp_driver_i2c esp_driver_gpio esp_driver_pcnt esp_driver_i2s
                                esp_driver_spi esp_lcd esp_lcd_gc9a01
                                esp_codec_dev esp32-camera esp_timer cjson nvs_flash
                                esp_wifi esp_netif esp_event esp_websocket_client esp_psram esp-sr
                                esp_http_server esp_http_client app_update mbedtls lwip esp_peer esp_mm bt)

target_link_options(${COMPONENT_LIB} INTERFACE "-Wl,--wrap=SCCB_Write")
