idf_component_register(SRCS "main.c" INCLUDE_DIRS "." REQUIRES robot_iot nvs_flash esp_driver_gpio esp_driver_usb_serial_jtag)
if(ROBOT_IOT_PRIVATE_INCLUDE)
 target_include_directories(${COMPONENT_LIB} PRIVATE "${ROBOT_IOT_PRIVATE_INCLUDE}")
endif()
