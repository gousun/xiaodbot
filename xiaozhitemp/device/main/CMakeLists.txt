idf_component_register(
    SRCS "app_main.c" "app_ui.c" "app_audio.c" "app_button.c" "app_net.c" "app_session.c" "ws_client.c"
    INCLUDE_DIRS "."
    REQUIRES bsp driver esp_wifi esp_netif nvs_flash esp_event json esp_timer freertos
)
