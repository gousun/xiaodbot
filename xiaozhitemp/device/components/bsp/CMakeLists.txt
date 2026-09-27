idf_component_register(
    SRCS "oled/oled.c" "es8311/es8311.c"
    INCLUDE_DIRS "oled" "es8311"
    REQUIRES driver freertos esp_common
)
